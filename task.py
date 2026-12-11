import os
import time
import requests
import re
import shutil
from pathlib import Path
import hashlib
import json
import logging
import threading
from urllib.parse import urlparse, parse_qs
import web_ui
import downloader
import health

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# Enable debug logging with environment variable
if os.getenv("DEBUG_LOGGING", "false").lower() == "true":
    logger.setLevel(logging.DEBUG)


class M3UItem:
    def __init__(self, title, url, group_title, tvg_id="", tvg_name="", tvg_logo=""):
        self.title = title
        self.url = url
        self.group_title = group_title
        self.tvg_id = tvg_id
        self.tvg_name = tvg_name
        self.tvg_logo = tvg_logo


class SeriesItem(M3UItem):
    def __init__(
        self,
        title,
        url,
        group_title,
        season=None,
        episode=None,
        series_name=None,
        **kwargs,
    ):
        super().__init__(title, url, group_title, **kwargs)
        self.season = season
        self.episode = episode
        self.series_name = series_name
        # series_name may get a group suffix for duplicates; keep the filter name
        self.base_series_name = series_name


class MovieItem(M3UItem):
    def __init__(self, title, url, group_title, year=None, **kwargs):
        super().__init__(title, url, group_title, **kwargs)
        self.year = year


class LiveTVItem(M3UItem):
    def __init__(self, title, url, group_title, **kwargs):
        super().__init__(title, url, group_title, **kwargs)


# Some providers reject the default python-requests User-Agent with 403
USER_AGENT = os.getenv("M3U_USER_AGENT", "VLC/3.0.20 LibVLC/3.0.20")


def download_m3u_file(url, destination):
    response = requests.get(url, headers={"User-Agent": USER_AGENT})
    if response.status_code == 200:
        with open(destination, "wb") as file:
            file.write(response.content)
        logger.info(f"Downloaded M3U file to {destination}")
        return True
    else:
        logger.error(
            f"Failed to download M3U file. Status code: {response.status_code}"
        )
        return False


def parse_m3u_file(file_path):
    items = []

    try:
        with open(file_path, "r", encoding="utf-8") as file:
            content = file.read()
    except UnicodeDecodeError:
        # Try with another encoding if UTF-8 fails
        with open(file_path, "r", encoding="latin-1") as file:
            content = file.read()

    # Skip first line if it's #EXTM3U
    if content.strip().startswith("#EXTM3U"):
        content = content[content.find("#EXTM3U") + len("#EXTM3U") :]

    # Split by #EXTINF to get individual entries
    entries = content.split("#EXTINF:")[1:]

    # Groups listed here never reach the UI, STRM files or notifications
    excluded_groups = {
        g.strip().lower() for g in os.getenv("EXCLUDE_GROUPS", "").split(",") if g.strip()
    }

    for entry in entries:
        lines = entry.strip().split("\n", 1)
        if len(lines) < 2:
            continue

        info_line = lines[0]
        url = lines[1].strip()

        # Extract metadata from info line
        tvg_id = extract_attribute(info_line, "tvg-id")
        tvg_name = extract_attribute(info_line, "tvg-name")
        tvg_logo = extract_attribute(info_line, "tvg-logo")
        group_title = extract_attribute(info_line, "group-title")
        if group_title.strip().lower() in excluded_groups:
            continue

        # Extract title (the part after the last comma in the info line)
        title_match = re.search(r",\s*([^,]+)$", info_line)
        title = title_match.group(1) if title_match else info_line

        items.append(
            {
                "title": title,
                "url": url,
                "tvg_id": tvg_id,
                "tvg_name": tvg_name,
                "tvg_logo": tvg_logo,
                "group_title": group_title,
            }
        )

    return items


def extract_attribute(text, attr_name):
    pattern = attr_name + '="([^"]*)"'
    match = re.search(pattern, text)
    return match.group(1) if match else ""


def detect_content_type(url):
    """Detect content type from URL pattern."""
    # Any container counts: the provider serves some titles as .mp4 or .avi
    if "/movie/" in url:
        return "movie"
    elif "/series/" in url:
        return "series"
    else:
        return "live"


def categorize_items(items, all=False):
    """Categorize items based on URL pattern + title filters. No filters = no output."""
    filters = web_ui.load_filters()

    series_filters = filters.get("series", [])
    movies_filters = filters.get("movies", [])
    live_filters = filters.get("live", [])
    live_groups_filters = os.getenv("LIVE_GROUPS", "").split(",")

    series_items = []
    movie_items = []
    live_items = []

    for item in items:
        url = item.get("url", "")
        group = item.get("group_title", "")
        content_type = detect_content_type(url)

        if content_type == "series":
            if series_filters or all:
                series_info = parse_series_info(item["title"])
                if series_info:
                    series_name = series_info["series_name"]
                    if (
                        series_name.lower() in [s.lower() for s in series_filters]
                        or all
                    ):
                        series_item = SeriesItem(
                            title=item["title"],
                            url=url,
                            group_title=group,
                            tvg_id=item["tvg_id"],
                            tvg_name=item["tvg_name"],
                            tvg_logo=item["tvg_logo"],
                            series_name=series_name,
                            season=series_info["season"],
                            episode=series_info["episode"],
                        )
                        series_items.append(series_item)

        elif content_type == "movie":
            if movies_filters or all:
                movie_title = item["title"]
                if movie_title.lower() in [m.lower() for m in movies_filters] or all:
                    movie_item = MovieItem(
                        title=item["title"],
                        url=url,
                        group_title=group,
                        tvg_id=item["tvg_id"],
                        tvg_name=item["tvg_name"],
                        tvg_logo=item["tvg_logo"],
                    )
                    movie_items.append(movie_item)

        else:
            if live_filters or all:
                live_title = item["title"]
                if live_title.lower() in [l.lower() for l in live_filters] or all:
                    if group in live_groups_filters or all:
                        live_item = LiveTVItem(
                            title=item["title"],
                            url=url,
                            group_title=group,
                            tvg_id=item["tvg_id"],
                            tvg_name=item["tvg_name"],
                            tvg_logo=item["tvg_logo"],
                        )
                        live_items.append(live_item)

    return {"series": series_items, "movies": movie_items, "live": live_items}


def parse_series_info(title):
    # Pattern for "Series Name S01 E01" format
    pattern1 = r"(.*?)\s+S(\d+)\s+E(\d+)"
    # Pattern for "Series Name 1x01" format
    pattern2 = r"(.*?)\s+(\d+)x(\d+)"

    match = re.search(pattern1, title, re.IGNORECASE) or re.search(
        pattern2, title, re.IGNORECASE
    )

    if match:
        series_name = match.group(1).strip()
        season = int(match.group(2))
        episode = int(match.group(3))
        return {"series_name": series_name, "season": season, "episode": episode}
    return None


def extract_movie_year(title):
    # Look for a year in parentheses at the end of the title
    year_match = re.search(r"\((\d{4})\)$", title)
    if year_match:
        return year_match.group(1)
    return None


def sanitize_filename(name):
    """Remove invalid characters from filenames."""
    # Replace invalid characters for filenames with underscore
    invalid_chars = r'[<>:"/\\|?*]'
    sanitized = re.sub(invalid_chars, "_", name)
    # Remove trailing dots and spaces which are problematic on some filesystems
    sanitized = sanitized.rstrip(". ")
    return sanitized


def calculate_content_hash(content):
    """Calculate a hash for the given content."""
    if not content:
        logger.warning("Attempting to hash empty content")
        return "empty_content_hash"
    hash_value = hashlib.md5(
        content.encode("utf-8") if isinstance(content, str) else content
    ).hexdigest()
    return hash_value


def normalize_path(path):
    """Normalize a path for consistent checksum keys."""
    # Convert to absolute path and normalize
    return os.path.normpath(path)


def load_checksums(checksums_file):
    """Load existing checksums from file."""
    if os.path.exists(checksums_file):
        try:
            with open(checksums_file, "r") as f:
                checksums = json.load(f)
                logger.debug(f"Loaded {len(checksums)} checksums from {checksums_file}")

                # Debug: Print some sample checksums if available
                if checksums and logger.isEnabledFor(logging.DEBUG):
                    sample_keys = list(checksums.keys())[:3]
                    for key in sample_keys:
                        logger.debug(
                            f"Sample checksum - Path: {key}, Hash: {checksums[key]}"
                        )

                return checksums
        except (json.JSONDecodeError, IOError) as e:
            logger.error(f"Error loading checksums file: {str(e)}, creating new one")
    else:
        logger.debug(
            f"Checksums file {checksums_file} doesn't exist, starting with empty checksums"
        )
    return {}


def save_checksums(checksums, checksums_file):
    """Save checksums to file."""
    try:
        with open(checksums_file, "w") as f:
            json.dump(checksums, f)
        logger.debug(f"Saved {len(checksums)} checksums to {checksums_file}")
    except IOError as e:
        logger.error(f"Failed to save checksums file: {str(e)}")


def check_file_content(file_path, expected_content):
    """Check if a file exists and its content matches the expected content."""
    try:
        if not os.path.exists(file_path):
            logger.debug(f"File doesn't exist: {file_path}")
            return False

        with open(file_path, "r", encoding="utf-8") as f:
            actual_content = f.read()

        if actual_content == expected_content:
            logger.debug(f"Content matches for file: {file_path}")
            return True
        else:
            logger.debug(f"Content differs for file: {file_path}")
            logger.debug(f"Expected content length: {len(expected_content)}")
            logger.debug(f"Actual content length: {len(actual_content)}")
            if len(expected_content) < 100 and len(actual_content) < 100:
                logger.debug(f"Expected: {expected_content}")
                logger.debug(f"Actual: {actual_content}")
            else:
                # Show just the first 50 chars of each
                logger.debug(f"Expected starts with: {expected_content[:50]}...")
                logger.debug(f"Actual starts with: {actual_content[:50]}...")
            return False
    except Exception as e:
        logger.error(f"Error checking file content: {str(e)}")
        return False


def create_strm_files_for_series(series_items, base_path, checksums=None):
    """Create folder structure and STRM files for series."""
    if checksums is None:
        checksums = {}

    logger.debug(
        f"Creating STRM files for {len(series_items)} series with {len(checksums)} existing checksums"
    )
    series_path = os.path.join(base_path, "series")
    os.makedirs(series_path, exist_ok=True)

    # No need to check filters here - already filtered in categorize_items

    # Skip if there are no series items
    if not series_items:
        logger.info(
            "No series items found or selected in filters. No files will be created."
        )
        return 0, 0, []

    # Detect duplicates across groups
    series_group_mapping = {}  # Maps series_name to set of group_titles
    for item in series_items:
        if not item.series_name:
            continue
        if item.series_name not in series_group_mapping:
            series_group_mapping[item.series_name] = set()
        series_group_mapping[item.series_name].add(item.group_title)

    # Identify series that appear in multiple groups
    duplicate_series = {
        name for name, groups in series_group_mapping.items() if len(groups) > 1
    }

    # Modify series_name for duplicates to include group name
    if duplicate_series:
        logger.info(
            f"Found {len(duplicate_series)} series with duplicates across groups: {', '.join(duplicate_series)}"
        )
        for item in series_items:
            if item.series_name in duplicate_series:
                # Append group name in parentheses
                original_name = item.series_name
                item.series_name = f"{item.series_name} ({item.group_title})"
                logger.debug(
                    f"Renamed '{original_name}' to '{item.series_name}' due to duplicate"
                )

    # Group series by name (with updated names for duplicates)
    series_dict = {}
    for item in series_items:
        if not item.series_name:
            continue

        if item.series_name not in series_dict:
            series_dict[item.series_name] = []
        series_dict[item.series_name].append(item)

    logger.info(f"Processing {len(series_dict)} series from filter list")

    # Create folders and STRM files
    updated_count = 0
    unchanged_count = 0
    new_files_count = 0
    new_items_details = []  # Track details of new items for notification

    for series_name, episodes in series_dict.items():
        # Create series directory
        safe_series_name = sanitize_filename(series_name)
        series_dir = os.path.join(series_path, safe_series_name)
        os.makedirs(series_dir, exist_ok=True)

        for episode in episodes:
            if episode.season is not None and episode.episode is not None:
                # Create season directory
                season_dir = os.path.join(series_dir, f"Season {episode.season:02d}")
                os.makedirs(season_dir, exist_ok=True)

                # Create STRM file for episode
                episode_filename = f"{safe_series_name} S{episode.season:02d}E{episode.episode:02d}.strm"
                strm_path = os.path.join(season_dir, episode_filename)
                episode.strm_path = strm_path

                if downloader.downloaded_file_for(strm_path):
                    # Local copy exists; a .strm next to it would duplicate the episode
                    if os.path.exists(strm_path):
                        os.remove(strm_path)
                    unchanged_count += 1
                    continue

                # Check if content has changed
                content_hash = calculate_content_hash(episode.url)
                file_path_rel = os.path.relpath(strm_path, base_path)

                # First check if file content actually differs from what we want to write
                needs_update = not check_file_content(strm_path, episode.url)
                is_new_file = not os.path.exists(strm_path)

                # Then check checksums
                if file_path_rel not in checksums:
                    logger.debug(f"New file: {file_path_rel} (hash: {content_hash})")
                    needs_update = True
                    is_new_file = True
                elif checksums[file_path_rel] != content_hash:
                    logger.debug(
                        f"Content changed: {file_path_rel} (old hash: {checksums[file_path_rel]}, new hash: {content_hash})"
                    )
                    needs_update = True

                if needs_update:
                    # Write URL to STRM file
                    try:
                        with open(strm_path, "w", encoding="utf-8") as strm_file:
                            strm_file.write(episode.url)

                        # Update checksum
                        checksums[file_path_rel] = content_hash
                        updated_count += 1
                        if is_new_file:
                            new_files_count += 1
                            # Add episode details for notification
                            new_items_details.append(
                                {
                                    "type": "series",
                                    "name": series_name,
                                    "season": episode.season,
                                    "episode": episode.episode,
                                    "display": f"{series_name} S{episode.season:02d}E{episode.episode:02d}",
                                }
                            )
                        logger.debug(
                            f"{'Created new' if is_new_file else 'Updated'} STRM file: {strm_path}"
                        )
                    except IOError as e:
                        logger.error(f"Failed to write STRM file {strm_path}: {str(e)}")
                else:
                    unchanged_count += 1

    logger.info(
        f"Series: Created {new_files_count} new, updated {updated_count - new_files_count} existing STRM files, {unchanged_count} files unchanged"
    )
    return updated_count, new_files_count, new_items_details


def create_strm_files_for_movies(movie_items, base_path, checksums=None):
    """Create folder structure and STRM files for movies."""
    if checksums is None:
        checksums = {}

    logger.debug(
        f"Creating STRM files for {len(movie_items)} movies with {len(checksums)} existing checksums"
    )
    movies_path = os.path.join(base_path, "movies")
    os.makedirs(movies_path, exist_ok=True)

    # Skip if there are no movie items
    if not movie_items:
        logger.info(
            "No movie items found or selected in filters. No files will be created."
        )
        return 0, 0, []

    logger.info(f"Processing {len(movie_items)} movies from filter list")

    updated_count = 0
    unchanged_count = 0
    new_files_count = 0
    new_items_details = []  # Track details of new items for notification

    for movie in movie_items:
        # Extract movie name and year for folder naming
        movie_title = movie.title
        year = movie.year

        # Extract clean movie name without year if present in the title
        if year and f"({year})" in movie_title:
            movie_name = movie_title.replace(f"({year})", "").strip()
        else:
            movie_name = movie_title.strip()

        # No need to filter here - already filtered in categorize_items

        # Create folder name with year if available
        if year:
            folder_name = f"{movie_name} ({year})"
        else:
            folder_name = movie_name

        # Create movie directory
        safe_folder_name = sanitize_filename(folder_name)
        movie_dir = os.path.join(movies_path, safe_folder_name)
        os.makedirs(movie_dir, exist_ok=True)

        # Create STRM file
        strm_path = os.path.join(movie_dir, f"{safe_folder_name}.strm")
        movie.strm_path = strm_path

        if downloader.downloaded_file_for(strm_path):
            # Local copy exists; a .strm next to it would duplicate the movie
            if os.path.exists(strm_path):
                os.remove(strm_path)
            unchanged_count += 1
            continue

        # Check if content has changed
        content_hash = calculate_content_hash(movie.url)
        file_path_rel = os.path.relpath(strm_path, base_path)

        # First check if file content actually differs from what we want to write
        needs_update = not check_file_content(strm_path, movie.url)
        is_new_file = not os.path.exists(strm_path)

        # Then check checksums
        if file_path_rel not in checksums:
            logger.debug(f"New file: {file_path_rel} (hash: {content_hash})")
            needs_update = True
            is_new_file = True
        elif checksums[file_path_rel] != content_hash:
            logger.debug(
                f"Content changed: {file_path_rel} (old hash: {checksums[file_path_rel]}, new hash: {content_hash})"
            )
            needs_update = True

        if needs_update:
            # Write URL to STRM file
            try:
                with open(strm_path, "w", encoding="utf-8") as strm_file:
                    strm_file.write(movie.url)

                # Update checksum
                checksums[file_path_rel] = content_hash
                updated_count += 1
                if is_new_file:
                    new_files_count += 1
                    # Add movie details for notification
                    display_name = folder_name if year else movie_name
                    new_items_details.append(
                        {"type": "movie", "name": display_name, "display": display_name}
                    )
                logger.debug(
                    f"{'Created new' if is_new_file else 'Updated'} STRM file: {strm_path}"
                )
            except IOError as e:
                logger.error(f"Failed to write STRM file {strm_path}: {str(e)}")
        else:
            unchanged_count += 1

    logger.info(
        f"Movies: Created {new_files_count} new, updated {updated_count - new_files_count} existing STRM files, {unchanged_count} files unchanged"
    )
    return updated_count, new_files_count, new_items_details


def create_live_m3u_file(live_items, base_path, checksums=None):
    """Create a live.m3u file containing all live TV streams."""
    if checksums is None:
        checksums = {}

    logger.debug(f"Creating live.m3u file for {len(live_items)} channels")
    # Create the live.m3u file path
    live_m3u_path = os.path.join(base_path, "live.m3u")

    # Skip if there are no live items
    if not live_items:
        logger.info(
            "No live TV items found or selected in filters. No live.m3u file will be created."
        )
        # If an old live.m3u file exists, remove it since we have no items
        if os.path.exists(live_m3u_path):
            try:
                os.remove(live_m3u_path)
                logger.info(f"Removed old live.m3u file since no channels are selected")
            except Exception as e:
                logger.error(f"Failed to remove old live.m3u file: {str(e)}")
        return 0, 0, []

    # Build the M3U file content
    m3u_content = "#EXTM3U\n"
    for item in live_items:
        # Add the EXTINF line with attributes including group-title
        m3u_content += f'#EXTINF:-1 tvg-id="{item.tvg_id}" tvg-name="{item.tvg_name}" tvg-logo="{item.tvg_logo}" group-title="{item.group_title}",{item.title}\n'
        # Add the URL
        m3u_content += f"{item.url}\n"

    # Calculate hash of the content
    content_hash = calculate_content_hash(m3u_content)
    file_path_rel = os.path.relpath(live_m3u_path, base_path)

    # Check if this is a new file
    is_new_file = not os.path.exists(live_m3u_path)

    # First check if file content actually differs from what we want to write
    needs_update = not check_file_content(live_m3u_path, m3u_content)

    # Then check checksums
    if file_path_rel not in checksums:
        logger.debug(f"New live.m3u file (hash: {content_hash})")
        needs_update = True
        is_new_file = True
    elif checksums[file_path_rel] != content_hash:
        logger.debug(
            f"live.m3u content changed (old hash: {checksums[file_path_rel]}, new hash: {content_hash})"
        )
        needs_update = True

    updated = False
    if needs_update:
        # Write content to the file
        try:
            with open(live_m3u_path, "w", encoding="utf-8") as m3u_file:
                m3u_file.write(m3u_content)

            # Update checksum
            checksums[file_path_rel] = content_hash
            updated = True
            logger.info(
                f"{'Created new' if is_new_file else 'Updated'} live.m3u file with {len(live_items)} channels"
            )
        except IOError as e:
            logger.error(f"Failed to write live.m3u file: {str(e)}")
    else:
        logger.info("Live.m3u file is unchanged")

    return (1 if updated else 0), (1 if is_new_file and updated else 0), []


def send_telegram_notification(message):
    """Send notification via Telegram bot."""
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if not bot_token or not chat_id:
        logger.warning(
            "Telegram bot token or chat ID not configured, skipping notification"
        )
        return

    try:
        api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        params = {"chat_id": chat_id, "text": message, "parse_mode": "HTML"}

        response = requests.post(api_url, params=params)
        response_data = response.json()

        if response.status_code == 200 and response_data.get("ok"):
            logger.info("Successfully sent notification via Telegram")
            health.record("telegram", True)
        else:
            logger.error(
                f"Failed to send Telegram notification. Status code: {response.status_code}, Response: {response_data}"
            )
            health.record("telegram", False, f"HTTP {response.status_code}")

    except Exception as e:
        logger.error(f"Error sending Telegram notification: {str(e)}")
        health.record("telegram", False, e)


def format_notification_message(new_series_details, new_movies_details, live_updated):
    """Format a detailed notification message."""
    message = "🎬 <b>Library Update</b>\n\n"

    # Add series details
    if new_series_details:
        message += "<b>New Series Episodes:</b>\n"
        # Group by series name
        series_groups = {}
        for item in new_series_details:
            series_name = item["name"]
            if series_name not in series_groups:
                series_groups[series_name] = []
            series_groups[series_name].append(item)

        # Format each series with its episodes
        for series_name, episodes in series_groups.items():
            if len(episodes) == 1:
                episode = episodes[0]
                message += f"• {series_name} S{episode['season']:02d}E{episode['episode']:02d}\n"
            else:
                message += f"• {series_name}: {len(episodes)} episodes\n"
                # List up to 5 episodes
                for episode in sorted(
                    episodes, key=lambda x: (x["season"], x["episode"])
                )[:5]:
                    message += (
                        f"  - S{episode['season']:02d}E{episode['episode']:02d}\n"
                    )
                # Add ellipsis if more than 5 episodes
                if len(episodes) > 5:
                    message += f"  - and {len(episodes) - 5} more...\n"
        message += "\n"

    # Add movie details
    if new_movies_details:
        message += "<b>New Movies:</b>\n"
        # List all movies (up to 20)
        for i, movie in enumerate(new_movies_details[:20]):
            message += f"• {movie['name']}\n"
        # Add ellipsis if more than 20 movies
        if len(new_movies_details) > 20:
            message += f"• and {len(new_movies_details) - 20} more...\n"
        message += "\n"

    # Add live TV update message if applicable
    if live_updated:
        message += "📺 <b>Live TV channels have been updated.</b>\n\n"

    # Add total count
    total_new = (
        len(new_series_details) + len(new_movies_details) + (1 if live_updated else 0)
    )
    message += f"Total: {total_new} new items added to your media library."

    return message


def log_system_catalog(items, output_dir):
    """Silently log all available items from M3U to a catalog file."""
    catalog_file = os.path.join(output_dir, ".catalog.json")

    catalog = {
        "series": {},
        "movies": [],
        "live": [],
        "total_items": len(items),
        "last_updated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    for item in items:
        group = item.get("group_title", "")
        title = item.get("title", "")
        url = item.get("url", "")

        series_info = parse_series_info(title)
        if series_info:
            series_name = series_info["series_name"]
            if series_name not in catalog["series"]:
                catalog["series"][series_name] = {
                    "group": group,
                    "episodes": [],
                    "tvg_logo": item.get("tvg_logo", ""),
                }
            catalog["series"][series_name]["episodes"].append(
                {
                    "season": series_info["season"],
                    "episode": series_info["episode"],
                    "title": title,
                }
            )
        else:
            if group.lower() in ["live", "live tv", "iptv"] or "live" in group.lower():
                catalog["live"].append(
                    {
                        "title": title,
                        "group": group,
                        "tvg_logo": item.get("tvg_logo", ""),
                    }
                )
            else:
                catalog["movies"].append(
                    {
                        "title": title,
                        "group": group,
                        "tvg_logo": item.get("tvg_logo", ""),
                    }
                )

    try:
        with open(catalog_file, "w", encoding="utf-8") as f:
            json.dump(catalog, f, indent=2)
        logger.debug(
            f"Catalog updated: {len(catalog['series'])} series, {len(catalog['movies'])} movies, {len(catalog['live'])} live channels"
        )
    except IOError as e:
        logger.error(f"Failed to write catalog file: {str(e)}")


def get_recently_added_items(m3u_file, limit=100):
    """Get items sorted by highest URL ID (newest first)."""
    items = parse_m3u_file(m3u_file)

    categorized = []
    for item in items:
        url = item.get("url", "")
        id_match = re.search(r"/(\d+)(\.\w+)?$", url)
        if id_match:
            item_id = int(id_match.group(1))
            content_type = detect_content_type(url)
            categorized.append(
                {
                    "id": item_id,
                    "title": item.get("title", ""),
                    "url": url,
                    "group_title": item.get("group_title", ""),
                    "tvg_logo": item.get("tvg_logo", ""),
                    "content_type": content_type,
                }
            )

    sorted_items = sorted(categorized, key=lambda x: x["id"], reverse=True)[:limit]
    grouped = group_series_episodes(sorted_items)

    return grouped


def group_series_episodes(items):
    """Group same series episodes as ranges."""
    series_dict = {}
    other_items = []

    for item in items:
        if item["content_type"] == "series":
            series_info = parse_series_info(item["title"])
            if series_info:
                series_name = series_info["series_name"]
                season = series_info["season"]
                episode = series_info["episode"]

                key = (series_name, season)
                if key not in series_dict:
                    series_dict[key] = {
                        "title": series_name,
                        "season": season,
                        "episodes": [],
                        "tvg_logo": item["tvg_logo"],
                        "group_title": item["group_title"],
                        "ids": [],
                    }
                series_dict[key]["episodes"].append(episode)
                series_dict[key]["ids"].append(item["id"])
        else:
            other_items.append(item)

    result = []
    for (series_name, season), data in series_dict.items():
        episodes = sorted(data["episodes"])
        ids = sorted(data["ids"])
        max_id = ids[-1]

        if len(episodes) == 1:
            episode_range = f"S{season:02d}E{episodes[0]:02d}"
        else:
            episode_range = f"S{season:02d}E{episodes[0]:02d}-E{episodes[-1]:02d}"

        result.append(
            {
                "id": max_id,
                "title": series_name,
                "episode_range": episode_range,
                "season": season,
                "total_episodes": len(episodes),
                "tvg_logo": data["tvg_logo"],
                "group_title": data["group_title"],
                "content_type": "series",
            }
        )

    result.extend(other_items)
    result = sorted(result, key=lambda x: x["id"], reverse=True)

    return result


def check_m3u_file(m3u_file):
    """Check if the M3U file exists and is readable."""
    if not m3u_file:
        logger.error("No M3U file specified")
        return False

    if not os.path.exists(m3u_file):
        logger.error(f"M3U file {m3u_file} does not exist")
        return False

    if not os.path.isfile(m3u_file):
        logger.error(f"{m3u_file} is not a file")
        return False

    logger.info(f"Found valid M3U file: {m3u_file}")
    return True


def download_from_url(url, destination):
    """Download an M3U file from a URL."""
    try:
        logger.info(f"Downloading M3U file from {url} to {destination}")
        response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
        response.raise_for_status()  # Raise an exception for HTTP errors

        with open(destination, "wb") as file:
            file.write(response.content)

        logger.info(f"Successfully downloaded M3U file to {destination}")
        health.record("playlist", True, size=len(response.content))
        return True
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to download M3U file: {str(e)}")
        health.record("playlist", False, e)
        return False
    except IOError as e:
        logger.error(f"Failed to save downloaded M3U file: {str(e)}")
        health.record("playlist", False, e)
        return False


def _note_playlist_reuse(m3u_file):
    """Keep the playlist health event alive while a previous file is reused.

    The file's mtime is reported as the success time, so the HA sensor shows
    when the playlist really changed instead of going unknown on restarts.
    """
    try:
        health.record("playlist", True, ts=os.path.getmtime(m3u_file), reused=True)
    except OSError:
        pass


def get_m3u_file():
    """Get the path to the M3U file. Download if needed."""
    # Get M3U file path from environment variable
    m3u_file = os.getenv("M3U_FILE", "")
    m3u_url = os.getenv("M3U_URL", "")
    config_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")

    logger.debug(f"M3U_FILE env: {m3u_file}, M3U_URL env: {m3u_url}")

    if m3u_file:
        if os.path.exists(m3u_file):
            _note_playlist_reuse(m3u_file)
        return m3u_file
    elif m3u_url:
        logger.info(f"Downloading M3U file from URL: {m3u_url}")
        m3u_file = os.path.join(config_dir, "downloaded_playlist.m3u")

        # Check if recently downloaded
        if os.path.exists(m3u_file):
            # Get the time the file was last modified
            last_modified = os.path.getmtime(m3u_file)
            # Get the current time
            current_time = time.time()
            # Check if the file was modified in the last 5 minutes
            if current_time - last_modified < 5 * 60:
                logger.info("M3U file was recently downloaded, skipping download")
                _note_playlist_reuse(m3u_file)
                return m3u_file

        # Never open a second provider connection while a download is running:
        # most IPTV panels allow a single concurrent connection per account.
        if downloader.queue.is_transferring():
            logger.info(
                "Download in progress; skipping playlist refresh this cycle"
            )
            _note_playlist_reuse(m3u_file)
            return m3u_file

        # Download the file
        if download_from_url(m3u_url, m3u_file):
            return m3u_file
    else:
        logger.error(
            "No M3U file specified. Please set M3U_FILE or M3U_URL environment variable."
        )

    return m3u_file


def refresh_jellyfin_libraries(updated_content_types):
    """Refresh Jellyfin libraries by sending a generic refresh request."""
    jellyfin_url = os.getenv("JELLYFIN_URL")
    jellyfin_api_key = os.getenv("JELLYFIN_API_KEY")

    if not jellyfin_url or not jellyfin_api_key:
        logger.debug("Jellyfin URL or API key not configured, skipping library refresh")
        return False

    try:
        # Strip trailing slash from URL if present
        jellyfin_url = jellyfin_url.rstrip("/")

        headers = {
            # Newer Jellyfin releases only accept the Authorization header
            "Authorization": f'MediaBrowser Token="{jellyfin_api_key}"',
            "Content-Type": "application/json",
        }

        # Use the generic library refresh endpoint
        refresh_url = f"{jellyfin_url}/Library/Refresh"

        # Send an empty POST request to refresh all libraries
        response = requests.post(refresh_url, data="", headers=headers)
        response.raise_for_status()

        logger.info(
            f"Successfully triggered Jellyfin library refresh for: {', '.join(updated_content_types)}"
        )
        health.record("jellyfin", True)
        return True

    except Exception as e:
        logger.error(f"Error refreshing Jellyfin libraries: {str(e)}")
        health.record("jellyfin", False, e)
        # Add more detailed debug info for network errors
        if isinstance(e, requests.exceptions.RequestException):
            logger.debug(
                f"Request error details: {e.response.text if getattr(e, 'response', None) else 'No response'}"
            )
        return False


def run_task():
    logger.info("Task is running...")

    # Get or download M3U file
    m3u_file = get_m3u_file()

    # Check if M3U file exists and is valid
    if not check_m3u_file(m3u_file):
        logger.error(
            "No valid M3U file found. Please specify a valid file using the M3U_FILE or M3U_URL environment variable."
        )

    # Set output directory to script folder + '/vods'
    script_folder = os.path.dirname(os.path.abspath(__file__))
    output_dir = os.path.join(script_folder, "vods")
    checksums_file = os.path.join(output_dir, ".checksums.json")

    # Parse and categorize M3U items
    items = parse_m3u_file(m3u_file)

    # Get recently added items (for UI + optional notification)
    recent_limit = int(os.getenv("RECENTLY_ADDED_LIMIT", "100"))
    recent_items = get_recently_added_items(m3u_file, recent_limit)

    # Log all items to system catalog (before filtering)
    log_system_catalog(items, output_dir)

    categorized_items = categorize_items(items)

    # Check if we have any items after filtering
    if (
        not categorized_items["series"]
        and not categorized_items["movies"]
        and not categorized_items["live"]
    ):
        logger.warning(
            "No items remain after applying filters. No files will be created."
        )
        logger.warning(
            "Please update your filters in the web UI to include specific content."
        )
        downloader.queue.sync([])
        return

    # Print summary of categorized items
    logger.info(
        f"Found {len(categorized_items['series'])} series items after filtering"
    )
    logger.info(f"Found {len(categorized_items['movies'])} movie items after filtering")
    logger.info(f"Found {len(categorized_items['live'])} live TV items after filtering")

    # Create output directories if they don't exist
    os.makedirs(output_dir, exist_ok=True)

    # Load existing checksums
    checksums = load_checksums(checksums_file)
    logger.debug(f"Initial checksums count: {len(checksums)}")

    # Save a copy of checksums for debugging
    orig_checksums = checksums.copy()

    # Create STRM files for movies and series
    series_updated, series_new, new_series_details = create_strm_files_for_series(
        categorized_items["series"], output_dir, checksums
    )
    movies_updated, movies_new, new_movies_details = create_strm_files_for_movies(
        categorized_items["movies"], output_dir, checksums
    )
    live_updated, live_new, _ = create_live_m3u_file(
        categorized_items["live"], output_dir, checksums
    )

    # Debug: Check for changes in checksums
    new_keys = set(checksums.keys()) - set(orig_checksums.keys())
    changed_keys = {
        k
        for k in set(checksums.keys()) & set(orig_checksums.keys())
        if checksums[k] != orig_checksums[k]
    }
    if new_keys:
        logger.debug(f"New checksums added: {len(new_keys)}")
        if logger.isEnabledFor(logging.DEBUG) and len(new_keys) < 10:
            logger.debug(f"New files: {', '.join(new_keys)}")
    if changed_keys:
        logger.debug(f"Checksums changed: {len(changed_keys)}")
        if logger.isEnabledFor(logging.DEBUG) and len(changed_keys) < 10:
            logger.debug(f"Changed files: {', '.join(changed_keys)}")
            for k in changed_keys:
                logger.debug(f"  {k}: {orig_checksums[k]} -> {checksums[k]}")

    # Save checksums
    logger.debug(f"Final checksums count: {len(checksums)}")
    save_checksums(checksums, checksums_file)

    total_updated = series_updated + movies_updated + live_updated
    total_new = series_new + movies_new + live_new

    if total_updated > 0:
        logger.info(
            f"File creation complete. Created {total_new} new files, updated {total_updated - total_new} existing files."
        )

        # Refresh Jellyfin libraries based on what content was updated
        updated_content_types = []
        if series_updated > 0:
            updated_content_types.append("series")
        if movies_updated > 0:
            updated_content_types.append("movies")
        if live_updated > 0:
            updated_content_types.append("live")

        if updated_content_types:
            refresh_result = refresh_jellyfin_libraries(updated_content_types)
            if refresh_result:
                logger.info("Successfully refreshed Jellyfin libraries")

        # Send user notification only for new files
        if total_new > 0:
            # Create detailed message
            notification_message = format_notification_message(
                new_series_details, new_movies_details, live_new > 0
            )
            send_telegram_notification(notification_message)

    else:
        logger.info("No changes detected, all files are up to date.")

    # Queue selected titles for download (also when nothing changed)
    downloader.queue.sync(download_jobs(categorized_items))


def download_jobs(categorized_items):
    """Download jobs for filtered items whose title is in the download lists."""
    filters = web_ui.load_filters()
    wanted_series = {s.lower() for s in filters.get("download_series", [])}
    wanted_movies = {m.lower() for m in filters.get("download_movies", [])}

    jobs = []
    for item in categorized_items["series"]:
        if item.base_series_name.lower() in wanted_series and getattr(item, "strm_path", None):
            name = f"{item.series_name} S{item.season:02d}E{item.episode:02d}"
            key = (item.series_name, item.season, item.episode)
            jobs.append((key, downloader.Job(item.strm_path, item.url, name)))
    for item in categorized_items["movies"]:
        if item.title.lower() in wanted_movies and getattr(item, "strm_path", None):
            jobs.append(((item.title, 0, 0), downloader.Job(item.strm_path, item.url, item.title)))
    # Series download in episode order
    jobs.sort(key=lambda pair: pair[0])
    return [job for _, job in jobs]


def jellyfin_request(path):
    jellyfin_url = os.getenv("JELLYFIN_URL", "").rstrip("/")
    jellyfin_api_key = os.getenv("JELLYFIN_API_KEY")
    if not jellyfin_url or not jellyfin_api_key:
        return None
    response = requests.get(
        f"{jellyfin_url}{path}",
        headers={"Authorization": f'MediaBrowser Token="{jellyfin_api_key}"'},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()


def provider_connections():
    """(active, max) connections from the Xtream API behind M3U_URL, or None."""
    m3u_url = os.getenv("M3U_URL", "")
    parsed = urlparse(m3u_url)
    query = parse_qs(parsed.query)
    if not query.get("username") or not query.get("password"):
        return None
    response = requests.get(
        f"{parsed.scheme}://{parsed.netloc}/player_api.php",
        params={"username": query["username"][0], "password": query["password"][0]},
        headers={"User-Agent": USER_AGENT},
        timeout=10,
    )
    response.raise_for_status()
    info = response.json().get("user_info", {})
    return int(info.get("active_cons", 0)), int(info.get("max_connections", 1))


def download_busy_reason(downloading):
    """Why the download should yield the provider connection, or None."""
    sessions = jellyfin_request("/Sessions?activeWithinSeconds=60") or []
    for session in sessions:
        item = session.get("NowPlayingItem")
        if not item:
            continue
        path = item.get("Path") or ""
        if item.get("Type") == "TvChannel" or path.endswith(".strm") or "://" in path:
            return f"Jellyfin is streaming {item.get('Name', '')}".strip()

    # Our own download counts as a connection, so only check before starting
    if not downloading:
        connections = provider_connections()
        if connections and connections[0] >= connections[1]:
            return f"provider connections in use ({connections[0]}/{connections[1]})"
    return None


def on_downloads_finished(names):
    refresh_jellyfin_libraries(["downloads"])
    message = "⬇️ <b>Downloaded</b>\n\n" + "\n".join(f"• {n}" for n in names[:20])
    if len(names) > 20:
        message += f"\n• and {len(names) - 20} more..."
    send_telegram_notification(message)


def start_download_worker():
    downloader.queue.configure(
        user_agent=USER_AGENT,
        hours=os.getenv("DOWNLOAD_HOURS", ""),
        min_free_gb=os.getenv("DOWNLOAD_MIN_FREE_GB", "20"),
        speed_limit_kbps=os.getenv("DOWNLOAD_SPEED_LIMIT_KBPS", "0"),
        busy_check=download_busy_reason,
        on_batch_done=on_downloads_finished,
    )
    downloader.queue.start()


def run_task_safely():
    """Run once; record the outcome instead of letting an error stop the loop."""
    try:
        run_task()
        health.record("run", True)
    except Exception as e:
        logger.error(f"Task run failed: {e}", exc_info=True)
        health.record("run", False, e)


# Start the web UI in a separate thread
def start_web_ui_thread():
    # Try to find or download M3U file before starting the web UI
    m3u_file = get_m3u_file()

    if not m3u_file or not os.path.exists(m3u_file):
        logger.warning("No valid M3U file found before starting web UI")

    web_thread = threading.Thread(target=web_ui.start_web_ui)
    web_thread.daemon = True
    web_thread.start()
    logger.info(f"Web UI started on port {web_ui.WEB_UI_PORT}")


# Global variable to store the last time the task was run
last_run_time = 0
deferred_run = None


# Function to rerun the task
def rerun_task():
    """Manually trigger the task to run"""
    logger.info("Manually triggering task run (likely from web UI)")
    global last_run_time
    # Only run if it's been at least 10 seconds since last run to prevent spam
    current_time = time.time()
    if current_time - last_run_time > 10:
        last_run_time = current_time
        # Run in a separate thread to not block the web UI
        task_thread = threading.Thread(target=run_task_safely)
        task_thread.daemon = True
        task_thread.start()
        return True
    else:
        # Run once the cooldown is over so quick successive UI changes are not lost
        global deferred_run
        if deferred_run is None or not deferred_run.is_alive():
            delay = 10 - (current_time - last_run_time) + 1
            logger.info(f"Task ran recently, rerunning in {delay:.0f}s")
            deferred_run = threading.Timer(delay, rerun_task)
            deferred_run.daemon = True
            deferred_run.start()
        return False


def ensure_config_directory():
    """Make sure the config directory exists and migrate env vars if needed"""
    config_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")
    os.makedirs(config_dir, exist_ok=True)

    filters_file = os.path.join(config_dir, "filters.json")

    # If filters file doesn't exist, try to create it from environment variables
    if not os.path.exists(filters_file):
        filters = {
            "series": [],
            "movies": [],
            "live": [],
            "download_series": [],
            "download_movies": [],
            "series_groups": [],
            "movies_groups": [],
            "live_groups": [],
        }

        # Check for legacy environment variables
        include_series = os.getenv("INCLUDE_SERIES", "")
        include_movies = os.getenv("INCLUDE_MOVIES", "")
        include_live = os.getenv("INCLUDE_LIVE", "")
        series_groups = os.getenv("SERIES_GROUPS", "")
        movies_groups = os.getenv("MOVIES_GROUPS", "")
        live_groups = os.getenv("LIVE_GROUPS", "")

        if include_series:
            filters["series"] = [
                s.strip() for s in include_series.split(",") if s.strip()
            ]
        if include_movies:
            filters["movies"] = [
                m.strip() for m in include_movies.split(",") if m.strip()
            ]
        if include_live:
            filters["live"] = [l.strip() for l in include_live.split(",") if l.strip()]

        # Save to config file
        try:
            with open(filters_file, "w") as f:
                json.dump(filters, f, indent=2)
            logger.info(f"Created initial filters.json from environment variables")
        except Exception as e:
            logger.error(f"Error creating initial filters.json: {str(e)}")

    # Check for filter update signal file
    signal_file = os.path.join(config_dir, ".filters_updated")
    if os.path.exists(signal_file):
        try:
            # Get modification time to avoid re-running too frequently
            mod_time = os.path.getmtime(signal_file)
            current_time = time.time()

            # Only react to recent updates (within last 30 seconds)
            if current_time - mod_time < 30:
                logger.info("Detected filters update, rerunning task")
                # Remove the signal file
                os.remove(signal_file)
                # Rerun the task
                return rerun_task()
            else:
                # File is old, remove it
                os.remove(signal_file)
        except Exception as e:
            logger.error(f"Error handling filters update signal: {str(e)}")

    return False


if __name__ == "__main__":
    try:
        health.install_logging()

        # Log system information
        script_folder = os.path.dirname(os.path.abspath(__file__))
        logger.info(f"Starting application from {script_folder}")
        logger.debug(f"Current directory: {os.getcwd()}")
        logger.debug(
            f"M3U_FILE environment variable: {os.getenv('M3U_FILE', 'not set')}"
        )
        logger.debug(f"M3U_URL environment variable: {os.getenv('M3U_URL', 'not set')}")

        # Ensure config directory exists and migrate env vars if needed
        ensure_config_directory()

        # Start the web UI
        start_web_ui_thread()

        start_download_worker()

        # Create initial directory structure
        output_dir = os.path.join(script_folder, "vods")
        os.makedirs(os.path.join(output_dir, "series"), exist_ok=True)
        os.makedirs(os.path.join(output_dir, "movies"), exist_ok=True)

        INTERVAL = int(os.getenv("TASK_INTERVAL", 5))  # Default to 5 minutes if not set
        logger.info(f"Task will run every {INTERVAL} minutes")

        while True:
            run_task_safely()

            logger.info(f"Sleeping for {INTERVAL} minutes")
            time.sleep(INTERVAL * 60)

    except Exception as e:
        logger.error(f"An error occurred: {str(e)}", exc_info=True)  # Include traceback
        print(f"An error occurred: {e}")

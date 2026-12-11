import os
import json
from flask import Flask, render_template, request, redirect, url_for, jsonify
import logging
import time

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
WEB_UI_PORT = int(os.getenv("WEB_UI_PORT", 5500))

CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")
os.makedirs(CONFIG_DIR, exist_ok=True)
FILTERS_FILE = os.path.join(CONFIG_DIR, "filters.json")


def load_filters():
    """Load filters from config file or environment variables for backward compatibility"""
    filters = {
        "series": [],
        "movies": [],
        "live": [],
        "download_series": [],
        "download_movies": [],
    }

    if os.path.exists(FILTERS_FILE):
        try:
            with open(FILTERS_FILE, "r") as f:
                filters = json.load(f)
            # Ensure download keys exist for backward compat
            filters.setdefault("download_series", [])
            filters.setdefault("download_movies", [])
            logger.info(f"Loaded filters from {FILTERS_FILE}")
            return filters
        except Exception as e:
            logger.error(f"Error loading filters from {FILTERS_FILE}: {str(e)}")

    return filters


def save_filters(filters, trigger_task=True):
    """Save filters to config file. Optionally skip task rerun."""
    try:
        os.makedirs(os.path.dirname(FILTERS_FILE), exist_ok=True)

        with open(FILTERS_FILE, "w") as f:
            json.dump(filters, f, indent=2)

        if trigger_task:
            from task import rerun_task

            rerun_task()

        logger.info(f"Saved filters to {FILTERS_FILE}")
        return True
    except Exception as e:
        logger.error(f"Error saving filters to {FILTERS_FILE}: {str(e)}")
        return False


@app.route("/")
def index():
    from task import (
        parse_m3u_file,
        categorize_items,
        get_m3u_file,
        get_recently_added_items,
    )

    filters = load_filters()
    include_series = filters.get("series", [])
    include_movies = filters.get("movies", [])
    include_live = filters.get("live", [])
    download_series = filters.get("download_series", [])
    download_movies = filters.get("download_movies", [])

    has_filters = bool(include_series or include_movies or include_live)

    m3u_file = get_m3u_file()

    if not m3u_file or not os.path.exists(m3u_file):
        return render_template(
            "index.html",
            series=[],
            movies=[],
            live_tv=[],
            include_series=include_series,
            include_movies=include_movies,
            include_live=include_live,
            has_filters=has_filters,
            filters_mandatory=True,
            recently_added=[],
            error="No valid M3U file found",
        )

    try:
        items = parse_m3u_file(m3u_file)
        categorized = categorize_items(items, True)

        series_groups = {}
        for s in categorized["series"]:
            series_groups.setdefault(s.series_name, set()).add(s.group_title)
        movie_groups = {}
        for m in categorized["movies"]:
            movie_groups.setdefault(m.title, set()).add(m.group_title)
        series_groups = {k: sorted(g for g in v if g) for k, v in series_groups.items()}
        movie_groups = {k: sorted(g for g in v if g) for k, v in movie_groups.items()}

        all_series_names = sorted(series_groups)
        all_movie_names = sorted(movie_groups)
        all_live = categorized["live"]

        recent_limit = int(os.getenv("RECENTLY_ADDED_LIMIT", "100"))
        recently_added = get_recently_added_items(m3u_file, recent_limit)

        for item in recently_added:
            if item["content_type"] == "series":
                if not item.get("group_title"):
                    item["group_title"] = ", ".join(series_groups.get(item["title"], []))
                item["is_selected"] = item["title"] in include_series
                item["is_download"] = item["title"] in download_series
            elif item["content_type"] == "movie":
                item["is_selected"] = item["title"] in include_movies
                item["is_download"] = item["title"] in download_movies
            else:
                item["is_selected"] = item["title"] in include_live
                item["is_download"] = False

        return render_template(
            "index.html",
            series=all_series_names,
            movies=all_movie_names,
            series_groups=series_groups,
            movie_groups=movie_groups,
            live_tv=all_live,
            include_series=include_series,
            include_movies=include_movies,
            include_live=include_live,
            download_series=download_series,
            download_movies=download_movies,
            has_filters=has_filters,
            filters_mandatory=True,
            recently_added=recently_added,
        )
    except Exception as e:
        logger.error(f"Error processing M3U file: {str(e)}", exc_info=True)
        return render_template(
            "index.html",
            series=[],
            movies=[],
            live_tv=[],
            include_series=include_series,
            include_movies=include_movies,
            include_live=include_live,
            has_filters=has_filters,
            filters_mandatory=True,
            recently_added=[],
            error=f"Error processing M3U file: {str(e)}",
        )


@app.route("/toggle_item", methods=["POST"])
def toggle_item():
    """Toggle selection of a single item (AJAX)."""
    data = request.get_json()
    item_type = data.get("type")
    item_title = data.get("title")

    if not item_type or not item_title:
        return jsonify({"success": False, "error": "Missing parameters"}), 400

    type_map = {"series": "series", "movie": "movies", "live": "live"}
    if item_type not in type_map:
        return jsonify({"success": False, "error": "Invalid type"}), 400

    filters = load_filters()
    filter_key = type_map[item_type]

    filter_list = filters.get(filter_key, [])
    item_title_lower = item_title.lower()

    present = any(f.lower() == item_title_lower for f in filter_list)
    # An explicit state keeps repeated calls idempotent; without one, toggle
    selected = data["selected"] if "selected" in data else not present

    if selected and not present:
        filter_list.append(item_title)
    elif not selected and present:
        filter_list = [f for f in filter_list if f.lower() != item_title_lower]
    filters[filter_key] = filter_list

    # The recently-added cards have no save button, so they generate right away;
    # list checkboxes wait for "Save Filters & Generate"
    save_filters(filters, trigger_task=bool(data.get("generate")))

    return jsonify({"success": True, "selected": selected})


@app.route("/toggle_download", methods=["POST"])
def toggle_download():
    """Toggle download flag for a single item (AJAX)."""
    data = request.get_json()
    item_type = data.get("type")
    item_title = data.get("title")

    if not item_type or not item_title:
        return jsonify({"success": False, "error": "Missing parameters"}), 400

    type_map = {"series": "download_series", "movie": "download_movies"}
    if item_type not in type_map:
        return jsonify({"success": False, "error": "Invalid type"}), 400

    filters = load_filters()
    filter_key = type_map[item_type]
    include_key = "series" if item_type == "series" else "movies"
    item_title_lower = item_title.lower()

    download_list = filters.setdefault(filter_key, [])
    include_list = filters.setdefault(include_key, [])

    matches = [f for f in download_list if f.lower() == item_title_lower]
    if matches:
        for f in matches:
            download_list.remove(f)
        download = False
    else:
        download_list.append(item_title)
        # Downloads are made from STRM entries, so the title must be included too
        if not any(f.lower() == item_title_lower for f in include_list):
            include_list.append(item_title)
        download = True

    # Rerun so the download queue picks up the change right away
    save_filters(filters)

    selected = any(f.lower() == item_title_lower for f in include_list)
    return jsonify({"success": True, "download": download, "selected": selected})


@app.route("/download_status", methods=["GET"])
def download_status():
    """Get current download queue status."""
    from downloader import queue

    return jsonify(queue.status())


@app.route("/api/status", methods=["GET"])
def api_status():
    """Health and download status for monitoring (e.g. Home Assistant)."""
    import health
    from downloader import queue

    return jsonify(health.snapshot(queue.status()))


@app.route("/save_and_generate", methods=["POST"])
def save_and_generate():
    data = request.get_json()
    include_series = data.get("series", [])
    include_movies = data.get("movies", [])
    include_live = data.get("live", [])

    # Download lists are managed by /toggle_download; keep them as they are
    filters = load_filters()
    filters.update({
        "series": include_series,
        "movies": include_movies,
        "live": include_live,
    })
    save_filters(filters)

    return jsonify({"success": True})


def start_web_ui():
    """Start the web UI server"""
    app.run(host="0.0.0.0", port=WEB_UI_PORT)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=WEB_UI_PORT, debug=True)

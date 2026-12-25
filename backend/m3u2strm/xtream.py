import math
import re
import threading
import time
from urllib.parse import quote, urlsplit

import requests


class ProviderError(Exception):
    pass


def text(value):
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


def number(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def rating(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


def timestamp(value):
    result = number(value)
    return result if result and 0 < result < 253402300800 else None


def year(value):
    match = re.search(r"\b(?:19|20)\d\d\b", text(value))
    return int(match.group()) if match else None


def identifier(value):
    value = number(value)
    return str(value) if value is not None and value > 0 else ""


def extension(value):
    value = text(value).lstrip(".").lower()
    return value if re.fullmatch(r"[a-z0-9]{1,8}", value) else ""


def matches_group(name, patterns):
    name = name.strip().casefold()
    return any(
        name.startswith(pattern[:-1].casefold()) if pattern.endswith("*")
        else name == pattern.casefold()
        for pattern in patterns
    )


def safe_asset(value):
    candidate = text(value)
    try:
        parsed = urlsplit(candidate)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username:
            return candidate
    except ValueError:
        pass
    return ""


def normalized_kind(kind, raw, categories, settings):
    id_field = "series_id" if kind == "series" else "stream_id"
    entity_id = identifier(raw.get(id_field))
    name = text(raw.get("name"))
    if not entity_id or not name:
        raise ProviderError("Sağlayıcı kataloğunda geçersiz kimlik veya başlık var.")
    ids = raw.get("category_ids")
    ids = ids if isinstance(ids, list) and ids else [raw.get("category_id")]
    groups = list(dict.fromkeys(categories[text(item)] for item in ids if text(item) in categories))
    excluded = any(matches_group(group, settings.exclude_groups) for group in groups)
    if kind == "channel" and settings.live_groups:
        excluded |= not any(matches_group(group, settings.live_groups) for group in groups)
    return {
        "key": f"{kind}:{entity_id}",
        "kind": kind,
        "provider_id": entity_id,
        "name": name,
        "original_name": text(raw.get("original_name") or raw.get("original_title")),
        "groups": groups,
        "year": year(raw.get("year") or raw.get("releaseDate") or raw.get("release_date") or name),
        "rating": rating(raw.get("rating")),
        "added": timestamp(raw.get("added")),
        "modified": timestamp(raw.get("last_modified")),
        "artwork": safe_asset(raw.get("cover") or raw.get("stream_icon")),
        "extension": extension(raw.get("container_extension")) or (extension(settings.live_extension) if kind == "channel" else ""),
        "epg_id": text(raw.get("epg_channel_id")) if kind == "channel" else "",
        "tmdb": identifier(raw.get("tmdb_id") or raw.get("tmdb")) if kind != "channel" else "",
        "summary": text(raw.get("plot")),
        "cast": text(raw.get("cast")),
        "trailer": text(raw.get("youtube_trailer")),
        "quality": quality(raw, name),
        "excluded": excluded,
    }


def quality(raw, name=""):
    video = raw.get("video")
    video = video if isinstance(video, dict) else {}
    height = number(video.get("height"))
    if height:
        return "4K" if height >= 2000 else "1080p" if height >= 1000 else "720p" if height >= 700 else "SD"
    match = re.search(r"\b(2160p|4k|1080p|720p|sd)\b", name, re.IGNORECASE)
    if match:
        return {"2160p": "4K", "4k": "4K", "sd": "SD"}.get(match[1].lower(), match[1].lower())
    return ""


def details(raw):
    return {
        "summary": text(raw.get("plot") or raw.get("description")),
        "cast": text(raw.get("cast") or raw.get("actors")),
        "trailer": text(raw.get("youtube_trailer")),
        "artwork": safe_asset(raw.get("cover_big") or raw.get("cover") or raw.get("movie_image")),
        "original_name": text(raw.get("original_name") or raw.get("original_title")),
        "year": year(raw.get("releasedate") or raw.get("release_date") or raw.get("releaseDate")),
        "rating": rating(raw.get("rating")),
        "quality": quality(raw),
        "tmdb": identifier(raw.get("tmdb_id") or raw.get("tmdb")),
    }


def normalized_series(parent, raw):
    seasons = raw.get("episodes")
    if not isinstance(seasons, (dict, list)):
        raise ProviderError("Dizi yanıtında bölüm listesi yok.")
    lists = seasons.items() if isinstance(seasons, dict) else enumerate(seasons)
    episodes = {}
    for season_hint, entries in lists:
        if not isinstance(entries, list):
            raise ProviderError("Dizi bölüm listesi eksik veya geçersiz.")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ProviderError("Dizi bölüm kaydı geçersiz.")
            entity_id = identifier(entry.get("id"))
            season = number(entry.get("season"))
            if season is None:
                season = number(season_hint)
            episode = number(entry.get("episode_num"))
            if not entity_id or season is None or season < 0 or episode is None or episode < 0:
                raise ProviderError("Dizi bölümünde geçersiz kimlik veya numara var.")
            info = entry.get("info")
            info = info if isinstance(info, dict) else {}
            key = f"episode:{entity_id}"
            episodes[key] = {
                "key": key, "kind": "episode", "provider_id": entity_id, "parent": parent,
                "name": text(entry.get("title")) or f"Bölüm {episode}",
                "season": season, "episode": episode,
                "added": timestamp(entry.get("added")), "extension": extension(entry.get("container_extension")),
                "quality": quality(info, text(entry.get("title"))),
                "duration": number(info.get("duration_secs")), "summary": text(info.get("plot")),
            }
    info = raw.get("info")
    return details(info if isinstance(info, dict) else {}), list(episodes.values())


class Xtream:
    def __init__(self, settings):
        self.settings = settings
        self.base = settings.xtream_url.rstrip("/")
        self.connection = threading.Lock()
        self.last_metadata = 0.0
        self.credentials = {
            "username": settings.username,
            "password": settings.password,
        }

    @property
    def configured(self):
        try:
            parts = urlsplit(self.base)
            return bool(parts.scheme in {"http", "https"} and parts.hostname and not (
                parts.username or parts.query or parts.fragment
            ) and all(self.credentials.values()))
        except ValueError:
            return False

    def scrub(self, value):
        value = text(value)
        for secret in (self.settings.username, self.settings.password):
            if not secret:
                continue
            variants = {secret, quote(secret, safe="")}
            for variant in variants:
                if len(variant) > 2:
                    value = re.sub(re.escape(variant), "***", value, flags=re.IGNORECASE)
                else:
                    value = re.sub(r"(?<!\w)" + re.escape(variant) + r"(?!\w)", "***", value)
        return value

    def public_asset(self, value):
        if self.scrub(value) != value:
            return ""
        try:
            parts = urlsplit(value)
            # Credentialed media routes are for STRM and M3U output only.
            if any(re.search(rf"/{route}/\S+/\S+/", parts.path) for route in ("live", "movie", "series")):
                return ""
        except ValueError:
            return ""
        return safe_asset(value)

    def request(self, action=None, *, xml=False, **parameters):
        if not self.configured:
            raise ProviderError("Xtream ayarları eksik veya geçersiz.")
        params = dict(self.credentials, **parameters)
        if action:
            params["action"] = action
        path = "xmltv.php" if xml else "player_api.php"
        with self.connection:
            time.sleep(max(0, 0.5 - (time.monotonic() - self.last_metadata)))
            try:
                with requests.get(f"{self.base}/{path}", params=params, timeout=(8, 45),
                                  headers={"User-Agent": self.settings.user_agent}, allow_redirects=False) as response:
                    if response.status_code != 200:
                        raise ProviderError(f"Xtream HTTP {response.status_code} ({action or path}).")
                    if xml:
                        return response.content
                    return response.json()
            except (requests.RequestException, ValueError):
                raise ProviderError(f"Xtream yanıtı alınamadı ({action or path}).") from None
            finally:
                self.last_metadata = time.monotonic()

    def account(self):
        response = self.request()
        info = response.get("user_info") if isinstance(response, dict) else None
        if not isinstance(info, dict) or number(info.get("auth")) == 0:
            raise ProviderError("Xtream hesap bilgisi doğrulanamadı.")
        return {
            "expires": timestamp(info.get("exp_date")),
            "active_connections": number(info.get("active_cons")),
            "max_connections": number(info.get("max_connections")),
        }

    def listing(self):
        result = {}
        for kind, provider_kind, action in (
            ("movie", "vod", "get_vod_streams"),
            ("series", "series", "get_series"),
            ("channel", "live", "get_live_streams"),
        ):
            groups = self.request(f"get_{provider_kind}_categories")
            rows = self.request(action)
            if not isinstance(groups, list) or not isinstance(rows, list) or not all(
                isinstance(item, dict) for item in [*groups, *rows]
            ):
                raise ProviderError(f"Xtream kategori veya katalog yanıtı geçersiz ({action}).")
            categories = {
                text(item.get("category_id")): text(item.get("category_name")) for item in groups
            }
            unique = {}
            for raw in rows:
                row = normalized_kind(kind, raw, categories, self.settings)
                row["artwork"] = self.public_asset(row["artwork"])
                unique[row["key"]] = row
            result[kind] = list(unique.values())
        return result

    def series(self, provider_id):
        raw = self.request("get_series_info", series_id=provider_id)
        if not isinstance(raw, dict):
            raise ProviderError("Xtream dizi yanıtı geçersiz.")
        info, episodes = normalized_series(f"series:{provider_id}", raw)
        info["artwork"] = self.public_asset(info["artwork"])
        return info, episodes

    def movie(self, provider_id):
        raw = self.request("get_vod_info", vod_id=provider_id)
        if not isinstance(raw, dict) or not isinstance(raw.get("info"), dict):
            raise ProviderError("Xtream film yanıtı geçersiz.")
        info = details(raw["info"])
        info["artwork"] = self.public_asset(info["artwork"])
        movie_data = raw.get("movie_data")
        if isinstance(movie_data, dict):
            info["extension"] = extension(movie_data.get("container_extension"))
        return info

    def stream_url(self, kind, provider_id, container):
        if not self.configured or not identifier(provider_id) or not extension(container):
            return ""
        route = {"episode": "series", "movie": "movie", "channel": "live"}[kind]
        user, password = (quote(value, safe="") for value in self.credentials.values())
        return f"{self.base}/{route}/{user}/{password}/{provider_id}.{container}"

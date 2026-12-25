import hashlib
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, SubElement, tostring

from . import epg
from .catalog import ITEM_QUERY, item_view, now, read_state, write_state

MEDIA_EXTENSIONS = {".mkv", ".mp4", ".avi", ".ts", ".m4v", ".mov", ".webm", ".mpg", ".mpeg", ".wmv", ".m2ts", ".3gp", ".flv"}


def safe_path(root, relative):
    path = Path(relative)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("Geçersiz medya yolu.")
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Medya yolunda sembolik bağlantı var.")
    return current


def atomic_write(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def digest(content):
    return hashlib.sha256(content).hexdigest()


def safe_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return value[:96].strip(" .") or "İsimsiz"


def media_exists(path):
    if not path.parent.is_dir():
        return False
    return any(candidate.suffix.lower() in MEDIA_EXTENSIONS and candidate.is_file() and not candidate.is_symlink()
               for candidate in path.parent.iterdir() if candidate.stem == path.stem)


def stream_key(url):
    try:
        path = urlsplit(url.strip()).path.split("/")
    except ValueError:
        return None
    if len(path) < 4:
        return None
    route = path[-4]
    kind = {"series": "episode", "movie": "movie", "live": "channel"}.get(route)
    if not kind and len(path) >= 4 and path[-1].partition(".")[0].isdigit():
        return f"channel:{int(path[-1].partition('.')[0])}"
    entity_id = path[-1].partition(".")[0]
    return f"{kind}:{int(entity_id)}" if kind and entity_id.isdigit() else None


def m3u(channels, provider):
    def tag(value):
        return str(value).replace('"', "'").replace("\n", " ").replace("\r", " ")

    parts = ["#EXTM3U"]
    for channel in channels:
        url = provider.stream_url("channel", channel["provider_id"], channel["extension"])
        if not url:
            continue
        tags = {
            "tvg-id": epg.channel_id(channel), "tvg-name": channel["name"],
            "tvg-logo": channel["artwork"], "group-title": ", ".join(channel["groups"]),
        }
        attributes = " ".join(f'{key}="{tag(value)}"' for key, value in tags.items())
        parts.extend((f"#EXTINF:-1 {attributes},{tag(channel['name'])}", url))
    return ("\n".join(parts) + "\n").encode("utf-8")


def nfo(item):
    root = Element("tvshow" if item["kind"] == "series" else "movie")
    SubElement(root, "title").text = item["name"]
    SubElement(root, "uniqueid", {"type": "tmdb", "default": "true"}).text = item["tmdb"]
    return b'<?xml version="1.0" encoding="UTF-8"?>\n<!-- m3u2strm -->\n' + tostring(root, encoding="utf-8")


class Output:
    def __init__(self, catalog, settings, provider):
        self.catalog = catalog
        self.root = settings.output_dir.resolve()
        self.settings = settings
        self.provider = provider

    def store(self, db, owner, relative, content, adopt=None, previous=None):
        path = safe_path(self.root, relative)
        existing = path.read_bytes() if path.is_file() else None
        record = db.execute("SELECT digest FROM managed WHERE path=?", (relative,)).fetchone()
        if existing is not None and existing != content:
            owned = record and digest(existing) == record["digest"]
            if not owned and not (adopt and adopt(existing)):
                return False
        elif existing is not None and not record and not (adopt and adopt(existing)):
            return False
        if existing != content:
            atomic_write(path, content)
        db.execute("INSERT OR REPLACE INTO managed VALUES (?, ?, ?)", (relative, owner, digest(content)))
        if previous is not None and existing != content:
            previous.append(relative)
        return True

    def remove(self, db, relative, expected):
        path = safe_path(self.root, relative)
        if path.is_file() and digest(path.read_bytes()) == expected:
            path.unlink()
        db.execute("DELETE FROM managed WHERE path=?", (relative,))

    def reserve(self, db, item, relative):
        registered = db.execute("SELECT path FROM paths WHERE key=?", (item["key"],)).fetchone()
        if registered:
            return registered["path"]
        candidate = Path(relative)
        index = 0
        while True:
            path = candidate
            if index:
                suffix = item["provider_id"]
                marker = suffix if index == 1 else f"{suffix}-{index}"
                path = candidate.with_name(f"{candidate.stem} [{marker}]{candidate.suffix}")
            final = (path / f"{path.name}.strm") if item["kind"] == "movie" else path
            value = final.as_posix()
            existing = safe_path(self.root, path)
            reserved = db.execute("SELECT 1 FROM paths WHERE path=? COLLATE NOCASE", (value,)).fetchone()
            if not reserved and (not existing.exists() or self.recover_path(db, item, path, final)):
                db.execute("INSERT INTO paths VALUES (?, ?)", (item["key"], value))
                return value
            index += 1

    def recover_path(self, db, item, path, final):
        if item["kind"] != "series":
            return self.stream_identity(safe_path(self.root, final)) == item["key"]
        root = safe_path(self.root, path)
        episode_keys = {row[0] for row in db.execute("SELECT key FROM items WHERE parent=?", (item["key"],))}
        matches = {self.stream_identity(file) for file in root.glob("Season */*.strm")
                   if not file.parent.is_symlink()}
        matches.discard(None)
        return bool(matches) and matches <= episode_keys

    @staticmethod
    def stream_identity(file):
        if file.is_file() and not file.is_symlink() and file.stat().st_size < 8192:
            return stream_key(file.read_text(errors="replace"))
        return None

    def strm(self, db, owner, item, relative, changed):
        relative = self.reserve(db, item, relative)
        path = safe_path(self.root, relative)
        if media_exists(path):
            managed = db.execute("SELECT digest FROM managed WHERE path=?", (relative,)).fetchone()
            if managed:
                self.remove(db, relative, managed["digest"])
            return None, 1
        url = self.provider.stream_url(item["kind"], item["provider_id"], item["extension"])
        if not url:
            return None, 0
        written = self.store(
            db, owner, relative, (url + "\n").encode(),
            lambda previous: stream_key(previous.decode("utf-8", errors="replace")) == item["key"],
            changed,
        )
        return (path, url) if written else None, 0

    def run(self, provider_xml, on_jobs=None):
        """Write the selected titles. Each title is its own transaction, because file access
        on a busy disk can be slow and must not keep the catalog locked for the whole run."""
        changed = []
        jobs = []
        with self.catalog.connect() as db:
            keys = [row[0] for row in db.execute(
                """SELECT i.key FROM items i JOIN selections s ON s.key=i.key
                   WHERE s.selected=1 AND i.excluded<2 AND i.kind!='channel' AND i.active=1 ORDER BY i.key"""
            )]
        for key in keys:
            with self.catalog.connect(write=True) as db:
                # The selection may have changed since the list was read.
                row = db.execute(ITEM_QUERY + " WHERE i.key=? AND s.selected=1", (key,)).fetchone()
                if row:
                    self.title(db, item_view(row), changed, jobs)
        with self.catalog.connect(write=True) as db:
            errors = self.live(db, provider_xml, changed)
            write_state(db, "last_sync", now())
            write_state(db, "sync_error", " ".join(errors) or None)
        if on_jobs:
            on_jobs(jobs)
        return changed

    def title(self, db, item, changed, jobs):
        key = item["key"]
        name = safe_name(item["name"])
        if item["kind"] == "movie" and item.get("year") and not re.search(r"\(\d{4}\)$", name):
            name = f"{name} ({item['year']})"
        folder_kind = "movies" if item["kind"] == "movie" else "series"
        stored = db.execute("SELECT path FROM paths WHERE key=?", (key,)).fetchone()
        if item["kind"] == "movie" and stored and str(stored[0]).endswith(".strm"):
            folder = Path(stored[0]).parent
            movie_path = Path(stored[0])
        elif item["kind"] == "movie":
            movie_path = Path(self.reserve(db, item, Path(folder_kind) / name))
            folder = movie_path.parent
        else:
            folder = Path(self.reserve(db, item, Path(folder_kind) / name))
        episodes = self.catalog.episodes(db, key) if item["kind"] == "series" else []
        local_count = 0
        if item["kind"] == "movie":
            entries = [(item, movie_path)]
        else:
            entries = [
                (episode, folder / f"Season {episode['season']:02d}" /
                 f"{folder.name} S{episode['season']:02d}E{episode['episode']:02d}.strm")
                for episode in episodes
            ]
        for entry, path in entries:
            result, local = self.strm(db, key, entry, path, changed)
            local_count += local
            if result and item["download"]:
                download_path, download_url = result
                jobs.append((entry["key"], download_path, download_url, item["name"] if item["kind"] == "movie"
                             else f"{item['name']} S{entry['season']:02d}E{entry['episode']:02d}"))
        write_state(db, f"local:{key}", local_count)
        if item.get("tmdb") and entries:
            name = "movie.nfo" if item["kind"] == "movie" else "tvshow.nfo"
            self.store(db, key, (folder / name).as_posix(), nfo(item),
                       lambda previous: b"<!-- m3u2strm -->" in previous, changed)

    def live(self, db, provider_xml, changed):
        errors = []
        selected = [item_view(row) for row in db.execute(
            ITEM_QUERY + " WHERE s.selected=1 AND i.kind='channel' AND i.excluded<2"
            " ORDER BY fold(json_extract(i.data,'$.name'))"
        )]
        channels = [channel for channel in selected if channel["active"]]
        missing = [channel["name"] for channel in selected if not channel["active"]]
        if missing:
            names = ", ".join(missing[:5]) + (f" ve {len(missing) - 5} kanal daha" if len(missing) > 5 else "")
            errors.append(f"Seçili kanal sağlayıcıda artık yok: {names}.")
        if missing and not channels:
            return errors  # Keep the last working list when every selected channel is gone.
        if channels and self.provider.configured:
            if not self.store(db, "live", "live.m3u", m3u(channels, self.provider),
                              lambda previous: digest(previous) == read_state(db, "legacy_live_digest"), changed):
                errors.append("Mevcut canlı TV listesi uygulamaya ait değil.")
        elif not channels:
            self.discard(db, "live.m3u")
        try:
            external, mapping = epg.fallback(self.settings)
            guide, count = epg.generate(channels, provider_xml, external, mapping)
            if count:
                self.store(db, "live", "guide.xml", guide,
                           lambda previous: b'generator-info-name="m3u2strm"' in previous, changed)
            else:
                self.discard(db, "guide.xml")
            write_state(db, "epg_channels", count)
        except (OSError, ValueError, SyntaxError):
            errors.append("Yerel XMLTV rehberi veya eşleme dosyası okunamadı.")
        return errors

    def discard(self, db, relative):
        row = db.execute("SELECT digest FROM managed WHERE path=?", (relative,)).fetchone()
        if row:
            self.remove(db, relative, row["digest"])

    def cleanup(self, key):
        with self.catalog.connect(write=True) as db:
            selection = db.execute("SELECT selected FROM selections WHERE key=?", (key,)).fetchone()
            if not selection or selection[0]:
                return False
            for record in db.execute("SELECT * FROM managed WHERE owner=?", (key,)).fetchall():
                self.remove(db, record["path"], record["digest"])
            return True

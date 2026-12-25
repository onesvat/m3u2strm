import json
import re
from collections import defaultdict
from pathlib import Path

from .catalog import Catalog, ITEM_QUERY, fold, item_view, write_state
from .media import MEDIA_EXTENSIONS, digest, safe_name, safe_path, stream_key

FILTERS = {
    "series": ("series", False), "movies": ("movie", False), "live": ("channel", False),
    "download_series": ("series", True), "download_movies": ("movie", True),
}


def legacy_inventory(root, episode_parents):
    hints = defaultdict(set)
    paths = defaultdict(set)
    episodes = defaultdict(set)
    for kind, subdir in (("movie", "movies"), ("series", "series")):
        directory = root / subdir
        if not directory.is_dir() or directory.is_symlink():
            continue
        for folder in directory.iterdir():
            if not folder.is_dir() or folder.is_symlink():
                continue
            filenames = folder.glob("Season */*.strm") if kind == "series" else folder.glob("*.strm")
            for file in filenames:
                relative = file.relative_to(root)
                if file.is_symlink() or file.parent.is_symlink() or safe_path(root, relative).stat().st_size > 8192:
                    continue
                key = stream_key(file.read_text(errors="replace"))
                if kind == "movie" and key and key.startswith("movie:"):
                    hints[(kind, fold(folder.name))].add(key)
                    paths[key].add(relative.as_posix())
                if kind == "series" and key in episode_parents:
                    parent = episode_parents[key]
                    hints[(kind, fold(folder.name))].add(parent)
                    paths[parent].add(folder.relative_to(root).as_posix())
                    episodes[key].add(relative.as_posix())
    live = root / "live.m3u"
    if live.is_file() and not live.is_symlink():
        name = ""
        for line in live.read_text(errors="replace").splitlines():
            if line.startswith("#EXTINF"):
                match = re.search(r'tvg-name="([^"]+)"', line)
                name = (match[1] if match and match[1] else line.partition(",")[2]).strip()
            elif name and line.startswith(("https://", "http://")):
                key = stream_key(line)
                if key and key.startswith("channel:"):
                    hints[("channel", fold(name))].add(key)
                name = ""
    return hints, paths, episodes


def named_paths(root, kind, legacy_name, item):
    if kind == "channel":
        return []
    subdir = "series" if kind == "series" else "movies"
    base = root / subdir
    if not base.is_dir() or base.is_symlink():
        return []
    names = {fold(safe_name(legacy_name)), fold(safe_name(item["name"]))}
    if item.get("year"):
        names.add(fold(safe_name(f"{item['name']} ({item['year']})")))
    names.update(fold(safe_name(f"{legacy_name} ({group})")) for group in item.get("groups", []))
    paths = []
    for folder in base.iterdir():
        if not folder.is_dir() or folder.is_symlink() or fold(folder.name) not in names:
            continue
        if kind == "series":
            paths.append(folder.relative_to(root).as_posix())
        else:
            stems = {path.stem for path in folder.iterdir() if not path.is_symlink()
                     and path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS | {".strm"}}
            if len(stems) > 1:
                paths.extend((folder / f"{stem}.strm").relative_to(root).as_posix() for stem in sorted(stems))
            else:
                stem = next(iter(stems), folder.name)
                paths.append((folder / f"{stem}.strm").relative_to(root).as_posix())
    return paths


def comparable_names(item):
    name = item["name"]
    names = {fold(name), fold(safe_name(name))}
    if item.get("year") and not re.search(r"\(\d{4}\)$", name):
        names.add(fold(f"{name} ({item['year']})"))
    names.update(fold(f"{name} ({group})") for group in item.get("groups", []))
    return names


def add_path(db, key, relative):
    existing = db.execute("SELECT path FROM paths WHERE key=?", (key,)).fetchone()
    conflict = db.execute("SELECT key FROM paths WHERE path=? COLLATE NOCASE", (relative,)).fetchone()
    if (existing and existing[0] != relative) or (conflict and conflict[0] != key):
        raise ValueError(f"Mevcut yol eşlemesiyle çakışıyor ({key}).")
    db.execute("INSERT OR IGNORE INTO paths VALUES (?, ?)", (key, relative))


def manual_choice(item):
    if isinstance(item, str):
        return {"key": item}
    if not isinstance(item, dict) or not isinstance(item.get("key"), str) or (
        "path" in item and not isinstance(item["path"], str)
    ):
        raise ValueError("Elle eşleme bir Xtream kimliği veya key ve path alanlarını içeren bir nesne olmalı.")
    return item


def import_path(root, kind, value):
    chosen = Path(value)
    actual = safe_path(root, chosen)
    if kind == "series" and len(chosen.parts) == 2 and chosen.parts[0] == "series" and actual.is_dir():
        return chosen.as_posix()
    if kind == "movie" and len(chosen.parts) == 3 and chosen.parts[0] == "movies" and (
        chosen.suffix.lower() == ".strm" and actual.parent.is_dir()
    ):
        return chosen.as_posix()
    raise ValueError("Elle verilen kütüphane yolu geçersiz.")


def local_episode_paths(root, folder):
    results = defaultdict(set)
    for file in safe_path(root, folder).glob("Season */*"):
        if file.is_symlink() or file.parent.is_symlink() or not file.is_file():
            continue
        if file.suffix.lower() not in MEDIA_EXTENSIONS:
            continue
        match = re.search(r"(?i)S(\d+)E(\d+)$", file.stem)
        if match:
            episode = int(match[1]), int(match[2])
            results[episode].add(file.with_suffix(".strm").relative_to(root).as_posix())
    return results


def apply_entry(db, root, key, download, path, episodes):
    db.execute(
        """INSERT INTO selections VALUES (?, 1, ?) ON CONFLICT(key)
        DO UPDATE SET selected=1, download=MAX(selections.download, excluded.download)""",
        (key, download),
    )
    if not path:
        return
    add_path(db, key, path)
    if not key.startswith("series:"):
        return
    local = local_episode_paths(root, path)
    for episode in Catalog.episodes(db, key):
        episode_key = episode["key"]
        paths = [value for value in episodes[episode_key] if Path(value).is_relative_to(path)]
        if not paths:
            paths = list(local[(episode["season"], episode["episode"])])
        if len(paths) == 1:
            add_path(db, episode_key, paths[0])


def import_v1(catalog, filters_path, root, mapping_path=None, apply=False):
    root = root.resolve(strict=True)
    filters = json.loads(filters_path.read_text(encoding="utf-8"))
    mapping = json.loads(mapping_path.read_text(encoding="utf-8")) if mapping_path else {}
    if not isinstance(filters, dict) or not isinstance(mapping, dict):
        raise ValueError("Filtreler ve eşlemeler JSON nesnesi olmalı.")
    for key in FILTERS:
        if not isinstance(filters.get(key, []), list) or not all(isinstance(name, str) for name in filters.get(key, [])):
            raise ValueError(f"Geçersiz seçim listesi ({key}).")
    if not catalog.state("last_catalog"):
        raise ValueError("İçe aktarmadan önce Xtream kataloğunu oluştur.")
    with catalog.connect(write=apply) as db:
        items = {row["key"]: item_view(row) for row in db.execute(
            ITEM_QUERY + " WHERE i.kind!='episode' AND i.active=1 AND i.excluded=0"
        )}
        episode_parents = {row[0]: row[1] for row in db.execute("SELECT key,parent FROM items WHERE kind='episode'")}
        hints, paths, episodes = legacy_inventory(root, episode_parents)
        report = {"matched": [], "unresolved": []}
        requested = {}
        for field, (kind, download) in FILTERS.items():
            for name in filters.get(field, []):
                requested[(kind, name)] = requested.get((kind, name), False) or download
        for (kind, name), download in requested.items():
            alias = f"{kind}:{name}"
            manual = mapping.get(alias)
            if manual is None:
                hinted = hints[(kind, fold(name))] & items.keys()
                options = hinted or {key for key, item in items.items() if item["kind"] == kind
                                     and fold(name) in comparable_names(item)}
                if len(options) != 1:
                    report["unresolved"].append({"legacy": alias, "candidates": sorted(options), "reason": "title"})
                    continue
                choices = [{"key": next(iter(options))}]
            else:
                choices = [manual_choice(choice) for choice in (manual if isinstance(manual, list) else [manual])]
                if not choices:
                    report["unresolved"].append({"legacy": alias, "candidates": [], "reason": "title"})
            for choice in choices:
                key = choice["key"]
                if key not in items or items[key]["kind"] != kind:
                    report["unresolved"].append({"legacy": alias, "candidates": [key], "reason": "title"})
                    continue
                candidates = sorted(paths[key]) or named_paths(root, kind, name, items[key])
                if choice.get("path"):
                    candidates = [import_path(root, kind, choice["path"])]
                if len(candidates) > 1:
                    report["unresolved"].append({"legacy": alias, "candidates": candidates, "reason": "path"})
                    continue
                path = next(iter(candidates), None)
                report["matched"].append({"legacy": alias, "key": key, "path": path, "download": download})
                if apply:
                    apply_entry(db, root, key, download, path, episodes)
        matched_channels = {item["key"] for item in report["matched"] if item["key"].startswith("channel:")}
        if apply and matched_channels and any(
            kind == "channel" and matched_channels & possible for (kind, _), possible in hints.items()
        ):
            original = safe_path(root, "live.m3u").read_bytes()
            if original.startswith(b"#EXTM3U"):
                write_state(db, "legacy_live_digest", digest(original))
    return report

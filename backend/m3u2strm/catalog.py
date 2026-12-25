import json
import sqlite3
import time
from contextlib import contextmanager

from .xtream import ProviderError


SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    parent TEXT,
    provider_id TEXT NOT NULL,
    data TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}',
    added INTEGER,
    first_seen INTEGER NOT NULL,
    date_known INTEGER NOT NULL,
    modified INTEGER,
    checked INTEGER,
    checked_modified INTEGER,
    retry_at INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    excluded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS by_parent ON items(parent, active);
CREATE INDEX IF NOT EXISTS by_kind ON items(kind, active, excluded, checked);
CREATE INDEX IF NOT EXISTS by_date ON items(COALESCE(added, date_known * first_seen));
CREATE TABLE IF NOT EXISTS selections (
    key TEXT PRIMARY KEY REFERENCES items(key),
    selected INTEGER NOT NULL,
    download INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS paths (
    key TEXT PRIMARY KEY REFERENCES items(key),
    path TEXT NOT NULL UNIQUE COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS managed (
    path TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def now():
    return int(time.time())


def fold(value):
    return (value or "").replace("İ", "i").replace("ı", "i").casefold()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def read_state(db, key, default=None):
    row = db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def write_state(db, key, value):
    db.execute(
        "INSERT INTO state VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, encode(value)),
    )


def upsert(db, item, seen, date_known):
    db.execute(
        """INSERT INTO items
        (key, kind, parent, provider_id, data, added, first_seen, date_known, modified, excluded)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET data=excluded.data, parent=excluded.parent,
            added=COALESCE(excluded.added, items.added), modified=excluded.modified,
            active=1, excluded=excluded.excluded""",
        (
            item["key"], item["kind"], item.get("parent"), item["provider_id"], encode(item),
            item.get("added"), seen, int(date_known), item.get("modified"), int(item.get("excluded", False)),
        ),
    )


def item_view(row):
    item = json.loads(row["data"]) | json.loads(row["details"])
    item.update(
        selected=bool(row["selected"]), download=bool(row["download"]), active=bool(row["active"]),
        added=row["added"], first_seen=row["first_seen"] if row["date_known"] else None,
        checked=row["checked"],
    )
    item.pop("excluded", None)
    return item


ITEM_QUERY = """
SELECT i.*, s.selected, s.download FROM items i
LEFT JOIN selections s ON s.key=i.key
"""


class Catalog:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        db = sqlite3.connect(path, timeout=10)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        finally:
            db.close()

    @contextmanager
    def connect(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.create_function("fold", 1, fold, deterministic=True)
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    def state(self, key, default=None):
        with self.connect() as db:
            return read_state(db, key, default)

    def set_state(self, key, value):
        with self.connect(write=True) as db:
            write_state(db, key, value)

    def listing(self, listings):
        seen = now()
        with self.connect(write=True) as db:
            previous = bool(read_state(db, "last_catalog"))
            pending = set(read_state(db, "sweep_pending", []))
            for kind, records in listings.items():
                keys = {item["key"] for item in records}
                current = {
                    row[0] for row in db.execute("SELECT key FROM items WHERE kind=? AND active=1", (kind,))
                }
                if current and len(keys) * 2 < len(current):
                    raise ProviderError("Xtream kataloğu olağandışı küçüldü. Önceki katalog korundu.")
                for item in records:
                    upsert(db, item, seen, previous)
                db.executemany("UPDATE items SET active=0 WHERE key=?", ((key,) for key in current - keys))
                if kind == "series":
                    visible = {item["key"] for item in records if not item.get("excluded")}
                    pending.update(visible - current)
                    pending.intersection_update(visible)
            write_state(db, "last_catalog", seen)
            write_state(db, "sweep_pending", sorted(pending))

    def candidates(self, limit, sweep_age=86400, skip=(), selected_age=None):
        with self.connect(write=True) as db:
            pending = set(read_state(db, "sweep_pending", []))
            rows = db.execute(
                """SELECT i.key, i.provider_id, i.checked, i.modified, i.checked_modified,
                          i.date_known, i.retry_at, COALESCE(s.selected, 0) AS selected
                   FROM items i LEFT JOIN selections s ON s.key=i.key
                   WHERE i.kind='series' AND i.active=1 AND i.excluded=0
                   ORDER BY selected DESC, i.modified DESC, i.key"""
            ).fetchall()
            keys = {row["key"] for row in rows}
            pending.intersection_update(keys)
            if not pending and keys and (read_state(db, "last_full_sweep", 0) or 0) < now() - sweep_age:
                pending = keys.copy()
            write_state(db, "sweep_pending", sorted(pending))
            current = now()

            def overdue(row):
                return bool(selected_age and row["selected"] and row["checked"] is not None
                            and row["checked"] <= current - selected_age)

            eligible = [r for r in rows if r["key"] not in skip and (r["retry_at"] or 0) <= current and (
                r["key"] in pending or r["checked"] is None or r["modified"] != r["checked_modified"]
                or overdue(r)
            )]
            eligible.sort(key=lambda row: (
                not overdue(row),
                row["checked"] is not None and row["modified"] == row["checked_modified"],
                row["checked"] or 0,
            ))
            return eligible[:limit]

    def save_series(self, parent, info, episodes):
        seen = now()
        with self.connect(write=True) as db:
            row = db.execute("SELECT * FROM items WHERE key=?", (parent,)).fetchone()
            if not row:
                return
            old = {r[0] for r in db.execute("SELECT key FROM items WHERE parent=? AND active=1", (parent,))}
            keys = {item["key"] for item in episodes}
            if old and len(keys) * 2 < len(old):
                raise ProviderError("Bölüm listesi olağandışı küçüldü. Önceki bölümler korundu.")
            for item in episodes:
                upsert(db, item, seen, bool(row["checked"] or row["date_known"]))
            db.executemany("UPDATE items SET active=0 WHERE key=?", ((key,) for key in old - keys))
            self._save_details(db, parent, info, seen)
            pending = set(read_state(db, "sweep_pending", []))
            was_pending = parent in pending
            pending.discard(parent)
            if was_pending and not pending and not db.execute(
                "SELECT 1 FROM items WHERE kind='series' AND active=1 AND excluded=0 AND checked IS NULL"
            ).fetchone():
                write_state(db, "last_full_sweep", seen)
            write_state(db, "sweep_pending", sorted(pending))

    def selected_movies_needing_details(self):
        with self.connect() as db:
            return db.execute(
                """SELECT i.key, i.provider_id FROM items i JOIN selections s ON s.key=i.key
                   WHERE s.selected=1 AND i.kind='movie' AND i.active=1 AND i.excluded=0
                   AND (i.checked IS NULL OR i.modified IS NOT i.checked_modified)"""
            ).fetchall()

    def defer_series(self, key):
        with self.connect(write=True) as db:
            db.execute("UPDATE items SET retry_at=? WHERE key=?", (now() + 300, key))

    def save_movie(self, key, info):
        with self.connect(write=True) as db:
            self._save_details(db, key, info, now())

    @staticmethod
    def _save_details(db, key, info, seen):
        useful = {key: value for key, value in info.items() if value not in (None, "")}
        db.execute(
            """UPDATE items SET details=?, checked=?, checked_modified=modified, retry_at=NULL WHERE key=?""",
            (encode(useful), seen, key),
        )

    def detail(self, key, *, include_excluded=False):
        with self.connect() as db:
            row = db.execute(ITEM_QUERY + " WHERE i.key=? AND (i.excluded=0 OR ?)", (key, include_excluded)).fetchone()
            if not row:
                return None
            item = item_view(row)
            if row["kind"] == "series":
                item["episodes"] = self.episodes(db, key)
            return item

    @staticmethod
    def episodes(db, key):
        return [item_view(row) for row in db.execute(
            ITEM_QUERY + """ WHERE i.parent=? AND i.active=1
            ORDER BY json_extract(i.data,'$.season'), json_extract(i.data,'$.episode'), i.provider_id""",
            (key,),
        )]

    def select(self, key, selected, download=False):
        with self.connect(write=True) as db:
            if not db.execute(
                """SELECT 1 FROM items WHERE key=? AND kind!='episode' AND excluded=0 AND (active=1 OR ?=0)""",
                (key, selected),
            ).fetchone():
                return False
            db.execute(
                """INSERT INTO selections VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET selected=excluded.selected, download=excluded.download""",
                (key, selected, selected and download),
            )
        return True

    def page(self, *, page=1, size=24, kind=None, query="", group="", selected=None,
             year=None, rating=None, quality="", library=False):
        conditions = ["i.kind!='episode'", "i.excluded=0"]
        params = []
        if library:
            conditions.append("(s.selected=1 OR i.key IN (SELECT owner FROM managed))")
        else:
            conditions.append("i.active=1")

        def restrict(condition, value):
            if value is not None and value != "":
                conditions.append(condition)
                params.append(value)

        restrict("i.kind=?", kind)
        restrict("instr(fold(json_extract(i.data, '$.name') || ' ' || COALESCE("
                 "json_extract(i.details, '$.original_name'), json_extract(i.data, '$.original_name'), '')), ?) > 0",
                 fold(query.strip()))
        restrict("EXISTS (SELECT 1 FROM json_each(i.data, '$.groups') WHERE value=?)", group)
        restrict("COALESCE(s.selected,0)=?", selected)
        for field, value, operator in (("year", year, "="), ("rating", rating, ">="), ("quality", quality, "=")):
            restrict(f"COALESCE(json_extract(i.details, '$.{field}'), json_extract(i.data, '$.{field}')) {operator} ?", value)
        where = " WHERE " + " AND ".join(conditions)
        with self.connect() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM items i LEFT JOIN selections s ON s.key=i.key" + where, params
            ).fetchone()[0]
            rows = db.execute(ITEM_QUERY + where + " ORDER BY fold(json_extract(i.data, '$.name')), i.key LIMIT ? OFFSET ?",
                              (*params, size, (page - 1) * size))
            items = [item_view(row) for row in rows]
            if library:
                for item in items:
                    item["generated"] = db.execute(
                        "SELECT COUNT(*) FROM managed WHERE owner=? AND path LIKE '%.strm'", (item["key"],)
                    ).fetchone()[0]
                    item["local"] = read_state(db, f"local:{item['key']}", 0)
            return {"items": items, "total": count, "page": page, "size": size}

    def groups(self, kind=None):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT g.value AS name, COUNT(*) AS total FROM items i, json_each(i.data, '$.groups') g
                   WHERE i.active=1 AND i.excluded=0 AND ((? IS NULL AND i.kind IN ('series','movie')) OR i.kind=?)
                   GROUP BY g.value ORDER BY fold(g.value)""", (kind, kind)
            )]

    def recent(self, page, size, undated=False):
        date = "COALESCE(i.added, CASE WHEN i.date_known=1 THEN i.first_seen END)"
        source = f"""FROM items i LEFT JOIN items parent ON i.parent=parent.key
            WHERE i.active=1 AND i.excluded=0 AND i.kind!='series'
            AND (i.parent IS NULL OR (parent.active=1 AND parent.excluded=0))
            AND {date} IS {'NULL' if undated else 'NOT NULL'}"""
        season = "COALESCE(json_extract(i.data, '$.season'), -1)"
        grouping = f"SELECT COALESCE(i.parent,i.key) AS owner, {season} AS season, MAX({date}) AS recent, MAX(CAST(i.provider_id AS INTEGER)) AS rank {source} GROUP BY owner, season"
        with self.connect() as db:
            count = db.execute(f"SELECT COUNT(*) FROM ({grouping})").fetchone()[0]
            groups = db.execute(grouping + " ORDER BY recent DESC, rank DESC, owner, season LIMIT ? OFFSET ?",
                                (size, (page - 1) * size))
            items = []
            for group in groups:
                title = item_view(db.execute(ITEM_QUERY + " WHERE i.key=?", (group["owner"],)).fetchone())
                entry = {"title": title, "date": group["recent"], "episodes": [], "season": None}
                if group["season"] != -1:
                    dated = f"{date} IS {'NULL' if undated else 'NOT NULL'}"
                    episodes = db.execute(
                        ITEM_QUERY + f" WHERE i.parent=? AND i.active=1 AND {season}=? AND {dated}"
                        " ORDER BY COALESCE(i.added,i.first_seen) DESC, i.key", (group["owner"], group["season"])
                    ).fetchall()
                    entry["episodes"] = [item_view(row) for row in episodes]
                    entry["episode_count"] = len(episodes)
                    entry["season"] = group["season"]
                items.append(entry)
            return {"items": items, "total": count, "page": page, "size": size}

    def status(self):
        with self.connect() as db:
            found, checked = db.execute(
                """SELECT COUNT(*), COUNT(checked) FROM items
                   WHERE kind='series' AND active=1 AND excluded=0"""
            ).fetchone()
            return {
                "last_catalog": read_state(db, "last_catalog"),
                "last_full_sweep": read_state(db, "last_full_sweep"),
                "pending_series": len(read_state(db, "sweep_pending", [])),
                "total_series": found, "indexed_series": checked,
                "account": read_state(db, "account", {}),
                "refresh_error": read_state(db, "refresh_error"),
                "sync_error": read_state(db, "sync_error"),
                "epg_error": read_state(db, "epg_error"),
                "epg_channels": read_state(db, "epg_channels", 0),
                "last_sync": read_state(db, "last_sync"),
                "events": read_state(db, "events", []),
            }

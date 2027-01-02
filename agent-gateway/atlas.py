"""Shared source and entity registry for the Atlas pilot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import unicodedata
from contextlib import closing
from datetime import datetime, timezone


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _time(value):
    if value is None or value == "":
        return _now()
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", value.strip())
    ):
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
    if not isinstance(value, str):
        raise ValueError("occurred_at must be an ISO date or epoch timestamp")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("occurred_at must be an ISO date or epoch timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _norm(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.findall(r"[\w]+", value, flags=re.UNICODE))


_SQL_CHUNK = 400
MAX_INGEST_ITEMS = 100

_SCHEMA_VERSION = 3

_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS sources(
        category TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        url TEXT, occurred_at TEXT NOT NULL, ingested_by TEXT NOT NULL, ingested_at TEXT NOT NULL,
        PRIMARY KEY(category,id))""",
    """CREATE TABLE IF NOT EXISTS entities(
        id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, name TEXT NOT NULL,
        normalized TEXT NOT NULL, merged_into INTEGER REFERENCES entities(id),
        created_from_category TEXT, created_from_id TEXT,
        UNIQUE(type,normalized))""",
    """CREATE TABLE IF NOT EXISTS aliases(
        type TEXT NOT NULL, normalized TEXT NOT NULL, alias TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id), PRIMARY KEY(type,normalized))""",
    """CREATE TABLE IF NOT EXISTS source_entities(
        category TEXT NOT NULL, source_id TEXT NOT NULL, type TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(category,source_id,type,entity_id),
        FOREIGN KEY(category,source_id) REFERENCES sources(category,id) ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS records(
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        occurred_at TEXT NOT NULL, created_by TEXT NOT NULL,
        source_category TEXT, source_id TEXT,
        FOREIGN KEY(source_category,source_id) REFERENCES sources(category,id) ON DELETE SET NULL)""",
    """CREATE TABLE IF NOT EXISTS record_entities(
        record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
        type TEXT NOT NULL, entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(record_id,type,entity_id))""",
    "CREATE INDEX IF NOT EXISTS alias_entity ON aliases(entity_id)",
    "CREATE INDEX IF NOT EXISTS alias_type_entity ON aliases(type, entity_id, alias COLLATE NOCASE, normalized)",
    "CREATE INDEX IF NOT EXISTS linked_entity ON source_entities(entity_id,type)",
    "CREATE INDEX IF NOT EXISTS sources_time ON sources(occurred_at)",
    "CREATE INDEX IF NOT EXISTS records_time ON records(occurred_at)",
    "CREATE INDEX IF NOT EXISTS record_linked_entity ON record_entities(entity_id,type)",
    "CREATE INDEX IF NOT EXISTS records_source ON records(source_category,source_id)",
    "CREATE INDEX IF NOT EXISTS entities_created_from ON entities(created_from_category,created_from_id)",
    "CREATE INDEX IF NOT EXISTS records_kind_time ON records(kind, occurred_at DESC, id)",
    "CREATE INDEX IF NOT EXISTS sources_category_time ON sources(category, occurred_at DESC, id)",
    "CREATE INDEX IF NOT EXISTS entities_active_name ON entities(type, name COLLATE NOCASE) WHERE merged_into IS NULL",
    """CREATE VIRTUAL TABLE IF NOT EXISTS sources_fts USING fts5(
        title, text, content='sources', content_rowid='rowid',
        tokenize="unicode61 tokenchars '_'")""",
    """CREATE TRIGGER IF NOT EXISTS sources_fts_ai AFTER INSERT ON sources BEGIN
        INSERT INTO sources_fts(rowid, title, text) VALUES (new.rowid, new.title, new.text);
    END""",
    """CREATE TRIGGER IF NOT EXISTS sources_fts_ad AFTER DELETE ON sources BEGIN
        INSERT INTO sources_fts(sources_fts, rowid, title, text) VALUES ('delete', old.rowid, old.title, old.text);
    END""",
    """CREATE TRIGGER IF NOT EXISTS sources_fts_au AFTER UPDATE OF title, text ON sources BEGIN
        INSERT INTO sources_fts(sources_fts, rowid, title, text) VALUES ('delete', old.rowid, old.title, old.text);
        INSERT INTO sources_fts(rowid, title, text) VALUES (new.rowid, new.title, new.text);
    END""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
        title, text, content='records', content_rowid='rowid',
        tokenize="unicode61 tokenchars '_'")""",
    """CREATE TRIGGER IF NOT EXISTS records_fts_ai AFTER INSERT ON records BEGIN
        INSERT INTO records_fts(rowid, title, text) VALUES (new.rowid, new.title, new.text);
    END""",
    """CREATE TRIGGER IF NOT EXISTS records_fts_ad AFTER DELETE ON records BEGIN
        INSERT INTO records_fts(records_fts, rowid, title, text) VALUES ('delete', old.rowid, old.title, old.text);
    END""",
    """CREATE TRIGGER IF NOT EXISTS records_fts_au AFTER UPDATE OF title, text ON records BEGIN
        INSERT INTO records_fts(records_fts, rowid, title, text) VALUES ('delete', old.rowid, old.title, old.text);
        INSERT INTO records_fts(rowid, title, text) VALUES (new.rowid, new.title, new.text);
    END""",
)


def _rollback_quietly(db):
    try:
        if db.in_transaction:
            db.execute("ROLLBACK")
    except sqlite3.Error:
        pass


_INIT_LOCK = threading.Lock()
_INITIALIZED = set()


def _file_key(path):
    if path is None:
        return None
    try:
        st = os.stat(path)
        return (os.path.realpath(path), st.st_dev, st.st_ino)
    except OSError:
        return None


def _ensure_schema(db, path=None):
    key = _file_key(path)
    if key is not None:
        with _INIT_LOCK:
            if key in _INITIALIZED:
                return
    with _INIT_LOCK:
        key = _file_key(path)
        if key is not None and key in _INITIALIZED:
            return
        try:
            db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        if db.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
            db.execute("BEGIN IMMEDIATE")
            try:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version < _SCHEMA_VERSION:
                    for stmt in _SCHEMA_STATEMENTS:
                        db.execute(stmt)
                    if version < 3:
                        db.execute(
                            "INSERT INTO sources_fts(sources_fts) VALUES('rebuild')"
                        )
                        db.execute(
                            "INSERT INTO records_fts(records_fts) VALUES('rebuild')"
                        )
                    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                db.execute("COMMIT")
            except BaseException:
                _rollback_quietly(db)
                raise
        key = _file_key(path)
        if key is not None:
            _INITIALIZED.add(key)


def _schema(db, path=None):
    _ensure_schema(db, path)


def _root(db, entity_id):
    seen = set()
    while entity_id is not None:
        if entity_id in seen:
            raise ValueError("Entity merge cycle")
        seen.add(entity_id)
        row = db.execute(
            "SELECT merged_into FROM entities WHERE id=?", (entity_id,)
        ).fetchone()
        if row is None:
            return entity_id
        if row[0] is None:
            return entity_id
        entity_id = row[0]
    return None


def _resolve(db, kind, label, create=True, source=None):
    if not isinstance(label, str) or not label.strip():
        raise ValueError(f"{kind} names must be non-empty strings")
    label = label.strip()
    normalized = _norm(label)
    row = db.execute(
        "SELECT a.entity_id, e.merged_into FROM aliases a "
        "LEFT JOIN entities e ON e.id=a.entity_id "
        "WHERE a.type=? AND a.normalized=?",
        (kind, normalized),
    ).fetchone()
    if row:
        return row[0] if row[1] is None else _root(db, row[0])
    row = db.execute(
        "SELECT id FROM entities WHERE type=? AND normalized=?", (kind, normalized)
    ).fetchone()
    if row:
        entity_id = _root(db, row[0])
        db.execute(
            "INSERT OR IGNORE INTO aliases VALUES(?,?,?,?)",
            (kind, normalized, label, entity_id),
        )
        return entity_id
    if not create:
        return None
    src = source or (None, None)
    cur = db.execute(
        "INSERT INTO entities(type,name,normalized,created_from_category,created_from_id) VALUES(?,?,?,?,?)",
        (kind, label, normalized, src[0], src[1]),
    )
    entity_id = cur.lastrowid
    db.execute(
        "INSERT OR IGNORE INTO aliases VALUES(?,?,?,?)",
        (kind, normalized, label, entity_id),
    )
    return entity_id


def _attach_names(db, table, category, sid, kind, names):
    if names is None:
        return
    if not isinstance(names, list):
        raise ValueError(f"{kind}s must be a list of strings")
    db.execute(
        f"DELETE FROM {table} WHERE category=? AND source_id=? AND type=?",
        (category, sid, kind),
    )
    for name in dict.fromkeys(names):
        entity_id = _resolve(db, kind, name, source=(category, sid))
        db.execute(
            f"INSERT OR IGNORE INTO {table}(category,source_id,type,entity_id) VALUES(?,?,?,?)",
            (category, sid, kind, entity_id),
        )


def _limit(value, default=50, maximum=100):
    if value is None:
        return default
    try:
        return max(1, min(maximum, int(value)))
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer")


_OPPORTUNITY_PLAN_TERMS = frozenset(
    {"plan", "plans", "roadmap", "proposal", "proposals", "strategy", "strategies"}
)
_OPPORTUNITY_NEED_TERMS = frozenset(
    {
        "need",
        "needs",
        "needed",
        "missing",
        "gap",
        "blocked",
        "workaround",
        "repeatedly",
        "waiting",
    }
)
_STALE_PLAN_DAYS = 90


def _stored_time(value):
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


_WORD_CHAR_RE = re.compile(r"\w", re.UNICODE)


def _fts_match_query(terms) -> str:
    return " OR ".join(f'"{term}"' for term in sorted(terms))


_PLAN_FTS_QUERY = _fts_match_query(_OPPORTUNITY_PLAN_TERMS)


def _fold_text(value: str) -> str:
    if value.isascii():
        return value.lower()
    return unicodedata.normalize("NFKC", value).casefold()


def _has_word(haystack: str, needle: str, is_ascii: bool) -> bool:
    n = len(needle)
    h_len = len(haystack)
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            return False
        if idx == 0:
            before_ok = True
        else:
            prev = haystack[idx - 1]
            before_ok = (
                not (prev.isalnum() or prev == "_")
                if is_ascii
                else not _WORD_CHAR_RE.match(prev)
            )
        after_idx = idx + n
        if after_idx == h_len:
            after_ok = True
        else:
            nxt = haystack[after_idx]
            after_ok = (
                not (nxt.isalnum() or nxt == "_")
                if is_ascii
                else not _WORD_CHAR_RE.match(nxt)
            )
        if before_ok and after_ok:
            return True
        start = idx + 1


def _matched_terms(title_folded, title_ascii, text_folded, text_ascii, target_terms):
    return {
        term
        for term in target_terms
        if _has_word(title_folded, term, title_ascii)
        or _has_word(text_folded, term, text_ascii)
    }


def _has_phrase(title_folded, text_folded, phrase_re, first_word, last_word) -> bool:
    if phrase_re.search(title_folded) or phrase_re.search(text_folded):
        return True
    if (
        title_folded
        and text_folded
        and first_word in title_folded
        and last_word in text_folded
    ):
        return bool(phrase_re.search(f"{title_folded} {text_folded}"))
    return False


def _candidate_ref(key):
    if key[0] == "record":
        return {"entry_type": "record", "id": key[1]}
    return {"entry_type": "source", "category": key[1], "id": key[2]}


def _opportunity_candidates(db, terms):
    candidates = []
    seen = set()

    def _add_record_rows(rows):
        for rid, kind, title, text, occurred, created_by, cat, sid in rows:
            key = ("record", rid)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                {
                    "key": key,
                    "entry_type": "record",
                    "id": rid,
                    "kind": kind,
                    "title": title,
                    "text": text,
                    "occurred_at": occurred,
                    "created_by": created_by,
                    "category": cat,
                    "source_id": sid,
                }
            )

    def _add_source_rows(rows):
        for cat, sid, title, text, url, occurred, ingested_by in rows:
            key = ("source", cat, sid)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                {
                    "key": key,
                    "entry_type": "source",
                    "id": sid,
                    "kind": None,
                    "title": title,
                    "text": text,
                    "url": url,
                    "occurred_at": occurred,
                    "ingested_by": ingested_by,
                    "category": cat,
                    "source_id": sid,
                }
            )

    def add_records(where, params, order="occurred_at DESC,id", suffix=""):
        _add_record_rows(
            db.execute(
                "SELECT id,kind,title,text,occurred_at,created_by,source_category,source_id FROM records "
                + where
                + f" ORDER BY {order}{suffix}",
                params,
            )
        )

    def add_sources(where, params, order="occurred_at DESC,category,id", suffix=""):
        _add_source_rows(
            db.execute(
                "SELECT category,id,title,text,url,occurred_at,ingested_by FROM sources "
                + where
                + f" ORDER BY {order}{suffix}",
                params,
            )
        )

    def add_records_fts(fts_query, order="r.occurred_at DESC,r.id", suffix=""):
        _add_record_rows(
            db.execute(
                "SELECT r.id,r.kind,r.title,r.text,r.occurred_at,r.created_by,r.source_category,r.source_id "
                "FROM records_fts f JOIN records r ON r.rowid=f.rowid "
                f"WHERE records_fts MATCH ? ORDER BY {order}{suffix}",
                (fts_query,),
            )
        )

    def add_sources_fts(fts_query, order="s.occurred_at DESC,s.category,s.id", suffix=""):
        _add_source_rows(
            db.execute(
                "SELECT s.category,s.id,s.title,s.text,s.url,s.occurred_at,s.ingested_by "
                "FROM sources_fts f JOIN sources s ON s.rowid=f.rowid "
                f"WHERE sources_fts MATCH ? ORDER BY {order}{suffix}",
                (fts_query,),
            )
        )

    if terms:
        fts_query = _fts_match_query(terms)
        add_records_fts(fts_query, suffix=" LIMIT 2000")
        add_sources_fts(fts_query, suffix=" LIMIT 2000")
    else:
        add_records("", (), suffix=" LIMIT 100")
        add_sources("", (), suffix=" LIMIT 100")
        add_records("WHERE kind='opportunity'", (), suffix=" LIMIT 1000")
        add_records_fts(
            _PLAN_FTS_QUERY, order="r.occurred_at ASC,r.id", suffix=" LIMIT 1000"
        )
        add_sources_fts(
            _PLAN_FTS_QUERY,
            order="s.occurred_at ASC,s.category,s.id",
            suffix=" LIMIT 1000",
        )
    return candidates


def _candidate_entity_ids(db, candidates):
    for candidate in candidates:
        candidate["person_ids"] = set()
        candidate["project_ids"] = set()
    by_record = {c["id"]: c for c in candidates if c["entry_type"] == "record"}
    by_source = {
        (c["category"], c["source_id"]): c
        for c in candidates
        if c["entry_type"] == "source"
    }
    record_ids = list(by_record)
    for start in range(0, len(record_ids), _SQL_CHUNK):
        chunk = record_ids[start : start + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        for rid, typ, entity_id in db.execute(
            f"SELECT record_id,type,entity_id FROM record_entities WHERE record_id IN ({marks})",
            chunk,
        ):
            target = by_record.get(rid)
            if target is not None:
                target["person_ids" if typ == "person" else "project_ids"].add(
                    entity_id
                )
    source_keys = list(by_source)
    for start in range(0, len(source_keys), _SQL_CHUNK):
        chunk = source_keys[start : start + _SQL_CHUNK]
        marks = ",".join("(?,?)" for _ in chunk)
        params = [part for pair in chunk for part in pair]
        for cat, sid, typ, entity_id in db.execute(
            "SELECT category,source_id,type,entity_id FROM source_entities "
            f"WHERE (category,source_id) IN (VALUES {marks})",
            params,
        ):
            target = by_source.get((cat, sid))
            if target is not None:
                target["person_ids" if typ == "person" else "project_ids"].add(
                    entity_id
                )


def _roots(db, entity_ids):
    if not entity_ids:
        return {}
    merged_into = {}
    pending = set(entity_ids)
    while pending:
        batch = sorted(pending)
        pending = set()
        for start in range(0, len(batch), _SQL_CHUNK):
            chunk = batch[start : start + _SQL_CHUNK]
            marks = ",".join("?" * len(chunk))
            for eid, target in db.execute(
                f"SELECT id,merged_into FROM entities WHERE id IN ({marks})",
                chunk,
            ):
                merged_into[eid] = target
                if target is not None and target not in merged_into:
                    pending.add(target)
    result = {}
    for eid in entity_ids:
        cur = eid
        seen = set()
        while cur is not None:
            if cur in seen:
                raise ValueError("Entity merge cycle")
            seen.add(cur)
            nxt = merged_into.get(cur)
            if nxt is None:
                break
            cur = nxt
        result[eid] = cur
    return result


def _later_project_mentions(db, project_ids, occurred_at):
    if not project_ids:
        return None
    root_map = _roots(db, project_ids)
    ids = sorted({*project_ids} | set(root_map.values()))
    seen_sources = set()
    seen_records = set()
    for start in range(0, len(ids), _SQL_CHUNK):
        chunk = ids[start : start + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        for cat, sid in db.execute(
            "SELECT DISTINCT s.category,s.id FROM source_entities se "
            "JOIN sources s ON s.category=se.category AND s.id=se.source_id "
            f"WHERE se.type='project' AND se.entity_id IN ({marks}) AND s.occurred_at>?",
            (*chunk, occurred_at),
        ):
            seen_sources.add((cat, sid))
        for (rid,) in db.execute(
            "SELECT DISTINCT r.id FROM record_entities re "
            "JOIN records r ON r.id=re.record_id "
            f"WHERE re.type='project' AND re.entity_id IN ({marks}) AND r.occurred_at>?",
            (*chunk, occurred_at),
        ):
            seen_records.add(rid)
    return len(seen_sources) + len(seen_records)


def _later_project_mentions_batch(db, stale_entries):
    if not stale_entries:
        return
    all_pids = {
        pid for entry in stale_entries for pid in entry["candidate"]["project_ids"]
    }
    root_map = _roots(db, all_pids)
    entry_pids = [
        {*entry["candidate"]["project_ids"]}
        | {root_map[pid] for pid in entry["candidate"]["project_ids"]}
        for entry in stale_entries
    ]
    expanded_pids = sorted({pid for pids in entry_pids for pid in pids})
    min_occurred = min(entry["candidate"]["occurred_at"] for entry in stale_entries)

    source_mentions = {}
    record_mentions = {}
    for start in range(0, len(expanded_pids), _SQL_CHUNK):
        chunk = expanded_pids[start : start + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        for eid, cat, sid, occurred in db.execute(
            "SELECT se.entity_id,s.category,s.id,s.occurred_at "
            "FROM source_entities se "
            "JOIN sources s ON s.category=se.category AND s.id=se.source_id "
            f"WHERE se.type='project' AND se.entity_id IN ({marks}) AND s.occurred_at>?",
            (*chunk, min_occurred),
        ):
            source_mentions.setdefault(eid, []).append((cat, sid, occurred))
        for eid, rid, occurred in db.execute(
            "SELECT re.entity_id,r.id,r.occurred_at "
            "FROM record_entities re "
            "JOIN records r ON r.id=re.record_id "
            f"WHERE re.type='project' AND re.entity_id IN ({marks}) AND r.occurred_at>?",
            (*chunk, min_occurred),
        ):
            record_mentions.setdefault(eid, []).append((rid, occurred))

    for entry, pids in zip(stale_entries, entry_pids):
        occurred_at = entry["candidate"]["occurred_at"]
        seen_sources = {
            (cat, sid)
            for pid in pids
            for cat, sid, s_occ in source_mentions.get(pid, ())
            if s_occ > occurred_at
        }
        seen_records = {
            rid
            for pid in pids
            for rid, r_occ in record_mentions.get(pid, ())
            if r_occ > occurred_at
        }
        entry["evidence"]["later_project_mentions"] = len(seen_sources) + len(
            seen_records
        )


def _hydrate_source_rows(db, rows):
    if not rows:
        return []
    keys = list(dict.fromkeys((cat, sid) for cat, sid, *_ in rows))
    links = {key: {"person": [], "project": []} for key in keys}
    for start in range(0, len(keys), _SQL_CHUNK):
        chunk = keys[start : start + _SQL_CHUNK]
        marks = ",".join("(?,?)" for _ in chunk)
        flat = [part for pair in chunk for part in pair]
        for cat, sid, typ, name in db.execute(
            "SELECT se.category,se.source_id,se.type,e.name "
            "FROM source_entities se JOIN entities e ON e.id=se.entity_id "
            f"WHERE (se.category,se.source_id) IN (VALUES {marks}) "
            "AND se.type IN ('person','project') "
            "ORDER BY se.category,se.source_id,se.type,e.name",
            flat,
        ):
            links[(cat, sid)][typ].append(name)
    return [
        {
            "category": cat,
            "id": sid,
            "title": title[:300],
            "text": text[:1200],
            "url": url,
            "occurred_at": occurred,
            "ingested_by": ingested_by,
            "people": links[(cat, sid)]["person"],
            "projects": links[(cat, sid)]["project"],
        }
        for cat, sid, title, text, url, occurred, ingested_by in rows
    ]


def _source_rows(db, where="", params=(), limit=50):
    rows = db.execute(
        "SELECT category,id,title,text,url,occurred_at,ingested_by FROM sources "
        + where
        + " ORDER BY occurred_at DESC,category,id LIMIT ?",
        (*params, limit),
    ).fetchall()
    return _hydrate_source_rows(db, rows)


def _entity_names_by_id(db, entity_ids):
    unique_ids = sorted(entity_ids)
    if not unique_ids:
        return {}
    names = {}
    for start in range(0, len(unique_ids), _SQL_CHUNK):
        chunk = unique_ids[start : start + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        for eid, name in db.execute(
            f"SELECT id,name FROM entities WHERE id IN ({marks})",
            chunk,
        ):
            names[eid] = name
    return names


def _hydrate_record_rows(db, rows):
    if not rows:
        return []
    rids = list(dict.fromkeys(row[0] for row in rows))
    links = {rid: {"person": [], "project": []} for rid in rids}
    for start in range(0, len(rids), _SQL_CHUNK):
        chunk = rids[start : start + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        for rid, typ, name in db.execute(
            "SELECT re.record_id,re.type,e.name "
            "FROM record_entities re JOIN entities e ON e.id=re.entity_id "
            f"WHERE re.record_id IN ({marks}) AND re.type IN ('person','project') "
            "ORDER BY re.record_id,re.type,e.name",
            chunk,
        ):
            links[rid][typ].append(name)
    return [
        {
            "id": rid,
            "kind": kind,
            "title": title[:300],
            "text": text[:1200],
            "occurred_at": occurred,
            "recorded_by": by,
            "source": ({"category": cat, "id": sid} if cat else None),
            "people": links[rid]["person"],
            "projects": links[rid]["project"],
        }
        for rid, kind, title, text, occurred, by, cat, sid in rows
    ]


def _record_rows(db, where="", params=(), limit=50):
    rows = db.execute(
        "SELECT id,kind,title,text,occurred_at,created_by,source_category,source_id FROM records "
        + where
        + " ORDER BY occurred_at DESC,id LIMIT ?",
        (*params, limit),
    ).fetchall()
    return _hydrate_record_rows(db, rows)


def _list_entities(db, kind, limit):
    rows = db.execute(
        "SELECT id,name FROM entities WHERE type=? AND merged_into IS NULL ORDER BY name COLLATE NOCASE LIMIT ?",
        (kind, limit),
    ).fetchall()
    if not rows:
        return []
    entity_ids = [entity_id for entity_id, _ in rows]
    norm_by_id = {entity_id: _norm(name) for entity_id, name in rows}
    aliases_by_id = {entity_id: [] for entity_id in entity_ids}
    counts_by_id = {entity_id: 0 for entity_id in entity_ids}
    for start in range(0, len(entity_ids), _SQL_CHUNK):
        chunk = entity_ids[start : start + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        for entity_id, normalized, alias in db.execute(
            "SELECT entity_id,normalized,alias FROM aliases "
            f"WHERE type=? AND entity_id IN ({marks}) "
            "ORDER BY entity_id,alias COLLATE NOCASE",
            (kind, *chunk),
        ):
            if normalized != norm_by_id[entity_id]:
                aliases_by_id[entity_id].append(alias)
        for entity_id, count in db.execute(
            "SELECT entity_id,COUNT(*) "
            "FROM source_entities "
            f"WHERE type=? AND entity_id IN ({marks}) "
            "GROUP BY entity_id",
            (kind, *chunk),
        ):
            counts_by_id[entity_id] = count
    return [
        {
            "id": entity_id,
            "name": name,
            "aliases": aliases_by_id[entity_id],
            "source_count": counts_by_id[entity_id],
        }
        for entity_id, name in rows
    ]


def _ingest(db, actor, args):
    category, sid = args.get("category"), args.get("id")
    title, content = args.get("title"), args.get("text")
    if not all(isinstance(v, str) and v.strip() for v in (category, sid, title)):
        raise ValueError("category, id, and title are required strings")
    if not isinstance(content, str):
        raise ValueError("text is required as a string")
    occurred = _time(args.get("occurred_at"))
    existing = db.execute(
        "SELECT occurred_at,ingested_by FROM sources WHERE category=? AND id=?",
        (category, sid),
    ).fetchone()
    if existing and "occurred_at" not in args:
        occurred = existing[0]
    db.execute(
        """INSERT INTO sources(category,id,title,text,url,occurred_at,ingested_by,ingested_at)
      VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(category,id) DO UPDATE SET title=excluded.title,text=excluded.text,
      url=excluded.url,occurred_at=excluded.occurred_at""",
        (
            category,
            sid,
            title.strip(),
            content,
            args.get("url"),
            occurred,
            actor,
            _now(),
        ),
    )
    _attach_names(db, "source_entities", category, sid, "person", args.get("people"))
    _attach_names(db, "source_entities", category, sid, "project", args.get("projects"))
    return category, sid, existing


def ingest_batch(path, actor, items):
    """Apply a bounded local snapshot as one transaction without returning bodies."""
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA foreign_keys=ON")
        _ensure_schema(db, path)
        for item in items:
            _ingest(db, actor, item)


def _forget(db, item):
    category, sid = item.get("category"), item.get("id")
    if not isinstance(category, str) or not isinstance(sid, str):
        raise ValueError("category and id are required strings")
    derived_entities = [
        r[0]
        for r in db.execute(
            "SELECT DISTINCT re.entity_id FROM record_entities re JOIN records r ON r.id=re.record_id WHERE r.source_category=? AND r.source_id=?",
            (category, sid),
        )
    ]
    db.execute(
        "DELETE FROM records WHERE source_category=? AND source_id=?",
        (category, sid),
    )
    deleted = db.execute(
        "DELETE FROM sources WHERE category=? AND id=?", (category, sid)
    ).rowcount
    # Drop history and links derived from the deleted source, then clean up orphaned entities
    # that were created solely while ingesting it.
    for entity_id in derived_entities:
        db.execute(
            "DELETE FROM aliases WHERE entity_id=? AND NOT EXISTS (SELECT 1 FROM source_entities WHERE entity_id=?) AND NOT EXISTS (SELECT 1 FROM record_entities WHERE entity_id=?)",
            (entity_id, entity_id, entity_id),
        )
        db.execute(
            "DELETE FROM entities WHERE id=? AND NOT EXISTS (SELECT 1 FROM source_entities WHERE entity_id=entities.id) AND NOT EXISTS (SELECT 1 FROM record_entities WHERE entity_id=entities.id)",
            (entity_id,),
        )
    db.execute(
        "DELETE FROM aliases WHERE entity_id IN (SELECT id FROM entities WHERE created_from_category=? AND created_from_id=?) AND NOT EXISTS (SELECT 1 FROM source_entities WHERE entity_id=aliases.entity_id) AND NOT EXISTS (SELECT 1 FROM record_entities WHERE entity_id=aliases.entity_id)",
        (category, sid),
    )
    db.execute(
        "DELETE FROM entities WHERE created_from_category=? AND created_from_id=? AND NOT EXISTS (SELECT 1 FROM source_entities WHERE entity_id=entities.id) AND NOT EXISTS (SELECT 1 FROM record_entities WHERE entity_id=entities.id)",
        (category, sid),
    )
    return bool(deleted), category, sid


def run(path, actor, action, args):
    """Run an Atlas operation. Data is shared by all actors using the same DB path."""
    if not isinstance(args, dict):
        raise ValueError("args must be an object")
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA foreign_keys=ON")
        _ensure_schema(db, path)
        if action == "ingest":
            if "items" in args:
                items = args["items"]
                if not isinstance(items, list) or len(items) > MAX_INGEST_ITEMS:
                    raise ValueError(
                        f"items must be a list of at most {MAX_INGEST_ITEMS} objects"
                    )
                created = 0
                for item in items:
                    if not isinstance(item, dict):
                        raise ValueError("each item must be an object")
                    _, _, existing = _ingest(db, actor, item)
                    if existing is None:
                        created += 1
                return {"ingested": len(items), "created": created}
            category, sid, existing = _ingest(db, actor, args)
            return {
                "source": _source_rows(
                    db, "WHERE category=? AND id=?", (category, sid), 1
                )[0],
                "created": existing is None,
            }

        if action == "forget":
            if "items" in args:
                items = args["items"]
                if not isinstance(items, list) or len(items) > MAX_INGEST_ITEMS:
                    raise ValueError(
                        f"items must be a list of at most {MAX_INGEST_ITEMS} objects"
                    )
                for item in items:
                    if not isinstance(item, dict):
                        raise ValueError("each item must be an object")
                    if not isinstance(item.get("category"), str) or not isinstance(
                        item.get("id"), str
                    ):
                        raise ValueError("category and id are required strings")
                forgotten = 0
                for item in items:
                    deleted, _, _ = _forget(db, item)
                    if deleted:
                        forgotten += 1
                return {"requested": len(items), "forgotten": forgotten}
            deleted, category, sid = _forget(db, args)
            return {"forgotten": deleted, "category": category, "id": sid}

        if action == "sources":
            clauses = []
            params = []
            for key in ("category", "id"):
                if args.get(key) is not None:
                    clauses.append(f"{key}=?")
                    params.append(str(args[key]))
            if args.get("query"):
                query = args["query"]
                if not isinstance(query, str):
                    raise ValueError("query must be a string")
                clauses.append("(lower(title) LIKE ? OR lower(text) LIKE ?)")
                params.extend([f"%{query.casefold()}%", f"%{query.casefold()}%"])
            if args.get("since"):
                clauses.append("occurred_at>=?")
                params.append(_time(args["since"]))
            if args.get("until"):
                clauses.append("occurred_at<=?")
                params.append(_time(args["until"]))
            for kind, key in (("person", "person"), ("project", "project")):
                if args.get(key):
                    entity_id = _resolve(db, kind, args[key], create=False)
                    if entity_id is None:
                        return {"items": []}
                    clauses.append(
                        "(category,id) IN (SELECT category,source_id FROM source_entities WHERE type=? AND entity_id=?)"
                    )
                    params.extend([kind, entity_id])
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            return {"items": _source_rows(db, where, params, _limit(args.get("limit")))}
        if action in ("people", "projects"):
            return {
                "items": _list_entities(
                    db,
                    "person" if action == "people" else "project",
                    _limit(args.get("limit")),
                )
            }
        if action == "merge":
            kind = args.get("type", args.get("entity_type"))
            if kind in ("people", "person"):
                kind = "person"
            elif kind in ("projects", "project"):
                kind = "project"
            else:
                raise ValueError("type must be person or project")
            source = args.get("from", args.get("source", args.get("source_id")))
            target = args.get("into", args.get("target", args.get("target_id")))

            def entity_id(value):
                if isinstance(value, bool):
                    return None
                if isinstance(value, int):
                    row = db.execute(
                        "SELECT id FROM entities WHERE id=? AND type=?", (value, kind)
                    ).fetchone()
                    return _root(db, row[0]) if row else None
                row = db.execute(
                    "SELECT id FROM entities WHERE type=? AND (CAST(id AS TEXT)=? OR normalized=?)",
                    (kind, str(value), _norm(str(value))),
                ).fetchone()
                if row:
                    return _root(db, row[0])
                row = db.execute(
                    "SELECT entity_id FROM aliases WHERE type=? AND normalized=?",
                    (kind, _norm(str(value))),
                ).fetchone()
                return _root(db, row[0]) if row else None

            src, dst = entity_id(source), entity_id(target)
            if src is None or dst is None or src == dst:
                raise ValueError("from and into must identify two distinct entities")
            if _root(db, dst) == src:
                raise ValueError("Merge would create a cycle")
            src_name = db.execute(
                "SELECT name FROM entities WHERE id=?", (src,)
            ).fetchone()[0]
            db.execute(
                "INSERT OR IGNORE INTO aliases VALUES(?,?,?,?)",
                (kind, _norm(src_name), src_name, dst),
            )
            for normalized, alias in db.execute(
                "SELECT normalized,alias FROM aliases WHERE type=? AND entity_id=?",
                (kind, src),
            ).fetchall():
                db.execute(
                    "INSERT OR IGNORE INTO aliases VALUES(?,?,?,?)",
                    (kind, normalized, alias, dst),
                )
            db.execute(
                "INSERT OR IGNORE INTO source_entities(category,source_id,type,entity_id) SELECT category,source_id,type,? FROM source_entities WHERE type=? AND entity_id=?",
                (dst, kind, src),
            )
            db.execute(
                "DELETE FROM source_entities WHERE type=? AND entity_id=?", (kind, src)
            )
            db.execute(
                "INSERT OR IGNORE INTO record_entities(record_id,type,entity_id) SELECT record_id,type,? FROM record_entities WHERE type=? AND entity_id=?",
                (dst, kind, src),
            )
            db.execute(
                "DELETE FROM record_entities WHERE type=? AND entity_id=?", (kind, src)
            )
            db.execute(
                "UPDATE aliases SET entity_id=? WHERE type=? AND entity_id=?",
                (dst, kind, src),
            )
            db.execute("UPDATE entities SET merged_into=? WHERE id=?", (dst, src))
            target_name = db.execute(
                "SELECT name FROM entities WHERE id=?", (dst,)
            ).fetchone()[0]
            return {
                "merged": True,
                "type": kind,
                "from": {"id": src, "name": src_name},
                "into": {"id": dst, "name": target_name},
                "aliases": [
                    r[0]
                    for r in db.execute(
                        "SELECT alias FROM aliases WHERE type=? AND entity_id=? ORDER BY alias COLLATE NOCASE",
                        (kind, dst),
                    )
                ],
            }

        if action in ("facts", "record"):
            if action == "facts":
                kind = args.get("kind")
                where, params = ("WHERE kind=?", (kind,)) if kind else ("", ())
                return {
                    "items": _record_rows(db, where, params, _limit(args.get("limit")))
                }
            kind = args.get("kind", "fact")
            if kind not in ("fact", "decision", "opportunity"):
                raise ValueError("kind must be fact, decision, or opportunity")
            title = args.get("title") or args.get("predicate")
            content = args.get("text", args.get("value", ""))
            if (
                not isinstance(title, str)
                or not title.strip()
                or not isinstance(content, str)
            ):
                raise ValueError(
                    "record requires a title (or predicate) and string text (or value)"
                )
            occurred = _time(args.get("occurred_at"))
            category, sid = (
                args.get("category"),
                args.get("source_id", args.get("source")),
            )
            if isinstance(sid, dict):
                category, sid = sid.get("category"), sid.get("id")
            if (category is None) != (sid is None):
                raise ValueError("source requires both category and id")
            if (
                category
                and not db.execute(
                    "SELECT 1 FROM sources WHERE category=? AND id=?", (category, sid)
                ).fetchone()
            ):
                raise ValueError("source not found")
            explicit_id = args.get("id") or None
            if explicit_id is not None:
                explicit_id = str(explicit_id)
                existing = db.execute(
                    "SELECT kind,title,text,occurred_at,source_category,source_id "
                    "FROM records WHERE id=?",
                    (explicit_id,),
                ).fetchone()
                if existing is not None:
                    mismatch = (
                        existing[0] != kind
                        or existing[1] != title.strip()
                        or existing[2] != content
                        or existing[4] != category
                        or existing[5] != sid
                        or ("occurred_at" in args and existing[3] != occurred)
                    )
                    resolved_existing = {}
                    if not mismatch:
                        for entity_kind, key in (
                            ("person", "people"),
                            ("project", "projects"),
                        ):
                            names = args.get(key, [])
                            if not isinstance(names, list):
                                raise ValueError("people and projects must be lists")
                            resolved = []
                            for name in names:
                                entity_id = _resolve(
                                    db, entity_kind, name, create=False
                                )
                                if entity_id is None:
                                    mismatch = True
                                    break
                                if entity_id not in resolved:
                                    resolved.append(entity_id)
                            resolved_existing[key] = set(resolved)
                            if mismatch:
                                break
                    if not mismatch:
                        stored = {"people": set(), "projects": set()}
                        for typ, stored_id in db.execute(
                            "SELECT type,entity_id FROM record_entities WHERE record_id=?",
                            (explicit_id,),
                        ):
                            stored["people" if typ == "person" else "projects"].add(
                                _root(db, stored_id)
                            )
                        mismatch = stored["people"] != resolved_existing.get(
                            "people", set()
                        ) or stored["projects"] != resolved_existing.get(
                            "projects", set()
                        )
                    if mismatch:
                        raise ValueError("id already exists with different content")
                    return {
                        "item": _record_rows(db, "WHERE id=?", (explicit_id,), 1)[0],
                        "created": False,
                    }
            entity_ids = {}
            for entity_kind, key in (("person", "people"), ("project", "projects")):
                names = args.get(key, [])
                if not isinstance(names, list):
                    raise ValueError("people and projects must be lists")
                resolved = []
                for name in names:
                    entity_id = _resolve(db, entity_kind, name)
                    if entity_id not in resolved:
                        resolved.append(entity_id)
                entity_ids[key] = sorted(resolved)
            payload = {
                "kind": kind,
                "title": title.strip(),
                "text": content,
                "source": [category, sid],
                "people": entity_ids["people"],
                "projects": entity_ids["projects"],
            }
            if "occurred_at" in args:
                payload["occurred_at"] = occurred
            rid = (
                explicit_id
                or hashlib.sha256(
                    json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest()[:24]
            )
            inserted = db.execute(
                "INSERT OR IGNORE INTO records VALUES(?,?,?,?,?,?,?,?)",
                (rid, kind, title.strip(), content, occurred, actor, category, sid),
            ).rowcount
            if explicit_id is not None and not inserted:
                raise ValueError("id already exists with different content")
            for entity_kind, key in (("person", "people"), ("project", "projects")):
                for entity_id in entity_ids[key]:
                    db.execute(
                        "INSERT OR IGNORE INTO record_entities VALUES(?,?,?)",
                        (rid, entity_kind, entity_id),
                    )
            return {
                "item": _record_rows(db, "WHERE id=?", (rid,), 1)[0],
                "created": bool(inserted),
            }

        if action == "timeline":
            person = args.get("person")
            project = args.get("project")
            if person or project:
                kind, label = ("person", person) if person else ("project", project)
                entity_id = _resolve(db, kind, label, create=False)
                if entity_id is None:
                    return {"items": []}
                # Merge moves links to the root, so bound both reads in SQL.
                limit = _limit(args.get("limit"))
                recs = _record_rows(
                    db,
                    "WHERE id IN (SELECT record_id FROM record_entities WHERE type=? AND entity_id=?)",
                    (kind, entity_id),
                    limit,
                )
                sources = _source_rows(
                    db,
                    "WHERE (category,id) IN (SELECT category,source_id FROM source_entities WHERE type=? AND entity_id=?)",
                    (kind, entity_id),
                    limit,
                )
            else:
                recs = _record_rows(db, limit=_limit(args.get("limit")))
                sources = _source_rows(db, limit=_limit(args.get("limit")))
            items = [dict(item, entry_type="record") for item in recs] + [
                dict(item, entry_type="source") for item in sources
            ]
            if args.get("since"):
                since = _time(args["since"])
                items = [item for item in items if item["occurred_at"] >= since]
            items.sort(
                key=lambda item: (
                    item["occurred_at"],
                    item["entry_type"],
                    item.get("id", ""),
                )
            )
            return {"items": items[-_limit(args.get("limit")) :]}

        if action == "opportunities":
            query = args.get("query", "")
            if not isinstance(query, str):
                raise ValueError("query must be a string")
            query_norm = _norm(query)
            query_words = query_norm.split()
            terms = set(query_words)
            limit = _limit(args.get("limit"), default=20)
            if len(terms) > 16:
                raise ValueError("Use at most 16 terms")
            candidates = _opportunity_candidates(db, terms)
            if not candidates:
                return {"items": []}
            rec_max = db.execute("SELECT MAX(occurred_at) FROM records").fetchone()[0]
            src_max = db.execute("SELECT MAX(occurred_at) FROM sources").fetchone()[0]
            reference_raw = max(
                (v for v in (rec_max, src_max) if v is not None), default=None
            )
            reference = _stored_time(reference_raw) or datetime.now(timezone.utc)
            focus_terms = terms or _OPPORTUNITY_NEED_TERMS
            extra_plan_terms = _OPPORTUNITY_PLAN_TERMS - focus_terms
            phrase_re = (
                re.compile(
                    r"\W+".join(re.escape(w) for w in query_words), re.UNICODE
                )
                if len(terms) > 1
                else None
            )
            first_qword = query_words[0] if phrase_re is not None else ""
            last_qword = query_words[-1] if phrase_re is not None else ""
            term_counts = {}
            term_examples = {}
            prepared = []
            for candidate in candidates:
                title_folded = _fold_text(candidate["title"])
                text_folded = _fold_text(candidate["text"])
                title_ascii = title_folded.isascii()
                text_ascii = text_folded.isascii()
                focus_hits = _matched_terms(
                    title_folded, title_ascii, text_folded, text_ascii, focus_terms
                )
                if terms and not focus_hits:
                    continue
                for term in focus_hits:
                    term_counts[term] = term_counts.get(term, 0) + 1
                    examples = term_examples.setdefault(term, [])
                    if len(examples) < 3:
                        examples.append(candidate["key"])
                occurred_dt = _stored_time(candidate["occurred_at"])
                age_days = (reference - occurred_dt).days if occurred_dt else 0
                if age_days >= _STALE_PLAN_DAYS:
                    plan_hits = focus_hits & _OPPORTUNITY_PLAN_TERMS
                    if extra_plan_terms:
                        plan_hits = plan_hits | _matched_terms(
                            title_folded,
                            title_ascii,
                            text_folded,
                            text_ascii,
                            extra_plan_terms,
                        )
                    plan_terms = sorted(plan_hits)
                else:
                    plan_terms = []
                has_phrase = (
                    _has_phrase(
                        title_folded,
                        text_folded,
                        phrase_re,
                        first_qword,
                        last_qword,
                    )
                    if phrase_re is not None
                    else False
                )
                prepared.append(
                    (
                        candidate,
                        sorted(focus_hits) if terms else [],
                        sorted(focus_hits) if not terms else [],
                        plan_terms,
                        age_days,
                        has_phrase,
                    )
                )
            if not prepared:
                return {"items": []}
            _candidate_entity_ids(db, [item[0] for item in prepared])
            scored = []
            for (
                candidate,
                matched,
                need_terms,
                plan_terms,
                age_days,
                has_phrase,
            ) in prepared:
                score = float(len(matched))
                if has_phrase:
                    score += 1.0
                signals = []
                if candidate.get("kind") == "opportunity":
                    score += 2.0
                    signals.append("explicit_opportunity")
                if plan_terms and age_days >= _STALE_PLAN_DAYS:
                    signals.append("stale_plan")
                    score += 1.0

                repeated_sources = matched if terms else need_terms
                repeated_terms = [
                    term for term in repeated_sources if term_counts.get(term, 0) >= 3
                ]
                if repeated_terms:
                    signals.append("repeated_need")
                    score += 0.75
                if candidate["project_ids"]:
                    score += 0.25
                if candidate["person_ids"]:
                    score += 0.1
                evidence = {"matched_terms": matched, "signals": signals}
                if repeated_terms:
                    evidence["repeated_terms"] = {
                        term: {
                            "count": term_counts[term],
                            "examples": [
                                _candidate_ref(key)
                                for key in term_examples.get(term, [])
                            ],
                        }
                        for term in repeated_terms
                    }
                if "stale_plan" in signals:
                    evidence["plan_age_days"] = age_days
                    evidence["plan_terms"] = plan_terms
                    evidence["as_of"] = reference.isoformat()
                scored.append(
                    {"candidate": candidate, "score": score, "evidence": evidence}
                )
            scored.sort(
                key=lambda entry: (
                    entry["score"],
                    entry["candidate"]["occurred_at"],
                ),
                reverse=True,
            )
            winners = scored[:limit]
            stale_entries = [
                entry
                for entry in winners
                if "stale_plan" in entry["evidence"]["signals"]
                and entry["candidate"]["project_ids"]
            ]
            _later_project_mentions_batch(db, stale_entries)
            winner_entity_ids = {
                eid
                for entry in winners
                for eid in (
                    entry["candidate"]["person_ids"]
                    | entry["candidate"]["project_ids"]
                )
            }
            entity_names = _entity_names_by_id(db, winner_entity_ids)
            items = []
            for entry in winners:
                candidate = entry["candidate"]
                people = sorted(
                    entity_names[eid]
                    for eid in candidate["person_ids"]
                    if eid in entity_names
                )
                projects = sorted(
                    entity_names[eid]
                    for eid in candidate["project_ids"]
                    if eid in entity_names
                )
                if candidate["entry_type"] == "record":
                    item = {
                        "id": candidate["id"],
                        "kind": candidate["kind"],
                        "title": candidate["title"][:300],
                        "text": candidate["text"][:1200],
                        "occurred_at": candidate["occurred_at"],
                        "recorded_by": candidate["created_by"],
                        "source": (
                            {
                                "category": candidate["category"],
                                "id": candidate["source_id"],
                            }
                            if candidate["category"]
                            else None
                        ),
                        "people": people,
                        "projects": projects,
                    }
                else:
                    item = {
                        "category": candidate["category"],
                        "id": candidate["source_id"],
                        "title": candidate["title"][:300],
                        "text": candidate["text"][:1200],
                        "url": candidate["url"],
                        "occurred_at": candidate["occurred_at"],
                        "ingested_by": candidate["ingested_by"],
                        "people": people,
                        "projects": projects,
                    }
                items.append(
                    {
                        **item,
                        "score": entry["score"],
                        "entry_type": candidate["entry_type"],
                        "evidence": entry["evidence"],
                    }
                )
            return {"items": items}
        raise ValueError(f"Unknown Atlas action: {action}")

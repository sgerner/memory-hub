"""Temporal fact supersession and as-of history over the Atlas records store.

Chronicle keeps one linear, valid-time chain per fact slot in the same SQLite
database as Atlas. Each assertion is also an Atlas record created through the
Atlas ``record`` action, so sources, entities, and records stay shared. A
later assertion for the same slot supersedes the previous version: the
previous interval closes at the new ``valid_from`` and the new row traces it
through ``supersedes``. Evidence is required for every assertion, either an
existing Atlas source reference or inline evidence text.
"""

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

import atlas

__all__ = ["run"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value, field="occurred_at"):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{field} must be an ISO date or epoch timestamp")
    if isinstance(value, str) and not value.strip():
        raise ValueError(f"{field} must be an ISO date or epoch timestamp")
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", value.strip())
    ):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"{field} must be an ISO date or epoch timestamp") from exc
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO date or epoch timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _dt(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _norm(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.findall(r"[\w]+", value, flags=re.UNICODE))


def _limit(value, default=50, maximum=100):
    if value is None:
        return default
    try:
        return max(1, min(maximum, int(value)))
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer")


def _present(args, *names):
    for name in names:
        if name in args and args[name] is not None:
            return True, args[name]
    return False, None


def _id_string(value, field):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{field} must be a non-empty string")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{field} must be a non-empty string")
    return text


_SQL_CHUNK = 900
_UNSET = object()

_REQUIRED_SCHEMA_OBJECTS = frozenset({
    ("table", "sources"),
    ("table", "entities"),
    ("table", "aliases"),
    ("table", "source_entities"),
    ("table", "records"),
    ("table", "record_entities"),
    ("table", "chronicle_assertions"),
    ("table", "chronicle_dirty_slots"),
    ("index", "predecessor"),
    ("index", "chronicle_slot"),
    ("index", "chronicle_lookup"),
    ("index", "chronicle_key"),
    ("index", "chronicle_history_order"),
    ("index", "chronicle_asof_order"),
    ("index", "chronicle_predicate_asof_order"),
    ("index", "chronicle_recorded_at"),
    ("trigger", "chronicle_records_before_delete"),
    ("trigger", "chronicle_assertions_after_delete"),
})


def _full_orphan_repair(db):
    orphans = [
        r[0]
        for r in db.execute(
            "SELECT DISTINCT fact_id FROM chronicle_assertions a "
            "WHERE NOT EXISTS (SELECT 1 FROM records r WHERE r.id=a.assertion_id) "
            "OR (a.supersedes IS NOT NULL AND NOT EXISTS (SELECT 1 FROM chronicle_assertions b WHERE b.assertion_id=a.supersedes)) "
            "OR (a.valid_to IS NOT a.explicit_valid_to AND NOT EXISTS (SELECT 1 FROM chronicle_assertions c WHERE c.supersedes=a.assertion_id))"
        )
    ]
    if not orphans:
        return
    db.execute(
        "DELETE FROM chronicle_assertions WHERE NOT EXISTS "
        "(SELECT 1 FROM records r WHERE r.id=chronicle_assertions.assertion_id)"
    )
    chains = _rows_for_slots(db, orphans)
    for fact_id in orphans:
        _recompute(db, chains.get(fact_id, []))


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


def _schema(db, path=None):
    key = _file_key(path)
    if key is not None:
        with _INIT_LOCK:
            if key in _INITIALIZED:
                return
    with _INIT_LOCK:
        key = _file_key(path)
        if key is not None and key in _INITIALIZED:
            return
        atlas._schema(db, path)
        existing = {
            (row[0], row[1])
            for row in db.execute(
                "SELECT type, name FROM sqlite_master "
                "WHERE type IN ('table', 'index', 'trigger')"
            )
        }
        if not _REQUIRED_SCHEMA_OBJECTS.issubset(existing):
            needs_initial_orphan_scan = (
                ("table", "chronicle_assertions") in existing
                and ("table", "chronicle_dirty_slots") not in existing
            )
            db.executescript(
                """
      CREATE TABLE IF NOT EXISTS chronicle_assertions(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        assertion_id TEXT NOT NULL UNIQUE REFERENCES records(id) ON DELETE CASCADE,
        fact_id TEXT NOT NULL, fact_key TEXT NOT NULL,
        subject TEXT, subject_norm TEXT NOT NULL DEFAULT '',
        subject_type TEXT,
        predicate TEXT NOT NULL, predicate_norm TEXT NOT NULL,
        kind TEXT NOT NULL, value_json TEXT NOT NULL, text TEXT NOT NULL,
        valid_from TEXT NOT NULL, valid_to TEXT, explicit_valid_to TEXT,
        recorded_at TEXT NOT NULL, recorded_by TEXT NOT NULL,
        supersedes TEXT, conflict INTEGER NOT NULL DEFAULT 0,
        evidence_json TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS predecessor ON chronicle_assertions(supersedes);
      CREATE INDEX IF NOT EXISTS chronicle_slot
        ON chronicle_assertions(fact_id,valid_from,recorded_at,seq);
      CREATE INDEX IF NOT EXISTS chronicle_lookup
        ON chronicle_assertions(subject_norm,predicate_norm);
      CREATE INDEX IF NOT EXISTS chronicle_key
        ON chronicle_assertions(fact_key);
      CREATE INDEX IF NOT EXISTS chronicle_history_order
        ON chronicle_assertions(valid_from,recorded_at,seq);
      CREATE INDEX IF NOT EXISTS chronicle_asof_order
        ON chronicle_assertions(subject_norm,predicate_norm,valid_from,assertion_id);
      CREATE INDEX IF NOT EXISTS chronicle_predicate_asof_order
        ON chronicle_assertions(predicate_norm,subject_norm,valid_from,assertion_id);
      CREATE INDEX IF NOT EXISTS chronicle_recorded_at
        ON chronicle_assertions(recorded_at,fact_id,valid_from,seq);
      CREATE TABLE IF NOT EXISTS chronicle_dirty_slots(
        fact_id TEXT PRIMARY KEY);
      CREATE TRIGGER IF NOT EXISTS chronicle_records_before_delete
        BEFORE DELETE ON records
      BEGIN
        INSERT OR IGNORE INTO chronicle_dirty_slots(fact_id)
        SELECT fact_id FROM chronicle_assertions WHERE assertion_id = OLD.id;
      END;
      CREATE TRIGGER IF NOT EXISTS chronicle_assertions_after_delete
        AFTER DELETE ON chronicle_assertions
      BEGIN
        INSERT OR IGNORE INTO chronicle_dirty_slots(fact_id)
        VALUES (OLD.fact_id);
      END;
    """
            )
            if needs_initial_orphan_scan:
                _full_orphan_repair(db)
                db.execute("DELETE FROM chronicle_dirty_slots")
        key = _file_key(path)
        if key is not None:
            _INITIALIZED.add(key)


def _connect(path):
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _rows(db, fact_id):
    rows = [dict(r) for r in db.execute(
        "SELECT * FROM chronicle_assertions WHERE fact_id=?", (fact_id,)
    )]
    rows.sort(key=lambda r: (_dt(r["valid_from"]), _dt(r["recorded_at"]), r["seq"]))
    return rows


def _rows_for_slots(db, slots):
    unique_slots = list(dict.fromkeys(slots))
    chains = {fact_id: [] for fact_id in unique_slots}
    if not unique_slots:
        return chains
    for i in range(0, len(unique_slots), _SQL_CHUNK):
        chunk = unique_slots[i : i + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        for r in db.execute(
            f"SELECT * FROM chronicle_assertions WHERE fact_id IN ({marks})",
            chunk,
        ):
            row = dict(r)
            chains[row["fact_id"]].append(row)
    for chain in chains.values():
        chain.sort(key=lambda r: (_dt(r["valid_from"]), _dt(r["recorded_at"]), r["seq"]))
    return chains


def _intervals(rows):
    for i, row in enumerate(rows):
        computed_to = row["explicit_valid_to"]
        if i + 1 < len(rows):
            nxt_from = rows[i + 1]["valid_from"]
            if computed_to is None or _dt(nxt_from) < _dt(computed_to):
                computed_to = nxt_from
        supersedes = rows[i - 1]["assertion_id"] if i else None
        yield row, computed_to, supersedes


def _recompute(db, rows):
    for row, computed_to, supersedes in _intervals(rows):
        if row["valid_to"] != computed_to or row["supersedes"] != supersedes:
            db.execute(
                "UPDATE chronicle_assertions SET valid_to=?, supersedes=? WHERE assertion_id=?",
                (computed_to, supersedes, row["assertion_id"]),
            )
            row["valid_to"] = computed_to
            row["supersedes"] = supersedes


def _conflicts(head, value_json, valid_from):
    return bool(
        head is not None
        and head["value_json"] != value_json
        and _dt(valid_from) >= _dt(head["valid_from"])
        and (head["explicit_valid_to"] is None or _dt(valid_from) < _dt(head["explicit_valid_to"]))
    )


def _known_chain(chain, known):
    """Project a transaction-time snapshot on detached rows, never in storage."""
    if known is None:
        return chain
    visible = [row for row in chain if _dt(row["recorded_at"]) <= known]
    if len(visible) == len(chain):
        return visible
    for row, valid_to, previous in _intervals(visible):
        row["valid_to"] = valid_to
        row["supersedes"] = previous
    # recorded_at may be supplied out of insertion order. A conflict with
    # an invisible assertion must not reveal that assertion either.
    head = None
    for row in sorted(visible, key=lambda row: row["seq"]):
        row["conflict"] = _conflicts(head, row["value_json"], row["valid_from"])
        if head is None or (row["valid_from"], row["recorded_at"]) >= (head["valid_from"], head["recorded_at"]):
            head = row
    return visible


def _repair(db):
    dirty = [r[0] for r in db.execute("SELECT fact_id FROM chronicle_dirty_slots")]
    if not dirty:
        return
    for i in range(0, len(dirty), _SQL_CHUNK):
        chunk = dirty[i : i + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        db.execute(
            f"DELETE FROM chronicle_assertions WHERE fact_id IN ({marks}) "
            "AND NOT EXISTS (SELECT 1 FROM records r WHERE r.id=chronicle_assertions.assertion_id)",
            chunk,
        )
    chains = _rows_for_slots(db, dirty)
    for fact_id in dirty:
        _recompute(db, chains.get(fact_id, []))
    for i in range(0, len(dirty), _SQL_CHUNK):
        chunk = dirty[i : i + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        db.execute(
            f"DELETE FROM chronicle_dirty_slots WHERE fact_id IN ({marks})",
            chunk,
        )


def _entity_names(db, ids):
    unique_ids = list(dict.fromkeys(ids))
    result = {i: {"people": [], "projects": []} for i in unique_ids}
    if not unique_ids:
        return result
    for i in range(0, len(unique_ids), _SQL_CHUNK):
        chunk = unique_ids[i : i + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        for rid, typ, name in db.execute(
            "SELECT re.record_id,re.type,e.name FROM record_entities re "
            "JOIN entities e ON e.id=re.entity_id "
            f"WHERE re.record_id IN ({marks}) ORDER BY re.type,e.name",
            chunk,
        ):
            key = "people" if typ == "person" else "projects" if typ == "project" else None
            if key and name not in result[rid][key]:
                result[rid][key].append(name)
    return result


def _version(row, chain, names_map, superseded_by=_UNSET):
    if superseded_by is _UNSET:
        index = {r["assertion_id"]: i for i, r in enumerate(chain)}
        i = index[row["assertion_id"]]
        superseded_by = chain[i + 1]["assertion_id"] if i + 1 < len(chain) else None
    evidence = json.loads(row["evidence_json"])
    names = names_map.get(row["assertion_id"], {"people": [], "projects": []})
    return {
        "id": row["assertion_id"],
        "assertion_id": row["assertion_id"],
        "fact_id": row["fact_id"],
        "fact_key": row["fact_key"],
        "subject": row["subject"],
        "subject_type": row["subject_type"],
        "predicate": row["predicate"],
        "title": row["predicate"],
        "kind": row["kind"],
        "value": json.loads(row["value_json"]),
        "text": row["text"],
        "valid_from": row["valid_from"],
        "valid_to": row["valid_to"],
        "occurred_at": row["valid_from"],
        "explicit_valid_to": row["explicit_valid_to"],
        "recorded_at": row["recorded_at"],
        "recorded_by": row["recorded_by"],
        "created_by": row["recorded_by"],
        "supersedes": row["supersedes"],
        "previous_id": row["supersedes"],
        "superseded_by": superseded_by,
        "current": superseded_by is None,
        "is_current": superseded_by is None,
        "conflict": bool(row["conflict"]),
        "evidence": evidence,
        "source": evidence.get("source"),
        "people": names["people"],
        "projects": names["projects"],
    }


def _versions(db, rows, chain):
    names_map = _entity_names(db, [r["assertion_id"] for r in rows])
    superseded_by_map = {
        chain[i]["assertion_id"]: (
            chain[i + 1]["assertion_id"] if i + 1 < len(chain) else None
        )
        for i in range(len(chain))
    }
    return [
        _version(
            r,
            chain,
            names_map,
            superseded_by=superseded_by_map[r["assertion_id"]],
        )
        for r in rows
    ]


def _canonical_value(raw):
    if isinstance(raw, str):
        value = raw.strip()
        if not value:
            raise ValueError("value is required as a non-empty string")
        return value, json.dumps(value, ensure_ascii=False), value
    if isinstance(raw, bool) or isinstance(raw, (int, float, dict, list)):
        if isinstance(raw, (dict, list)) and not raw:
            raise ValueError("value is required")
        value_json = json.dumps(raw, sort_keys=True, ensure_ascii=False)
        return raw, value_json, value_json
    raise ValueError("value must be a string, number, boolean, object, or list")


def _subject_from(args):
    present, raw = _present(args, "subject")
    if present:
        if isinstance(raw, dict):
            name = raw.get("name") or raw.get("label") or raw.get("value")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("subject name must be a non-empty string")
            typ = raw.get("type") or raw.get("kind")
            typ = {"person": "person", "people": "person",
                   "project": "project", "projects": "project"}.get(typ, typ)
            return name.strip(), typ if isinstance(typ, str) else None, True
        if isinstance(raw, str) and raw.strip():
            return raw.strip(), None, True
        raise ValueError("subject must be a non-empty string")
    for key, typ in (("person", "person"), ("project", "project")):
        present, raw = _present(args, key)
        if present:
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError(f"{key} must be a non-empty string")
            return raw.strip(), typ, True
    for key, typ in (("people", "person"), ("projects", "project")):
        raw = args.get(key)
        if isinstance(raw, list) and raw and isinstance(raw[0], str) and raw[0].strip():
            return raw[0].strip(), typ, True
    return None, None, False


def _lists(args, subject, subject_type):
    people = args.get("people", [])
    projects = args.get("projects", [])
    if not isinstance(people, list):
        raise ValueError("people must be a list of strings")
    if not isinstance(projects, list):
        raise ValueError("projects must be a list of strings")
    for names, kind in ((people, "person"), (projects, "project")):
        for name in names:
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"{kind} names must be non-empty strings")
    people = list(dict.fromkeys(p.strip() for p in people))
    projects = list(dict.fromkeys(p.strip() for p in projects))
    for key, target in (("person", people), ("project", projects)):
        value = args.get(key)
        if isinstance(value, str) and value.strip() and _norm(value) not in {
            _norm(x) for x in target
        }:
            target.append(value.strip())
    if subject and subject_type == "person" and _norm(subject) not in {
        _norm(x) for x in people
    }:
        people.append(subject)
    if subject and subject_type == "project" and _norm(subject) not in {
        _norm(x) for x in projects
    }:
        projects.append(subject)
    return people, projects


def _predicate_from(args):
    present, raw = _present(args, "predicate", "title")
    if not present:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("predicate must be a non-empty string")
    return raw.strip()


def _ids_and_evidence(args):
    """Split assertion-id arguments from evidence references.

    ``id`` names the new assertion, except that ``category`` plus ``id`` with
    no other source fields names an existing Atlas source as evidence,
    mirroring Atlas ``ingest`` arguments.
    """
    _, assertion_id = _present(args, "assertion_id", "assertionId")
    _, source_id = _present(args, "source_id", "sourceId")
    _, id_value = _present(args, "id")
    has_container = any(args.get(k) is not None for k in ("source", "evidence"))
    category = args.get("category")
    if assertion_id is None and id_value is not None:
        if source_id is not None or has_container or category is None:
            assertion_id = id_value
    if assertion_id is not None:
        assertion_id = _id_string(assertion_id, "id")
    evidence_sid = source_id
    if (
        evidence_sid is None
        and category is not None
        and id_value is not None
        and str(id_value) != str(assertion_id)
    ):
        evidence_sid = id_value

    refs, texts, inline = [], [], []

    def add_ref(cat, sid):
        pair = (_id_string(cat, "category"), _id_string(sid, "id"))
        if pair not in refs:
            refs.append(pair)

    def visit(item):
        if isinstance(item, dict):
            cat = item.get("category")
            sid = item.get("id", item.get("source_id"))
            if cat is not None or sid is not None:
                add_ref(cat, sid)
                body = item.get("text", item.get("content"))
                if isinstance(item.get("title"), str) and isinstance(body, str):
                    inline.append(item)
                return
            body = item.get("text", item.get("content", item.get("evidence")))
            if isinstance(body, str) and body.strip():
                texts.append(body.strip())
            return
        if isinstance(item, str):
            text = item.strip()
            if not text:
                return
            if ":" in text and " " not in text:
                cat, sid = text.split(":", 1)
                if cat and sid:
                    add_ref(cat, sid)
                    return
            texts.append(text)
            return
        if isinstance(item, (list, tuple)):
            for entry in item:
                visit(entry)
            return
        raise ValueError("evidence must be a source reference or text")

    if args.get("source") is not None:
        visit(args["source"])
    if args.get("evidence") is not None:
        visit(args["evidence"])
    if category is not None or evidence_sid is not None:
        if not refs:
            if category is None or evidence_sid is None:
                raise ValueError("source requires both category and id")
            add_ref(category, evidence_sid)
    for key in ("evidence_text", "evidence_str"):
        value = args.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError("evidence text must be a string")
        if value.strip():
            texts.append(value.strip())
    return assertion_id, refs, texts, inline


def _slot_ids(db, where, params, known_iso=None):
    if known_iso is not None:
        where = f"({where}) AND recorded_at<=?"
        params = (*params, known_iso)
    return [
        r[0]
        for r in db.execute(
            f"SELECT fact_id FROM chronicle_assertions WHERE {where} "
            "GROUP BY fact_id ORDER BY MIN(seq)",
            params,
        )
    ]


def _resolve_query(db, args, known_iso=None):
    """Return (fact_ids or None for all slots, single assertion id or None)."""
    present, fact_ref = _present(args, "fact_id", "fact_key", "key", "chain_id")
    if present:
        fact_ref = _id_string(fact_ref, "fact_id")
        return _slot_ids(db, "fact_id=? OR fact_key=?", (fact_ref, fact_ref), known_iso), None
    _, assertion_ref = _present(args, "assertion_id", "assertionId", "id")
    subject, _, subject_supplied = _subject_from(args)
    predicate = _predicate_from(args)
    if assertion_ref is not None:
        assertion_ref = _id_string(assertion_ref, "id")
        row = db.execute(
            "SELECT fact_id FROM chronicle_assertions WHERE assertion_id=? "
            "AND (? IS NULL OR recorded_at<=?)",
            (assertion_ref, known_iso, known_iso),
        ).fetchone()
        if row:
            return [row[0]], assertion_ref
        slots = _slot_ids(db, "fact_id=? OR fact_key=?", (assertion_ref, assertion_ref), known_iso)
        if slots:
            return slots, None
        if not subject_supplied and predicate is None:
            return [], None
    if not subject_supplied and predicate is None:
        return None, None
    clauses, params = [], []
    if subject_supplied:
        clauses.append("subject_norm=?")
        params.append(_norm(subject))
    if predicate is not None:
        clauses.append("predicate_norm=?")
        params.append(_norm(predicate))
    return _slot_ids(db, " AND ".join(clauses), params, known_iso), None


def _resolve_asof_query(db, args, known_iso=None):
    """Return (slots_or_None, single_id_or_None, subject_norm_or_None, predicate_norm_or_None).

    Explicit fact_id/fact_key/assertion_id lookups return concrete slot IDs for
    exact single-slot hydration. Unfiltered and subject/predicate-filtered
    queries return slots=None along with normalized filter bounds so _asof can
    execute temporal filtering, ordering, and LIMIT in SQL.
    """
    present, fact_ref = _present(args, "fact_id", "fact_key", "key", "chain_id")
    if present:
        fact_ref = _id_string(fact_ref, "fact_id")
        return (
            _slot_ids(db, "fact_id=? OR fact_key=?", (fact_ref, fact_ref), known_iso),
            None,
            None,
            None,
        )
    _, assertion_ref = _present(args, "assertion_id", "assertionId", "id")
    subject, _, subject_supplied = _subject_from(args)
    predicate = _predicate_from(args)
    if assertion_ref is not None:
        assertion_ref = _id_string(assertion_ref, "id")
        row = db.execute(
            "SELECT fact_id FROM chronicle_assertions WHERE assertion_id=? "
            "AND (? IS NULL OR recorded_at<=?)",
            (assertion_ref, known_iso, known_iso),
        ).fetchone()
        if row:
            return [row[0]], assertion_ref, None, None
        slots = _slot_ids(db, "fact_id=? OR fact_key=?", (assertion_ref, assertion_ref), known_iso)
        if slots:
            return slots, None, None, None
        if not subject_supplied and predicate is None:
            return [], None, None, None
    subject_norm = _norm(subject) if subject_supplied else None
    predicate_norm = _norm(predicate) if predicate is not None else None
    return None, None, subject_norm, predicate_norm


def _valid_at(row, query):
    if query is None:
        return True
    if _dt(row["valid_from"]) > query:
        return False
    return row["valid_to"] is None or query < _dt(row["valid_to"])


def _assert_response(db, row, chain, created, conflict, previous_row):
    item = _versions(db, [row], chain)[0]
    previous = _versions(db, [previous_row], chain)[0] if previous_row else None
    return {
        "item": item,
        "assertion": item,
        "fact": item,
        "id": item["id"],
        "assertion_id": item["id"],
        "fact_id": item["fact_id"],
        "fact_key": item["fact_key"],
        "created": created,
        "conflict": conflict,
        "conflicting": conflict,
        "changed": conflict,
        "supersedes": item["supersedes"],
        "previous_id": item["supersedes"],
        "previous": previous,
        "replaced": previous,
        "value": item["value"],
        "text": item["text"],
        "predicate": item["predicate"],
        "title": item["title"],
        "subject": item["subject"],
        "valid_from": item["valid_from"],
        "valid_to": item["valid_to"],
        "recorded_at": item["recorded_at"],
        "source": item["source"],
        "evidence": item["evidence"],
    }


def _resolve_assert_slot(db, explicit_fact, explicit_supersedes,
                         subject, subject_supplied, subject_type, predicate):
    """Find or create the fact slot for an assertion and inherit identity."""
    def inherited(chain):
        first = min(chain, key=lambda r: r["seq"]) if chain else None
        return {
            "predicate": predicate or (first["predicate"] if first else None),
            "subject": subject or (first["subject"] if first else None),
            "subject_type": subject_type or (first["subject_type"] if first else None),
        }

    def finish(fact_id, chain):
        ident = inherited(chain)
        if ident["predicate"] is None:
            raise ValueError("predicate is required (or title)")
        return fact_id, chain, ident

    if explicit_supersedes is not None:
        row = db.execute(
            "SELECT fact_id FROM chronicle_assertions WHERE assertion_id=?",
            (explicit_supersedes,),
        ).fetchone()
        if row:
            return finish(row[0], _rows(db, row[0]))
        slots = _slot_ids(
            db, "fact_id=? OR fact_key=?", (explicit_supersedes, explicit_supersedes)
        )
        if slots:
            return finish(slots[0], _rows(db, slots[0]))
        raise ValueError("previous assertion not found")
    if explicit_fact is not None:
        slots = _slot_ids(db, "fact_id=? OR fact_key=?", (explicit_fact, explicit_fact))
        if slots:
            return finish(slots[0], _rows(db, slots[0]))
        return finish(explicit_fact, [])
    if predicate is None:
        raise ValueError("predicate is required (or title)")
    subject_norm = _norm(subject) if subject_supplied and subject else ""
    predicate_norm = _norm(predicate)
    slots = _slot_ids(
        db, "subject_norm=? AND predicate_norm=?", (subject_norm, predicate_norm)
    )
    if slots:
        return finish(slots[0], _rows(db, slots[0]))
    if not subject_supplied:
        pred_slots = _slot_ids(db, "predicate_norm=?", (predicate_norm,))
        if len(pred_slots) == 1:
            return finish(pred_slots[0], _rows(db, pred_slots[0]))
    fact_key = f"{subject_norm}|{predicate_norm}" if subject_norm else predicate_norm
    fact_id = "fact-" + hashlib.sha256(fact_key.encode()).hexdigest()[:24]
    return finish(fact_id, [])


def _assert(path, actor, args):
    assertion_id, refs, texts, inline = _ids_and_evidence(args)
    if not refs and not texts:
        raise ValueError(
            "evidence is required: supply a source reference or evidence text"
        )
    predicate = _predicate_from(args)
    subject, subject_type, subject_supplied = _subject_from(args)
    _lists(args, subject, subject_type)
    kind_present, kind_raw = _present(args, "kind")
    kind = _id_string(kind_raw, "kind") if kind_present else "fact"
    atlas_kind = kind if kind in ("fact", "decision", "opportunity") else "fact"
    value_present, raw_value = _present(args, "value", "text", "object")
    if not value_present:
        raise ValueError("value is required (or text)")
    _, value_json, text_value = _canonical_value(raw_value)
    vf_present, vf_raw = _present(
        args, "valid_from", "effective_at", "occurred_at", "valid_at", "at",
        "since", "timestamp",
    )
    valid_from = _parse_time(vf_raw, "valid_from") if vf_present else _now()
    vt_present, vt_raw = _present(
        args, "valid_to", "valid_until", "ends_at", "until", "expires_at"
    )
    explicit_valid_to = _parse_time(vt_raw, "valid_to") if vt_present else None
    _, recorded_raw = _present(args, "recorded_at", "transaction_at")
    recorded_at = _parse_time(recorded_raw, "recorded_at") if recorded_raw is not None else _now()
    fact_present, fact_raw = _present(args, "fact_id", "fact_key", "key", "chain_id")
    explicit_fact = _id_string(fact_raw, "fact_id") if fact_present else None
    sup_present, sup_raw = _present(
        args, "supersedes", "previous_id", "supersedes_id", "previous"
    )
    explicit_supersedes = None
    if sup_present:
        if isinstance(sup_raw, dict):
            sup_raw = (
                sup_raw.get("assertion_id") or sup_raw.get("id") or sup_raw.get("fact_id")
            )
        explicit_supersedes = _id_string(sup_raw, "supersedes")

    plan = {}
    with closing(_connect(path)) as db, db:
        _schema(db, path)
        _repair(db)
        fact_id, chain, ident = _resolve_assert_slot(
            db, explicit_fact, explicit_supersedes,
            subject, subject_supplied, subject_type, predicate,
        )
        predicate_display = ident["predicate"]
        subject_display = ident["subject"]
        subject_type = ident["subject_type"]
        subject_norm = _norm(subject_display) if subject_display else ""
        predicate_norm = _norm(predicate_display)
        fact_key = (
            f"{subject_norm}|{predicate_norm}" if subject_norm else predicate_norm
        )
        people, projects = _lists(args, subject_display, subject_type)
        head = chain[-1] if chain else None

        if assertion_id is not None:
            existing = db.execute(
                "SELECT * FROM chronicle_assertions WHERE assertion_id=?",
                (assertion_id,),
            ).fetchone()
            if existing:
                existing = dict(existing)
                if (
                    existing["fact_id"] == fact_id
                    and existing["value_json"] == value_json
                    and existing["valid_from"] == valid_from
                ):
                    pos = [r["assertion_id"] for r in chain].index(assertion_id)
                    prev = chain[pos - 1] if pos else None
                    return _assert_response(db, existing, chain, False, False, prev)
                raise ValueError("id already exists with different content")
        if (
            head is not None
            and head["value_json"] == value_json
            and (not vf_present or valid_from == head["valid_from"])
            and (assertion_id is None or assertion_id == head["assertion_id"])
        ):
            return _assert_response(db, head, chain, False, False,
                                    chain[-2] if len(chain) > 1 else None)
        conflict = _conflicts(head, value_json, valid_from)

        inline_by_ref = {
            (str(d.get("category")), str(d.get("id", d.get("source_id")))): d
            for d in inline
        }
        to_ingest, missing = [], []
        for cat, sid in refs:
            if db.execute(
                "SELECT 1 FROM sources WHERE category=? AND id=?", (cat, sid)
            ).fetchone():
                continue
            if (cat, sid) in inline_by_ref:
                to_ingest.append(inline_by_ref[(cat, sid)])
            else:
                missing.append((cat, sid))
        if missing:
            raise ValueError("source not found")

        primary = refs[0] if refs else None
        if assertion_id is not None:
            record = db.execute(
                "SELECT title,text,source_category,source_id FROM records WHERE id=?",
                (assertion_id,),
            ).fetchone()
            if record:
                record_source = (
                    None
                    if record["source_category"] is None
                    else (record["source_category"], record["source_id"])
                )
                if not (
                    record["title"] == predicate_display
                    and record["text"] == text_value
                    and record_source == primary
                ):
                    raise ValueError("id already exists with different content")
            final_id = assertion_id
        else:
            payload = json.dumps(
                [fact_id, value_json, valid_from, recorded_at,
                 head["assertion_id"] if head else ""],
                sort_keys=True, ensure_ascii=False,
            ).encode()
            final_id = "assert-" + hashlib.sha256(payload).hexdigest()[:24]
            counter = 2
            while db.execute(
                "SELECT 1 FROM records WHERE id=?", (final_id,)
            ).fetchone():
                final_id = f"assert-{hashlib.sha256(payload).hexdigest()[:24]}-{counter}"
                counter += 1
        evidence = {
            "source": {"category": primary[0], "id": primary[1]} if primary else None,
            "text": " ".join(texts) if texts else None,
            "references": [{"category": c, "id": i} for c, i in refs],
        }
        plan = {
            "fact_id": fact_id, "fact_key": fact_key,
            "subject": subject_display, "subject_norm": subject_norm,
            "subject_type": subject_type, "predicate": predicate_display,
            "predicate_norm": predicate_norm, "kind": kind,
            "atlas_kind": atlas_kind, "value_json": value_json,
            "text_value": text_value, "valid_from": valid_from,
            "explicit_valid_to": explicit_valid_to, "recorded_at": recorded_at,
            "conflict": conflict, "evidence": evidence, "refs": refs,
            "to_ingest": to_ingest, "people": people, "projects": projects,
            "final_id": final_id, "primary": primary,
        }

    for source in plan["to_ingest"]:
        atlas.run(path, actor, "ingest", {
            "category": source.get("category"),
            "id": source.get("id", source.get("source_id")),
            "title": source.get("title"),
            "text": source.get("text", source.get("content")),
            "url": source.get("url"),
            "occurred_at": source.get("occurred_at", plan["valid_from"]),
            "people": source.get("people", plan["people"]),
            "projects": source.get("projects", plan["projects"]),
        })
    record_args = {
        "kind": plan["atlas_kind"], "title": plan["predicate"],
        "text": plan["text_value"], "id": plan["final_id"],
        "occurred_at": plan["valid_from"],
        "people": plan["people"], "projects": plan["projects"],
    }
    if plan["primary"]:
        record_args["source"] = {
            "category": plan["primary"][0], "id": plan["primary"][1]
        }
    atlas.run(path, actor, "record", record_args)

    with closing(_connect(path)) as db, db:
        _schema(db, path)
        _repair(db)
        try:
            db.execute(
                "INSERT INTO chronicle_assertions(assertion_id,fact_id,fact_key,"
                "subject,subject_norm,subject_type,predicate,predicate_norm,kind,"
                "value_json,text,valid_from,valid_to,explicit_valid_to,recorded_at,"
                "recorded_by,supersedes,conflict,evidence_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?)",
                (
                    plan["final_id"], plan["fact_id"], plan["fact_key"],
                    plan["subject"], plan["subject_norm"], plan["subject_type"],
                    plan["predicate"], plan["predicate_norm"], plan["kind"],
                    plan["value_json"], plan["text_value"], plan["valid_from"],
                    plan["explicit_valid_to"], plan["recorded_at"], actor,
                    None,
                    int(plan["conflict"]),
                    json.dumps(plan["evidence"], ensure_ascii=False),
                ),
            )
        except sqlite3.IntegrityError:
            db.rollback()
            chain = _rows(db, plan["fact_id"])
            row = next(
                (r for r in chain if r["assertion_id"] == plan["final_id"]), None
            )
            if (
                row is not None
                and row["value_json"] == plan["value_json"]
                and row["valid_from"] == plan["valid_from"]
            ):
                pos = chain.index(row)
                prev = chain[pos - 1] if pos else None
                return _assert_response(db, row, chain, False, False, prev)
            raise ValueError("id already exists with different content")
        chain = _rows(db, plan["fact_id"])
        _recompute(db, chain)
        row = next(r for r in chain if r["assertion_id"] == plan["final_id"])
        pos = chain.index(row)
        prev = chain[pos - 1] if pos else None
        return _assert_response(db, row, chain, True, plan["conflict"], prev)


def _asof_query(query_iso, known_iso, limit, subject_norm=None, predicate_norm=None):
    order = "ORDER BY a.subject_norm, a.predicate_norm, a.valid_from, a.assertion_id LIMIT ?"
    filters = []
    filter_params = []
    if subject_norm is not None:
        filters.append("a.subject_norm = ?")
        filter_params.append(subject_norm)
    if predicate_norm is not None:
        filters.append("a.predicate_norm = ?")
        filter_params.append(predicate_norm)
    has_both_filters = subject_norm is not None and predicate_norm is not None

    if query_iso is None and known_iso is None:
        conditions = [
            *filters,
            "NOT EXISTS ("
            "SELECT 1 FROM chronicle_assertions nxt "
            "WHERE nxt.supersedes = a.assertion_id"
            ")",
        ]
        sql = (
            "SELECT a.*, NULL AS superseded_by "
            "FROM chronicle_assertions a "
            f"WHERE {' AND '.join(conditions)} "
            f"{order}"
        )
        return sql, (*filter_params, limit)
    if query_iso is not None and known_iso is None:
        valid_from_cmp = "a.valid_from <= ?" if has_both_filters else "+a.valid_from <= ?"
        conditions = [
            *filters,
            valid_from_cmp,
            "(a.valid_to IS NULL OR a.valid_to > ?)",
        ]
        sql = (
            "SELECT a.*, nxt.assertion_id AS superseded_by "
            "FROM chronicle_assertions a "
            "LEFT JOIN chronicle_assertions nxt ON nxt.supersedes = a.assertion_id "
            f"WHERE {' AND '.join(conditions)} "
            f"{order}"
        )
        return sql, (*filter_params, query_iso, query_iso, limit)
    # Select the latest visible version at or before the effective time.
    # A later version blocks earlier ones even after it explicitly expires.
    # Full-chain valid_to and supersedes may describe a future correction.
    conditions = [*filters, "+a.recorded_at <= ?"]
    params = [*filter_params, known_iso]
    if query_iso is not None:
        valid_from_cmp = "a.valid_from <= ?" if has_both_filters else "+a.valid_from <= ?"
        conditions.extend((valid_from_cmp, "(a.explicit_valid_to IS NULL OR a.explicit_valid_to > ?)"))
        params.extend((query_iso, query_iso))
    later = ["b.fact_id = a.fact_id", "b.recorded_at <= ?"]
    params.append(known_iso)
    if query_iso is not None:
        later.append("b.valid_from <= ?")
        params.append(query_iso)
    later.append("(b.valid_from, b.recorded_at, b.seq) > (a.valid_from, a.recorded_at, a.seq)")
    sql = (
        "SELECT a.fact_id FROM chronicle_assertions a "
        f"WHERE {' AND '.join(conditions)} "
        "AND NOT EXISTS (SELECT 1 FROM chronicle_assertions b "
        f"WHERE {' AND '.join(later)}) {order}"
    )
    return sql, (*params, limit)


def _asof(path, actor, args):
    _, at_raw = _present(
        args, "at", "as_of", "asOf", "valid_at", "asof", "timestamp", "time",
        "when", "occurred_at",
    )
    query_iso = _parse_time(at_raw, "at") if at_raw is not None else None
    query = _dt(query_iso) if query_iso else None
    _, known_raw = _present(args, "known_at", "recorded_before", "transaction_at")
    known_iso = _parse_time(known_raw, "known_at") if known_raw is not None else None
    known = _dt(known_iso) if known_iso else None
    limit = _limit(args.get("limit"))
    with closing(_connect(path)) as db, db:
        _schema(db, path)
        _repair(db)
        slots, single_id, subject_norm, predicate_norm = _resolve_asof_query(
            db, args, known_iso
        )
        if slots is None:
            sql, params = _asof_query(
                query_iso,
                known_iso,
                limit,
                subject_norm=subject_norm,
                predicate_norm=predicate_norm,
            )
            rows = [dict(r) for r in db.execute(sql, params)]
            if known is not None:
                # Hydrate only the selected page, using the same projection
                # as subject, slot and individual assertion lookups.
                slots = [row["fact_id"] for row in rows]
            else:
                names_map = _entity_names(db, [row["assertion_id"] for row in rows])
                items = [
                    _version(row, None, names_map, superseded_by=row["superseded_by"])
                    for row in rows
                ]
        if slots is not None:
            picked = []
            for chain in _rows_for_slots(db, slots).values():
                visible = _known_chain(chain, known)
                if single_id is not None:
                    chosen = next((r for r in visible if r["assertion_id"] == single_id
                                   and _valid_at(r, query)), None)
                elif query is None:
                    chosen = visible[-1] if visible else None
                else:
                    chosen = next((r for r in visible if _valid_at(r, query)), None)
                if chosen is not None:
                    picked.append((chosen, visible))
            picked.sort(key=lambda pair: (
                pair[0]["subject_norm"], pair[0]["predicate_norm"],
                pair[0]["valid_from"], pair[0]["assertion_id"],
            ))
            picked = picked[:limit]
            names_map = _entity_names(db, [row["assertion_id"] for row, _ in picked])
            items = [_version(row, chain, names_map) for row, chain in picked]
        item = items[0] if len(items) == 1 else None
        return {
            "items": items,
            "item": item,
            "fact": item,
            "id": item["id"] if item else None,
            "assertion_id": item["assertion_id"] if item else None,
            "fact_id": item["fact_id"] if item else None,
            "value": item["value"] if item else None,
            "text": item["text"] if item else None,
            "at": query_iso,
            "as_of": query_iso,
            "known_at": known_iso,
        }


def _history(path, actor, args):
    with closing(_connect(path)) as db, db:
        _schema(db, path)
        _repair(db)
        slots, _single = _resolve_query(db, args)
        if slots is None:
            limit = _limit(args.get("limit"))
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT a.*, nxt.assertion_id AS superseded_by "
                    "FROM chronicle_assertions a "
                    "LEFT JOIN chronicle_assertions nxt ON nxt.supersedes = a.assertion_id "
                    "ORDER BY a.valid_from, a.recorded_at, a.seq LIMIT ?",
                    (limit,),
                )
            ]
            names_map = _entity_names(db, [r["assertion_id"] for r in rows])
            items = [
                _version(row, None, names_map, superseded_by=row["superseded_by"])
                for row in rows
            ]
            return {"items": items, "count": len(items), "fact_id": None,
                    "fact_key": None, "current": None, "item": None}
        if not slots:
            if args.get("limit") is not None:
                _limit(args.get("limit"))
            return {"items": [], "count": 0, "fact_id": None,
                    "fact_key": None, "current": None, "item": None}
        unique_slots = list(dict.fromkeys(slots))
        is_single_slot = len(unique_slots) == 1
        has_limit = args.get("limit") is not None
        limit = _limit(args.get("limit")) if (not is_single_slot or has_limit) else None
        if is_single_slot:
            sql = (
                "SELECT a.*, nxt.assertion_id AS superseded_by "
                "FROM chronicle_assertions a "
                "LEFT JOIN chronicle_assertions nxt ON nxt.supersedes = a.assertion_id "
                "WHERE a.fact_id = ? "
                "ORDER BY a.valid_from, a.recorded_at, a.seq"
            )
            params = (unique_slots[0],)
            if limit is not None:
                sql += " LIMIT ?"
                params = (unique_slots[0], limit)
            rows = [dict(r) for r in db.execute(sql, params)]
            if not rows:
                current_row = None
            elif limit is None or rows[-1]["superseded_by"] is None:
                current_row = rows[-1]
            else:
                head_row = db.execute(
                    "SELECT a.*, NULL AS superseded_by "
                    "FROM chronicle_assertions a "
                    "WHERE a.fact_id = ? "
                    "ORDER BY a.valid_from DESC, a.recorded_at DESC, a.seq DESC "
                    "LIMIT 1",
                    (unique_slots[0],),
                ).fetchone()
                current_row = dict(head_row) if head_row is not None else None
        else:
            rows = []
            for i in range(0, len(unique_slots), _SQL_CHUNK):
                chunk = unique_slots[i : i + _SQL_CHUNK]
                marks = ",".join("?" * len(chunk))
                rows.extend(
                    dict(r)
                    for r in db.execute(
                        "SELECT a.*, nxt.assertion_id AS superseded_by "
                        "FROM chronicle_assertions a "
                        "LEFT JOIN chronicle_assertions nxt ON nxt.supersedes = a.assertion_id "
                        f"WHERE a.fact_id IN ({marks}) "
                        "ORDER BY a.subject_norm, a.predicate_norm, a.valid_from, a.recorded_at, a.seq "
                        "LIMIT ?",
                        (*chunk, limit),
                    )
                )
            if len(unique_slots) > _SQL_CHUNK:
                rows.sort(key=lambda r: (
                    r["subject_norm"], r["predicate_norm"],
                    _dt(r["valid_from"]), _dt(r["recorded_at"]), r["seq"],
                ))
                rows = rows[:limit]
            current_row = None
        entity_ids = [row["assertion_id"] for row in rows]
        if current_row is not None:
            entity_ids.append(current_row["assertion_id"])
        names_map = _entity_names(db, entity_ids)
        items = [
            _version(row, None, names_map, superseded_by=row["superseded_by"])
            for row in rows
        ]
        current = (
            _version(current_row, None, names_map, superseded_by=current_row["superseded_by"])
            if current_row is not None
            else None
        )
        return {
            "items": items,
            "count": len(items),
            "fact_id": current["fact_id"] if current else (unique_slots[0] if is_single_slot else None),
            "fact_key": current["fact_key"] if current else None,
            "current": current,
            "item": current,
        }


def run(path, actor, action, args):
    """Run a Chronicle operation. Data is shared via the Atlas database."""
    if not isinstance(args, dict):
        raise ValueError("args must be an object")
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("actor is required")
    normalized = action.replace("-", "_") if isinstance(action, str) else action
    if normalized == "as_of":
        normalized = "asof"
    if normalized not in ("assert", "asof", "history"):
        raise ValueError(f"Unknown Chronicle action: {action}")
    if normalized == "assert":
        return _assert(path, actor, args)
    if normalized == "asof":
        return _asof(path, actor, args)
    return _history(path, actor, args)

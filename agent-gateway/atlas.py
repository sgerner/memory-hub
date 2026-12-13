"""Shared source and entity registry for the Atlas pilot."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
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


def _schema(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS sources(
        category TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        url TEXT, occurred_at TEXT NOT NULL, ingested_by TEXT NOT NULL, ingested_at TEXT NOT NULL,
        PRIMARY KEY(category,id));
      CREATE TABLE IF NOT EXISTS entities(
        id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, name TEXT NOT NULL,
        normalized TEXT NOT NULL, merged_into INTEGER REFERENCES entities(id),
        created_from_category TEXT, created_from_id TEXT,
        UNIQUE(type,normalized));
      CREATE TABLE IF NOT EXISTS aliases(
        type TEXT NOT NULL, normalized TEXT NOT NULL, alias TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id), PRIMARY KEY(type,normalized));
      CREATE TABLE IF NOT EXISTS source_entities(
        category TEXT NOT NULL, source_id TEXT NOT NULL, type TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(category,source_id,type,entity_id),
        FOREIGN KEY(category,source_id) REFERENCES sources(category,id) ON DELETE CASCADE);
      CREATE TABLE IF NOT EXISTS records(
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
        occurred_at TEXT NOT NULL, created_by TEXT NOT NULL,
        source_category TEXT, source_id TEXT,
        FOREIGN KEY(source_category,source_id) REFERENCES sources(category,id) ON DELETE SET NULL);
      CREATE TABLE IF NOT EXISTS record_entities(
        record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
        type TEXT NOT NULL, entity_id INTEGER NOT NULL REFERENCES entities(id),
        PRIMARY KEY(record_id,type,entity_id));
      CREATE INDEX IF NOT EXISTS alias_entity ON aliases(entity_id);
      CREATE INDEX IF NOT EXISTS linked_entity ON source_entities(entity_id,type);
      CREATE INDEX IF NOT EXISTS sources_time ON sources(occurred_at);
      CREATE INDEX IF NOT EXISTS records_time ON records(occurred_at);
    """)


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
        "SELECT entity_id FROM aliases WHERE type=? AND normalized=?",
        (kind, normalized),
    ).fetchone()
    if row:
        return _root(db, row[0])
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


def _source_rows(db, where="", params=(), limit=50):
    rows = db.execute(
        "SELECT category,id,title,text,url,occurred_at,ingested_by FROM sources "
        + where
        + " ORDER BY occurred_at DESC,category,id LIMIT ?",
        (*params, limit),
    ).fetchall()
    result = []
    for cat, sid, title, text, url, occurred, ingested_by in rows:
        people = [
            r[0]
            for r in db.execute(
                "SELECT e.name FROM source_entities se JOIN entities e ON e.id=se.entity_id WHERE se.category=? AND se.source_id=? AND se.type='person' ORDER BY e.name",
                (cat, sid),
            )
        ]
        projects = [
            r[0]
            for r in db.execute(
                "SELECT e.name FROM source_entities se JOIN entities e ON e.id=se.entity_id WHERE se.category=? AND se.source_id=? AND se.type='project' ORDER BY e.name",
                (cat, sid),
            )
        ]
        result.append(
            {
                "category": cat,
                "id": sid,
                "title": title[:300],
                "text": text[:1200],
                "url": url,
                "occurred_at": occurred,
                "ingested_by": ingested_by,
                "people": people,
                "projects": projects,
            }
        )
    return result


def _record_rows(db, where="", params=(), limit=50):
    rows = db.execute(
        "SELECT id,kind,title,text,occurred_at,created_by,source_category,source_id FROM records "
        + where
        + " ORDER BY occurred_at DESC,id LIMIT ?",
        (*params, limit),
    ).fetchall()
    result = []
    for rid, kind, title, text, occurred, by, cat, sid in rows:
        links = db.execute(
            "SELECT re.type,e.name FROM record_entities re JOIN entities e ON e.id=re.entity_id WHERE re.record_id=? ORDER BY re.type,e.name",
            (rid,),
        ).fetchall()
        result.append(
            {
                "id": rid,
                "kind": kind,
                "title": title[:300],
                "text": text[:1200],
                "occurred_at": occurred,
                "recorded_by": by,
                "source": ({"category": cat, "id": sid} if cat else None),
                "people": [name for typ, name in links if typ == "person"],
                "projects": [name for typ, name in links if typ == "project"],
            }
        )
    return result


def _list_entities(db, kind, limit):
    rows = db.execute(
        "SELECT id,name FROM entities WHERE type=? AND merged_into IS NULL ORDER BY name COLLATE NOCASE LIMIT ?",
        (kind, limit),
    ).fetchall()
    items = []
    for entity_id, name in rows:
        aliases = [
            r[0]
            for r in db.execute(
                "SELECT alias FROM aliases WHERE type=? AND entity_id=? AND normalized<>? ORDER BY alias COLLATE NOCASE",
                (kind, entity_id, _norm(name)),
            )
        ]
        count = db.execute(
            "SELECT count(DISTINCT category||':'||source_id) FROM source_entities WHERE type=? AND entity_id=?",
            (kind, entity_id),
        ).fetchone()[0]
        items.append(
            {"id": entity_id, "name": name, "aliases": aliases, "source_count": count}
        )
    return items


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
        db.execute("PRAGMA foreign_keys=ON")
        _schema(db)
        for item in items:
            _ingest(db, actor, item)


def run(path, actor, action, args):
    """Run an Atlas operation. Data is shared by all actors using the same DB path."""
    if not isinstance(args, dict):
        raise ValueError("args must be an object")
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        _schema(db)
        if action == "ingest":
            category, sid, existing = _ingest(db, actor, args)
            return {
                "source": _source_rows(
                    db, "WHERE category=? AND id=?", (category, sid), 1
                )[0],
                "created": existing is None,
            }

        if action == "forget":
            category, sid = args.get("category"), args.get("id")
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
            return {"forgotten": bool(deleted), "category": category, "id": sid}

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
                        "EXISTS (SELECT 1 FROM source_entities se JOIN entities e ON e.id=se.entity_id WHERE se.category=sources.category AND se.source_id=sources.id AND se.type=? AND (se.entity_id=? OR e.merged_into=?))"
                    )
                    params.extend([kind, entity_id, entity_id])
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
                if isinstance(value, int):
                    row = db.execute(
                        "SELECT id FROM entities WHERE id=? AND type=?", (value, kind)
                    ).fetchone()
                    return row[0] if row else None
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
                args.get("id")
                or hashlib.sha256(
                    json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest()[:24]
            )
            inserted = db.execute(
                "INSERT OR IGNORE INTO records VALUES(?,?,?,?,?,?,?,?)",
                (rid, kind, title.strip(), content, occurred, actor, category, sid),
            ).rowcount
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
                entity_ids = [
                    r[0]
                    for r in db.execute("SELECT id FROM entities WHERE type=?", (kind,))
                    if _root(db, r[0]) == entity_id
                ]
                if kind == "person":
                    src_ids = [
                        r
                        for r in db.execute(
                            "SELECT DISTINCT category,source_id FROM source_entities WHERE type=? AND entity_id IN (%s)"
                            % ",".join("?" * len(entity_ids)),
                            [kind, *entity_ids],
                        )
                    ]
                else:
                    src_ids = [
                        r
                        for r in db.execute(
                            "SELECT DISTINCT category,source_id FROM source_entities WHERE type=? AND entity_id IN (%s)"
                            % ",".join("?" * len(entity_ids)),
                            [kind, *entity_ids],
                        )
                    ]
                clauses = []
                params = []
                if entity_ids:
                    clauses.append(
                        "EXISTS (SELECT 1 FROM record_entities re WHERE re.record_id=records.id AND re.type=? AND re.entity_id IN (%s))"
                        % ",".join("?" * len(entity_ids))
                    )
                    params.extend([kind, *entity_ids])
                # Include ingested sources with matching entities below.
                recs = _record_rows(
                    db,
                    "WHERE " + " OR ".join(clauses) if clauses else "WHERE 0",
                    params,
                    _limit(args.get("limit")),
                )
                sources = []
                for cat, sid in src_ids:
                    sources.extend(
                        _source_rows(db, "WHERE category=? AND id=?", (cat, sid), 1)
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
            terms = set(_norm(query).split())
            items = []
            for item in _record_rows(db, limit=100) + _source_rows(db, limit=100):
                text = (item.get("title", "") + " " + item.get("text", "")).casefold()
                score = sum(1 for term in terms if term in set(_norm(text).split()))
                if item.get("kind") == "opportunity":
                    score += 2
                if item.get("projects"):
                    score += 0.25
                if item.get("people"):
                    score += 0.1
                if not terms or score:
                    items.append(
                        {
                            **item,
                            "score": score,
                            "entry_type": "record" if "kind" in item else "source",
                        }
                    )
            items.sort(
                key=lambda item: (item["score"], item["occurred_at"]), reverse=True
            )
            return {"items": items[: _limit(args.get("limit"), default=20)]}
        raise ValueError(f"Unknown Atlas action: {action}")

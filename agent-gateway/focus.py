"""Bounded context selection. Persist only hashes, counts and explicit ratings."""
import hashlib
import json
import re
import secrets
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

_SCHEMA_SQL = """
  CREATE TABLE IF NOT EXISTS impressions(
    id TEXT PRIMARY KEY, actor TEXT, ts INTEGER, count INTEGER, bytes INTEGER,
    ms INTEGER, rating TEXT, query_hash TEXT);
  CREATE TABLE IF NOT EXISTS seen(
    actor TEXT, session TEXT, item TEXT, ts INTEGER, PRIMARY KEY(actor,session,item));
  CREATE TABLE IF NOT EXISTS limits(actor TEXT PRIMARY KEY, depth INTEGER, budget INTEGER);
  CREATE INDEX IF NOT EXISTS idx_seen_ts ON seen(ts);
  CREATE INDEX IF NOT EXISTS idx_impressions_ts
    ON impressions(ts, actor, count, bytes, rating);
  CREATE INDEX IF NOT EXISTS idx_impressions_actor_ms
    ON impressions(actor, ms, ts, rating, count, bytes);
  CREATE INDEX IF NOT EXISTS idx_impressions_actor_query_rated
    ON impressions(actor, query_hash) WHERE rating IS NOT NULL;
"""

_INIT_LOCK = threading.Lock()
_INITIALIZED = {}


def _empty_metrics():
    return {"calls": 0, "ratings": {}, "days": 90, "abstained": 0, "bytes": 0, "p95_ms": None}


def _file_id(path: Path):
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _ensure_initialized(db, path: Path):
    key = str(path.resolve())
    fid = _file_id(path)
    with _INIT_LOCK:
        if fid is not None and _INITIALIZED.get(key) == fid:
            return
        try:
            db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(_SCHEMA_SQL)
        fid = _file_id(path)
        if fid is not None:
            _INITIALIZED[key] = fid


def _connect_readonly(path: Path):
    uri = "file:" + quote(str(path.resolve()), safe="/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=15)


def _metrics(path: Path, actor):
    if not path.is_file():
        return _empty_metrics()
    with closing(_connect_readonly(path)) as db:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='impressions'"
        ).fetchone() is not None
        if not has_table:
            return _empty_metrics()
        rows = db.execute(
            """SELECT rating,count,bytes,ms FROM impressions
               WHERE actor=? AND ts >= unixepoch()-7776000
               ORDER BY ms""",
            (actor,),
        ).fetchall()
    ratings = {}
    for rating, *_ in rows:
        if rating:
            ratings[rating] = ratings.get(rating, 0) + 1
    return {
        "calls": len(rows),
        "ratings": ratings,
        "days": 90,
        "abstained": sum(r[1] == 0 for r in rows),
        "bytes": sum(r[2] for r in rows),
        "p95_ms": rows[(95 * len(rows) - 1) // 100][3] if rows else None,
    }


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def words(text):
    return set(re.findall(r"\w{3,}", text.casefold())) - set(
        "the and for are from that what where when how who this with was can you please".split())


def run(path, actor, action, args):
    db_path = Path(path)
    if action == "metrics":
        return _metrics(db_path, actor)
    if action not in ("preferences", "rate", "context"):
        raise ValueError
    with closing(sqlite3.connect(db_path, timeout=15)) as db:
        _ensure_initialized(db, db_path)
        db.execute("PRAGMA synchronous=NORMAL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if action == "preferences":
                depth, budget = db.execute(
                    "SELECT depth,budget FROM limits WHERE actor=?", (actor,)
                ).fetchone() or (2, 1200)
                depth, budget = int(args.get("depth", depth)), int(args.get("budget", budget))
                if not 0 <= depth <= 4 or not 0 <= budget <= 8000:
                    raise ValueError
                db.execute("INSERT OR REPLACE INTO limits VALUES(?,?,?)", (actor, depth, budget))
                return {"depth": depth, "budget": budget}
            if action == "rate":
                if args["rating"] not in ("helpful", "missed", "irrelevant", "stale"):
                    raise ValueError
                db.execute("DELETE FROM impressions WHERE ts < unixepoch()-7776000")
                if not db.execute("UPDATE impressions SET rating=? WHERE id=? AND actor=?",
                                  (args["rating"], args["id"], actor)).rowcount:
                    raise ValueError
                return {"recorded": True}
            if not isinstance(args["query"], str):
                raise ValueError
            db.execute("DELETE FROM seen WHERE ts < unixepoch()-86400")
            db.execute("DELETE FROM impressions WHERE ts < unixepoch()-7776000")
            depth, budget = db.execute(
                "SELECT depth,budget FROM limits WHERE actor=?", (actor,)
            ).fetchone() or (2, 1200)
            query = words(args["query"])
            key = fingerprint(sorted(query))
            previous = db.execute("""SELECT rating FROM impressions WHERE actor=? AND query_hash=?
                AND rating IS NOT NULL ORDER BY rowid DESC LIMIT 1""", (actor, key)).fetchone()
            if depth and previous:
                depth = max(1, min(4, depth + {"missed": 1, "irrelevant": -1, "stale": -1}.get(previous[0], 0)))
            depth = max(0, min(4, int(args.get("depth", depth))))
            budget = min(budget, int(args.get("budget", budget)))
            session = fingerprint(args.get("session")) if args.get("session") else None
            picks, size = [], 0
            for hit in args["results"]:
                if len(picks) >= (0, 1, 3, 6, 10)[depth]:
                    break
                if args.get("semantic") is not True and not query.intersection(words(hit["summary"])):
                    continue
                item = fingerprint(hit)
                cost = len(json.dumps(hit, ensure_ascii=False).encode()) + 2
                if size + cost > budget:
                    continue
                if session and not db.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?,unixepoch())",
                                              (actor, session, item)).rowcount:
                    continue
                picks.append(hit)
                size += cost
            ref = secrets.token_hex(12)
            db.execute("INSERT INTO impressions VALUES(?,?,unixepoch(),?,?,?,NULL,?)",
                       (ref, actor, len(picks), size, args["ms"], key))
            return {"id": ref, "results": picks, "bytes": size, "depth": depth}

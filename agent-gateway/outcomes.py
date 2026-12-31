"""Single-owner outcomes, evidence and attention history. No network or execution."""

from contextlib import closing
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time


# Only the operator publishes observations, keyed by a source-specific stable identity.
# A disconnected or partial input must never resolve previously outstanding work.
FEEDS = {
    "routines",
    "accounting",
    "calendar",
    "tasks",
    "operations",
    "decisions",
    "opportunities",
    "work",
    "replies",
    "learning",
    "renewals",
    "radar",
}
KINDS = {"routine", "decision", "opportunity", "deadline", "renewal", "change"}
SCOPES = {"emails", "code", "documents", "obsidian", "agent", "calendar", "contacts"} | {
    name.strip() for name in os.getenv("MEMORY_CATEGORIES", "").split(",") if name.strip()
}
ID = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")
REF = re.compile(
    r"^[a-z][a-z0-9_]{0,62}:[a-zA-Z0-9_.-]{1,128}$"  # Any memory category, work, radar, ...
)
MARKS = {
    "selected",
    "delivered",
    "failed",
    "suppressed",
    "opened",
    "helpful",
    "irrelevant",
    "dismiss",
    "snooze",
    "done",
    "missed",
    "reopen",
}
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_SCHEMA_VERSION = 3
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS finding_work_id ON findings(json_extract(body, '$.work_id'))",
    "CREATE INDEX IF NOT EXISTS finding_project ON findings(lower(json_extract(body, '$.project')))",
    "CREATE INDEX IF NOT EXISTS finding_state_changed ON findings(state, changed) WHERE state = 'withdrawn'",
    "CREATE INDEX IF NOT EXISTS signal_feedback ON signals(event, at, id) WHERE event IN ('helpful', 'irrelevant')",
    "CREATE INDEX IF NOT EXISTS reservation_created ON reservations(created)",
    "CREATE INDEX IF NOT EXISTS reservation_active ON reservations(created) WHERE outcome IS NULL",
    "CREATE INDEX IF NOT EXISTS finding_ready_active ON findings(quiet_until, priority, changed) WHERE state = 'ready' AND disposition IS NULL",
)
_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS watches (
 id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL, version INTEGER NOT NULL,
 actor TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS findings (
 id TEXT PRIMARY KEY, feed TEXT NOT NULL, revision TEXT NOT NULL, body TEXT NOT NULL,
 watch_id TEXT, state TEXT NOT NULL, priority INTEGER NOT NULL, first_seen INTEGER NOT NULL,
 changed INTEGER NOT NULL, expires INTEGER, disposition TEXT, quiet_until INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS finding_feed ON findings(feed, state)",
    "CREATE INDEX IF NOT EXISTS finding_watch ON findings(watch_id)",
    """CREATE TABLE IF NOT EXISTS signals (
 id TEXT NOT NULL, revision TEXT NOT NULL, event TEXT NOT NULL, actor TEXT NOT NULL,
 at INTEGER NOT NULL, PRIMARY KEY(id, revision, event, actor, at))""",
    "CREATE INDEX IF NOT EXISTS signal_time ON signals(at)",
    """CREATE TABLE IF NOT EXISTS coverage (
 feed TEXT PRIMARY KEY, state TEXT NOT NULL, checked INTEGER NOT NULL, verified INTEGER,
 metrics TEXT NOT NULL, reason TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS reservations (
 token TEXT PRIMARY KEY, items TEXT NOT NULL, created INTEGER NOT NULL, outcome TEXT)""",
    *_INDEXES,
)
SCHEMA = (
    "\n"
    + ";\n".join((*_SCHEMA_STATEMENTS, f"PRAGMA user_version = {_SCHEMA_VERSION}"))
    + ";\n"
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
                if version == 0:
                    for stmt in _SCHEMA_STATEMENTS:
                        db.execute(stmt)
                elif version < _SCHEMA_VERSION:
                    for stmt in _INDEXES:
                        db.execute(stmt)
                if version < _SCHEMA_VERSION:
                    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                db.execute("COMMIT")
            except BaseException:
                _rollback_quietly(db)
                raise
        key = _file_key(path)
        if key is not None:
            _INITIALIZED.add(key)


def _json(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def fingerprint(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()[:32]


def _text(value, limit, required=False):
    if (
        not isinstance(value, str)
        or len(value) > limit
        or CONTROL.search(value.replace("\r\n", "\n"))
    ):
        raise ValueError
    if required and not value.strip():
        raise ValueError
    return value.replace("\r\n", "\n").strip()


def _id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError
    return value


def _choice(value, options):
    if value not in options:
        raise ValueError
    return value


def _count(value, maximum, minimum=1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError
    return value


def _refs(value):
    if (
        not isinstance(value, list)
        or len(value) > 20
        or not all(isinstance(ref, str) and REF.fullmatch(ref) for ref in value)
    ):
        raise ValueError
    return list(dict.fromkeys(value))


def _date(value):
    if not value:
        return None
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError
    return value


def _watch(row):
    return dict(
        json.loads(row["spec"]),
        id=row["id"],
        state=row["state"],
        version=row["version"],
        actor=row["actor"],
        created=row["created"],
        updated=row["updated"],
    )


def _propose(db, actor, args, now):
    # Proposals are passive until an owner decision. Never evaluate query as code, SQL or regex.
    kind = _choice(args["kind"], KINDS)
    spec = dict(
        kind=kind,
        title=_text(args["title"], 180, True),
        query=_text(args.get("query", ""), 240, kind not in {"deadline", "renewal"}),
        next_step=_text(args.get("next_step", ""), 500),
        scope=_choice(args.get("scope", "all"), SCOPES | {"all"}),
        due_date=_date(args.get("due_date")),
        evidence=_refs(args.get("evidence", [])),
    )
    if kind in {"deadline", "renewal"} and not spec["due_date"]:
        raise ValueError
    if args.get("project"):
        spec["project"] = _text(args["project"], 150, True)
    if kind == "routine":
        _id(spec["query"])
    key = fingerprint([actor, _id(args["request_id"])])
    prior = db.execute("SELECT * FROM watches WHERE id=?", (key,)).fetchone()
    if prior:
        if _json(spec) != prior["spec"]:
            raise ValueError
        return _watch(prior)
    if (
        db.execute("SELECT count(*) FROM watches WHERE state!='dismissed'").fetchone()[
            0
        ]
        >= 250
    ):
        raise ValueError
    db.execute(
        "INSERT INTO watches VALUES (?,?, 'proposed',1,?,?,?)",
        (key, _json(spec), actor, now, now),
    )
    return _watch(db.execute("SELECT * FROM watches WHERE id=?", (key,)).fetchone())


def _decide(db, actor, args, now):
    key = _id(args["id"])
    version = _count(args["version"], 2**31)
    state = _choice(args["state"], {"active", "paused", "dismissed"})
    row = db.execute("SELECT * FROM watches WHERE id=?", (key,)).fetchone()
    if not row or row["version"] != version or row["state"] == "dismissed":
        raise ValueError
    if row["state"] != state:
        db.execute(
            "UPDATE watches SET state=?,updated=?,version=version+1 WHERE id=?",
            (state, now, key),
        )
        db.execute(
            "INSERT OR IGNORE INTO signals VALUES(?,?,?,?,?)",
            (key, str(version + 1), state, actor, now),
        )
        # Hide old findings immediately. Re-enabling requires fresh evidence.
        db.execute("UPDATE findings SET state='withdrawn' WHERE watch_id=?", (key,))
    return _watch(db.execute("SELECT * FROM watches WHERE id=?", (key,)).fetchone())


def _observation(db, feed, item, now, watches=None):
    key = fingerprint([feed, _id(item["key"])])
    watch_id = _id(item["watch_id"]) if item.get("watch_id") else None
    if watch_id:
        watch = (
            watches.get(watch_id)
            if watches is not None
            else db.execute(
                "SELECT version,state FROM watches WHERE id=?", (watch_id,)
            ).fetchone()
        )
        if (
            not watch
            or watch["state"] != "active"
            or item.get("watch_version") != watch["version"]
        ):
            return None
    state = _choice(
        item.get("state", "ready"), {"ready", "verified", "waiting", "unknown"}
    )
    priority = _count(item.get("priority", 2), 5)
    expires = (
        _count(item["expires"], 2**40) if item.get("expires") is not None else None
    )
    body = dict(
        title=_text(item["title"], 300, True),
        reason=_text(item["reason"], 700, True),
        next_step=_text(item.get("next_step", ""), 700),
        evidence=_refs(item.get("evidence", [])),
        due_date=_date(item.get("due_date")),
        prepared=_text(item.get("prepared", ""), 4000),
    )
    if item.get("work_id"):
        body["work_id"] = _id(item["work_id"])
    if item.get("project"):
        body["project"] = _text(item["project"], 150, True)
    # A change to a source's revision is meaningful. A refreshed timestamp, new copy,
    # duplicate quote or a different presentation order isn't.
    revision = fingerprint(
        [
            item.get("revision") and _id(item["revision"]) or body,
            state,
            priority,
            body["due_date"],
            watch_id,
        ]
    )
    db.execute(
        """INSERT INTO findings
        (id,feed,revision,body,watch_id,state,priority,first_seen,changed,expires)
        VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET body=excluded.body,watch_id=excluded.watch_id,
        priority=excluded.priority,state=excluded.state,expires=excluded.expires,
        changed=CASE WHEN revision!=excluded.revision THEN excluded.changed ELSE changed END,
        disposition=CASE WHEN revision!=excluded.revision THEN NULL ELSE disposition END,
        quiet_until=CASE WHEN revision!=excluded.revision THEN 0 ELSE quiet_until END,
        revision=excluded.revision""",
        (
            key,
            feed,
            revision,
            _json(body),
            watch_id,
            state,
            priority,
            now,
            now,
            expires,
        ),
    )
    return key


def _publish(db, actor, args, now):
    feed = _choice(args["feed"], FEEDS)
    state = _choice(args["state"], {"ok", "partial", "offline", "unconfigured"})
    items = args.get("items", [])
    if (
        not isinstance(items, list)
        or len(items) > 500
        or (items and state not in {"ok", "partial"})
    ):
        raise ValueError
    reason = _text(args.get("reason", ""), 280)
    metrics = args.get("metrics", {})
    if not isinstance(metrics, dict) or len(metrics) > 80:
        raise ValueError
    for k, v in metrics.items():
        _id(k)
        _count(v, 2**53, 0)
    watch_ids = list(
        dict.fromkeys(
            _id(item["watch_id"])
            for item in items
            if isinstance(item, dict) and item.get("watch_id")
        )
    )
    watches = {}
    if watch_ids:
        placeholders = ",".join("?" * len(watch_ids))
        watches = {
            row["id"]: row
            for row in db.execute(
                f"SELECT id, version, state FROM watches WHERE id IN ({placeholders})",
                watch_ids,
            )
        }
    seen = set()
    for item in items:
        key = _observation(db, feed, item, now, watches=watches)
        if not key:
            continue
        if key in seen:
            raise ValueError
        seen.add(key)
    # Exclusively a complete, successful snapshot is allowed to withdraw old items.
    if state == "ok":
        missing = [
            (row["id"],)
            for row in db.execute(
                "SELECT id FROM findings WHERE feed=? AND state!='withdrawn'", (feed,)
            )
            if row["id"] not in seen
        ]
        db.executemany(
            "UPDATE findings SET state='withdrawn',changed=? WHERE id=?",
            [(now, key) for (key,) in missing],
        )
    db.execute(
        """INSERT INTO coverage VALUES(?,?,?,?,?,?) ON CONFLICT(feed) DO UPDATE SET
        state=excluded.state,checked=excluded.checked,verified=coalesce(excluded.verified,verified),
        metrics=excluded.metrics,reason=excluded.reason""",
        (feed, state, now, now if state == "ok" else None, _json(metrics), reason),
    )
    db.execute("DELETE FROM signals WHERE at<?", (now - 90 * 86400,))
    db.execute("DELETE FROM reservations WHERE created<?", (now - 7 * 86400,))
    db.execute(
        "DELETE FROM findings WHERE state='withdrawn' AND changed<?",
        (now - 90 * 86400,),
    )
    return {"feed": feed, "state": state, "observed": len(seen)}


def _public(row, compact=False):
    body = json.loads(row["body"])
    if "coverage" in row.keys():
        body["coverage"] = row["coverage"]
    if "watch_title" in row.keys() and row["watch_title"] is not None:
        body["watch_title"] = row["watch_title"]
    if compact:
        body.pop("prepared", None)
        body["reason"] = body["reason"][:240]
        body["evidence"] = body["evidence"][:3]
        body["next_step"] = body["next_step"][:240]
    return dict(
        body,
        **{
            k: row[k]
            for k in (
                "id",
                "feed",
                "revision",
                "state",
                "priority",
                "watch_id",
                "first_seen",
                "changed",
                "expires",
                "disposition",
                "quiet_until",
            )
        },
    )


def _mark(db, actor, args, now, *, receipt=False):
    key, revision = _id(args["id"]), _id(args["revision"])
    event = _choice(args["event"], MARKS)
    if not receipt and event in {"selected", "delivered", "failed", "suppressed"}:
        raise ValueError
    prior = db.execute(
        "SELECT * FROM findings WHERE id=? AND revision=? AND state!='withdrawn'",
        (key, revision),
    ).fetchone()
    if prior is None:
        if receipt:
            return False
        raise ValueError
    if event == "snooze":
        quiet = now + 3600 * _count(args.get("hours", 24), 24 * 30)
        db.execute(
            "UPDATE findings SET quiet_until=?,disposition=NULL WHERE id=?",
            (quiet, key),
        )
    elif event in {"dismiss", "done", "irrelevant"}:
        db.execute("UPDATE findings SET disposition=? WHERE id=?", (event, key))
    elif event == "reopen":
        db.execute(
            "UPDATE findings SET disposition=NULL,quiet_until=0 WHERE id=?",
            (key,),
        )
    db.execute(
        "INSERT OR IGNORE INTO signals VALUES(?,?,?,?,?)",
        (key, revision, event, actor, now),
    )
    return True


def _list(db, args, now, *, brief=False, compact=False, include_status=False):
    limit = _count(args.get("limit", 3 if brief else 30), 3 if brief else 100)
    where = ["f.state!='withdrawn'", "(f.expires IS NULL OR f.expires>?)"]
    bind = [now]
    ctes = [
        """feedback AS (
          SELECT feed, max(-1,min(1,sum(CASE event WHEN 'helpful' THEN 1 ELSE -1 END))) AS adjustment
          FROM signals s JOIN findings ON s.id=findings.id
          WHERE event IN ('helpful','irrelevant') AND s.at>=? GROUP BY feed)"""
    ]
    cte_bind = [now - 30 * 86400]
    if brief or args.get("all") is not True:
        where.extend(
            [
                "f.state='ready'",
                "f.disposition IS NULL",
                "f.quiet_until<=?",
                "c.state='ok'",
                "c.checked>?",
            ]
        )
        bind.extend([now, now - 7200])
    if brief:
        ctes.append(
            """active_reserved AS MATERIALIZED (
          SELECT CAST(json_extract(i.value,'$.id') AS TEXT) AS id,
                 CAST(json_extract(i.value,'$.revision') AS TEXT) AS revision
          FROM reservations r, json_each(r.items) i
          WHERE r.outcome IS NULL AND r.created>?)"""
        )
        cte_bind.append(now - 1800)
        where.extend(
            [
                """NOT EXISTS (SELECT 1 FROM signals s WHERE s.id=f.id AND s.revision=f.revision
                           AND s.event='delivered' AND (f.quiet_until=0 OR s.at>=f.quiet_until))""",
                """NOT EXISTS (SELECT 1 FROM signals s WHERE s.id=f.id AND s.revision=f.revision
                           AND s.event='suppressed' AND s.at>? AND (f.quiet_until=0 OR s.at>=f.quiet_until))""",
                """NOT EXISTS (SELECT 1 FROM active_reserved ar WHERE ar.id=f.id AND ar.revision=f.revision)""",
            ]
        )
        bind.append(now - 86400)
    if args.get("feed"):
        where.append("f.feed=?")
        bind.append(_choice(args["feed"], FEEDS))
    if args.get("work_id"):
        where.append("json_extract(f.body,'$.work_id')=?")
        bind.append(_id(args["work_id"]))
    if args.get("project"):
        where.append("lower(json_extract(f.body,'$.project'))=lower(?)")
        bind.append(_text(args["project"], 150, True))
    # Only explicit preference signals influence ranking. No inferred dislike from silence.
    ctes.append(
        f"""page AS (
        SELECT f.*, CASE WHEN c.state='ok' AND c.checked<=? THEN 'stale' ELSE c.state END AS coverage,
        count(*) OVER () AS n,
        (f.priority=5) AS _p5,
        f.priority+coalesce(t.adjustment,0) AS _score
        FROM findings f
        JOIN coverage c ON c.feed=f.feed LEFT JOIN feedback t ON t.feed=f.feed
        WHERE {" AND ".join(where)}
        ORDER BY (f.priority=5) DESC, f.priority+coalesce(t.adjustment,0) DESC, f.changed DESC, f.id LIMIT ?)"""
    )
    rows = db.execute(
        f"""
        WITH {", ".join(ctes)}
        SELECT p.*, json_extract(w.spec, '$.title') AS watch_title
        FROM page p
        LEFT JOIN watches w ON w.id=p.watch_id AND w.state!='dismissed'
        ORDER BY p._p5 DESC, p._score DESC, p.changed DESC, p.id
    """,
        (*cte_bind, now - 7200, *bind, limit),
    ).fetchall()
    result = {
        "items": [_public(row, compact or brief) for row in rows],
        "total": rows[0]["n"] if rows else 0,
    }
    if include_status and not brief:
        result["coverage"] = [
            {
                "feed": row["feed"],
                "state": "stale"
                if row["state"] == "ok" and row["checked"] <= now - 7200
                else row["state"],
                "checked": row["checked"],
            }
            for row in db.execute(
                "SELECT feed, state, checked FROM coverage ORDER BY feed"
            )
        ]
        result["proposed_count"] = db.execute(
            "SELECT count(*) FROM watches WHERE state='proposed'"
        ).fetchone()[0]
    return result


def _reserve(db, actor, args, now):
    token = _id(args["token"])
    old = db.execute("SELECT * FROM reservations WHERE token=?", (token,)).fetchone()
    if old:
        return {"items": [], "reserved": False}
    page = _list(db, {"limit": args.get("limit", 3)}, now, brief=True)
    refs = [{"id": i["id"], "revision": i["revision"]} for i in page["items"]]
    if refs:
        db.execute(
            "INSERT INTO reservations VALUES(?,?,?,NULL)", (token, _json(refs), now)
        )
        for ref in refs:
            _mark(db, actor, dict(ref, event="selected"), now, receipt=True)
    return {**page, "reserved": bool(refs)}


def _receipt(db, actor, args, now):
    token = _id(args["token"])
    event = _choice(args["event"], {"delivered", "failed", "suppressed"})
    row = db.execute("SELECT * FROM reservations WHERE token=?", (token,)).fetchone()
    if not row or row["outcome"] not in (None, event):
        raise ValueError
    if row["outcome"]:
        return {"recorded": 0}
    count = sum(
        _mark(db, actor, dict(ref, event=event), now, receipt=True)
        for ref in json.loads(row["items"])
    )
    db.execute("UPDATE reservations SET outcome=? WHERE token=?", (event, token))
    return {"recorded": count}


def _overview(db, now):
    coverage = [
        dict(
            row,
            metrics=json.loads(row["metrics"]),
            state="stale"
            if row["state"] == "ok" and row["checked"] <= now - 7200
            else row["state"],
        )
        for row in db.execute("SELECT * FROM coverage ORDER BY feed")
    ]
    events = dict(
        db.execute(
            """SELECT event, count(*) FROM (
      SELECT DISTINCT id,revision,event FROM signals WHERE at>=?) GROUP BY event""",
            (now - 30 * 86400,),
        )
    )
    return {
        "coverage": coverage,
        "events": events,
        "days": 30,
        "counts": dict(
            db.execute(
                """SELECT state,count(*) FROM findings WHERE state!='withdrawn'
                AND (expires IS NULL OR expires>?) GROUP BY state""",
                (now,),
            )
        ),
    }


def run(path, actor, action, args, *, now=None):
    now = int(time.time() if now is None else now)
    db_path = Path(path)
    with closing(sqlite3.connect(db_path, timeout=8)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=NORMAL")
        _ensure_schema(db, db_path)
        db.execute(
            "BEGIN IMMEDIATE"
            if action
            in {"propose", "decide", "publish", "mark", "reserve", "receipt", "retire"}
            else "BEGIN"
        )
        if action == "propose":
            return _propose(db, actor, args, now)
        if action == "decide":
            return _decide(db, actor, args, now)
        if action == "publish":
            return _publish(db, actor, args, now)
        if action == "mark":
            return {"recorded": _mark(db, actor, args, now)}
        if action == "watches":
            rows = db.execute("""SELECT * FROM watches WHERE state!='dismissed'
                                 ORDER BY updated DESC,id LIMIT 250""").fetchall()
            return {"items": [_watch(row) for row in rows]}
        if action == "summary":
            return _overview(db, now)
        if action == "reserve":
            return _reserve(db, actor, args, now)
        if action == "receipt":
            return _receipt(db, actor, args, now)
        if action == "retire":
            key = fingerprint([_choice(args["feed"], FEEDS), _id(args["key"])])
            db.execute(
                "UPDATE findings SET state='withdrawn',changed=? WHERE id=?", (now, key)
            )
            return {"retired": db.total_changes}
        if action == "history":
            rows = db.execute(
                """SELECT id,revision,event,actor,at FROM signals
                WHERE id=? ORDER BY at DESC,rowid DESC LIMIT 50""",
                (_id(args["id"]),),
            )
            return {"items": [dict(row) for row in rows]}
        if action in {"brief", "list"}:
            return _list(
                db,
                args,
                now,
                brief=action == "brief",
                compact=args.get("compact") is True,
                include_status=action == "list" and args.get("include_status") is True,
            )
        if action == "get":
            row = db.execute(
                """SELECT f.*, CASE WHEN c.state='ok' AND c.checked<=? THEN 'stale' ELSE c.state END AS coverage,
                          json_extract(w.spec, '$.title') AS watch_title
                   FROM findings f
                   JOIN coverage c ON f.feed=c.feed
                   LEFT JOIN watches w ON w.id=f.watch_id AND w.state!='dismissed'
                   WHERE f.id=? AND f.state!='withdrawn'
                   AND (f.expires IS NULL OR f.expires>?)""",
                (now - 7200, _id(args["id"]), now),
            ).fetchone()
            if not row:
                raise ValueError
            return _public(row)
        raise ValueError

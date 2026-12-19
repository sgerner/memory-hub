"""Immutable, reviewable text changes. Never replay an uncertain write."""

from contextlib import closing
import hashlib
import json
import re
import sqlite3

import workspace_files


_SCHEMA_VERSION = 1

_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS proposals(
      id TEXT PRIMARY KEY, actor TEXT, requested INTEGER, body TEXT,
      status TEXT DEFAULT 'pending', reviewer TEXT, result TEXT)""",
    "CREATE INDEX IF NOT EXISTS proposals_status_requested ON proposals(status, requested DESC)",
    "CREATE INDEX IF NOT EXISTS proposals_history_requested ON proposals(requested DESC) WHERE status != 'pending'",
)


def _rollback_quietly(db):
    try:
        if db.in_transaction:
            db.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _ensure_schema(db):
    if db.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
        return
    try:
        db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
            for stmt in _SCHEMA_STATEMENTS:
                db.execute(stmt)
            db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        db.execute("COMMIT")
    except BaseException:
        _rollback_quietly(db)
        raise


def run(path, actor, action, args, roots):
    if action in {"read", "list"}:
        root = roots[args["root"]]
        return workspace_files.run(
            str(root), action, {k: v for k, v in args.items() if k != "root"}
        )
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        _ensure_schema(db)
        if action == "propose":
            root, op = args["root"], args["operation"]
            name, content = args["name"], args["content"]
            if root not in roots or op not in ("create", "replace", "append"):
                raise ValueError
            if not isinstance(content, str) or len(content.encode()) > 32000:
                raise ValueError
            if not isinstance(name, str) or not re.fullmatch(
                r"[^./\\\x00-\x1f][^/\\\x00-\x1f]{0,200}\.(md|txt|json)", name
            ):
                raise ValueError
            if root == "obsidian" and not name.endswith(".md"):
                raise ValueError
            change = dict(name=name, content=content)
            if op != "create":
                current = workspace_files.run(
                    str(roots[root]), "read", {"name": name, "limit": 1}
                )
                if current["sha256"] != args["expectedSha256"]:
                    raise ValueError
                change["expectedSha256"] = current["sha256"]
            body = json.dumps(dict(root=root, operation=op, **change), sort_keys=True)
            key = args["request_id"]
            if not isinstance(key, str) or not 1 <= len(key) <= 128:
                raise ValueError
            ref = hashlib.sha256(json.dumps([actor, key]).encode()).hexdigest()
            db.execute(
                "INSERT OR IGNORE INTO proposals(id,actor,requested,body) VALUES(?,?,unixepoch(),?)",
                (ref, actor, body),
            )
            row = db.execute(
                "SELECT status,body FROM proposals WHERE id=?", (ref,)
            ).fetchone()
            if body != row["body"]:
                raise ValueError
            return {"id": ref, "status": row["status"]}
        if action in ("pending", "history"):
            condition = (
                "status='pending'" if action == "pending" else "status!='pending'"
            )
            rows = db.execute(
                f"SELECT * FROM proposals WHERE {condition} ORDER BY requested DESC LIMIT 20"
            )
            return {
                "items": [dict(dict(row), body=json.loads(row["body"])) for row in rows]
            }
        if action != "review" or args["decision"] not in ("approve", "reject"):
            raise ValueError
        ref = args["id"]
        status = "applying" if args["decision"] == "approve" else "rejected"
        if not db.execute(
            "UPDATE proposals SET status=?,reviewer=? WHERE id=? AND status='pending'",
            (status, actor, ref),
        ).rowcount:
            raise ValueError
        if status == "rejected":
            return {"status": status}
        change = json.loads(
            db.execute("SELECT body FROM proposals WHERE id=?", (ref,)).fetchone()[0]
        )
        db.commit()
        try:
            result = workspace_files.run(
                str(roots[change.pop("root")]), change.pop("operation"), change
            )
            status, result = "applied", result["sha256"]
        except (KeyError, ValueError):
            status, result = "conflict", None
        except OSError:
            status, result = "uncertain", None
        db.execute(
            "UPDATE proposals SET status=?,result=? WHERE id=?", (status, result, ref)
        )
        return {"status": status, "sha256": result}

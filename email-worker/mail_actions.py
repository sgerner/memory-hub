"""Private, opt-in mail endpoint. One process owns the durable action journal."""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

import ingest_emails as worker

JOURNAL = "/journal/actions.sqlite"
POLICY = "/etc/mail-actions.json"
LOCK = threading.Lock()
READS = {"accounts", "list", "history", "preview"}
WRITES = {"archive", "move", "flag", "draft", "undo", "send"}
PERMANENT_RELOCATE_STATUSES = {404, 409}
RECONCILE_BATCH_SIZE = 20
RECONCILE_INTERVAL = 30.0


class Error(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def authenticate(header, policy):
    token = header[7:] if header.startswith("Bearer ") else ""
    if len(token) < 32 or not token.isascii() or token == worker.AGENTMEMORY_TOKEN:
        raise Error(401, "Invalid mail credential")
    admin = os.environ.get("MEMORY_MAIL_ADMIN_TOKEN", "")
    matches = [(name, rules) for name, rules in policy.get("agents", {}).items()
               if hmac.compare_digest(digest(token), rules["sha256"])]
    if admin and hmac.compare_digest(token, admin):
        if not matches:
            return "dashboard", {name: READS | WRITES for name in policy["accounts"]}
    elif len(matches) == 1 and matches[0][0] != "dashboard":
        name, rules = matches[0]
        return name, {key: set(actions) - {"send"} for key, actions in rules["accounts"].items()
                      if key in policy["accounts"] and isinstance(actions, list)}
    raise Error(401, "Invalid mail credential")


def field(data, key, limit=256):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise Error(400, f"Invalid {key}")
    if key != "body" and ("\r" in value or "\n" in value):
        raise Error(400, f"Invalid {key}")
    return value


def identity(account, memory_id):
    if not isinstance(memory_id, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", memory_id):
        raise Error(400, "Invalid memory_id")
    row = worker.fetch_backend_memory(memory_id)
    if not row or str(row.get("id")) != memory_id:
        raise Error(404, "Email unavailable")
    meta = row.get("metadata") or {}
    result = worker._email_identity_from_metadata(meta)
    if not result or result["account"] != account or not worker.is_active_memory_metadata(meta):
        raise Error(409, "Email unavailable or missing mailbox identity")
    return result


def backend(route, **payload):
    response = worker.session.post(f"{worker.AGENTMEMORY_URL}/mail/{route}",
                                   headers=worker._backend_headers(), json=payload, timeout=12)
    response.raise_for_status()
    return response.json()


def provider(account, config, drafts):
    accounts = [a for a in worker.load_accounts() if a.get("name") == account]
    if len(accounts) != 1:
        raise Error(409, "Account configuration unavailable")
    settings = {k: v for k, v in accounts[0].items()
                if k in ("name", "user", "host", "port", "ssl", "password")}
    settings.update(config)
    if config.get("provider", "imap") == "gmail":
        from gmail_actions import Gmail
        return Gmail({k: settings[k] for k in ("name", "user", "client_id", "client_secret", "refresh_token")})
    if config.get("provider", "imap") != "imap":
        raise Error(400, "Unknown provider")
    if not worker.parse_bool(settings.get("ssl"), True):
        raise Error(409, "Mail actions require IMAP TLS")
    if drafts:
        from mail_drafts import Drafts
        if settings.get("smtp_security", "starttls") not in ("starttls", "ssl"):
            raise Error(409, "SMTP TLS required")
        settings.setdefault("smtp_user", settings["user"])
        return Drafts(settings)
    from imap_actions import Provider
    return Provider(settings)


def inbox(client, account, data, limit, gmail=False):
    cursor = data.get("before_uid")
    if cursor is not None:
        if gmail and isinstance(cursor, str) and cursor.startswith("gmail:") and 6 < len(cursor) <= 1030:
            cursor = cursor[6:]
        elif gmail or type(cursor) is not int or cursor <= 0:
            raise Error(400, "Invalid cursor")
    folder = field(data, "folder") if "folder" in data else "INBOX"
    page = client.list(folder, limit, cursor)
    if isinstance(page, list):
        page = {"messages": page, "next_before_uid": page[-1]["uid"] if len(page) == limit else None}
    if gmail and page.get("next_before_uid"):
        page["next_before_uid"] = "gmail:" + str(page["next_before_uid"])
    messages = page["messages"]
    keys = [dict(folder=folder, uid=m["uid"], uidvalidity=str(m["uidvalidity"]),
                 message_id=worker.normalize_message_id(m.get("message_id"))) for m in messages]
    if messages:
        ids = backend("lookup", account=account, messages=keys)["ids"]
        for message, mid in zip(messages, ids, strict=True):
            message["memory_id"] = str(mid) if mid is not None else None
            message.pop("message_id", None)
            message.pop("uidvalidity", None)
    return page


def journal():
    db = sqlite3.connect(JOURNAL)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS actions (
        action_id TEXT PRIMARY KEY, actor TEXT, account TEXT, action TEXT, request_id TEXT,
        fingerprint TEXT, target TEXT, status TEXT, result TEXT, reversal TEXT, relocation TEXT, sync_attempts INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(actor, request_id))""")
    return db


def _is_permanent_relocate_error(exc):
    response = getattr(exc, "response", None)
    return (isinstance(exc, requests.HTTPError)
            and getattr(response, "status_code", None) in PERMANENT_RELOCATE_STATUSES)


def _reconcile_one(db, account, action_id=None):
    row = db.execute("""SELECT action_id, relocation FROM actions
                        WHERE account=? AND relocation IS NOT NULL
                        AND (? IS NULL OR action_id=?)
                        ORDER BY sync_attempts, rowid LIMIT 1""",
                     (account, action_id, action_id)).fetchone()
    if not row:
        return "empty"
    with db:
        db.execute("UPDATE actions SET sync_attempts=sync_attempts+1 WHERE action_id=?",
                   (row["action_id"],))
    try:
        backend("relocate", **json.loads(row["relocation"]))
    except Exception as exc:
        if _is_permanent_relocate_error(exc):
            with db:
                db.execute(
                    "UPDATE actions SET status='sync_failed', relocation=NULL, reversal=NULL WHERE action_id=?",
                    (row["action_id"],))
            return "sync_failed"
        return "transient"
    with db:
        db.execute("UPDATE actions SET status='completed', relocation=NULL WHERE action_id=?",
                   (row["action_id"],))
    return "completed"


def reconcile(db, account, action_id=None, limit=None):
    # A new move syncs its own row. History and background passes drain a
    # bounded batch, clearing permanent failures and stopping on transient errors.
    batch_limit = RECONCILE_BATCH_SIZE if limit is None else limit
    max_rows = 1 if action_id is not None else max(1, int(batch_limit))
    for _ in range(max_rows):
        outcome = _reconcile_one(db, account, action_id=action_id)
        if outcome == "transient":
            return "transient"
        if outcome == "empty":
            break
    return None


def reconcile_pending_accounts(limit=None):
    with LOCK, closing(journal()) as db:
        accounts = [row[0] for row in db.execute(
            "SELECT DISTINCT account FROM actions WHERE relocation IS NOT NULL ORDER BY account")]
    batch_limit = RECONCILE_BATCH_SIZE if limit is None else limit
    max_rows = max(1, int(batch_limit))
    for account in accounts:
        for _ in range(max_rows):
            with LOCK, closing(journal()) as db:
                outcome = _reconcile_one(db, account)
            if outcome == "transient":
                return
            if outcome == "empty":
                break


def _reconcile_loop(interval=None, stop_event=None):
    sleep_seconds = RECONCILE_INTERVAL if interval is None else interval
    while True:
        if stop_event is not None:
            if stop_event.wait(sleep_seconds):
                return
        else:
            time.sleep(sleep_seconds)
        try:
            reconcile_pending_accounts()
        except Exception:
            pass


def start_reconciler(interval=None, stop_event=None):
    thread = threading.Thread(
        target=_reconcile_loop,
        kwargs={"interval": interval, "stop_event": stop_event},
        name="mail-reconciler",
        daemon=True,
    )
    thread.start()
    return thread


def history(db, actor, accounts, limit):
    marks = ",".join("?" for _ in accounts)
    rows = db.execute(f"""SELECT action_id, actor, account, action, status, created_at, target,
                         (reversal IS NOT NULL AND status='completed') AS undoable, result
                         FROM actions WHERE account IN ({marks}) AND (actor=? OR ?='dashboard')
                         ORDER BY rowid DESC LIMIT ?""", (*accounts, actor, actor, limit))
    actions = []
    for row in rows:
        item = dict(row)
        target = item.pop("target")
        if target and target.startswith("memory:"):
            item["memory_id"] = target[7:]
        item["undoable"] = bool(item["undoable"])
        result = json.loads(item.pop("result") or "{}")
        if "draft_id" in result:
            item["draft_id"] = result["draft_id"]
        actions.append(item)
    return {"actions": actions}


def mutate(client, action, data, account, current, reversal):
    if action == "draft":
        return client.draft(field(data, "to", 320), field(data, "subject", 998),
                            field(data, "body", 120000), current,
                            field(data, "draft_id", 1024) if "draft_id" in data else None)
    if action == "send":
        from mail_drafts import (
            DraftConfigError,
            DraftConflict,
            DraftNotFound,
            DraftValidationError,
            SubmissionNotStarted,
        )
        from gmail_actions import (
            GmailConfigError,
            GmailConflictError,
            GmailNotFoundError,
            GmailSubmissionNotStarted,
            GmailValidationError,
        )
        try:
            return client.send(field(data, "draft_id", 1024), field(data, "version", 1024))
        except (DraftConflict, GmailConflictError):
            raise Error(409, "Draft changed. Review it again before sending.") from None
        except (DraftNotFound, GmailNotFoundError):
            raise Error(404, "Draft not found.") from None
        except (DraftValidationError, GmailValidationError):
            raise Error(400, "Invalid draft send request.") from None
        except (DraftConfigError, GmailConfigError, SubmissionNotStarted, GmailSubmissionNotStarted):
            raise Error(409, "Submission did not start. Check mail settings and preview again.") from None
    if action == "undo":
        if reversal.get("restore_inbox"):
            return client.restore_inbox(current)
        if hasattr(client, "undo"):
            return client.undo(current, reversal)
        action = "flag" if "flag" in reversal else "move"
        data = reversal
    if action == "flag":
        if data.get("flag") not in ("seen", "flagged") or type(data.get("enabled")) is not bool:
            raise Error(400, "Invalid flag or enabled value")
        return client.flag(current, data["flag"], data["enabled"])
    if action == "move":
        folder = field(data, "folder")
        if worker.classify_folder([], folder) != "normal":
            raise Error(400, "Restricted destination")
        return client.move(current, folder)
    return client.archive(current)


def write(db, actor, allowed, account, config, action, data):
    request_id = field(data, "request_id", 128)
    fingerprint = digest(json.dumps([action, data], sort_keys=True))
    old = db.execute("SELECT * FROM actions WHERE actor=? AND request_id=?", (actor, request_id)).fetchone()
    if old:
        if old["fingerprint"] == fingerprint and old["status"] == "completed":
            return json.loads(old["result"])
        raise Error(409, "Request already recorded. Check history before taking further action.")
    reversal = current = None
    mid = data.get("reply_to_id") if action == "draft" else data.get("memory_id")
    if action == "undo":
        row = db.execute("SELECT * FROM actions WHERE account=? AND action_id=? AND reversal IS NOT NULL AND status='completed'",
                         (account, field(data, "action_id"))).fetchone()
        if not row or (actor != "dashboard" and row["actor"] != actor) or row["action"] not in allowed:
            raise Error(409, "Action cannot be undone")
        mid, expected, reversal = json.loads(row["reversal"])
        current = identity(account, mid)
        if current != expected:
            raise Error(409, "Mailbox location changed")
    elif action in ("move", "archive", "flag") or mid is not None:
        current = identity(account, mid)
    target = "memory:" + str(mid) if current else None
    if target and db.execute("SELECT 1 FROM actions WHERE account=? AND target=? AND relocation IS NOT NULL",
                             (account, target)).fetchone():
        raise Error(409, "Mailbox location update pending")
    if action in ("send", "draft"):
        target = "draft:" + field(data, "draft_id", 1024) if "draft_id" in data else None
    if action == "send":
        version = field(data, "version", 1024)
        field(data, "draft_id", 1024)
        if db.execute("SELECT 1 FROM actions WHERE account=? AND action='send' AND status <> 'rejected' AND target=?",
                      (account, target)).fetchone():
            raise Error(409, "Send already attempted for this draft")
        # Only a dashboard preview issues a matching short-lived approval challenge.
        data = dict(data, version=check_review(account, data["draft_id"], version))
    client = provider(account, config, action in ("draft", "send"))
    key = uuid.uuid4().hex
    with db:
        db.execute("""INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status)
                      VALUES(?,?,?,?,?,?,?,'pending')""",
                   (key, actor, account, action, request_id, fingerprint, target))
    try:
        outcome = mutate(client, action, data, account, current, reversal) or {}
        result = {"status": "completed", "action_id": key}
        undo = relocation = None
        if action == "draft":
            result.update(draft_id=outcome["draft_id"], version=outcome["version"])
        elif action == "send":
            result["draft_retained"] = outcome.get("draft_deleted") is False
        else:
            after = outcome["identity"]
            if after != current:
                relocation = json.dumps(dict(memory_id=mid, previous=current, **after))
            if action != "undo" and outcome.get("undo"):
                undo = json.dumps([mid, after, outcome["undo"]])
        with db:
            db.execute("UPDATE actions SET reversal=NULL WHERE account=? AND target=?", (account, target))
            db.execute("UPDATE actions SET status=?,result=?,reversal=?,relocation=? WHERE action_id=?",
                       ("sync_pending" if relocation else "completed", json.dumps(result), undo, relocation, key))
    except Exception as exc:
        with db:
            db.execute("UPDATE actions SET status=? WHERE action_id=?",
                       ("rejected" if isinstance(exc, Error) else "uncertain", key))
        if isinstance(exc, Error):
            raise
        raise Error(409, "Could not verify completion. Check mailbox and history before retrying.") from None


    if relocation:
        reconcile(db, account, key)
        row = db.execute("SELECT status, relocation FROM actions WHERE action_id=?", (key,)).fetchone()
        if row["status"] == "sync_failed":
            raise Error(409, "Mailbox changed, but the index could not be updated due to an identity conflict.")
        if row["relocation"]:
            raise Error(503, "Mailbox changed. Index update pending. Refresh history to retry sync.")
    return result


def review(account, draft, version, minute):
    payload = json.dumps([account, draft, version, minute]).encode()
    return hmac.digest(os.environ["MEMORY_MAIL_ADMIN_TOKEN"].encode(), payload, "sha256").hex()


def check_review(account, draft, value):
    minute, sep, rest = value.partition(".")
    proof, _, version = rest.partition(".")
    if (not sep or not minute.isdigit() or len(minute) > 12 or not version or
            not 0 <= int(time.time() // 60) - int(minute) < 10 or
            not hmac.compare_digest(proof.encode(), review(account, draft, version, minute).encode())):
        raise Error(409, "Preview the draft again before sending")
    return version


def dispatch(action, data, actor, grants, policy):
    if not isinstance(data, dict) or action not in READS | WRITES:
        raise Error(400, "Unknown mail request")
    if action == "accounts":
        return {"accounts": sorted(k for k, v in grants.items() if "accounts" in v)}
    limit = data.get("limit", 20)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise Error(400, "Invalid limit")
    if action == "history":
        names = [name for name in grants if action in grants[name] and
                 ("account" not in data or data["account"] == name)]
        if not names:
            raise Error(403, "Access denied")
        with LOCK, closing(journal()) as db:
            for name in names:
                if reconcile(db, name) == "transient":
                    break
            return history(db, actor, names, limit)
    account = field(data, "account")
    if action not in grants.get(account, ()) or (action == "send" and actor != "dashboard"):
        raise Error(403, "Access denied")
    config = policy["accounts"][account]
    if action == "list":
        return inbox(provider(account, config, False), account, data, limit, config.get("provider") == "gmail")
    if action == "preview":
        draft = field(data, "draft_id", 1024)
        result = provider(account, config, True).preview(draft)
        if actor == "dashboard":
            minute = str(int(time.time() // 60))
            version = result["version"]
            result["version"] = ".".join([minute, review(account, draft, version, minute), version])
        return result
    with LOCK, closing(journal()) as db:
        return write(db, actor, grants[account], account, config, action, data)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            policy = json.loads(Path(POLICY).read_text())
            actor, grants = authenticate(self.headers.get("Authorization", ""), policy)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 262144:
                raise Error(413, "Invalid request size")
            self.connection.settimeout(10)
            data = json.loads(self.rfile.read(length))
            result = dispatch(self.path[1:], data, actor, grants, policy)
            body = json.dumps(result).encode()
            status = 200
        except Error as exc:
            status, body = exc.status, json.dumps({"detail": str(exc)}).encode()
        except json.JSONDecodeError:
            status, body = 400, b'{"detail":"Invalid JSON"}'
        except Exception:
            status, body = 503, b'{"detail":"Mailbox unavailable. Check configuration and history."}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def startup():
    with LOCK, closing(journal()) as db, db:
        db.execute("UPDATE actions SET status='uncertain' WHERE status='pending'")
    reconcile_pending_accounts()
    return start_reconciler()


if __name__ == "__main__":
    os.umask(0o077)
    startup()
    ThreadingHTTPServer(("0.0.0.0", 3121), Handler).serve_forever()

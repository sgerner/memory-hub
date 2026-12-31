"""Private, opt-in mail endpoint. One process owns the durable action journal."""
import copy
import hashlib
import hmac
import json
import logging
import os
import re
import signal
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

import ingest_emails as worker

JOURNAL = "/journal/actions.sqlite"
POLICY = "/etc/mail-actions.json"
JOURNAL_LOCK = threading.Lock()
_JOURNAL_CONN = None
_JOURNAL_PATH = None
class _KeyedLocks:
    def __init__(self):
        self._guard = threading.Lock()
        self._entries = {}

    @contextmanager
    def acquire(self, key):
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._entries[key] = entry
            entry[1] += 1
        acquired = False
        try:
            entry[0].acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry[0].release()
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0:
                    del self._entries[key]


_REQUEST_LOCKS = _KeyedLocks()
_TARGET_LOCKS = _KeyedLocks()
_IN_FLIGHT_RELOCATIONS = set()
_RECONCILE_WAKE = threading.Event()
_GMAIL_CACHE = {}
_GMAIL_CACHE_LOCK = threading.Lock()
_POLICY_CACHE = None
_POLICY_CACHE_LOCK = threading.Lock()
_ACCOUNTS_CACHE = None
_ACCOUNTS_CACHE_LOCK = threading.Lock()
_ORIG_LOAD_ACCOUNTS = worker.load_accounts
_LIST_CACHE = {}
_LIST_CACHE_LOCK = threading.Lock()
LIST_CACHE_TTL_SECONDS = 10.0
LIST_CACHE_MAX_ENTRIES = 128
READS = {"accounts", "list", "history", "preview"}
WRITES = {"archive", "move", "flag", "draft", "undo", "send"}
PERMANENT_RELOCATE_STATUSES = {400, 404, 409, 422}
RECONCILE_BATCH_SIZE = 20
RECONCILE_INTERVAL = 30.0
logger = logging.getLogger(__name__)
# Read-only mailbox listing gets bounded transient retries (mailbox
# listing plus backend lookup). Writes never retry: see _read_list_with_retry.
LIST_MAX_ATTEMPTS = 3
LIST_RETRY_DELAYS = (0.25, 1.0)
LIST_RETRY_AFTER_MAX_SECONDS = 5.0
TRANSIENT_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
LIST_UNAVAILABLE_MESSAGE = "Mailbox temporarily unavailable. Please try again shortly."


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


def canonical_draft_id(config, value):
    kind = config.get("provider", "imap")
    if kind == "gmail":
        from gmail_actions import Gmail, GmailValidationError
        try:
            return Gmail._validate_draft_id(value)
        except GmailValidationError:
            raise Error(400, "Invalid draft_id") from None
    if kind == "imap":
        from mail_drafts import DraftValidationError, _decode_draft_id, _encode_draft_id
        try:
            decoded = _decode_draft_id(value)
        except DraftValidationError:
            raise Error(400, "Invalid draft_id") from None
        return _encode_draft_id(decoded["id"], decoded["folder"], decoded["uidvalidity"], decoded["uid"])
    raise Error(400, "Unknown provider")


def _validate_memory_id(memory_id):
    if not isinstance(memory_id, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", memory_id):
        raise Error(400, "Invalid memory_id")
    return memory_id


def identity(account, memory_id, *, complete=False):
    _validate_memory_id(memory_id)
    row = worker.fetch_backend_memory(memory_id)
    if not row or str(row.get("id")) != memory_id:
        raise Error(404, "Email unavailable")
    meta = row.get("metadata") or {}
    result = worker._email_identity_from_metadata(meta)
    if not result or result["account"] != account or not worker.is_active_memory_metadata(meta):
        raise Error(409, "Email unavailable or missing mailbox identity")
    if complete and (meta.get("body_truncated") != "False" or meta.get("calendar_invite")):
        raise Error(409, "Complete non-calendar email required")
    return result


def backend(route, **payload):
    response = worker.session.post(f"{worker.AGENTMEMORY_URL}/mail/{route}",
                                   headers=worker._backend_headers(), json=payload, timeout=12)
    response.raise_for_status()
    return response.json()


def _load_policy():
    global _POLICY_CACHE
    path = str(POLICY)
    st = os.stat(path)
    sig = (path, st.st_mtime_ns, st.st_size)
    with _POLICY_CACHE_LOCK:
        if _POLICY_CACHE is not None and _POLICY_CACHE[0] == sig:
            return _POLICY_CACHE[1]
    parsed = json.loads(Path(path).read_text())
    with _POLICY_CACHE_LOCK:
        _POLICY_CACHE = (sig, parsed)
    return parsed


def _load_accounts_cached():
    global _ACCOUNTS_CACHE
    loader = worker.load_accounts
    if loader is not _ORIG_LOAD_ACCOUNTS:
        return loader()
    path = str(worker.ACCOUNTS_PATH)
    st = os.stat(path)
    sig = (path, st.st_mtime_ns, st.st_size)
    with _ACCOUNTS_CACHE_LOCK:
        if _ACCOUNTS_CACHE is not None and _ACCOUNTS_CACHE[0] == sig:
            return _ACCOUNTS_CACHE[1]
    accounts = loader(path)
    with _ACCOUNTS_CACHE_LOCK:
        _ACCOUNTS_CACHE = (sig, accounts)
    return accounts


def _invalidate_list_cache(account=None):
    with _LIST_CACHE_LOCK:
        if account is None:
            _LIST_CACHE.clear()
            return
        stale = [key for key in _LIST_CACHE if key[0] == account]
        for key in stale:
            del _LIST_CACHE[key]


def _list_cache_get(key):
    now = time.monotonic()
    with _LIST_CACHE_LOCK:
        entry = _LIST_CACHE.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at <= now:
            del _LIST_CACHE[key]
            return None
        return copy.deepcopy(value)


def _list_cache_set(key, value):
    now = time.monotonic()
    with _LIST_CACHE_LOCK:
        expired = [k for k, (exp, _v) in _LIST_CACHE.items() if exp <= now]
        for k in expired:
            del _LIST_CACHE[k]
        while len(_LIST_CACHE) >= LIST_CACHE_MAX_ENTRIES:
            oldest = next(iter(_LIST_CACHE))
            del _LIST_CACHE[oldest]
        _LIST_CACHE[key] = (now + LIST_CACHE_TTL_SECONDS, copy.deepcopy(value))


def provider(account, config, drafts):
    accounts = [a for a in _load_accounts_cached() if a.get("name") == account]
    if len(accounts) != 1:
        raise Error(409, "Account configuration unavailable")
    settings = {k: v for k, v in accounts[0].items()
                if k in ("name", "user", "host", "port", "ssl", "password")}
    settings.update(config)
    if config.get("provider", "imap") == "gmail":
        from gmail_actions import Gmail
        gmail_config = {k: settings[k] for k in ("name", "user", "client_id", "client_secret", "refresh_token")}
        fingerprint = digest(json.dumps(gmail_config, sort_keys=True))
        with _GMAIL_CACHE_LOCK:
            cached = _GMAIL_CACHE.get(account)
            if cached is not None and cached[0] == fingerprint:
                return cached[1]
            client = Gmail(gmail_config)
            _GMAIL_CACHE[account] = (fingerprint, client)
            return client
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


def _exception_chain(exc):
    chain, seen, current = [], set(), exc
    while current is not None and id(current) not in seen and len(chain) < 10:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ if current.__cause__ is not None else current.__context__
    return chain


def _http_status(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if type(status) is int else None


def _classify_list_error(exc):
    """Return (transient, upstream_status) for a read-only list failure.

    Classification inspects types, causes and numeric statuses only.
    Exception messages/bodies are never returned or logged: they can
    embed hosts, accounts or credentials. The single exception is the
    numeric code in gmail_actions' own fixed upstream message format,
    read internally and not exposed.
    """
    if isinstance(exc, Error):
        return False, None
    permanent = transient_types = gmail_upstream = ()
    try:
        from gmail_actions import (GmailConfigError, GmailConflictError,
                                   GmailIdentityMismatchError, GmailNotFoundError,
                                   GmailUpstreamError, GmailValidationError)
        from imap_actions import (FolderNotFoundError, IdentityMismatchError,
                                  InvalidIdentityError, ProviderError)
        permanent = (GmailConfigError, GmailConflictError, GmailIdentityMismatchError,
                     GmailNotFoundError, GmailValidationError, FolderNotFoundError,
                     IdentityMismatchError, InvalidIdentityError)
        transient_types = (GmailUpstreamError, ProviderError)
        gmail_upstream = (GmailUpstreamError,)
    except Exception:
        pass
    # Definitive configuration failures can arrive wrapped by a plain
    # provider error, so they are matched anywhere in the cause chain.
    extra = tuple(cls for cls in (getattr(worker, "DisallowedIMAPHostError", None),)
                  if isinstance(cls, type))
    try:
        from imapclient.exceptions import LoginError
        extra += (LoginError,)
    except Exception:
        pass
    permanent += extra
    if isinstance(exc, permanent):
        return False, _http_status(exc)
    chain = _exception_chain(exc)
    # First pass: definitive signals anywhere in the chain win over the
    # generic provider wrappers in the outer exceptions.
    for err in chain:
        if isinstance(err, permanent):
            return False, _http_status(err)
        status = _http_status(err)
        if status is not None:
            return status in TRANSIENT_HTTP_STATUSES, status
        if gmail_upstream and isinstance(err, gmail_upstream):
            match = re.search(r"\((\d{3})\)", str(err))
            status = int(match.group(1)) if match else getattr(err, "status", None)
            status = status if type(status) is int else None
            return status is None or status in TRANSIENT_HTTP_STATUSES, status
        if isinstance(err, requests.exceptions.RequestException):
            return True, None
        if isinstance(err, OSError):
            # socket timeouts, connection resets, DNS and TLS failures
            # all surface as OSError subclasses inside the providers.
            return True, None
    # Second pass: a bare provider wrapper (for example a mid-list
    # UIDVALIDITY change or a dropped IMAP connection) is transient.
    for err in chain:
        if transient_types and isinstance(err, transient_types):
            status = getattr(err, "status", None)
            return True, status if type(status) is int else None
    return False, None


def _retry_after_seconds(exc):
    for err in _exception_chain(exc):
        headers = getattr(getattr(err, "response", None), "headers", None)
        if headers is None:
            continue
        try:
            value = headers.get("Retry-After")
        except Exception:
            return None
        if value is None:
            return None
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return None  # HTTP-date form: fall back to the bounded backoff.
    return None


def _list_retry_delay(attempt, exc):
    delay = LIST_RETRY_DELAYS[min(attempt - 1, len(LIST_RETRY_DELAYS) - 1)] \
        if LIST_RETRY_DELAYS else 0.0
    retry_after = _retry_after_seconds(exc)
    if retry_after is not None:
        delay = max(delay, retry_after)
    return min(delay, LIST_RETRY_AFTER_MAX_SECONDS)


def _log_list_failure(stage, attempt, exc, outcome, upstream_status):
    chain = _exception_chain(exc)
    cause_type = type(chain[1]).__name__ if len(chain) > 1 else "-"
    message = ("mail list stage=%s attempt=%d/%d outcome=%s error_type=%s "
               "cause_type=%s upstream_status=%s")
    args = (stage, attempt, LIST_MAX_ATTEMPTS, outcome, type(exc).__name__,
            cause_type, upstream_status if upstream_status is not None else "-")
    if outcome == "exhausted":
        logger.error(message, *args)
    else:
        logger.warning(message, *args)


def _read_list_with_retry(stage, operation):
    """Run one read-only mailbox-list stage with bounded transient retries.

    Only inbox()'s provider listing and backend lookup (both idempotent
    reads) may route through here. Write actions never retry: an
    ambiguous write outcome stays with the existing journal handling.
    Exhausted transient failures become a safe 503; permanent failures
    propagate unchanged after a safe log line.
    """
    deadline = time.monotonic() + 12
    attempt = 0
    while True:
        attempt += 1
        try:
            return operation()
        except Error:
            raise
        except Exception as exc:
            transient, status = _classify_list_error(exc)
            if not transient:
                _log_list_failure(stage, attempt, exc, "permanent", status)
                raise
            delay = _list_retry_delay(attempt, exc)
            if attempt >= LIST_MAX_ATTEMPTS or time.monotonic() + delay >= deadline:
                _log_list_failure(stage, attempt, exc, "exhausted", status)
                raise Error(503, LIST_UNAVAILABLE_MESSAGE) from None
            _log_list_failure(stage, attempt, exc, "retry", status)
            time.sleep(delay)


def inbox(client, account, data, limit, gmail=False):
    cursor = data.get("before_uid")
    if cursor is not None:
        if gmail and isinstance(cursor, str) and cursor.startswith("gmail:") and 6 < len(cursor) <= 1030:
            cursor = cursor[6:]
        elif gmail or type(cursor) is not int or cursor <= 0:
            raise Error(400, "Invalid cursor")
    folder = field(data, "folder") if "folder" in data else "INBOX"
    page = _read_list_with_retry("mailbox", lambda: client.list(folder, limit, cursor))
    if isinstance(page, list):
        page = {"messages": page, "next_before_uid": page[-1]["uid"] if len(page) == limit else None}
    if gmail and page.get("next_before_uid"):
        page["next_before_uid"] = "gmail:" + str(page["next_before_uid"])
    messages = page["messages"]
    keys = [dict(folder=folder, uid=m["uid"], uidvalidity=str(m["uidvalidity"]),
                 message_id=worker.normalize_message_id(m.get("message_id"))) for m in messages]
    if messages:
        ids = _read_list_with_retry(
            "lookup", lambda: backend("lookup", account=account, messages=keys)["ids"])
        for message, mid in zip(messages, ids, strict=True):
            message["memory_id"] = str(mid) if mid is not None else None
            message.pop("message_id", None)
            message.pop("uidvalidity", None)
    return page


def _init_journal(db):
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("""CREATE TABLE IF NOT EXISTS actions (
        action_id TEXT PRIMARY KEY, actor TEXT, account TEXT, action TEXT, request_id TEXT,
        fingerprint TEXT, target TEXT, status TEXT, result TEXT, reversal TEXT, relocation TEXT, sync_attempts INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(actor, request_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_actions_account_target ON actions(account, target)")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_actions_relocation_pending
        ON actions(account, sync_attempts) WHERE relocation IS NOT NULL""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_actions_account ON actions(account)")
    db.commit()
    return db


def _close_journal_conn():
    global _JOURNAL_CONN, _JOURNAL_PATH
    conn = _JOURNAL_CONN
    _JOURNAL_CONN = None
    _JOURNAL_PATH = None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


@contextmanager
def _journal_conn():
    """Yield the process-scoped SQLite connection. Caller must hold JOURNAL_LOCK."""
    global _JOURNAL_CONN, _JOURNAL_PATH
    path = os.fspath(JOURNAL)
    if _JOURNAL_CONN is None or _JOURNAL_PATH != path:
        _close_journal_conn()
        conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
        try:
            _init_journal(conn)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        _JOURNAL_CONN = conn
        _JOURNAL_PATH = path
    conn = _JOURNAL_CONN
    try:
        yield conn
    except sqlite3.IntegrityError:
        if conn.in_transaction:
            try:
                conn.rollback()
            except Exception:
                _close_journal_conn()
        raise
    except sqlite3.DatabaseError:
        if conn.in_transaction:
            try:
                conn.rollback()
            except Exception:
                pass
        _close_journal_conn()
        raise
    except Exception:
        if conn.in_transaction:
            try:
                conn.rollback()
            except Exception:
                _close_journal_conn()
        raise


def journal():
    db = sqlite3.connect(JOURNAL, timeout=30)
    try:
        return _init_journal(db)
    except Exception:
        db.close()
        raise


def backup_journal():
    fd, tmp_path = tempfile.mkstemp(prefix="mail-journal-backup-", suffix=".sqlite")
    os.close(fd)
    try:
        os.chmod(tmp_path, 0o600)
        with closing(sqlite3.connect(tmp_path)) as dst:
            with JOURNAL_LOCK, _journal_conn() as src:
                src.backup(dst)
            mode_row = dst.execute("PRAGMA journal_mode=DELETE").fetchone()
            if not mode_row or str(mode_row[0]).lower() != "delete":
                raise Error(500, "Journal backup failed to switch to DELETE journal mode")
            check = dst.execute("PRAGMA integrity_check").fetchall()
            if check != [("ok",)]:
                raise Error(500, "Journal backup integrity check failed")
        return tmp_path
    except Exception:
        for path in (tmp_path, f"{tmp_path}-wal", f"{tmp_path}-shm", f"{tmp_path}-journal"):
            try:
                os.unlink(path)
            except OSError:
                pass
        raise


def _is_permanent_relocate_error(exc):
    response = getattr(exc, "response", None)
    return (isinstance(exc, requests.HTTPError)
            and getattr(response, "status_code", None) in PERMANENT_RELOCATE_STATUSES)


def _reconcile_one(account, action_id=None, claimed=False):
    # Active action_ids are tracked in _IN_FLIGHT_RELOCATIONS under JOURNAL_LOCK.
    # The journal lock is held only for short select/increment and completion
    # updates, never during backend I/O. A new move claims and syncs its own row.
    # Other passes rotate through failed updates, so an identity conflict cannot
    # starve subsequent messages.
    row_action_id = action_id if claimed else None
    try:
        with JOURNAL_LOCK, _journal_conn() as db:
            if action_id is not None:
                if not claimed and action_id in _IN_FLIGHT_RELOCATIONS:
                    return "empty"
                row = db.execute("""SELECT action_id, relocation FROM actions
                                    WHERE account=? AND relocation IS NOT NULL AND action_id=?
                                    LIMIT 1""",
                                 (account, action_id)).fetchone()
            else:
                if _IN_FLIGHT_RELOCATIONS:
                    marks = ",".join("?" for _ in _IN_FLIGHT_RELOCATIONS)
                    row = db.execute(f"""SELECT action_id, relocation FROM actions
                                         WHERE account=? AND relocation IS NOT NULL
                                         AND action_id NOT IN ({marks})
                                         ORDER BY sync_attempts, rowid LIMIT 1""",
                                     (account, *_IN_FLIGHT_RELOCATIONS)).fetchone()
                else:
                    row = db.execute("""SELECT action_id, relocation FROM actions
                                        WHERE account=? AND relocation IS NOT NULL
                                        ORDER BY sync_attempts, rowid LIMIT 1""",
                                     (account,)).fetchone()
            if not row:
                return "empty"
            row_action_id = row["action_id"]
            try:
                relocation_payload = json.loads(row["relocation"])
            except (json.JSONDecodeError, TypeError):
                relocation_payload = None
            if not isinstance(relocation_payload, dict):
                with db:
                    db.execute(
                        """UPDATE actions
                           SET sync_attempts=sync_attempts+1, status='sync_failed', relocation=NULL, reversal=NULL
                           WHERE action_id=?""",
                        (row_action_id,),
                    )
                return "sync_failed"
            with db:
                db.execute("UPDATE actions SET sync_attempts=sync_attempts+1 WHERE action_id=?",
                           (row_action_id,))
            if not claimed:
                _IN_FLIGHT_RELOCATIONS.add(row_action_id)
                claimed = True
        try:
            backend("relocate", **relocation_payload)
        except Exception as exc:
            if _is_permanent_relocate_error(exc):
                with JOURNAL_LOCK, _journal_conn() as db, db:
                    db.execute(
                        "UPDATE actions SET status='sync_failed', relocation=NULL, reversal=NULL WHERE action_id=?",
                        (row_action_id,))
                return "sync_failed"
            return "transient"
        with JOURNAL_LOCK, _journal_conn() as db, db:
            db.execute("UPDATE actions SET status='completed', relocation=NULL WHERE action_id=?",
                       (row_action_id,))
        return "completed"
    finally:
        if claimed and row_action_id is not None:
            with JOURNAL_LOCK:
                _IN_FLIGHT_RELOCATIONS.discard(row_action_id)


def reconcile(account, action_id=None, limit=None):
    # Background and explicit passes drain a bounded batch for one account,
    # clearing permanent failures and stopping on the first transient error.
    if action_id is not None:
        outcome = _reconcile_one(account, action_id)
        return "transient" if outcome == "transient" else None
    batch_limit = RECONCILE_BATCH_SIZE if limit is None else limit
    for _ in range(max(1, int(batch_limit))):
        outcome = _reconcile_one(account)
        if outcome == "transient":
            return "transient"
        if outcome == "empty":
            break
    return None


def reconcile_pending_accounts(limit=None):
    with JOURNAL_LOCK, _journal_conn() as db:
        accounts = [row[0] for row in db.execute(
            "SELECT DISTINCT account FROM actions WHERE relocation IS NOT NULL ORDER BY account")]
    for account in accounts:
        reconcile(account, limit=limit)


def trigger_reconcile():
    _RECONCILE_WAKE.set()


def _reconcile_loop(interval=None, stop_event=None, wake_event=None):
    sleep_seconds = RECONCILE_INTERVAL if interval is None else interval
    wake = _RECONCILE_WAKE if wake_event is None else wake_event
    while True:
        if stop_event is not None:
            deadline = time.monotonic() + sleep_seconds
            while not stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if wake.wait(min(remaining, 0.05)):
                    wake.clear()
                    break
            if stop_event.is_set():
                return
        else:
            if wake.wait(sleep_seconds):
                wake.clear()
        try:
            reconcile_pending_accounts()
        except Exception:
            pass


def start_reconciler(interval=None, stop_event=None, wake_event=None):
    thread = threading.Thread(
        target=_reconcile_loop,
        kwargs={"interval": interval, "stop_event": stop_event, "wake_event": wake_event},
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
            if result.get("reply_to_id"):
                item["memory_id"] = result["reply_to_id"]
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
            GmailIdentityMismatchError,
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
        except (DraftConfigError, GmailConfigError, GmailIdentityMismatchError,
                SubmissionNotStarted, GmailSubmissionNotStarted):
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


def write(actor, allowed, account, config, action, data):
    request_id = field(data, "request_id", 128)
    fingerprint = digest(json.dumps([action, data], sort_keys=True))
    with _REQUEST_LOCKS.acquire((actor, account, request_id)):
        reversal = current = expected = None
        undo_action_id = None
        mid = data.get("reply_to_id") if action == "draft" else data.get("memory_id")
        with JOURNAL_LOCK, _journal_conn() as db:
            old = db.execute("SELECT * FROM actions WHERE actor=? AND request_id=?", (actor, request_id)).fetchone()
            if old:
                if old["fingerprint"] == fingerprint and old["status"] == "completed":
                    return json.loads(old["result"])
                raise Error(409, "Request already recorded. Check history before taking further action.")
            if action == "undo":
                undo_action_id = field(data, "action_id")
                row = db.execute("SELECT * FROM actions WHERE account=? AND action_id=? AND reversal IS NOT NULL AND status='completed'",
                                 (account, undo_action_id)).fetchone()
                if not row or (actor != "dashboard" and row["actor"] != actor) or row["action"] not in allowed:
                    raise Error(409, "Action cannot be undone")
                mid, expected, reversal = json.loads(row["reversal"])
        if action == "undo":
            target = "memory:" + str(mid)
        elif action in ("move", "archive", "flag"):
            _validate_memory_id(mid)
            target = "memory:" + str(mid)
        elif action in ("send", "draft"):
            if action == "send" or "draft_id" in data:
                draft_id = canonical_draft_id(config, field(data, "draft_id", 1024))
                target = "draft:" + draft_id
                data = dict(data, draft_id=draft_id)
            else:
                target = None
        else:
            target = None

        relocation = None
        key = None
        result = None
        with (_TARGET_LOCKS.acquire((account, target)) if target else nullcontext()):
            if action == "undo":
                with JOURNAL_LOCK, _journal_conn() as db:
                    row = db.execute("SELECT * FROM actions WHERE account=? AND action_id=? AND reversal IS NOT NULL AND status='completed'",
                                     (account, undo_action_id)).fetchone()
                    if not row or (actor != "dashboard" and row["actor"] != actor) or row["action"] not in allowed:
                        raise Error(409, "Action cannot be undone")
                    mid, expected, reversal = json.loads(row["reversal"])
                    if db.execute("SELECT 1 FROM actions WHERE account=? AND target=? AND relocation IS NOT NULL",
                                  (account, target)).fetchone():
                        raise Error(409, "Mailbox location update pending")
                current = identity(account, mid)
                if current != expected:
                    raise Error(409, "Mailbox location changed")
            elif action in ("move", "archive", "flag"):
                with JOURNAL_LOCK, _journal_conn() as db:
                    if db.execute("SELECT 1 FROM actions WHERE account=? AND target=? AND relocation IS NOT NULL",
                                  (account, target)).fetchone():
                        raise Error(409, "Mailbox location update pending")
                current = identity(account, mid)
            elif mid is not None:
                current = identity(account, mid)
                memory_target = "memory:" + str(mid)
                with JOURNAL_LOCK, _journal_conn() as db:
                    if db.execute("SELECT 1 FROM actions WHERE account=? AND target=? AND relocation IS NOT NULL",
                                  (account, memory_target)).fetchone():
                        raise Error(409, "Mailbox location update pending")
            if action == "send":
                version = field(data, "version", 1024)
                with JOURNAL_LOCK, _journal_conn() as db:
                    if db.execute("SELECT 1 FROM actions WHERE account=? AND action='send' AND status <> 'rejected' AND target=?",
                                  (account, target)).fetchone():
                        raise Error(409, "Send already attempted for this draft")
                # Only a dashboard preview issues a matching short-lived approval challenge.
                data = dict(data, version=check_review(account, data["draft_id"], version))
            client = provider(account, config, action in ("draft", "send"))
            key = uuid.uuid4().hex
            try:
                with JOURNAL_LOCK, _journal_conn() as db, db:
                    if action == "send" and db.execute(
                            "SELECT 1 FROM actions WHERE account=? AND action='send' AND status <> 'rejected' AND target=?",
                            (account, target)).fetchone():
                        raise Error(409, "Send already attempted for this draft")
                    db.execute("""INSERT INTO actions(action_id,actor,account,action,request_id,fingerprint,target,status)
                                  VALUES(?,?,?,?,?,?,?,'pending')""",
                               (key, actor, account, action, request_id, fingerprint, target))
            except sqlite3.IntegrityError:
                raise Error(409, "Request already recorded. Check history before taking further action.") from None
            try:
                outcome = mutate(client, action, data, account, current, reversal) or {}
                result = {"status": "completed", "action_id": key}
                undo = relocation = None
                if action == "draft":
                    result.update(draft_id=outcome["draft_id"], version=outcome["version"])
                    if mid is not None:
                        result["reply_to_id"] = mid
                elif action == "send":
                    result["draft_retained"] = outcome.get("draft_deleted") is False
                else:
                    after = outcome["identity"]
                    if after != current:
                        relocation = json.dumps(dict(memory_id=mid, previous=current, **after))
                    if action != "undo" and outcome.get("undo"):
                        undo = json.dumps([mid, after, outcome["undo"]])
                with JOURNAL_LOCK:
                    with _journal_conn() as db, db:
                        db.execute("UPDATE actions SET reversal=NULL WHERE account=? AND target=?", (account, target))
                        db.execute("UPDATE actions SET status=?,result=?,reversal=?,relocation=? WHERE action_id=?",
                                   ("sync_pending" if relocation else "completed", json.dumps(result), undo, relocation, key))
                    if relocation:
                        _IN_FLIGHT_RELOCATIONS.add(key)
            except Exception as exc:
                with JOURNAL_LOCK, _journal_conn() as db, db:
                    db.execute("UPDATE actions SET status=? WHERE action_id=?",
                               ("rejected" if isinstance(exc, Error) else "uncertain", key))
                if isinstance(exc, Error):
                    raise
                raise Error(409, "Could not verify completion. Check mailbox and history before retrying.") from None
            finally:
                _invalidate_list_cache(account)

        if relocation:
            outcome = _reconcile_one(account, key, claimed=True)
            if outcome == "sync_failed":
                raise Error(409, "Mailbox changed, but the index could not be updated due to an identity conflict.")
            if outcome != "completed":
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
        with JOURNAL_LOCK, _journal_conn() as db:
            result = history(db, actor, names, limit)
        trigger_reconcile()
        return result
    account = field(data, "account")
    if action not in grants.get(account, ()) or (action == "send" and actor != "dashboard"):
        raise Error(403, "Access denied")
    config = policy["accounts"][account]
    if action == "list" and "reply_to_id" in data:
        from reply_checks import gmail_reply, imap_reply
        if "draft" not in grants[account]:
            raise Error(403, "Access denied")
        mid = _validate_memory_id(data["reply_to_id"])
        aliases = config.get("reply_aliases", [])
        if not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
            raise Error(409, "Invalid aliases")
        cfg_fp = digest(json.dumps(config, sort_keys=True, default=str))
        cache_key = (account, "reply", mid, tuple(sorted(aliases)), cfg_fp)
        cached = _list_cache_get(cache_key)
        if cached is not None:
            return cached
        try:
            current = identity(account, mid, complete=True)
        except Error as exc:
            if exc.status in (404, 409):
                return {"reply": {"blocked": "identity"}}
            raise
        if not re.fullmatch(r"[A-Za-z0-9._%+=@-]{1,255}", current["message_id"]):
            return {"reply": {"blocked": "identity"}}
        check = gmail_reply if config.get("provider") == "gmail" else imap_reply
        result = {"reply": check(provider(account, config, False), current, [account, *aliases])}
        _list_cache_set(cache_key, result)
        return result
    if action == "list":
        is_gmail = config.get("provider") == "gmail"
        folder = field(data, "folder") if "folder" in data else "INBOX"
        raw_cursor = data.get("before_uid")
        if raw_cursor is not None:
            if is_gmail and isinstance(raw_cursor, str) and raw_cursor.startswith("gmail:") and 6 < len(raw_cursor) <= 1030:
                cursor_key = raw_cursor
            elif is_gmail or type(raw_cursor) is not int or raw_cursor <= 0:
                raise Error(400, "Invalid cursor")
            else:
                cursor_key = raw_cursor
        else:
            cursor_key = None
        extra_filters = tuple(sorted(
            (k, json.dumps(v, sort_keys=True, default=str))
            for k, v in data.items()
            if k not in ("account", "limit", "folder", "before_uid")
        ))
        cfg_fp = digest(json.dumps(config, sort_keys=True, default=str))
        cache_key = (account, "list", folder, limit, cursor_key, extra_filters, cfg_fp)
        cached = _list_cache_get(cache_key)
        if cached is not None:
            return cached
        result = inbox(provider(account, config, False), account, data, limit, is_gmail)
        _list_cache_set(cache_key, result)
        return result
    if action == "preview":
        draft = canonical_draft_id(config, field(data, "draft_id", 1024))
        result = provider(account, config, True).preview(draft)
        # Use the stored draft even if it predates the journal or was edited
        # outside the dashboard. Never expose RFC Message-IDs to callers.
        parent = result.pop("reply_message_id", None)
        if actor == "dashboard":
            if parent is not None:
                mid = None
                if parent:
                    mid, = backend("lookup", account=account, messages=[{"message_id": parent}])["ids"]
                if mid is None:
                    result["reply_unavailable"] = True
                else:
                    result["reply_to_id"] = _validate_memory_id(str(mid))
            minute = str(int(time.time() // 60))
            version = result["version"]
            result["version"] = ".".join([minute, review(account, draft, version, minute), version])
        return result
    return write(actor, grants[account], account, config, action, data)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body_consumed = False
        try:
            policy = _load_policy()
            actor, grants = authenticate(self.headers.get("Authorization", ""), policy)
            has_transfer_encoding = bool(self.headers.get_all("Transfer-Encoding"))
            content_lengths = self.headers.get_all("Content-Length") or []
            length = int(self.headers.get("Content-Length", "0"))
            if self.path == "/backup":
                if actor != "dashboard":
                    raise Error(403, "Access denied")
                if not 0 <= length <= 262144:
                    raise Error(413, "Invalid request size")
                if length:
                    self.connection.settimeout(10)
                    raw_body = self.rfile.read(length)
                    if not has_transfer_encoding and len(content_lengths) <= 1 and len(raw_body) == length:
                        body_consumed = True
                elif not has_transfer_encoding and len(content_lengths) <= 1:
                    body_consumed = True
                tmp_path = backup_journal()
                try:
                    size = os.path.getsize(tmp_path)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Cache-Control", "private, no-store")
                    self.send_header("Content-Length", str(size))
                    if not body_consumed:
                        self.close_connection = True
                        self.send_header("Connection", "close")
                    self.end_headers()
                    with open(tmp_path, "rb") as snapshot:
                        while True:
                            chunk = snapshot.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                finally:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                return
            if not 0 < length <= 262144:
                raise Error(413, "Invalid request size")
            self.connection.settimeout(10)
            raw_body = self.rfile.read(length)
            if not has_transfer_encoding and len(content_lengths) <= 1 and len(raw_body) == length:
                body_consumed = True
            data = json.loads(raw_body)
            result = dispatch(self.path[1:], data, actor, grants, policy)
            body = json.dumps(result).encode()
            status = 200
        except Error as exc:
            status, body = exc.status, json.dumps({"detail": str(exc)}).encode()
        except json.JSONDecodeError:
            status, body = 400, b'{"detail":"Invalid JSON"}'
        except Exception as exc:
            # Safe diagnostics only: the action name and the exception
            # type. Messages can embed hosts, accounts or credentials.
            logger.warning("mail action failed action=%.32s error_type=%s",
                           self.path[1:].split("?", 1)[0], type(exc).__name__)
            status, body = 503, b'{"detail":"Mailbox unavailable. Check configuration and history."}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Length", str(len(body)))
        if not body_consumed:
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


def startup(stop_event=None):
    with JOURNAL_LOCK, _journal_conn() as db, db:
        db.execute("UPDATE actions SET status='uncertain' WHERE status='pending'")
    reconcile_pending_accounts()
    if stop_event is None:
        return start_reconciler()
    return start_reconciler(stop_event=stop_event)


def run_server(host="0.0.0.0", port=3121, stop_event=None, install_signals=True):
    stop_event = threading.Event() if stop_event is None else stop_event
    shutdown_signals = []
    prev_handlers = None

    def _handle_shutdown_signal(signum, _frame):
        shutdown_signals.append(signum)
        stop_event.set()
        _RECONCILE_WAKE.set()

    if install_signals:
        prev_handlers = (
            signal.signal(signal.SIGTERM, _handle_shutdown_signal),
            signal.signal(signal.SIGINT, _handle_shutdown_signal),
        )

    reconciler = None
    server = None
    watcher = None
    server_done = threading.Event()
    try:
        reconciler = startup(stop_event=stop_event)
        if not stop_event.is_set():
            server = ThreadingHTTPServer((host, port), Handler)

            def _watch_shutdown():
                stop_event.wait()
                if not server_done.is_set():
                    if shutdown_signals:
                        logger.info(
                            "Received signal %s; shutting down mail-actions...",
                            shutdown_signals[0],
                        )
                    server.shutdown()

            watcher = threading.Thread(
                target=_watch_shutdown,
                name="mail-actions-shutdown",
                daemon=True,
            )
            watcher.start()
            server.serve_forever()
    finally:
        server_done.set()
        stop_event.set()
        _RECONCILE_WAKE.set()
        if watcher is not None:
            watcher.join(timeout=5.0)
        if server is not None:
            server.server_close()
        if reconciler is not None:
            reconciler.join(timeout=5.0)
        with JOURNAL_LOCK:
            _close_journal_conn()
        if prev_handlers is not None:
            signal.signal(signal.SIGTERM, prev_handlers[0])
            signal.signal(signal.SIGINT, prev_handlers[1])


if __name__ == "__main__":
    os.umask(0o077)
    run_server()

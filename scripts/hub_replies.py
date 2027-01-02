"""Host-side intake of new indexed mail for the review-only Hermes draft job."""
from contextlib import closing
from datetime import datetime, timezone
from email.utils import getaddresses
import fcntl
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess

DAY = 86400
BATCH = 4
MAX_JOBS = 4000
MAX_ATTEMPTS = 5
STATUSES = ("created", "skipped", "retryable", "uncertain")
ADDRESS = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
SAFE_REF = re.compile(r"[A-Za-z0-9_.-]{1,128}")
COMMAND = [
    "docker", "exec", "-i", "-u", "hermes", "-w", "/opt/hermes",
    "-e", "PYTHONPATH=/opt/hermes", "hermes-agent", "/opt/hermes/.venv/bin/python",
    "/home/hermes/.hermes/scripts/personal_replies.py", "--events",
]
SCHEMA = """
CREATE TABLE IF NOT EXISTS reply_mailboxes(
 box TEXT PRIMARY KEY, floor REAL NOT NULL, last_turn INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS reply_jobs(
 box TEXT, mid TEXT, parent TEXT NOT NULL, received REAL NOT NULL, expires INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
 due REAL NOT NULL DEFAULT 0, draft TEXT, action TEXT, PRIMARY KEY(box,mid));
"""


def _hash(*values):
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _approved(path):
    policy = json.loads(path.read_text())
    accounts = policy["agents"].get("hermes-replies", {}).get("accounts", {})
    approved = {}
    for address, rights in accounts.items():
        if (address in policy["accounts"] and len(address) <= 256 and ADDRESS.fullmatch(address)
                and isinstance(rights, list) and {"accounts", "list", "draft"}.issubset(rights)
                and "send" not in rights):
            approved[_hash(address)] = address
    if len(approved) > 64:
        raise ValueError
    return approved


def _floors(db, boxes, stamp):
    # Commit first activation before asking the index. Never backfill on an
    # outage, policy change or later reactivation of a removed mailbox.
    with db:
        for box, in db.execute("SELECT box FROM reply_mailboxes").fetchall():
            if box not in boxes:
                db.execute("DELETE FROM reply_mailboxes WHERE box=?", (box,))
                db.execute("DELETE FROM reply_jobs WHERE box=?", (box,))
        db.executemany("INSERT OR IGNORE INTO reply_mailboxes(box,floor) VALUES(?,?)",
                       [(box, stamp) for box in boxes])
        db.execute("DELETE FROM reply_jobs WHERE expires<=?", (stamp,))
    return dict(db.execute("SELECT box,floor FROM reply_mailboxes"))


def _scan(sql, boxes, floors, stamp):
    # Re-read the active window to cover out-of-order commits, delayed indexing,
    # owner replies and withdrawals. Only hex and numeric values enter psql.
    limit = min(1000, MAX_JOBS // len(boxes))
    values = ",".join(
        f"(convert_from(decode('{name.encode().hex()}','hex'),'UTF8'),{max(stamp - DAY, floors[box]):.6f})"
        for box, name in boxes.items())
    lines = sql(f"""WITH approved(mailbox,lower_bound) AS (VALUES {values})
        SELECT row_to_json(recent) FROM (
            SELECT id,account,created_at,date,folder,left(sender,512) AS sender,
                   left(receiver,512) AS receiver,
                   left(message_id,256) AS message_id,left(in_reply_to,256) AS in_reply_to,
                   right(references_ids,512) AS references_ids,
                   row_number() OVER (PARTITION BY account ORDER BY created_at DESC,id DESC) AS position
            FROM memory_emails JOIN approved ON account=mailbox
            WHERE (lifecycle_status IS NULL OR lifecycle_status = 'active')
              AND created_at >= '{int(stamp - DAY)}'
              AND CASE WHEN created_at ~ '^[0-9]{{10}}([.][0-9]+)?$'
                  THEN created_at::double precision BETWEEN lower_bound AND {stamp:.6f}
                  ELSE false END
        ) recent WHERE position <= {limit + 1}""")
    candidates = {}
    replies = {}
    limited = set()
    invalid = 0
    owners = {a.casefold() for a in boxes.values()}
    for raw in lines:
        row = json.loads(raw)
        box = _hash(row["account"])
        if box not in boxes or row.get("lifecycle_status") not in (None, "active"):
            continue
        if row.get("position", 1) > limit:
            limited.add(box)
            continue
        try:
            mid = str(row["id"])
            indexed = float(row["created_at"])
            date = datetime.fromisoformat(row["date"].replace("Z", "+00:00"))
            received = (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
            if not re.fullmatch(r"[1-9][0-9]{0,9}", mid):
                raise ValueError
            floor = max(stamp - DAY, floors[box])
            if not (floor < indexed <= stamp and floor <= received <= stamp):
                continue
            folder = re.split(r"[/\.]", row["folder"].casefold())[-1].strip()
            addresses = getaddresses([row["sender"] or ""])
            if len(addresses) != 1 or not ADDRESS.fullmatch(addresses[0][1]):
                continue
            sender = addresses[0][1].casefold()
            if sender in owners:
                if sender == row["account"].casefold() and folder in {
                        "sent", "sent mail", "sent messages", "sent items", "all mail"}:
                    refs = (row.get("references_ids") or "").split()
                    parent = row.get("in_reply_to") or (refs[-1] if refs else "")
                    if parent:
                        # A forward to a different recipient is not an answer.
                        for _, recipient in getaddresses([row.get("receiver") or ""]):
                            tag = _hash(box, parent.strip("<>"), recipient.casefold())
                            replies[tag] = max(received, replies.get(tag, 0))
                continue
            token = (row.get("message_id") or "").strip("<>")
            if re.search(r"no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer-daemon|newsletter", sender):
                continue
            if folder in ("inbox", "all mail") and re.fullmatch(r"[A-Za-z0-9._%+=@-]{1,255}", token):
                candidates[box, mid] = (_hash(box, token, sender), received)
        except (ValueError, TypeError, AttributeError, KeyError, OverflowError, OSError):
            invalid += 1
    return candidates, replies, limited, invalid


def _reconcile(db, candidates, replies, limited, invalid):
    with db:
        keys = {tuple(row) for row in db.execute("SELECT box,mid FROM reply_jobs")}
        capacity = MAX_JOBS - len(keys)
        # Install candidates in mailbox rounds so a full queue cannot be
        # filled entirely by the first account in a large result.
        new = {}
        for box, mid in candidates.keys() - keys:
            new.setdefault(box, []).append(mid)
        for box, ids in new.items():
            ids.sort(key=lambda mid: (candidates[box, mid][1], mid))
        for _, box, mid in sorted((i, box, mid) for box, ids in new.items() for i, mid in enumerate(ids)):
            if capacity <= 0:
                limited.add(box)
                continue
            parent, received = candidates[box, mid]
            db.execute("""INSERT INTO reply_jobs(box,mid,parent,received,expires)
                          VALUES(?,?,?,?,?)""", (box, mid, parent, received, int(received) + DAY))
            capacity -= 1
        for job in db.execute("SELECT * FROM reply_jobs WHERE status NOT IN ('skipped','retired')").fetchall():
            key = job["box"], job["mid"]
            source = candidates.get(key)
            answered = replies.get(job["parent"], 0) >= job["received"]
            missing = not source and not invalid and job["box"] not in limited
            changed = source and source[0] != job["parent"]
            if answered or missing or changed:
                db.execute("UPDATE reply_jobs SET status='retired' WHERE box=? AND mid=?", key)


def _claim(db, candidates, stamp):
    rows = db.execute("""SELECT j.*,m.last_turn,
              row_number() OVER (PARTITION BY j.box ORDER BY
                 CASE WHEN j.due=0 THEN j.received ELSE j.due END,j.received,j.mid) AS turn
        FROM reply_jobs j JOIN reply_mailboxes m USING(box)
        WHERE j.status IN ('queued','retryable') AND j.due<=? AND j.expires>?
        ORDER BY turn,last_turn,j.box""", (stamp, stamp))
    jobs = [dict(r) for r in rows if (r["box"], r["mid"]) in candidates][:BATCH]
    if jobs:
        # A crash or transport timeout after this commit leaves a durable stop.
        # No SQLite write transaction spans the potentially slow Hermes call.
        with db:
            last = db.execute("SELECT max(last_turn) FROM reply_mailboxes").fetchone()[0]
            for order, job in enumerate(jobs, 1):
                db.execute("""UPDATE reply_jobs SET status='uncertain',attempts=attempts+1
                              WHERE box=? AND mid=?""", (job["box"], job["mid"]))
                db.execute("UPDATE reply_mailboxes SET last_turn=? WHERE box=?",
                           (last + order, job["box"]))
    return jobs


def _dispatch(events):
    try:
        result = subprocess.run(COMMAND, input=json.dumps({"events": events}).encode(),
                                capture_output=True, timeout=300)
    except OSError:
        return None
    # The Hermes batch contract permits replay on nonzero exit. Its own
    # pre-write ledger and request IDs fence any completed or uncertain items.
    if result.returncode:
        return None
    payload = json.loads(result.stdout.splitlines()[-1])
    rows = payload["results"]
    if not isinstance(rows, list) or len(rows) != len(events):
        raise ValueError
    for event, row in zip(events, rows):
        if row["id"] != event["id"] or row["status"] not in STATUSES:
            raise ValueError
    for status in STATUSES:
        if type(payload[status]) is not int or payload[status] != sum(r["status"] == status for r in rows):
            raise ValueError
    return rows


def _record(db, jobs, rows, stamp, metrics):
    if rows is None:
        metrics["dispatch_errors"] += 1
    with db:
        for job, row in zip(jobs, rows or [{"status": "retryable"}] * len(jobs)):
            status = row["status"]
            due = 0
            if status == "retryable":
                due = stamp + 60 * 2 ** job["attempts"]
                if job["attempts"] + 1 >= MAX_ATTEMPTS:
                    status = "failed"
            draft = row.get("draft_id")
            action = row.get("action_id")
            # Long IMAP draft handles aren't valid outcome refs. The mail
            # action ID can still locate them in history.
            if status != "created" or not isinstance(draft, str) or not SAFE_REF.fullmatch(draft):
                draft = None
            if status != "created" or not isinstance(action, str) or not SAFE_REF.fullmatch(action):
                action = None
            db.execute("""UPDATE reply_jobs SET status=?,due=?,draft=?,action=?
                          WHERE box=? AND mid=?""",
                       (status, due, draft, action, job["box"], job["mid"]))


def _finding(job):
    created = job["status"] == "created"
    evidence = ["emails:" + job["mid"]]
    if job["draft"]:
        evidence.append("draft:" + job["draft"])
    key = _hash(job["box"], job["mid"])
    title = "Review a saved email reply" if created else "Check whether a reply draft was saved"
    reason = ("Hermes saved a draft for your review. Nothing was sent." if created else
              "Draft creation could not be confirmed. Automatic retries are blocked.")
    step = ("Compare the draft with the original request before deciding whether to send." if created else
            "Check Mail history and Drafts before preparing another reply.")
    prepared = f"Original email {job['mid']}. {step}"
    if job["action"]:
        prepared += f" Mail history action {job['action']}."
    return dict(key=key, revision=_hash(key, job["status"], job["draft"], job["action"]),
                priority=3 if created else 4, title=title, reason=reason, next_step=step,
                evidence=evidence, prepared=prepared, expires=job["expires"])


def _snapshot(db, boxes, stamp, metrics):
    items = []
    for row in db.execute("SELECT * FROM reply_jobs WHERE expires>? ORDER BY received DESC,mid", (stamp,)):
        if row["box"] not in boxes:
            continue
        metrics[row["status"]] += 1
        if row["status"] in ("created", "uncertain"):
            items.append(_finding(row))
    limited = metrics["limited"] or metrics["invalid"] or len(items) > 500
    if limited:
        reason = "Some indexed mail could not be checked."
    elif metrics["uncertain"]:
        reason = "Check Mail history for unconfirmed draft attempts."
    elif metrics["failed"]:
        reason = "Some draft checks exhausted their retries. Review the original messages."
    elif metrics["dispatch_errors"]:
        reason = "Hermes could not complete this batch. Draft checks will retry."
    elif metrics["retryable"] or metrics["queued"]:
        reason = "Draft checks are queued."
    elif metrics["dispatched"]:
        reason = "Checked new email for review-only drafts."
    else:
        reason = "No new draft checks due."
    return dict(feed="replies", state="partial" if limited else "ok", reason=reason,
                metrics=metrics, items=items[:500])


def in_flight(home: Path):
    """True while another process is dispatching and will publish the result."""
    try:
        with (Path(home) / ".replies.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def collect(home: Path, *, now: datetime, sql, dispatch: bool = True):
    """Return one bounded snapshot. Passive calls never advance intake."""
    if now.tzinfo is None:
        raise ValueError("An aware timestamp is required")
    stamp = now.timestamp()
    home = Path(home)
    path = home / "state/outcomes.sqlite"
    metrics = dict.fromkeys((*STATUSES, "accounts", "queued", "retired", "failed", "dispatched",
                             "candidates", "invalid", "limited", "dispatch_errors"), 0)

    def unavailable(state, reason):
        return dict(feed="replies", state=state, reason=reason, metrics=metrics, items=[])

    try:
        policy = home / "mail/policy.json"
        if not policy.is_file():
            return unavailable("unconfigured", "No reply policy is configured.")
        boxes = _approved(policy)
        metrics["accounts"] = len(boxes)
        if not dispatch:
            if not boxes or not path.is_file():
                return unavailable("unconfigured", "Draft checks have not started.")
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='reply_jobs'").fetchone():
                    return unavailable("unconfigured", "Draft checks have not started.")
                return _snapshot(db, boxes, stamp, metrics)
        with (home / ".replies.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with closing(sqlite3.connect(path, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                db.executescript(SCHEMA)
                floors = _floors(db, boxes, stamp)
                if not boxes:
                    return unavailable("unconfigured", "No mailbox is approved for reply drafts.")
                candidates, replies, limited, invalid = _scan(sql, boxes, floors, stamp)
                _reconcile(db, candidates, replies, limited, invalid)
                metrics.update(candidates=len(candidates), limited=len(limited), invalid=invalid)
                jobs = _claim(db, candidates, stamp)
                if not jobs:
                    return _snapshot(db, boxes, stamp, metrics)
            metrics["dispatched"] = len(jobs)
            events = [dict(id=job["mid"], account=boxes[job["box"]]) for job in jobs]
            rows = None
            uncertain = False
            try:
                rows = _dispatch(events)
            except (subprocess.TimeoutExpired, ValueError, TypeError, KeyError, IndexError, RecursionError):
                # The caller cannot determine which writes occurred. Keep the stop.
                metrics["dispatch_errors"] += 1
                uncertain = True
            with closing(sqlite3.connect(path, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                if not uncertain:
                    _record(db, jobs, rows, stamp, metrics)
                return _snapshot(db, boxes, stamp, metrics)
    except BlockingIOError:
        return unavailable("partial", "A draft check is already running.")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, RecursionError,
            sqlite3.Error, subprocess.SubprocessError):
        return unavailable("offline", "Draft intake unavailable. Check the mail policy, index and queue.")

"""Build review-only work and Radar snapshots from the host's local stores."""

from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3

import radar
import work_items


WEEK = 7 * 86400
MAX_ROWS = 5000
MAX_ITEMS = 500
ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
SOURCE = re.compile(r"(?:emails|documents|obsidian|agent|code|calendar|contacts):[A-Za-z0-9_.-]{1,128}")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
PRIVATE = re.compile(r"password|private key|api[_ -]?key|bearer\s|access[_ -]?token|https?://\S+\?", re.I)
NOISE = re.compile(
    r"\b(?:tests?|testing|fixtures?|samples?|examples?|templates?|unsubscribe|newsletter|"
    r"marketing|webinar|sign up|automated message|do not reply)\b|\.(?:py|js|ts|go|rs)\b", re.I
)
PROMISE = re.compile(r"^(?:i|we)(?:['’]ll| will| shall| am going to| are going to)\s", re.I)
ERRORS = (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError)


@contextmanager
def _read(path):
    # mode=ro also prevents accidentally initializing a missing or old database.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        yield db


def _text(value, limit):
    text = " ".join(CONTROL.sub(" ", value or "").split())
    return "" if PRIVATE.search(text) else text[:limit]


def _refs(*entries):
    refs = []
    for entry in entries:
        if isinstance(entry, dict):
            entry = f"{entry.get('category')}:{entry.get('id')}"
        if isinstance(entry, str) and SOURCE.fullmatch(entry) and entry not in refs:
            refs.append(entry)
    return refs


def _revision(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def _work_rows(path):
    with _read(path) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(f"""
            SELECT id, kind, title, due_date, status, next_step, metadata_json, evidence_json, updated_at
            FROM work_items WHERE status NOT IN ({work_items._BRIEF_TERMINAL_STATUSES_SQL})
            ORDER BY due_date IS NULL, due_date, id LIMIT ?
        """, (MAX_ROWS + 1,)).fetchall()
        records = [dict(row, metadata=json.loads(row["metadata_json"])) for row in rows]
        if any(not isinstance(row["metadata"], dict) for row in records):
            raise ValueError("invalid work metadata")
        return records


def _work_item(row, accepted, today):
    meta = row["metadata"]
    radar_id = meta.get("radar_id")
    card = accepted.get(radar_id) if isinstance(radar_id, str) else None
    direction = meta.get("direction")
    if not ID.fullmatch(row["id"]):
        raise ValueError("invalid work ID")
    due = date.fromisoformat(row["due_date"][:10]).isoformat() if row["due_date"] else None
    blocked = row["status"] == "blocked"
    title = _text(row["title"], 300) or "Review tracked work"
    step = _text(row["next_step"], 700)
    event = None
    if card and meta.get("radar_revision") and card["revision"] != meta["radar_revision"]:
        amendment = card.get("amendment")
        if amendment in ("completed", "cancelled"):
            event = amendment
        elif amendment == "updated" and card.get("due_date") != due:
            event = "updated"

    if event == "cancelled":
        priority = 5
        reason = "The linked conversation suggests this commitment was cancelled."
        step = "Verify the cancellation before closing or changing the tracked work."
    elif event == "completed":
        priority = 4
        reason = "The linked conversation reports progress that may complete this work."
        step = "Check the result against the original request before marking work complete."
    elif event == "updated":
        priority = 4
        proposed = card.get("due_date") or "no date"
        reason = f"The linked conversation suggests a different deadline ({proposed})."
        step = "Check the latest evidence and confirm the date before updating the tracked work."
    elif due and due <= today:
        event = "overdue" if due < today else "due today"
        priority = 5 if blocked or due < today else 4
        subject = "A response you are waiting for" if direction == "waiting" else "This work"
        reason = f"{subject} is {event}." + (" The work is blocked." if blocked else "")
        step = step or ("Review the blocker." if blocked else "Check progress and confirm the next step.")
    elif blocked:
        priority, event = 3, "blocked"
        reason = "This work is blocked."
        step = step or "Identify who can remove the blocker."
    elif row["kind"] == "objective" and row["status"] in ("open", "active", "in_progress", "pending"):
        if due and (date.fromisoformat(due) - date.fromisoformat(today)).days <= 3:
            priority, event = 3, "approaching"
            reason = f"This goal is due on {due}."
        elif (date.fromisoformat(today) - date.fromisoformat(row["updated_at"][:10])).days >= 7:
            priority, event = 2, "review-" + row["updated_at"][:10]
            reason = "The goal has no recorded update in a week. Progress outside the Hub is unknown."
        else:
            return None
        step = step or "Choose one next action, update the date or close the goal."
    else:
        return None

    evidence = ["work:" + row["id"]]
    if card:
        evidence.append("radar:" + radar_id)
    evidence += _refs(*(reversed(card["evidence"]) if card else []), *json.loads(row["evidence_json"]))
    # Do not re-alert on an unrelated work edit, a new copy of the same mail, or another overdue day.
    revision = _revision(event, due, blocked, direction, card.get("due_date") if event == "updated" else None)
    item = dict(key=row["id"], work_id=row["id"], title=title, priority=priority, reason=reason,
                next_step=step, due_date=due, revision=revision, evidence=evidence[:20])
    if isinstance(meta.get("project"), str) and _text(meta["project"], 150):
        item["project"] = _text(meta["project"], 150)
    return item


def _pending(db, now):
    # Exclude old imports even if the scan itself ran today. Unscoped legacy
    # suggestions, code, and bare TODOs remain available through the normal Inbox.
    rows = db.execute("""
        SELECT i.id, i.title, i.created_at, i.intent,
               json_group_array(json_array(e.category,e.source_id,e.source_title))
        FROM radar_items i JOIN radar_evidence e ON i.id=e.item_id
        WHERE i.status='needs_review' AND i.kind='commitment' AND i.scope!=''
          AND i.created_at BETWEEN ? AND ?
        GROUP BY i.id
        HAVING min(e.category='emails' AND e.subscription_id IS NULL)
        ORDER BY i.created_at DESC, i.id LIMIT ?
    """, (now - WEEK, now, MAX_ROWS + 1)).fetchall()
    items = []
    for key, title, created, raw, sources in rows[:MAX_ROWS]:
        intent = json.loads(raw)
        at = intent.get("_at")
        # Older Radar rows only distinguish source time when it differs from scan time.
        if (not isinstance(at, int) or not intent.get("_dated", at != created)
                or not now - WEEK < at <= now or not intent.get("account")
                or not intent.get("_counterparty") or not ID.fullmatch(key)):
            continue
        due = intent.get("due_date")
        promise = PROMISE.match(title) and radar._COMMITMENT.match(title)
        if not promise and not (due and radar._REQUEST.match(title)):
            continue
        evidence = json.loads(sources)
        if NOISE.search(title) or any(NOISE.search(source[2]) for source in evidence):
            continue
        refs = _refs(*(f"{category}:{sid}" for category, sid, _ in evidence))
        title = _text(title, 300)
        if not title or not refs:
            continue
        waiting = intent.get("direction") == "waiting"
        reason = ("Mail suggests you are waiting on someone else." if waiting else
                  "Mail suggests you may have an action to take.")
        items.append(dict(
            key=key, revision=_revision(title, due, waiting), title=title, reason=reason,
            next_step="Review the owner, next step and date in Inbox before accepting.",
            priority=2, due_date=due, expires=at + WEEK, evidence=["radar:" + key, *refs[:19]],
        ))
    return items, len(rows)


def _snapshot(feed, items, count, *, offline=False, incomplete=False, reason=None):
    incomplete = incomplete or count > MAX_ROWS or len(items) > MAX_ITEMS
    state = "offline" if offline else "partial" if incomplete else "ok"
    if reason is None:
        reason = {"ok": "", "offline": "Local store unavailable.",
                  "partial": "Some records or linked evidence could not be checked."}[state]
    items.sort(key=lambda item: -item["priority"])
    return dict(feed=feed, state=state, reason=reason, items=items[:MAX_ITEMS],
                metrics=dict(scanned=min(count, MAX_ROWS), matches=len(items)))


def collect(home: Path, *, now: datetime):
    """Read local snapshots. Only the caller can publish, and review never writes work."""
    if now.tzinfo is None:
        raise ValueError("now must include a time zone")
    now = now.astimezone(timezone.utc)
    state = home / "state"
    try:
        rows = _work_rows(state / "work.sqlite")
    except ERRORS:
        rows = None

    linked = [rid for row in (rows or [])[:MAX_ROWS]
              if isinstance(rid := row["metadata"].get("radar_id"), str) and ID.fullmatch(rid)]
    accepted = {}
    try:
        with _read(state / "radar.sqlite") as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if 2 <= version <= radar._SCHEMA_VERSION:
                accepted = radar.accepted_updates(db, linked)
                pending, count = _pending(db, int(now.timestamp()))
                inbox = _snapshot("radar", pending, count)
            elif version == 1:
                db.execute("SELECT 1 FROM radar_items LIMIT 1").fetchone()
                accepted = radar.accepted_updates(db, linked)
                inbox = _snapshot(
                    "radar", [], 0, incomplete=True,
                    reason=(
                        "Radar store is on schema v1; run scripts/pilot-setup.py or radar.migrate "
                        f"to upgrade to schema v{radar._SCHEMA_VERSION} for pending commitment checks."
                    ),
                )
            elif version > radar._SCHEMA_VERSION:
                inbox = _snapshot(
                    "radar", [], 0, offline=True,
                    reason=(
                        f"Radar store uses unsupported schema v{version}; "
                        f"schema v{radar._SCHEMA_VERSION} is required."
                    ),
                )
            else:
                has_radar = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='radar_items'"
                ).fetchone()
                reason = (
                    f"Radar store uses unsupported schema v{version}; "
                    f"migrate to schema v{radar._SCHEMA_VERSION}."
                    if has_radar else None
                )
                inbox = _snapshot("radar", [], 0, offline=True, reason=reason)
    except ERRORS:
        inbox = _snapshot("radar", [], 0, offline=True)

    items = []
    incomplete = bool(linked and inbox["state"] == "offline")
    for row in (rows or [])[:MAX_ROWS]:
        try:
            item = _work_item(row, accepted, now.date().isoformat())
            if item:
                items.append(item)
        except ERRORS:
            incomplete = True
    work = _snapshot("work", items, len(rows or []), offline=rows is None, incomplete=incomplete)
    return [work, inbox]

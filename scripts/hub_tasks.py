"""Opt-in local Mindwtr task observations for the personal outcomes worker."""

from contextlib import closing
from datetime import date, datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from zoneinfo import ZoneInfo


MAX_ITEMS = 100
MAX_OUTPUT = 1024 * 1024
SAFE_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
TERMINAL = {"done", "completed", "complete", "closed", "cancelled", "canceled",
            "archived", "accepted", "decided", "rejected"}
INVALID = (ValueError, TypeError, KeyError, OverflowError, RecursionError, AttributeError)

# This program is a constant, including the directory and file selection.
# Do not transmit the namespace, sync document, settings, notes or contacts.
READER = r"""
import { openSync, fstatSync, readSync, closeSync, readdirSync, constants } from "node:fs";
try {
    const files = [...new Bun.Glob('*.json').scanSync('cloud_data')];
    // A glob can omit dotfiles and symlinks. Never guess among namespaces.
    const roots = readdirSync("cloud_data").filter(name => /\.json$/i.test(name));
    if (files.length !== 1 || roots.length !== 1 || files[0] !== roots[0] ||
        !/^[a-f0-9]{64}\.json$/.test(files[0])) process.exit(1);
    const fd = openSync("cloud_data/" + files[0], constants.O_RDONLY | constants.O_NOFOLLOW);
    const stat = fstatSync(fd);
    if (!stat.isFile() || stat.size > 8 * 1024 * 1024) process.exit(1);
    const data = Buffer.alloc(stat.size + 1);
    const n = readSync(fd, data, 0, data.length, 0);
    closeSync(fd);
    if (n !== stat.size) process.exit(1);
    const doc = JSON.parse(data.toString("utf8", 0, n));
    if (!Array.isArray(doc.tasks) || !Array.isArray(doc.projects)) process.exit(1);
    const inactive = new Set(doc.projects.filter(p =>
        p.deletedAt || p.cancelledAt || p.status === "archived" || p.status === "someday"
    ).map(p => p.id));
    const rows = [];
    for (const t of doc.tasks) {
        if (t.deletedAt || t.purgedAt || t.completedAt || t.cancelledAt || t.archivedAt ||
            t.projectArchivedAt || inactive.has(t.projectId) || t.taskMode === "list" ||
            t.suppressMindwtrReminders || ["done","archived","reference","someday"].includes(t.status))
            continue;
        if (!["inbox","next","waiting"].includes(t.status)) process.exit(1);
        if (!t.dueDate && t.status !== "waiting") continue;
        if (typeof t.id !== "string" || !/^[a-zA-Z0-9_.-]{1,128}$/.test(t.id) ||
            typeof t.title !== "string" || !t.title.trim()) process.exit(1);
        for (const field of [t.dueDate, t.startTime, t.reviewAt, t.updatedAt]) {
            if (field != null && (typeof field !== "string" || field.length > 64)) process.exit(1);
        }
        const row = {id: t.id, title: t.title.slice(0, 300), status: t.status,
                     dueDate: t.dueDate, startTime: t.startTime};
        if (t.status === "waiting") {
            row.reviewAt = t.reviewAt;
            if (!t.reviewAt) row.updatedAt = t.updatedAt;
        }
        rows.push(row);
    }
    const result = JSON.stringify(rows);
    if (Buffer.byteLength(result) > 1024 * 1024) process.exit(1);
    process.stdout.write(result);
} catch { process.exit(1); }
"""


def _read():
    raw = subprocess.run(
        ["docker", "exec", "mindwtr-cloud", "bun", "-e", READER],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=12,
    ).stdout
    if len(raw) > MAX_OUTPUT:
        raise ValueError
    rows = json.loads(raw)
    if not isinstance(rows, list):
        raise ValueError
    return rows


def _title(text):
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]", " ", text)
    text = re.sub(r"(?i)(?:https?://|www\.)\S+|\S+@\S+", "[private]", text)
    return " ".join(text.split())[:300]


def _trusted(path):
    links, titles = set(), set()
    if not path.exists():
        return links, titles
    with closing(sqlite3.connect(path.absolute().as_uri()+"?mode=ro", uri=True, timeout=2)) as db:
        for title, due, status, evidence, metadata in db.execute(
            "SELECT title,due_date,status,evidence_json,metadata_json FROM work_items"
        ):
            if status not in TERMINAL:
                titles.add((_title(title).casefold(), due[:10] if due else None))
            for ref in json.loads(evidence):
                if isinstance(ref, dict):
                    ref = f"{ref.get('category')}:{ref.get('id')}"
                if isinstance(ref, str) and ref.startswith(("task:", "mindwtr:")):
                    links.add(ref.partition(":")[2])
            meta = json.loads(metadata)
            for field in ("mindwtr_id", "mindwtr_task_id"):
                if field in meta:
                    links.add(str(meta[field]))
    return links, titles


def _instant(value, zone, *, end=False):
    if not value:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return datetime.combine(date.fromisoformat(value), time.max if end else time.min, zone)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(zone) if parsed.tzinfo else parsed.replace(tzinfo=zone)


def _candidate(row, now):
    title = _title(row["title"])
    status = row["status"]
    if not title or status not in ("next", "inbox", "waiting"):
        raise ValueError
    zone = now.tzinfo
    start = _instant(row.get("startTime"), zone)
    due = _instant(row.get("dueDate"), zone, end=True)
    review = _instant(row.get("reviewAt"), zone)
    if start and start > now:
        return
    waiting = status == "waiting"
    due_date = due.date().isoformat() if due else None
    if due and due < now:
        kind, priority = "overdue", 5
        reason = f"Overdue in Mindwtr since {due_date}."
    elif due and (due.date()-now.date()).days <= 3:
        kind, priority = "due_soon", 4 if due.date() == now.date() else 3
        reason = f"Due in Mindwtr on {due_date}."
    elif waiting:
        if review:
            if review > now:
                return
            reason = f"Mindwtr follow-up scheduled for {review.date()}."
        else:
            updated = _instant(row.get("updatedAt"), zone)
            if not updated or updated > now-timedelta(days=7):
                return
            reason = "Waiting in Mindwtr without an update for at least seven days."
        kind, priority = "waiting", 2
    else:
        return
    if waiting:
        if kind != "waiting":
            reason = "Waiting for a response. " + reason
        step = "Check for a reply before following up or setting the next review date."
        prepared = f"Follow-up draft\n\nCould you share an update on “{title}” and when I can expect the next step?"
    else:
        step = "Check progress in Mindwtr and complete the next action or revise the due date."
        prepared = f"{title}\n{reason}\n\nConfirm what remains, choose the next action and reserve time for it."
    revision = hashlib.sha256(json.dumps(
        [title, status, row.get("dueDate"), row.get("reviewAt")], ensure_ascii=False
    ).encode()).hexdigest()[:32]
    return kind, dict(
        key=row["id"], title=title, reason=reason, next_step=step,
        due_date=due_date, priority=priority, prepared=prepared,
        evidence=["task:" + row["id"]], revision=revision, expires=int(now.timestamp()) + 7200,
    )


def collect(home: Path, *, now: datetime):
    """Build a single publish snapshot, without creating work or touching task state."""
    if now.tzinfo is None:
        raise ValueError("An aware timestamp is required")
    metrics = dict(candidates=0, overdue=0, due_soon=0, waiting=0, linked=0, limited=0)

    def snapshot(state, reason, items=None):
        return dict(feed="tasks", state=state, reason=reason, metrics=metrics, items=items or [])

    marker = home / "mindwtr.enabled"
    if marker.is_symlink() or not marker.is_file():
        return snapshot("unconfigured", "Local Mindwtr review is disabled.")
    try:
        now = now.astimezone(ZoneInfo(os.getenv("HUB_CALENDAR_TZ") or "America/Phoenix"))
        rows = _read()
    except (OSError, subprocess.SubprocessError, *INVALID):
        return snapshot("offline", "A single readable Mindwtr snapshot could not be verified.")
    metrics["candidates"] = len(rows)
    if not rows:
        return snapshot("ok", "No dated or waiting Mindwtr tasks.")
    try:
        links, titles = _trusted(home / "state" / "work.sqlite")
    except (OSError, sqlite3.Error, *INVALID):
        return snapshot("partial", "Unable to check existing work for duplicates.")
    items = []
    seen = set()
    try:
        for row in rows:
            sid = row["id"]
            if not SAFE_ID.fullmatch(sid) or sid in seen:
                raise ValueError
            seen.add(sid)
            candidate = _candidate(row, now)
            if not candidate:
                continue
            kind, item = candidate
            title = item["title"].casefold()
            if sid in links or (title, item["due_date"]) in titles or (title, None) in titles:
                metrics["linked"] += 1
                continue
            items.append(item)
            metrics[kind] += 1
    except INVALID:
        return snapshot("partial", "Mindwtr task identities or dates could not be verified.")
    items.sort(key=lambda item: (-item["priority"], item["due_date"] or "9999-12-31", item["key"]))
    if len(items) > MAX_ITEMS:
        metrics["limited"] = 1
        return snapshot("partial", "More Mindwtr tasks matched than fit in one review.", items[:MAX_ITEMS])
    return snapshot("ok", "Open Mindwtr tasks due within three days or ready for follow-up.", items)

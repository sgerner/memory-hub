#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["vobject==0.9.12"]
# ///
"""Incremental calendar and address-book import from local exports."""
import argparse
import fcntl
from functools import cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys

import vobject

ROOT = Path(__file__).resolve().parent
MAX_INGEST_ITEMS = 100
MAX_INGEST_BYTES = 400 * 1024
_INGEST_ENVELOPE_BYTES = len(
    json.dumps({"action": "ingest", "args": {"items": []}}, ensure_ascii=False).encode("utf-8")
)
_FORGET_ENVELOPE_BYTES = len(
    json.dumps({"action": "forget", "args": {"items": []}}, ensure_ascii=False).encode("utf-8")
)


def _ingest_batches(pending, max_items=None, max_bytes=None, envelope_bytes=None):
    if max_items is None:
        max_items = MAX_INGEST_ITEMS
    if max_bytes is None:
        max_bytes = MAX_INGEST_BYTES
    if envelope_bytes is None:
        envelope_bytes = _INGEST_ENVELOPE_BYTES
    batch_items = []
    batch_rows = []
    batch_bytes = envelope_bytes
    for item, row in pending:
        item_bytes = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
        added_bytes = item_bytes + (2 if batch_items else 0)
        if batch_items and (len(batch_items) >= max_items or batch_bytes + added_bytes > max_bytes):
            yield batch_items, batch_rows
            batch_items = []
            batch_rows = []
            batch_bytes = envelope_bytes
            added_bytes = item_bytes
        batch_items.append(item)
        batch_rows.append(row)
        batch_bytes += added_bytes
    if batch_items:
        yield batch_items, batch_rows


def _forget_batches(pending, max_items=None, max_bytes=None):
    return _ingest_batches(
        pending,
        max_items=max_items,
        max_bytes=max_bytes,
        envelope_bytes=_FORGET_ENVELOPE_BYTES,
    )


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def records(content, source):
    for component in vobject.readComponents(content):
        if component.name not in ("VCALENDAR", "VCARD"):
            raise ValueError("Expected a calendar or contact export")
        calendar = component.name == "VCALENDAR"
        objects = component.contents.get("vevent", []) if calendar else [component]
        exceptions = {}
        for event in objects:
            if calendar and "recurrence-id" in event.contents and "uid" in event.contents:
                occurrence = event.contents["recurrence-id"][0].value
                exceptions.setdefault(str(event.uid.value), []).append(occurrence.isoformat())
        for obj in objects:
            def values(key):
                return [str(field.value).removeprefix("mailto:").removeprefix("MAILTO:")
                        for field in obj.contents.get(key, [])]
            def first(key):
                return next(iter(values(key)), "")
            category = "calendar" if calendar else "contacts"
            title = first("summary" if calendar else "fn") or "Untitled"
            uid = first("uid") or first("email")
            if not uid:
                raise ValueError("Missing stable UID or email")
            identifier = digest([source, category, uid, first("recurrence-id")])
            ref = dict(category=category, id=identifier)
            if first("status").upper() == "CANCELLED":
                yield ref, None
                continue
            fields = ("location", "description", "organizer", "attendee") if calendar else (
                "email", "tel", "org", "title", "note")
            lines = []
            if calendar:
                # Keep timing fields ahead of untrusted free text, even when
                # Atlas truncates a long event description.
                keys = ("dtstart", "dtend", "rrule", "sequence", "transp", "status")
                lines = [f"{k}: {v}" for k in keys for v in values(k)]
                if "dtstart" in obj.contents:
                    params = obj.dtstart.params
                    zones = params.get("X-VOBJ-ORIGINAL-TZID") or params.get("TZID")
                    if zones:
                        lines.append(f"tzid: {zones[0]}")
                if "duration" in obj.contents:
                    lines.append(f"duration: {int(obj.duration.value.total_seconds())}")
                excluded = [dt.isoformat() for line in obj.contents.get("exdate", [])
                            for dt in line.value]
                if not first("recurrence-id"):
                    excluded.extend(exceptions.get(str(obj.uid.value), []))
                if excluded:
                    lines.append("exdate: " + ",".join(sorted(set(excluded))))
                if "rdate" in obj.contents or "exrule" in obj.contents or sum(map(len, lines)) > 5000:
                    lines.insert(0, "unsupported: recurrence")
            lines.extend(f"{k}: {v}" for k in fields for v in values(k))
            text = "\n".join(lines)
            people = values("attendee") + values("organizer") if calendar else [title]
            item = dict(**ref, title=title[:160], text=(text or title)[:6000], people=people[:12])
            if calendar and first("dtstart"):
                item["occurred_at"] = obj.dtstart.value.isoformat()
            yield ref, item


def _load_agent_module():
    spec = importlib.util.spec_from_file_location("hub_agent", ROOT / "hub-agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_AGENT = _load_agent_module()
HubError = _AGENT.HubError


@cache
def _get_client(url, token):
    return _AGENT.HubClient(url, token)


def post(action, item):
    url = (os.environ.get("HUB_AGENT_URL") or "").strip() or _AGENT.DEFAULT_URL
    token = _AGENT.get_token(os.environ)
    return _get_client(url, token).call_tool("atlas", action, item)


def sync(db, source, content, prune, send=post):
    db.execute("""CREATE TABLE IF NOT EXISTS exports(
        source TEXT, category TEXT, id TEXT, checksum TEXT, PRIMARY KEY(source,category,id))""")
    entries = list(records(content, source))
    previous = {(cat, mid): checksum for cat, mid, checksum in db.execute(
        "SELECT category,id,checksum FROM exports WHERE source=?", (source,))}
    changes = 0
    seen = set()
    for ref, item in entries:
        key = ref["category"], ref["id"]
        if key in seen:
            raise ValueError("Duplicate export identity")
        seen.add(key)
    pending_ingests = []
    cancelled = []
    for ref, item in entries:
        key = ref["category"], ref["id"]
        old = previous.pop(key, None)
        if item is None:
            if old is None:
                continue
            cancelled.append((ref, (source, *key)))
        else:
            checksum = digest(item)
            if old == checksum:
                continue
            pending_ingests.append((item, (source, *key, checksum)))

    def delete_checkpoint(rows):
        nonlocal changes
        db.executemany(
            "DELETE FROM exports WHERE source=? AND category=? AND id=?",
            rows,
        )
        db.commit()
        changes += len(rows)

    def forget(pending):
        for batch_items, batch_rows in _forget_batches(pending):
            if len(batch_items) == 1:
                send("forget", batch_items[0])
                delete_checkpoint(batch_rows)
                continue
            try:
                send("forget", {"items": batch_items})
            except HubError as exc:
                if exc.status != 422:
                    raise
                # One invalid item or an older gateway rejects the batch. Send
                # singly so succeeded items are still checkpointed.
                for ref, row in zip(batch_items, batch_rows):
                    send("forget", ref)
                    delete_checkpoint([row])
            else:
                delete_checkpoint(batch_rows)

    def checkpoint(rows):
        nonlocal changes
        db.executemany("INSERT OR REPLACE INTO exports VALUES(?,?,?,?)", rows)
        db.commit()
        changes += len(rows)

    # Cancellations go first so a rejected item cannot keep them pending forever.
    forget(cancelled)
    for batch_items, batch_rows in _ingest_batches(pending_ingests):
        try:
            send("ingest", {"items": batch_items})
        except HubError as exc:
            if exc.status != 422:
                raise
            # One invalid item rejects the whole batch. Send singly so the
            # items before it are still stored.
            for item, row in zip(batch_items, batch_rows):
                send("ingest", item)
                checkpoint([row])
        else:
            checkpoint(batch_rows)
    if prune and seen:
        forget([(dict(category=cat, id=mid), (source, cat, mid)) for cat, mid in previous])
    return changes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Stable unique name per export and target hub")
    parser.add_argument("file", type=Path)
    parser.add_argument("--prune", action="store_true", help="Remove absent items from a complete nonempty export")
    args = parser.parse_args()
    os.umask(0o077)
    home = Path(os.getenv("HUB_HOME", "~/.local/share/personal-hub")).expanduser()
    home.mkdir(parents=True, exist_ok=True)
    with (home / ".sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with sqlite3.connect(home / "exports.sqlite") as database:
                print(sync(database, args.source, args.file.read_text(encoding="utf-8-sig"), args.prune))
        except HubError as exc:
            token = (os.environ.get("HUB_AGENT_TOKEN") or "").strip() or None
            print(f"error: {_AGENT.scrub(str(exc), token)}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()

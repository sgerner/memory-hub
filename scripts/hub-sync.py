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


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def records(content, source):
    for component in vobject.readComponents(content):
        if component.name not in ("VCALENDAR", "VCARD"):
            raise ValueError("Expected a calendar or contact export")
        calendar = component.name == "VCALENDAR"
        for obj in component.contents.get("vevent", []) if calendar else [component]:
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
            fields = ("dtstart", "dtend", "location", "description", "rrule", "organizer",
                      "attendee") if calendar else ("email", "tel", "org", "title", "note")
            text = "\n".join(f"{k}: {v}" for k in fields for v in values(k))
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
    for ref, item in entries:
        key = ref["category"], ref["id"]
        old = previous.pop(key, None)
        if item is None:
            if old is None:
                continue
            send("forget", ref)
            db.execute("DELETE FROM exports WHERE source=? AND category=? AND id=?", (source, *key))
            db.commit()
        elif old == digest(item):
            continue
        else:
            send("ingest", item)
            db.execute("INSERT OR REPLACE INTO exports VALUES(?,?,?,?)", (source, *key, digest(item)))
            db.commit()
        changes += 1
    if prune and seen:
        for cat, mid in previous:
            send("forget", dict(category=cat, id=mid))
            db.execute("DELETE FROM exports WHERE source=? AND category=? AND id=?", (source, cat, mid))
            db.commit()
            changes += 1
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

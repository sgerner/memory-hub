#!/usr/bin/env python3
"""Reconcile the personal pilot on the existing event pump. Logs are content-free."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import runpy
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT / "scripts"),
    str(ROOT / "agent-gateway"),
    str(ROOT / "deploy/hermes"),
]

import hub_calendar
import hub_checks
import hub_commitments
import hub_handoffs
import hub_replies
import hub_signals
import hub_tasks
import outcomes
import personal_receipts

# Coalesce expensive checks. Never run overlapping copies or start a new daemon.
INTERVALS = {
    ("radar", "work"): 45,
    ("calendar",): 5 * 60,
    ("tasks",): 5 * 60,
    ("decisions", "opportunities", "renewals"): 10 * 60,
    ("routines", "accounting"): 15 * 60,
    ("operations",): 15 * 60,
    ("learning",): 30 * 60,
    ("replies",): 45,
}
INDEXED = {
    "radar",
    "work",
    "calendar",
    "routines",
    "accounting",
    "decisions",
    "opportunities",
    "renewals",
    "replies",
}
MAX_WORKERS = 4
_COLUMN_CATEGORIES = ("obsidian", "code", "emails")


def _column_cache(sql):
    """Lazily fetch and memoize pg_attribute columns for one proactive tick."""
    lock = threading.Lock()
    cached = None

    def get(category):
        nonlocal cached
        if category not in _COLUMN_CATEGORIES:
            return set(
                sql(
                    f"SELECT attname FROM pg_attribute "
                    f"WHERE attrelid=to_regclass('memory_{category}') "
                    f"AND attnum > 0 AND NOT attisdropped"
                )
            )
        with lock:
            if cached is None:
                union_sql = " UNION ALL ".join(
                    f"SELECT '{cat}' AS cat, attname FROM pg_attribute "
                    f"WHERE attrelid=to_regclass('memory_{cat}') "
                    f"AND attnum > 0 AND NOT attisdropped"
                    for cat in _COLUMN_CATEGORIES
                )
                found = {cat: set() for cat in _COLUMN_CATEGORIES}
                for line in sql(union_sql):
                    cat, sep, attname = line.partition("|")
                    if sep and cat in found:
                        found[cat].add(attname)
                cached = found
            return cached[category]

    return get


def query(statement):
    # Bound server work as well as the process. Never include query text in errors.
    return pump_sql(
        "BEGIN READ ONLY; SET LOCAL statement_timeout='20s';\n"
        + statement.rstrip().rstrip(";")
        + ";\nCOMMIT;"
    )


pump = runpy.run_path(str(ROOT / "scripts/hub-pump.py"))
pump_sql = pump["sql"]


def tick(home, *, now, sql=query, force=False, drafts=False, pump_ok=True, hermes=None):
    if now.tzinfo is None:
        raise ValueError("expected an aware clock")
    stamp = int(now.timestamp())
    path = home / "state/outcomes.sqlite"
    if hermes is None:
        hermes = Path(
            os.getenv("HUB_HERMES_HOME", "~/opt/appdata/hermes/home")
        ).expanduser()

    def call(action, **args):
        return outcomes.run(path, "operator", action, args, now=stamp)

    summary = call("summary")
    coverage = {c["feed"]: c for c in summary["coverage"]}
    result = {"checked": {}, "errors": {}, "receipts": 0}
    try:
        result["receipts"] = personal_receipts.reconcile(
            path, hermes, lambda key, event: call("receipt", token=key, event=event)
        )
    except Exception as exc:
        # Unconfirmed batches will time out, never synthesize successful delivery.
        result["errors"]["receipts"] = type(exc).__name__
    watches = call("watches")["items"]
    modified = max((w["updated"] for w in watches), default=0)
    columns = _column_cache(sql) if sql is not None else None
    collectors = {
        "radar": lambda: hub_commitments.collect(home, now=now),
        "calendar": lambda: [
            hub_calendar.collect(home, now=now, sql=sql, columns=columns)
        ],
        "tasks": lambda: [hub_tasks.collect(home, now=now)],
        "decisions": lambda: hub_signals.collect(
            home,
            watches,
            now=now,
            sql=sql,
            categories=pump["CATEGORIES"],
            columns=columns,
        ),
        "routines": lambda: hub_handoffs.collect(home, now=now, sql=sql),
        "operations": lambda: [hub_checks.operations(home, now=now, sql=sql)],
        "learning": lambda: [hub_checks.learning(home, now=now)],
        "replies": lambda: [
            hub_replies.collect(home, now=now, sql=sql, dispatch=drafts)
        ],
    }
    due = []
    for feeds, interval in INTERVALS.items():
        name = feeds[0]
        previous = min((coverage.get(feed, {}).get("checked", 0) for feed in feeds))
        disrupted = not pump_ok and name in INDEXED
        changed = name in ("decisions", "routines") and modified >= previous
        if any(coverage.get(feed, {}).get("state") == "offline" for feed in feeds):
            interval = min(interval, 120)
        if not (force or disrupted or changed) and 0 <= stamp - previous < interval:
            continue
        due.append((feeds, name, disrupted))

    # Publish each group as soon as it and every earlier one finishes. "replies"
    # stays on this thread, after the pool: it can wait 300 seconds on Hermes, and
    # closing its flock descriptor on outcomes.sqlite would drop the SQLite locks
    # of any concurrent connection in this process.
    parallel = [name for _, name, off in due if not off and name != "replies"]
    session_ctx = pump["sql_session"]() if sql is query else nullcontext()
    with session_ctx, ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {name: pool.submit(collectors[name]) for name in parallel}
        for feeds, name, disrupted in due:
            updates = {}
            if not disrupted:
                try:
                    snapshots = (
                        futures[name].result()
                        if name in futures
                        else collectors[name]()
                    )
                    if len(snapshots) != len(feeds) or {
                        s["feed"] for s in snapshots
                    } != set(feeds):
                        raise ValueError
                    updates = {s["feed"]: s for s in snapshots}
                except Exception as exc:
                    result["errors"][name] = type(exc).__name__
            for feed in feeds:
                failure = dict(
                    feed=feed,
                    state="offline",
                    reason=(
                        "The source pump is behind. Review after it has caught up."
                        if disrupted
                        else "The check did not finish. Earlier evidence has been retained."
                    ),
                )
                try:
                    ack = call("publish", **updates.get(feed, failure))
                except Exception as exc:
                    result["errors"][feed] = type(exc).__name__
                    ack = call("publish", **failure)
                result["checked"][feed] = [ack["state"], ack["observed"]]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--force", action="store_true", help="Refresh even if a recent check succeeded."
    )
    parser.add_argument(
        "--pump-failed",
        action="store_true",
        help="Quarantine sources affected by pump failure.",
    )
    parser.add_argument(
        "--no-drafts",
        action="store_true",
        help="Do not dispatch or advance reply intake.",
    )
    args = parser.parse_args(argv)
    home = Path(os.getenv("HUB_HOME", "~/.local/share/personal-hub")).expanduser()
    os.umask(0o077)
    try:
        with (home / ".proactive.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            drafts = home / "drafts.enabled"
            report = tick(
                home,
                now=datetime.now(timezone.utc),
                force=args.force,
                drafts=not args.no_drafts
                and drafts.is_file()
                and not drafts.is_symlink(),
                pump_ok=not args.pump_failed,
            )
            print(json.dumps(report, sort_keys=True))
            return int(bool(report["errors"]))
    except Exception as exc:
        print(json.dumps(dict(error=type(exc).__name__)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Drain archived legacy email references without discarding user-added history."""

import fcntl
import json
import os
import runpy
import sqlite3
from contextlib import closing
from pathlib import Path

sql = runpy.run_path(str(Path(__file__).with_name("hub-pump.py")))["sql"]


def retire(db, rows):
    """Fast path for unreferenced imports only. Other changes use ordinary delivery."""
    db.execute("PRAGMA foreign_keys=ON")
    radar = Path(rows["radar"]) if rows.get("radar") else None
    has_radar = bool(radar and radar.is_file())
    if has_radar:
        db.execute("ATTACH DATABASE ? AS radar", (str(radar),))
    done = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        for row in rows["events"]:
            mid = str(row["source_id"])
            if has_radar:
                referenced = db.execute(
                    """SELECT 1 FROM records WHERE source_category='emails' AND source_id=?
                     UNION ALL SELECT 1 FROM radar.radar_evidence WHERE category='emails' AND source_id=?
                     UNION ALL SELECT 1 FROM radar.radar_monitor_results WHERE category='emails' AND source_id=?
                     LIMIT 1""",
                    (mid, mid, mid),
                ).fetchone()
            else:
                referenced = db.execute(
                    "SELECT 1 FROM records WHERE source_category='emails' AND source_id=? LIMIT 1",
                    (mid,),
                ).fetchone()
            if referenced:
                continue
            db.execute("DELETE FROM sources WHERE category='emails' AND id=?", (mid,))
            done.append(int(row["revision"]))
    return done


def ready():
    return sql("""SELECT 1
        WHERE to_regclass('hub_pending') IS NOT NULL
          AND to_regclass('hub_legacy_copies') IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM pg_attribute
              WHERE attrelid = to_regclass('memory_emails')
                AND attname = 'lifecycle_status'
                AND NOT attisdropped
          )""") == ["1"]


def run(home):
    state = home / "state"
    atlas_db = state / "atlas.sqlite"
    with (home / ".pump.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not atlas_db.is_file() or not ready():
            print("Retired", 0)
            return 0
        events = list(
            map(
                json.loads,
                sql("""SELECT row_to_json(p) FROM hub_pending p
            JOIN hub_legacy_copies c ON c.original=p.source_id
            JOIN memory_emails e ON e.id=c.original
            WHERE p.category='emails' AND e.lifecycle_status='archived'"""),
            )
        )
        total = 0
        for start in range(0, len(events), 500):
            with closing(sqlite3.connect(atlas_db, timeout=15)) as db:
                done = retire(
                    db,
                    dict(
                        radar=state / "radar.sqlite", events=events[start : start + 500]
                    ),
                )
            if done:
                sql(
                    "DELETE FROM hub_pending WHERE revision IN ("
                    + ",".join(map(str, done))
                    + ")"
                )
                total += len(done)
        print("Retired", total)
        return total


if __name__ == "__main__":
    run(Path(os.getenv("HUB_HOME", "~/.local/share/personal-hub")).expanduser())

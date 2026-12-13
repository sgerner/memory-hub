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
    db.execute("ATTACH DATABASE ? AS radar", (str(rows["radar"]),))
    done = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        for row in rows["events"]:
            mid = str(row["source_id"])
            if db.execute(
                """SELECT 1 FROM records WHERE source_category='emails' AND source_id=?
                 UNION ALL SELECT 1 FROM radar.radar_evidence WHERE category='emails' AND source_id=?
                 UNION ALL SELECT 1 FROM radar.radar_monitor_results WHERE category='emails' AND source_id=?
                 LIMIT 1""",
                (mid, mid, mid),
            ).fetchone():
                continue
            db.execute("DELETE FROM sources WHERE category='emails' AND id=?", (mid,))
            done.append(int(row["revision"]))
    return done


if __name__ == "__main__":
    home = Path(os.getenv("HUB_HOME", "~/.local/share/personal-hub")).expanduser()
    with (home / ".pump.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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
        state = home / "state"
        for start in range(0, len(events), 500):
            with closing(sqlite3.connect(state / "atlas.sqlite", timeout=15)) as db:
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

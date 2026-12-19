"""Correlate scheduled briefings with Hermes execution receipts, never with chat content."""

from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3


def _read(path):
    return closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    )


def token(execution):
    # Hermes IDs are never passed to the model or the personal service.
    return "hermes-" + hashlib.sha256(str(execution).encode()).hexdigest()


def current(home, mode, now):
    """Return a reservation key only for a unique, recent active execution."""
    if mode not in ("morning", "afternoon", "weekly"):
        return None
    jobs = json.loads((home / "cron/jobs.json").read_text())["jobs"]
    ids = {
        j["id"]
        for j in jobs
        if j.get("script") == f"personal_{mode}.py" and j.get("enabled")
    }
    if len(ids) != 1:
        return None
    with _read(home / "cron/executions.db") as db:
        rows = db.execute(
            """SELECT id,started_at FROM executions WHERE job_id=?
          AND status='running' AND finished_at IS NULL ORDER BY started_at DESC LIMIT 2""",
            (next(iter(ids)),),
        ).fetchall()
    if len(rows) != 1:
        return None
    started = datetime.fromisoformat(rows[0][1])
    if started.tzinfo is not None and -5 <= now - started.timestamp() <= 300:
        return token(rows[0][0])
    return None


def reconcile(ledger: Path, home: Path, ack):
    """Apply terminal results once. An unconfirmed batch becomes eligible again after its hold."""
    with _read(ledger) as db:
        pending = dict(
            db.execute("""SELECT token,created FROM reservations
            WHERE token LIKE 'hermes-%' AND outcome IS NULL""")
        )
    if not pending:
        return 0
    with _read(home / "cron/executions.db") as db:
        rows = db.execute(
            """SELECT id,status,delivery_outcome,started_at,finished_at
          FROM executions WHERE finished_at IS NOT NULL AND unixepoch(finished_at)>=?
          ORDER BY finished_at DESC LIMIT 10000""",
            (min(pending.values()) - 5,),
        ).fetchall()
    total = 0
    for execution, status, outcome, started, finished in rows:
        key = token(execution)
        if key not in pending or not started:
            continue
        start, finish = (
            datetime.fromisoformat(started),
            datetime.fromisoformat(finished),
        )
        if (
            start.tzinfo is None
            or finish.tzinfo is None
            or not start.timestamp() - 5 <= pending[key] <= finish.timestamp() + 5
        ):
            continue
        if status != "completed":
            outcome = "failed"
        if outcome in {"failed", "delivered", "suppressed"}:
            ack(key, outcome)
            total += 1
    return total

"""Evidence for recovery, ingestion health and feedback-driven improvements."""

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import sqlite3

import outcomes

DAY = 86400
STAMP = re.compile(r"^\d{8}-\d{6}$")
WORKERS = {
    "backup": 36,
    "email-worker": 2,
    "docs-worker": 8,
    "obsidian-worker": 8,
    "github-worker": 12,
}
VERIFY = runpy.run_path(str(Path(__file__).with_name("backup-personal-state.py")))[
    "verify"
]


def _stamp(name):
    return datetime.strptime(name, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)


def _backup(home, now, metrics, issues):
    directory = home / "snapshots"
    candidates = sorted(
        p
        for p in directory.glob("????????-??????")
        if STAMP.fullmatch(p.name)
        and p.is_dir()
        and not p.is_symlink()
        and (p / "manifest.json").is_file()
    )
    metrics["local_verified"] = 0
    if candidates:
        latest = candidates[-1]
        try:
            when = _stamp(latest.name)
            age = int((now - when).total_seconds())
            if age < -60:
                raise ValueError
            metrics["snapshot_age_minutes"] = max(0, age // 60)
            manifest = VERIFY(latest)
            metrics["local_verified"] = 1
            metrics["journal_included"] = int("mail/actions.sqlite" in manifest)
            metrics["outcomes_included"] = int("outcomes.sqlite" in manifest)
            if age > 36 * 3600:
                issues.append(
                    (
                        "snapshot-late",
                        "The latest personal snapshot is older than 36 hours.",
                    )
                )
            if (home / "mail/policy.json").exists() and not metrics["journal_included"]:
                issues.append(
                    ("journal", "The personal snapshot lacks the mail action journal.")
                )
        except (ValueError, OSError, TypeError, sqlite3.Error):
            issues.append(
                (
                    "snapshot-check",
                    "The newest personal snapshot did not pass the integrity check.",
                )
            )
    else:
        issues.append(("snapshot", "There is no completed local personal snapshot."))
    receipt = directory / ".offsite-verified"
    metrics["offsite_verified"] = 0
    if not receipt.exists() and not (home / "offsite.enabled").exists():
        return
    try:
        name, digest = receipt.read_text().strip().split()
        if not STAMP.fullmatch(name) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError
        manifest = directory / name / "manifest.json"
        if (
            manifest.is_symlink()
            or manifest.parent.is_symlink()
            or hashlib.sha256(manifest.read_bytes()).hexdigest() != digest
        ):
            raise ValueError
        age = int((now - _stamp(name)).total_seconds())
        if age < -60:
            raise ValueError
        metrics["offsite_age_minutes"] = max(0, age // 60)
        if age > 48 * 3600:
            issues.append(
                (
                    "offsite-late",
                    "No confirmed off-host restore of a snapshot from the last 48 hours.",
                )
            )
        else:
            metrics["offsite_verified"] = 1
    except (OSError, ValueError):
        issues.append(
            (
                "offsite",
                "The off-host restore receipt is missing or does not match its manifest.",
            )
        )


def operations(home, *, now, sql):
    issues, metrics = [], {}
    _backup(home, now, metrics, issues)
    status_dir = Path(
        os.getenv("HUB_STATUS_DIR", "~/opt/appdata/memory-hub/status")
    ).expanduser()
    if status_dir.is_dir() or os.getenv("HUB_STATUS_DIR"):
        for service, hours in WORKERS.items():
            label = (
                "Database dump staging"
                if service == "backup"
                else service.replace("-worker", " ingestion")
            )
            try:
                doc = json.loads((status_dir / (service + ".json")).read_text())
                stamp = datetime.fromisoformat(
                    doc["last_success_at"].replace("Z", "+00:00")
                )
                age = int((now - stamp).total_seconds())
                if age < -300:
                    raise ValueError
                metrics[service.replace("-", "_") + "_age_minutes"] = max(0, age // 60)
                if age > hours * 3600:
                    issues.append(
                        (service, f"{label} has no verified success in {hours} hours.")
                    )
                elif service == "backup" and doc.get("status") == "error":
                    issues.append(
                        (
                            service,
                            "The latest database dump failed. Check the prior copy before any retry.",
                        )
                    )
                if service == "email-worker":
                    metrics["dead_letters"] = max(
                        0, int(doc.get("details", {}).get("dead_letter_count") or 0)
                    )
                    if metrics["dead_letters"]:
                        issues.append(
                            (
                                "email-repair",
                                "Mail ingestion has messages awaiting repair.",
                            )
                        )
            except (KeyError, TypeError, AttributeError, ValueError, OSError):
                issues.append(
                    (
                        service,
                        f"{label} status is unavailable. Check the worker before assuming a failure.",
                    )
                )
    rows = sql("""SELECT json_build_array(count(*),count(*) FILTER
              (WHERE attempts>=5 OR due < now()-interval '15 minutes'))
              FROM hub_pending WHERE NOT historical""")
    metrics["queued"], metrics["delayed"] = json.loads(rows[0])
    if metrics["delayed"]:
        issues.append(
            (
                "queue",
                "Personal events are overdue or have failed at least five attempts.",
            )
        )
    items = []
    if issues:
        items.append(
            dict(
                key="health",
                revision=outcomes.fingerprint(sorted(code for code, _ in issues)),
                title="Check recovery or source coverage",
                priority=4,
                reason=issues[0][1]
                + (f" Plus {len(issues) - 1} other checks." if len(issues) > 1 else ""),
                next_step="Review the failed checks. Confirm a verified copy before attempting any repair.",
                prepared="\n".join(msg for _, msg in issues),
            )
        )
    return dict(
        feed="operations",
        state="ok",
        items=items,
        metrics=dict(metrics, concerns=len(issues)),
        reason="Verifies personal snapshots and matching off-host receipts when enabled. Database staging is a separate check.",
    )


def _read(path):
    return closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    )


def learning(home, *, now):
    """Report only explicit evidence. Never count silence, selection or byte counts as success."""
    start = int(now.timestamp()) - 30 * DAY
    metrics, items = {}, []
    state = home / "state"
    with _read(state / "outcomes.sqlite") as db:
        votes = defaultdict(Counter)
        for feed, action, count in db.execute(
            """
            SELECT feed,event,count(*) FROM (
                SELECT DISTINCT f.feed,s.id,s.revision,s.event FROM signals s
                JOIN findings f ON f.id=s.id WHERE s.at>=? AND f.feed!='learning'
            ) GROUP BY feed,event""",
            (start,),
        ):
            votes[feed][action] += count
            metrics[action] = metrics.get(action, 0) + count
        (
            metrics["batches_delivered"],
            metrics["batches_suppressed"],
            metrics["batches_failed"],
        ) = db.execute(
            """
            SELECT count(*) FILTER (WHERE outcome='delivered'),
                   count(*) FILTER (WHERE outcome='suppressed'),
                   count(*) FILTER (WHERE outcome='failed')
            FROM reservations WHERE created>=?""",
            (int(now.timestamp()) - 7 * DAY,),
        ).fetchone()
    for feed, counts in votes.items():
        bad, good = counts["irrelevant"], counts["helpful"]
        missed = counts["missed"]
        if bad >= 3 and bad >= good * 2:
            items.append(
                dict(
                    key="noise-" + feed,
                    title="Review alerts for " + feed,
                    priority=1,
                    reason=f"{bad} of {bad + good} explicit ratings marked changes irrelevant in 30 days.",
                    next_step="Inspect those updates and pause or narrow a watch if it no longer helps.",
                    revision="noise",
                )
            )
        if missed >= 2:
            items.append(
                dict(
                    key="missed-" + feed,
                    title="Check what slipped through in " + feed,
                    priority=2,
                    reason=f"{missed} distinct updates were marked missed in 30 days.",
                    next_step="Check source freshness, delivery receipts and the watch scope for these examples.",
                    revision="missed",
                )
            )
    if (state / "focus.sqlite").is_file():
        with _read(state / "focus.sqlite") as db:
            rows = db.execute(
                """SELECT rating,count(*),coalesce(sum(bytes),0)
              FROM impressions WHERE ts>=? GROUP BY rating""",
                (start,),
            ).fetchall()
        metrics["recalls"] = sum(row[1] for row in rows)
        metrics["context_bytes"] = sum(max(0, int(row[2])) for row in rows)
        metrics["saved_repeats"] = sum(
            row[1] for row in rows if row[0] == "saved_repeat"
        )
        metrics["rated_recalls"] = sum(row[1] for row in rows if row[0])
        misses = sum(row[1] for row in rows if row[0] in ("missed", "stale"))
        if misses >= 3 and misses * 2 >= metrics["rated_recalls"]:
            items.append(
                dict(
                    key="recall",
                    title="Check retrieval against recent misses",
                    priority=2,
                    reason=f"{misses} of {metrics['rated_recalls']} rated recalls were stale or missed relevant evidence.",
                    next_step="Replay the missed queries with known source IDs before changing the retrieval settings.",
                    revision="review",
                )
            )
    return dict(
        feed="learning",
        state="ok",
        items=items,
        metrics=metrics,
        reason="30 days of explicit feedback and recall activity. Batch delivery counts cover seven days and do not prove a read.",
    )

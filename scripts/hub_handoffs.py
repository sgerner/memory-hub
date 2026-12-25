"""Turn recurring handoffs into owner-reviewed watches and verified intake exceptions."""

from collections import Counter, defaultdict
from contextlib import closing
import json
import os
import sqlite3

import hub_farin
import hub_routines
import outcomes


def approved(home):
    """Use only accounts with an existing, explicit personal mail list grant."""
    policy = json.loads((home / "mail/policy.json").read_text())
    accounts = policy["agents"].get("hermes-replies", {}).get("accounts", {})
    return {
        name: name
        for name, rights in accounts.items()
        if "list" in rights and name in policy["accounts"] and "@" in name
    }


def _key(path):
    # The stable IDs must survive a restore. This is independent of mail credentials.
    with closing(sqlite3.connect(path, timeout=8)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS routine_key (id INTEGER PRIMARY KEY, value BLOB NOT NULL)"
        )
        db.execute("INSERT OR IGNORE INTO routine_key VALUES (1,?)", (os.urandom(32),))
        return db.execute("SELECT value FROM routine_key WHERE id=1").fetchone()[0]


def _proposal(group):
    head = group[0]
    key = head["destination_id"]
    titles = {
        "farin_accounting": "Check recurring Farin handoffs",
        "mail_handoff": "Check recurring mail handoffs",
        "document_handoff": "Check recurring document handoffs",
    }
    count = sum(p["originals"] for p in group)
    return dict(
        kind="routine",
        scope="emails",
        request_id="handoff-" + key,
        query=key,
        title=titles[head["template"]],
        next_step=(
            f"Found {count} linked originals across {len(group)} mailbox"
            f"{'es' if len(group) != 1 else ''} in the discovery window. "
            "Review examples before enabling. Only flag possible gaps. Never forward automatically."
        ),
        evidence=[
            f"emails:{p[field]}"
            for p in group[:10]
            for field in ("sample_source_id", "last_forward_source_id")
        ],
    )


def _exceptions(watch, reviews):
    groups = defaultdict(list)
    for item in reviews:
        if item["status"] in ("failed", "missing", "unforwarded"):
            groups[item["status"]].append(item)
    for state, rows in groups.items():
        failed = state == "failed"
        rows.sort(key=lambda x: x["date"], reverse=True)
        if state == "unforwarded":
            title = "Check possible handoff gaps"
            reason = (
                f"{len(rows)} recurring messages have no linked forward after a day. "
                "An alternate route, a different subject or a sync gap could explain this."
            )
            step = "Compare the originals with Sent and intake before deciding whether anything needs a handoff."
        else:
            title = (
                "Review reported intake failures"
                if failed
                else "Check unconfirmed intake"
            )
            reason = (
                f"The intake service reported {len(rows)} "
                f"{'failed' if failed else 'missing'} handoffs. Check for another copy first."
            )
            step = "Check the sent copy and latest intake status before retrying."
        source = []
        for row in rows:
            source.append(f"emails:{row['source_id']}")
            source.extend(f"emails:{v}" for v in row["forward_source_ids"][:1])
        yield dict(
            key=f"{watch['id']}-{state}",
            watch_id=watch["id"],
            watch_version=watch["version"],
            revision=outcomes.fingerprint(sorted(r["original_id"] for r in rows)),
            title=title,
            reason=reason,
            next_step=step,
            priority=4 if failed else 2,
            evidence=source[:20],
            prepared="\n".join(
                f"{r['date']} · emails:{r['source_id']} · "
                f"{r['prior_days']} prior matching days"
                for r in rows[:20]
            ),
        )


def collect(home, *, now, sql):
    path = home / "state/outcomes.sqlite"
    boxes = approved(home)
    if not boxes:
        return [
            dict(
                feed=f, state="unconfigured", reason="No approved mailbox is available."
            )
            for f in ("routines", "accounting")
        ]
    snapshot = home / "farin-intake.json"
    intake = None
    status = "unconfigured"
    metrics = {}
    reason = "No workstation intake snapshot. A forward alone does not confirm intake."
    if snapshot.exists():
        try:
            data = json.loads(snapshot.read_text())
            intake = hub_farin.Intake(data, boxes, now)
            status = "partial" if data["ambiguous"] else "ok"
            reason = (
                "Multiple companies share an address. Those routes are excluded."
                if data["ambiguous"]
                else "Recent confirmed matches only. Absence is inconclusive."
            )
            metrics = dict(
                entries=len(data["entries"]),
                as_of=data["as_of"],
                ambiguous_routes=data["ambiguous"],
            )
        except (OSError, ValueError, KeyError, TypeError):
            status = "offline"
            reason = "The intake projection is invalid or older than 36 hours. Intake is unknown."
    stamp = int(now.timestamp())
    watches = outcomes.run(path, "operator", "watches", {}, now=stamp)["items"]
    report = hub_routines.discover(
        sql,
        key=_key(path),
        mailboxes=boxes,
        routes=intake or {},
        lookup=intake.lookup if intake else None,
        now=now,
    )
    coverage = {k: int(v) for k, v in report["coverage"].items()}
    partial = coverage["truncated"] or coverage["skipped"]
    groups = defaultdict(list)
    for p in report["proposals"]:
        groups[p["destination_id"]].append(p)
    coverage["patterns"] = len(groups)
    for threshold, scores in report["replay"].items():
        coverage.update({f"days{threshold}_{k}": v for k, v in scores.items()})
    ready, accounting = [], []
    with closing(sqlite3.connect(path, timeout=8)) as db:
        known = {r[0] for r in db.execute("SELECT id FROM watches")}
    active_watches = {}
    for watch in watches:
        if watch["state"] == "active":
            active_watches.setdefault(watch["id"], watch)
    routine_to_dest = {
        p["routine_id"]: p["destination_id"] for p in report["proposals"]
    }
    reviews_by_dest = defaultdict(list)
    for review in report["reviews"]:
        dest_id = routine_to_dest.get(review["routine_id"])
        if dest_id is not None:
            reviews_by_dest[dest_id].append(review)
    for dest, group in groups.items():
        proposal = _proposal(group)
        watch_id = outcomes.fingerprint(["operator", proposal["request_id"]])
        if watch_id not in known and not partial and len(watches) < 250:
            created = outcomes.run(path, "operator", "propose", proposal, now=stamp)
            watches.append(created)
            if created["state"] == "active":
                active_watches.setdefault(created["id"], created)
        active = active_watches.get(watch_id)
        if not active:
            continue
        for item in _exceptions(active, reviews_by_dest.get(dest, ())):
            if item["key"].endswith("-unforwarded"):
                ready.append(item)
            elif intake:
                accounting.append(item)
    reviews = [r for r in report["reviews"] if r["template"] == "farin_accounting"]
    metrics.update(Counter(r["status"] for r in reviews))
    metrics["linked"] = sum(r["observed_forward"] for r in reviews)
    metrics["confirmed"] = sum(
        r["intake_status"] in ("posted", "intake", "pending") for r in reviews
    )
    if partial and intake:
        status, reason = (
            "partial",
            "Incomplete mail coverage. Intake counts are lower bounds.",
        )
    return [
        dict(
            feed="routines",
            state="partial" if partial else "ok",
            items=ready,
            metrics=coverage,
            reason=(
                "Some headers are missing or truncated. Handoff gaps are uncertain."
                if partial
                else "Compare 30-day predictions with observed forwards. New routines require review."
            ),
        ),
        dict(
            feed="accounting",
            state=status,
            reason=reason,
            metrics=metrics,
            items=accounting,
        ),
    ]

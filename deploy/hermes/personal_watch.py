"""Scheduled reviews. No mail body, sending or work-edit access."""

import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import time
import urllib.request
from email.utils import parsedate_to_datetime

os.umask(0o077)
home = Path(__file__).resolve().parent.parent
token = (home / ".watch-token").read_text().strip()


def call(tool, action, **args):
    request = urllib.request.Request(
        "http://personal-hub:3122/tools/" + tool,
        data=json.dumps(dict(action=action, args=args)).encode(),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        request, timeout=18
    ) as res:
        return json.load(res)


def clean(value):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", str(value))[
        :110
    ]


def inbox(account):
    cooldown = home / (
        ".mail-retry-" + hashlib.sha256(account.encode()).hexdigest()[:16]
    )
    if cooldown.exists() and time.time() - cooldown.stat().st_mtime < 3600:
        return None
    try:
        page = call("mail", "list", account=account, limit=20)
        rows = []
        for m in page["messages"]:
            try:
                age = (
                    time.time() - parsedate_to_datetime(m["date"]).timestamp()
                ) / 3600
            except Exception:
                age = None
            seen = "\\Seen" in m["flags"]
            if age is not None and age > (24 if seen else 168):
                continue
            key = hashlib.sha256(
                json.dumps([account, m["uid"], m["date"], m["subject"]]).encode()
            ).hexdigest()
            rows.append(
                (
                    key,
                    dict(
                        account=account,
                        sender=clean(m["sender"]),
                        subject=clean(m["subject"]),
                        hours_old=round(age, 1) if age is not None else None,
                        seen=seen,
                        id=m.get("memory_id"),
                    ),
                )
            )
        cooldown.unlink(missing_ok=True)
        return rows
    except Exception:
        cooldown.touch()
        return None


def briefing(mode, dry, now, out, candidates):
    """Only fresh, bounded observations. Never give the model a reservation or raw evidence."""
    from personal_receipts import current

    key = None
    if not dry:
        try:
            key = current(home, mode, now)
        except Exception:
            # A manual invocation or a changed scheduler schema cannot acknowledge a selection.
            pass
    try:
        page = (
            call("outcomes", "reserve", token=key) if key else call("outcomes", "brief")
        )
        suggestions = [
            {
                "title": clean(i["title"]),
                "kind": i["feed"],
                "priority": i["priority"],
                "reason": clean(i["reason"]),
                "next_step": clean(i["next_step"]),
                "due_date": i["due_date"],
            }
            for i in page["items"][:3]
        ]
    except Exception:
        suggestions = []
        out["unavailable"].append("personal updates")
    out["reviews"] = len(suggestions)
    out["untrusted_suggestions"] = suggestions
    path = home / ".brief-headers"
    old = json.loads(path.read_text()) if path.exists() else {}
    state = {k: v for k, v in old.items() if now - v < 8 * 86400}
    # Keep header triage separate from confirmed transport receipts. A covered
    # change takes priority over redisplaying a header in a regular review.
    fresh = [(k, row) for k, row in candidates if k not in state and not row["seen"]]
    selected = fresh[: max(0, 3 - len(suggestions))]
    out["filtered_count"] = len(fresh)
    out["untrusted_headers"] = [row for _, row in selected]
    state.update((k, now) for k, _ in selected)
    failures = hashlib.sha256(str(sorted(out["unavailable"])).encode()).hexdigest()
    if not out["unavailable"] or now - old.get(failures, 0) < 86400:
        out["unavailable"] = []
    else:
        state[failures] = now
    if key and not dry and state != old:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(path)
    out["wakeAgent"] = bool(selected or suggestions or out["unavailable"])
    return out


def run(mode, dry=False):
    urgent = mode == "alert"
    path = home / ".watch-state"
    old = json.loads(path.read_text()) if path.exists() else {}
    now = time.time()
    state = {k: v for k, v in old.items() if now - v < 8 * 86400}
    out = {"mode": mode, "untrusted_headers": [], "unavailable": []}
    try:
        accounts = call("mail", "accounts")["accounts"]
    except Exception:
        accounts = []
        out["unavailable"].append("mail service")
    candidates = []
    with concurrent.futures.ThreadPoolExecutor(5) as pool:
        for account, rows in zip(accounts, pool.map(inbox, accounts)):
            if rows is None:
                out["unavailable"].append(account)
                continue
            for key, row in rows:
                if not urgent or (key not in old and not row["seen"]):
                    candidates.append((key, row))
                elif urgent:
                    state[key] = now
    candidates.sort(key=lambda pair: (pair[1]["seen"], pair[1]["hours_old"] or 0))
    if not urgent and (home / ".outcome-brief").is_file():
        return briefing(mode, dry, now, out, candidates)
    out["filtered_count"] = len(candidates)
    selected = candidates[:24]
    out["untrusted_headers"] = [row for _, row in selected]
    if urgent:
        # Leave overflow eligible for the next alert.
        state.update((key, now) for key, _ in selected)
        failures = hashlib.sha256(str(sorted(out["unavailable"])).encode()).hexdigest()
        if not out["unavailable"] or now - old.get(failures, 0) < 86400:
            out["unavailable"] = []
        else:
            state[failures] = now
        if not dry:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state))
            tmp.replace(path)
    else:
        try:
            radar = call("radar", "digest", limit=3)
            review_path = home / ".watch-reviews"
            seen = json.loads(review_path.read_text()) if review_path.exists() else {}
            seen = {key: ts for key, ts in seen.items() if now - ts < 7 * 86400}
            suggestions = []
            for row in radar["items"][:3]:
                key = hashlib.sha256(
                    json.dumps(
                        [row.get("id", row["title"]), row.get("evidence_count")]
                    ).encode()
                ).hexdigest()
                if key not in seen:
                    suggestions.append(
                        {"title": clean(row["title"]), "kind": row["kind"]}
                    )
                    seen[key] = now
            out["reviews"] = len(suggestions)
            out["untrusted_suggestions"] = suggestions
            if suggestions and not dry:
                tmp = review_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(seen))
                tmp.replace(review_path)
        except Exception:
            out["unavailable"].append("review queue")
        try:
            out["work"] = call("work", "brief", limit=12)
        except Exception:
            out["unavailable"].append("work")
        try:
            out["ready"] = call("operations", "ready").get("status")
        except Exception:
            out["unavailable"].append("gateway")
    out["wakeAgent"] = bool(
        out["untrusted_headers"]
        or out["unavailable"]
        or out.get("work", {}).get("unresolved")
        or out.get("reviews")
    )
    return out

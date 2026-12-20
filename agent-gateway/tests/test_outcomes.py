import json
import sqlite3
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import outcomes

NOW = 1800000000


@pytest.fixture
def call(tmp_path):
    def invoke(action, t=0, actor="test", **args):
        return outcomes.run(
            tmp_path / "outcomes.sqlite", actor, action, args, now=NOW + t
        )

    return invoke


def change(key="case1", **fields):
    return dict(
        {
            "key": key,
            "title": "Check upload",
            "reason": "No matching document yet.",
            "next_step": "Compare the original.",
            "prepared": "Private note",
            "evidence": ["emails:23"],
            "priority": 3,
        },
        **fields,
    )


def snapshot(call, *items, **args):
    return call("publish", feed="accounting", state="ok", items=list(items), **args)


def ref(item):
    return {"id": item["id"], "revision": item["revision"]}


def test_owner_review_and_provider_freshness(call):
    args = dict(
        title="Verify receipts",
        kind="routine",
        query="route",
        request_id="req",
        project="Travel",
    )
    proposal = call("propose", **args)
    assert proposal["project"] == "Travel"
    assert call("propose", **args) == proposal
    with pytest.raises(ValueError):
        call("propose", **dict(args, query="elsewhere"))
    sample = change(watch_id=proposal["id"], watch_version=1)
    assert snapshot(call, sample)["observed"] == 0
    active = call("decide", id=proposal["id"], state="active", version=1)
    assert active["version"] == 2
    with pytest.raises(ValueError):
        call("decide", id=proposal["id"], state="paused", version=1)
    sample["watch_version"] = 2
    snapshot(call, sample, metrics={"matched": 3})
    assert call("brief")["total"] == 1
    assert call("brief", t=7201)["total"] == 0
    assert call("summary", t=7201)["coverage"][0]["state"] == "stale"
    assert call("list", t=7201)["total"] == 0
    call("publish", feed="accounting", state="offline", t=2, reason="Cannot check now")
    assert call("list")["total"] == 0
    assert call("list", all=True)["items"][0]["coverage"] == "offline"
    assert call("brief", t=3)["total"] == 0
    summary = call("summary")
    assert summary["coverage"][0]["verified"] == NOW
    assert "document" not in json.dumps(summary)
    call("decide", id=proposal["id"], state="paused", version=2)
    assert snapshot(call, sample)["observed"] == 0
    assert not call("list", all=True)["items"]


def test_suppress_before_cap_and_acknowledge_only_real_delivery(call):
    snapshot(call, *(change(str(n), priority=n) for n in range(1, 5)))
    first = call("reserve", token="first")
    assert [row["priority"] for row in first["items"]] == [4, 3, 2]
    assert "Private note" not in str(first)
    assert not call("reserve", token="first")["reserved"]
    assert call("brief")["items"][0]["priority"] == 1
    assert call("receipt", token="first", event="failed")["recorded"] == 3
    assert call("brief")["total"] == 4
    call("reserve", token="retry")
    assert call("receipt", token="retry", event="delivered")["recorded"] == 3
    assert call("receipt", token="retry", event="delivered")["recorded"] == 0
    assert call("brief")["total"] == 1
    assert call("list")["total"] == 4
    one = ref(first["items"][0])
    call("mark", event="snooze", hours=1, **one)
    assert call("list", t=3599)["total"] == 3
    assert call("brief", t=3600)["total"] == 2
    assert call("summary")["events"]["delivered"] == 3


def test_dismissals_survive_repeats_but_not_changes(call):
    snapshot(call, change(revision="a"))
    one = call("list")["items"][0]
    call("mark", event="dismiss", actor="owner", **ref(one))
    snapshot(call, change(revision="a", evidence=["emails:23", "emails:24"]))
    assert not call("brief", actor="other")["items"]
    assert call("get", id=one["id"])["disposition"] == "dismiss"
    snapshot(call, change(revision="b", due_date="2027-02-02"))
    new = call("list")["items"][0]
    assert new["id"] == one["id"] and new["revision"] != one["revision"]
    with pytest.raises(ValueError):
        call("mark", event="done", **ref(one))
    assert call("history", id=one["id"])["items"][0]["event"] == "dismiss"
    snapshot(call, change(state="verified"))
    assert not call("brief")["items"]
    assert call("list", all=True)["total"] == 1
    snapshot(call)
    assert not call("list", all=True)["total"]


def test_snapshot_rollback_and_no_accidental_withdrawal(call):
    snapshot(call, change())
    for row in [
        change("bad", evidence=["javascript:alert(1)"]),
        change("bad", expires=-1),
        change("bad", title="x" * 301),
        change("bad", due_date="not-a-date"),
    ]:
        with pytest.raises(ValueError):
            snapshot(call, change("new"), row)
    with pytest.raises(ValueError):
        snapshot(call, change(), change())
    call("publish", state="partial", feed="accounting", items=[])
    assert call("list", all=True)["total"] == 1
    assert call("list")["total"] == 0
    assert call("brief")["total"] == 0
    with pytest.raises(ValueError):
        call("mark", event="delivered", **ref(call("list", all=True)["items"][0]))
    with pytest.raises(ValueError):
        call("propose", kind="deadline", title="Check", request_id="bad")


def test_signal_windows_and_delivery_race(call):
    snapshot(call, change("u", project="hub", expires=NOW + 3600))
    assert not call("brief", project="other")["items"]
    assert call("brief", project="HUB")["items"]
    call("reserve", token="old")
    assert call("brief", t=1801)["items"]
    snapshot(
        call, change("u", project="hub", expires=NOW + 3600, title="New information")
    )
    assert call("receipt", token="old", event="delivered")["recorded"] == 0
    assert call("brief")["items"]
    assert not call("list", t=3600)["items"]


def test_backup_restores_owner_attention(tmp_path, call):
    import runpy

    backup = runpy.run_path(
        str(Path(__file__).parents[2] / "scripts/backup-personal-state.py")
    )
    snapshot(call, change())
    call("mark", event="done", **ref(call("list")["items"][0]))
    for name in ["files", "backup"]:
        (tmp_path / name).mkdir()
    with sqlite3.connect(tmp_path / "activity.sqlite") as db:
        db.execute("create table empty(n)")
    dest = tmp_path / "backup"
    backup["snapshot"](tmp_path, dest, None)
    assert "outcomes.sqlite" in backup["verify"](dest)
    restored = outcomes.run(
        dest / "outcomes.sqlite", "helper", "list", {"all": True}, now=NOW
    )
    assert restored["items"][0]["disposition"] == "done"


def test_reopen_clears_dispositions_and_snooze_and_preserves_history(call):
    snapshot(call, change("case-reopen", revision="rev1"))
    item = call("list")["items"][0]

    for idx, disposition in enumerate(("done", "dismiss", "irrelevant"), start=1):
        call("mark", event=disposition, t=idx * 10, actor="owner", **ref(item))
        assert call("list", t=idx * 10)["total"] == 0
        assert call("get", id=item["id"], t=idx * 10)["disposition"] == disposition

        call("mark", event="reopen", t=idx * 10 + 1, actor="owner", **ref(item))
        reopened = call("get", id=item["id"], t=idx * 10 + 1)
        assert reopened["disposition"] is None
        assert reopened["quiet_until"] == 0
        assert call("list", t=idx * 10 + 1)["total"] == 1

    # Snooze then reopen early
    call("mark", event="snooze", hours=168, t=50, actor="owner", **ref(item))
    assert call("list", t=50)["total"] == 0
    assert call("get", id=item["id"], t=50)["quiet_until"] == NOW + 50 + 168 * 3600

    call("mark", event="reopen", t=51, actor="owner", **ref(item))
    reopened = call("get", id=item["id"], t=51)
    assert reopened["disposition"] is None
    assert reopened["quiet_until"] == 0
    assert call("list", t=51)["total"] == 1

    # History preserves all prior signals alongside reopen events
    events = [row["event"] for row in call("history", id=item["id"], t=52)["items"]]
    assert events == [
        "reopen",
        "snooze",
        "reopen",
        "irrelevant",
        "reopen",
        "dismiss",
        "reopen",
        "done",
    ]


def test_reopen_rejects_stale_revision_and_withdrawn_findings(call):
    snapshot(call, change("case-stale", revision="v1"))
    v1 = call("list")["items"][0]
    call("mark", event="dismiss", **ref(v1))

    # New revision arrives; reopening with stale revision must fail
    snapshot(call, change("case-stale", revision="v2", title="Updated title"))
    v2 = call("list")["items"][0]
    assert v2["revision"] != v1["revision"]
    with pytest.raises(ValueError):
        call("mark", event="reopen", **ref(v1))

    # Withdraw finding via empty ok snapshot; reopening withdrawn finding must fail
    call("mark", event="done", **ref(v2))
    snapshot(call)
    with pytest.raises(ValueError):
        call("mark", event="reopen", **ref(v2))


def test_reopen_preserves_briefing_dedup_and_ranking_weights(call):
    # Deliver finding, then dismiss and reopen: returns to Open updates without re-delivering in brief
    snapshot(call, change("case-brief", priority=3))
    reserved = call("reserve", token="brief-1")
    assert reserved["reserved"] is True
    assert call("receipt", token="brief-1", event="delivered")["recorded"] == 1
    assert call("brief")["total"] == 0

    item = call("list")["items"][0]
    call("mark", event="dismiss", t=10, **ref(item))
    assert call("list", t=10)["total"] == 0
    call("mark", event="reopen", t=11, **ref(item))
    assert call("list", t=11)["total"] == 1
    assert call("brief", t=11)["total"] == 0

    # Reopen must not skew 30-day ranking adjustment (only helpful/irrelevant adjust priority)
    call(
        "publish",
        feed="routines",
        state="ok",
        items=[change("r1", priority=3)],
        t=20,
    )
    call(
        "publish",
        feed="work",
        state="ok",
        items=[change("w1", priority=3)],
        t=20,
    )
    r_item = call("list", feed="routines", t=20)["items"][0]
    call("mark", event="irrelevant", t=21, **ref(r_item))
    call("mark", event="reopen", t=22, **ref(r_item))
    call("mark", event="reopen", t=23, **ref(r_item))
    ordered = call("list", t=24)["items"]
    feeds = [row["feed"] for row in ordered]
    # routines has -1 adjustment from irrelevant (unaffected by reopen), so work ranks ahead of routines
    assert feeds.index("work") < feeds.index("routines")


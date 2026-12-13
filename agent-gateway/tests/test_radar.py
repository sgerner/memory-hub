import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import radar  # noqa: E402


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "radar.sqlite")


def source(source_id="1", text="I'll send the revised plan on Friday."):
    return {
        "category": "emails",
        "id": source_id,
        "title": "Planning thread",
        "text": text,
        "url": f"https://example.test/memories/emails/{source_id}",
    }


def test_scan_extracts_commitment_and_follow_up_with_evidence_dedup_shared(db):
    found = radar.run(
        db,
        "alice",
        "scan",
        {
            "items": [
                source(
                    text="I'll send the revised plan. I'll send the revised plan. "
                    "We should review the budget. I will follow up with Sam."
                )
            ],
            "now": "2026-01-01T12:00:00Z",
        },
    )
    assert found["extracted"] == 4
    assert found["added"] == 3
    assert found["duplicates"] == 1

    # A second actor and source can add corroborating evidence without making
    # another review card for the same extracted sentence.
    duplicate = radar.run(
        db,
        "bob",
        "scan",
        {
            "items": [source("2", "I'll send the revised plan.")],
            "now": "2026-01-02T12:00:00Z",
        },
    )
    assert duplicate["added"] == 0
    assert duplicate["duplicates"] == 1
    inbox = radar.run(db, "bob", "inbox", {})
    assert inbox["review_required"] is True
    assert inbox["total"] == 3
    assert inbox["review_action"] == {
        "action": "review",
        "decisions": ["accept", "dismiss"],
    }
    plan = next(
        item
        for item in inbox["items"]
        if item["title"] == "I'll send the revised plan."
    )
    assert plan["kind"] == "commitment"
    assert {(ev["category"], ev["id"]) for ev in plan["evidence"]} == {
        ("emails", "1"),
        ("emails", "2"),
    }
    followup = next(item for item in inbox["items"] if "follow up" in item["title"])
    assert followup["kind"] == "follow_up"


def test_review_is_shared_and_only_pending_items_can_be_reviewed(db):
    radar.run(db, "alice", "scan", {"items": [source()]})
    candidate = radar.run(db, "bob", "inbox", {})["items"][0]
    result = radar.run(
        db, "bob", "review", {"id": candidate["id"], "decision": "accept"}
    )
    assert result["item"]["status"] == "accepted"
    assert result["reviewed_by"] == "bob"
    assert radar.run(db, "alice", "inbox", {})["total"] == 0
    with pytest.raises(ValueError):
        radar.run(db, "alice", "review", {"id": candidate["id"], "decision": "dismiss"})


def test_rules_and_digest_include_review_and_due_work(db):
    radar.run(db, "alice", "scan", {"items": [source()]})
    sub = radar.run(
        db,
        "alice",
        "subscribe",
        {
            "query": "regional rail funding",
            "interval_days": 2,
            "now": "2026-03-01T00:00:00Z",
        },
    )
    rules = radar.run(db, "alice", "rules", {})
    assert rules["review_required"] is True
    assert {rule["kind"] for rule in rules["rules"]} == {"commitment", "follow_up"}
    digest = radar.run(db, "bob", "digest", {"now": "2026-03-01T00:00:00Z"})
    assert digest["counts"] == {"review": 1, "research": 1}
    assert (
        digest["items"][0]["evidence"][0]["url"]
        == "https://example.test/memories/emails/1"
    )
    assert digest["due"][0]["id"] == sub["id"]


def test_research_repeats_until_successful_scan_then_schedule_rolls(db):
    start = "2026-04-01T00:00:00Z"
    sub = radar.run(
        db,
        "alice",
        "subscribe",
        {
            "query": "new battery recycling rules",
            "interval_days": 3,
            "now": start,
        },
    )
    due = radar.run(db, "bob", "research", {"now": start})["due"]
    assert [(item["id"], item["query"]) for item in due] == [
        (sub["id"], "new battery recycling rules")
    ]
    # Delivery is not acknowledged until the caller completes its scan. Empty
    # results count as a successful check and roll the monitor forward.
    assert radar.run(db, "bob", "research", {"now": start})["due"] == due
    radar.run(
        db,
        "bob",
        "scan",
        {
            "items": [],
            "subscription_id": sub["id"],
            "now": start,
        },
    )
    assert radar.run(db, "bob", "research", {"now": start})["due"] == []
    next_due = radar.run(db, "alice", "research", {"now": "2026-04-04T00:00:00Z"})[
        "due"
    ]
    assert next_due[0]["id"] == sub["id"]


def test_subscriptions_list_deduplicate_unsubscribe_and_forget(db):
    sub = radar.run(
        db, "alice", "subscribe", {"query": "  city zoning  ", "interval_days": 5}
    )
    same = radar.run(
        db, "bob", "subscribe", {"query": "city   zoning", "interval_days": 5}
    )
    assert same["created"] is False
    assert same["id"] == sub["id"]
    assert len(radar.run(db, "bob", "subscriptions", {})["subscriptions"]) == 1
    radar.run(db, "alice", "scan", {"items": [source()]})
    result = radar.run(db, "bob", "forget", {"category": "emails", "id": "1"})
    assert result == {
        "forgotten_evidence": 1,
        "forgotten_results": 0,
        "forgotten_items": 1,
    }
    assert radar.run(db, "alice", "inbox", {})["total"] == 0
    assert (
        radar.run(db, "bob", "unsubscribe", {"id": sub["id"]})["unsubscribed"] is True
    )
    assert radar.run(db, "alice", "subscriptions", {})["subscriptions"] == []


def test_monitor_keeps_latest_result_even_without_commitment_and_deduplicates(db):
    sub = radar.run(db, "a", "subscribe", {"query": "new tax guidance"})
    first = {
        "category": "documents",
        "id": "memo-1",
        "title": "Tax guidance",
        "text": "The department published a new guidance document.",
        "url": "https://example.test/tax",
    }
    radar.run(
        db,
        "a",
        "scan",
        {
            "items": [first],
            "subscription_id": sub["id"],
            "now": "2026-07-01T00:00:00Z",
        },
    )
    updated = dict(
        first,
        title="Updated tax guidance",
        text="The department clarified the effective date.",
    )
    radar.run(
        db,
        "a",
        "scan",
        {
            "items": [updated],
            "subscription_id": sub["id"],
            "now": "2026-07-02T00:00:00Z",
        },
    )
    monitors = radar.run(db, "b", "subscriptions", {})["subscriptions"]
    assert len(monitors) == 1
    assert monitors[0]["results"] == [
        {
            "category": "documents",
            "id": "memo-1",
            "title": "Updated tax guidance",
            "url": "https://example.test/tax",
            "excerpt": "The department clarified the effective date.",
            "scanned_at": "2026-07-02T00:00:00Z",
        }
    ]
    assert radar.run(db, "a", "inbox", {})["total"] == 0
    assert radar.run(db, "a", "forget", {"category": "documents", "id": "memo-1"}) == {
        "forgotten_evidence": 0,
        "forgotten_results": 1,
        "forgotten_items": 0,
    }
    assert radar.run(db, "b", "subscriptions", {})["subscriptions"][0]["results"] == []


def test_accept_callback_runs_before_review_commit_and_failure_keeps_pending(db):
    radar.run(db, "a", "scan", {"items": [source()]})
    item = radar.run(db, "a", "inbox", {})["items"][0]
    seen = []
    accepted = radar.run(
        db,
        "b",
        "review",
        {"id": item["id"], "decision": "accept"},
        on_accept=lambda value: seen.append(value) or {"work_id": "work-1"},
    )
    assert seen[0]["status"] == "accepted"
    assert seen[0]["evidence"] == item["evidence"]
    assert accepted["accept_result"] == {"work_id": "work-1"}

    radar.run(
        db, "a", "scan", {"items": [source("2", "We will deliver the signed copy.")]}
    )
    pending = radar.run(db, "a", "inbox", {})["items"][0]
    with pytest.raises(RuntimeError):
        radar.run(
            db,
            "b",
            "review",
            {"id": pending["id"], "decision": "accept"},
            on_accept=lambda _value: (_ for _ in ()).throw(RuntimeError("failed")),
        )
    assert radar.run(db, "a", "inbox", {})["total"] == 1


def test_forget_keeps_candidate_if_other_evidence_remains(db):
    radar.run(db, "a", "scan", {"items": [source("1"), source("2")]})
    item = radar.run(db, "a", "inbox", {})["items"][0]
    assert len(item["evidence"]) == 2
    assert radar.run(db, "b", "forget", {"category": "emails", "id": "1"}) == {
        "forgotten_evidence": 1,
        "forgotten_results": 0,
        "forgotten_items": 0,
    }
    remaining = radar.run(db, "a", "inbox", {})["items"][0]
    assert len(remaining["evidence"]) == 1
    assert remaining["evidence"][0]["id"] == "2"


@pytest.mark.parametrize(
    "args",
    [
        {
            "items": [{"category": "emails", "id": "1", "title": "x", "text": "ok"}]
            * 101
        },
        {
            "items": [
                {
                    "category": "emails",
                    "id": "1",
                    "title": "x",
                    "text": "I'll send " + "x" * 50_001,
                }
            ]
        },
    ],
)
def test_scan_bounds_input(db, args):
    with pytest.raises(ValueError):
        radar.run(db, "a", "scan", args)

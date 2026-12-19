"""Exercise synthetic mail through the real Personal ASGI app and host collectors."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import json
from pathlib import Path
import runpy
import sys

from fastapi.testclient import TestClient
import pytest

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "agent-gateway"))
sys.path.insert(0, str(ROOT / "scripts"))
import hub_commitments
import personal


@pytest.fixture
def journey(tmp_path, monkeypatch):
    # Each client uses a separate grant. The only shared context is the
    # service's disposable state, exactly as on a cold client handoff.
    permissions = {
        "operator": "atlas.ingest radar.scan outcomes.publish outcomes.reserve outcomes.receipt",
        "owner": "radar.inbox radar.review work.create work.list work.get work.update outcomes.brief",
        "reader": "radar.review work.resume",
        "assistant": "work.resume work.history work.get knowledge.read outcomes.list",
        "restricted": "work.resume work.get knowledge.read outcomes.list",
    }
    policy = {}
    tokens = {}
    for actor, actions in permissions.items():
        token = hashlib.sha256(f"synthetic-{actor}".encode()).hexdigest()
        tokens[actor] = token
        policy[actor] = dict(sha256=hashlib.sha256(token.encode()).hexdigest(),
                             categories=["emails"] if actor == "assistant" else ["agent"],
                             allow=actions.split())
    importlib.reload(personal)
    monkeypatch.setattr(personal, "STATE", tmp_path / "state")
    monkeypatch.setattr(personal, "POLICY", tmp_path / "agents.json")
    personal.POLICY.write_text(json.dumps(policy))
    monkeypatch.setattr(personal.oauth_bridge, "metadata", lambda: None)

    async def no_provider(*args, **kwargs):
        pytest.fail("this handoff must never fetch mail, files or upstream data")

    monkeypatch.setattr(personal, "upstream", no_provider)
    base = "http://localhost:3122"

    def call(actor, tool, action, *, expected_http=200, **args):
        headers = {"Authorization": "Bearer " + tokens[actor]}
        with closing(TestClient(personal.app, base_url=base, headers=headers)) as client:
            response = client.post("/tools/" + tool, json={"action": action, "args": args})
        assert response.status_code == expected_http, (actor, tool, action, response.text)
        return response.json()

    pump = runpy.run_path(str(ROOT / "scripts/hub-pump.py"))
    monkeypatch.setitem(pump["deliver"].__globals__, "call",
                        lambda tool, action, **args: call("operator", tool, action, **args))
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def mail(mid, text):
        at = (now - timedelta(minutes=60-mid)).isoformat()
        meta = dict(subject="Contract review", account="office", folder="INBOX",
                    sender="Alex <alex@example.test>", receiver="owner@example.test",
                    created_at=at, date=at, lifecycle_status="active", message_id=f"m{mid}",
                    references_ids="m1" if mid > 1 else "")
        body = f"Subject: Contract review\nFrom: Alex\nDate: {at}\n\nBody:\n{text}"
        pump["deliver"](dict(category="emails", source_id=mid, revision=mid),
                        row=dict(body=body, meta=meta))

    def refresh():
        snapshots = hub_commitments.collect(tmp_path, now=datetime.now(timezone.utc))
        for snapshot in snapshots:
            assert snapshot["state"] == "ok", snapshot
            published = call("operator", "outcomes", "publish", **snapshot)
            assert published["observed"] == len(snapshot["items"])
        return call("owner", "outcomes", "brief")["items"]

    with TestClient(personal.app, base_url=base):
        assert call("owner", "work", "list")["total"] == 0
        yield call, mail, refresh, now.date()


@pytest.mark.parametrize("terminal,reason,finish", [
    ("Never mind.", "cancelled", "cancelled"),
    ("Done.", "progress", "done"),
])
def test_owner_review_amendment_cold_resume_and_explicit_finish(journey, terminal, reason, finish):
    call, mail, refresh, today = journey
    proposed = (today + timedelta(days=8)).isoformat()
    chosen = (today + timedelta(days=7)).isoformat()
    revised = (today + timedelta(days=5)).isoformat()
    mail(1, f"Please send the contract by {proposed}.")
    pending, = refresh()
    card, = call("owner", "radar", "inbox")["items"]
    assert pending["feed"] == "radar"
    assert pending["evidence"] == ["radar:" + card["id"], "emails:1"]
    assert card["direction"] == "mine" and card["due_date"] == proposed
    review = dict(id=card["id"], revision=card["revision"], decision="accept",
                  direction="waiting", owner="Alex", due_date=chosen,
                  next_step="Check whether Alex sent the contract.")
    call("reader", "radar", "review", expected_http=403, **review)
    assert call("owner", "work", "list")["total"] == 0
    accepted = call("owner", "radar", "review", **review)
    work = accepted["accept_result"]
    wid = work["id"]
    assert accepted["reviewed_by"] == "owner" and work["created_by"] == "owner"
    assert work["evidence_pointers"] == ["emails:1"]
    assert work["metadata"] == dict(direction="waiting", radar_id=card["id"],
                                    radar_revision=card["revision"])
    assert work["owner"] == "Alex" and work["due_date"] == chosen
    assert work["next_step"] == review["next_step"]
    call("owner", "radar", "review", expected_http=422, **review)
    assert call("owner", "work", "list")["total"] == 1
    assert not call("owner", "outcomes", "brief")["items"]
    assert not refresh()

    mail(2, f"Correction: {revised} instead.\n> Please send the contract by {proposed}.")
    change, = refresh()
    assert change["feed"] == "work" and change["work_id"] == wid
    assert revised in change["reason"] and change["due_date"] == chosen
    assert call("owner", "work", "get", id=wid) == work
    call("reader", "work", "resume", id=wid, expected_http=403)
    handoff = call("assistant", "work", "resume", id=wid)
    assert handoff["owner"] == "Alex" and handoff["next_step"] == review["next_step"]
    assert handoff["version"] == 1 and handoff["due_date"] == chosen
    assert handoff["changes"][0]["actor"] == "owner"
    assert handoff["evidence"] == ["emails:1"]
    assert handoff["updates"][0]["evidence"] == ["work:" + wid, "radar:" + card["id"], "emails:2"]
    assert handoff["direction"] == "waiting"
    limited = call("restricted", "work", "resume", id=wid)
    assert "changes" not in limited and "emails:" not in json.dumps(limited)
    assert limited["updates"][0]["reason"] == change["reason"]
    call("assistant", "work", "update", id=wid, status="done", expected_version=1,
         idempotency_key="not-allowed", expected_http=403)

    # Confirming the date retires only the advisory. No acceptance or
    # evidence update independently closes a trusted commitment.
    long_project = "Contract renewal " + "x" * 180
    changed = call(
        "owner", "work", "update", id=wid, expected_version=1,
        idempotency_key="confirm-date", due_date=revised,
        metadata={"project": long_project},
    )
    assert changed["version"] == 2 and not refresh()
    mail(3, terminal)
    closed_hint, = refresh()
    assert reason in closed_hint["reason"] and closed_hint["revision"] != change["revision"]
    assert closed_hint["evidence"][-1] == "emails:3"
    handoff = call("assistant", "work", "resume", id=wid, since_version=1)
    assert handoff["due_date"] == revised and handoff["status"] == work["status"]
    assert handoff["project"] == long_project[:150] and handoff["direction"] == "waiting"
    assert [entry["version"] for entry in handoff["changes"]] == [2]
    assert reason in handoff["updates"][0]["reason"]
    finish_args = dict(id=wid, status=finish, idempotency_key="finish")
    call("owner", "work", "update", expected_version=1, expected_http=422, **finish_args)
    assert call("owner", "outcomes", "brief")["total"] == 1
    finished = call("owner", "work", "update", expected_version=2, **finish_args)
    assert finished["version"] == 3 and finished["status"] == finish
    assert not call("owner", "outcomes", "brief")["items"]
    for _ in range(2):
        assert not refresh()
    final = call("assistant", "work", "resume", id=wid, since_version=2)
    assert final["version"] == 3 and final["status"] == finish and not final["updates"]
    assert not call("operator", "outcomes", "reserve", token="no-stale-alert")["reserved"]


@pytest.mark.parametrize("decision", ["accept", "dismiss"])
def test_stale_review_does_not_consume_changed_request(journey, decision):
    call, mail, refresh, today = journey
    mail(1, "Please review the proposal tomorrow.")
    old, = call("owner", "radar", "inbox")["items"]
    mail(2, f"Correction: {today + timedelta(days=4)} instead.")
    latest, = refresh()
    call("owner", "radar", "review", id=old["id"], revision=old["revision"],
         decision=decision, expected_http=422)
    current, = call("owner", "radar", "inbox")["items"]
    assert current["id"] == old["id"] and current["revision"] != old["revision"]
    assert call("owner", "work", "list")["total"] == 0
    assert call("owner", "outcomes", "brief")["items"] == [latest]
    call("owner", "radar", "review", id=current["id"], revision=current["revision"],
         decision=decision)
    assert not refresh()

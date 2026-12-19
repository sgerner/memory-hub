import json
from pathlib import Path
import runpy
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "deploy/hermes"), str(ROOT / "agent-gateway")]
import personal_receipts as receipts
import outcomes


@pytest.fixture
def scheduled(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "cron").mkdir()
    (tmp_path / ".watch-token").write_text("private")
    (tmp_path / ".outcome-brief").touch()
    (tmp_path / "cron/jobs.json").write_text(
        json.dumps(
            dict(
                jobs=[
                    dict(id="job", script="personal_morning.py", enabled=True),
                    dict(id="other", script="personal_afternoon.py", enabled=True),
                ]
            )
        )
    )
    source = Path(__file__).with_name("personal_watch.py")
    run = runpy.run_path(shutil.copy(source, tmp_path / "scripts"))["run"]
    now = datetime.now(timezone.utc)
    with sqlite3.connect(tmp_path / "cron/executions.db") as db:
        db.execute(
            "CREATE TABLE executions(id,job_id,status,started_at,finished_at,delivery_outcome)"
        )
        db.execute(
            "INSERT INTO executions VALUES('a1','job','running',?,NULL,NULL)",
            (now.isoformat(),),
        )
    ledger = tmp_path / "outcomes.sqlite"

    def call(tool, action, **args):
        if tool == "mail":
            return dict(accounts=[])
        if tool == "outcomes":
            return outcomes.run(ledger, "hermes-watch", action, args)
        raise AssertionError

    run.__globals__["call"] = call
    call(
        "outcomes",
        "publish",
        feed="work",
        state="ok",
        items=[
            dict(
                key="a",
                title="Review change",
                reason="Date changed",
                prepared="secret note",
                evidence=["emails:1"],
            )
        ],
    )
    return run, call, ledger


@pytest.mark.parametrize(
    "status,transport,expected",
    [
        ("completed", "delivered", "delivered"),
        ("completed", "suppressed", "suppressed"),
        ("failed", "delivered", "failed"),
        ("completed", "failed", "failed"),
    ],
)
def test_actual_outcome_only(tmp_path, scheduled, status, transport, expected):
    run, call, ledger = scheduled
    assert run("morning", dry=True)["wakeAgent"]
    assert not call("outcomes", "summary")["events"]
    assert not run("alert", dry=True)["wakeAgent"]
    result = run("morning")
    assert result["reviews"] == 1
    assert all(
        text not in json.dumps(result)
        for text in ("secret note", "emails:1", receipts.token("a1"))
    )
    assert not run("morning")["wakeAgent"]
    assert call("outcomes", "summary")["events"] == {"selected": 1}

    def ack(key, event):
        call("outcomes", "receipt", token=key, event=event)

    assert receipts.reconcile(ledger, tmp_path, ack) == 0
    with sqlite3.connect(tmp_path / "cron/executions.db") as db:
        db.execute(
            "UPDATE executions SET status=?,finished_at=?,delivery_outcome=?",
            (status, datetime.now(timezone.utc).isoformat(), transport),
        )
    assert receipts.reconcile(ledger, tmp_path, ack) == 1
    assert receipts.reconcile(ledger, tmp_path, ack) == 0
    assert call("outcomes", "summary")["events"] == {"selected": 1, expected: 1}
    assert call("outcomes", "brief")["total"] == int(expected == "failed")
    assert call("outcomes", "list")["total"] == 1


def test_ambiguous_job_never_gets_credit(tmp_path, scheduled):
    run, call, ledger = scheduled
    with sqlite3.connect(tmp_path / "cron/executions.db") as db:
        db.execute(
            "INSERT INTO executions SELECT 'another',job_id,status,started_at,NULL,NULL FROM executions"
        )
    assert not receipts.current(tmp_path, "morning", time.time())
    assert run("morning")["reviews"] == 1
    assert not call("outcomes", "summary")["events"]


def test_header_budget_and_deduplication(tmp_path, scheduled):
    run, call, ledger = scheduled

    def stub(tool, action, **args):
        if tool == "mail":
            return {"accounts": ["example"]}
        return call(tool, action, **args)

    run.__globals__["call"] = stub
    run.__globals__["inbox"] = lambda account: [
        (str(i), dict(seen=False, hours_old=i, subject="example")) for i in range(4)
    ]
    assert len(run("morning", dry=True)["untrusted_headers"]) == 2
    assert not (tmp_path / ".brief-headers").exists()
    assert len(run("morning")["untrusted_headers"]) == 2
    assert "example" not in (tmp_path / ".brief-headers").read_text()
    assert len(run("morning")["untrusted_headers"]) == 2
    assert not run("morning")["wakeAgent"]

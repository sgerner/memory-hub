import hashlib
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
import sqlite3
import sys
import runpy

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "agent-gateway"), str(ROOT / "scripts")]
import hub_checks as checks
import outcomes

NOW = datetime(2026, 11, 23, 14, tzinfo=timezone.utc)


def test_verified_and_expired_receipts(tmp_path, monkeypatch):
    state = tmp_path / "state"
    (state / "files").mkdir(parents=True)
    with sqlite3.connect(state / "activity.sqlite") as db:
        db.execute("create table alive(k)")
    name = NOW.strftime("%Y%m%d-%H%M%S")
    dest = tmp_path / "snapshots" / name
    dest.mkdir(parents=True)
    runpy.run_path(str(ROOT / "scripts/backup-personal-state.py"))["snapshot"](
        state, dest, None
    )
    receipt = dest.parent / ".offsite-verified"
    (tmp_path / "offsite.enabled").touch()
    status = tmp_path / "status"
    status.mkdir()
    monkeypatch.setenv("HUB_STATUS_DIR", str(status))
    for k in checks.WORKERS:
        (status / f"{k}.json").write_text(
            json.dumps(dict(status="idle", last_success_at=NOW.isoformat()))
        )

    def check(now=NOW, delayed=0):
        value = checks.operations(
            tmp_path, now=now, sql=lambda q: [json.dumps([3, delayed])]
        )
        outcomes.run(
            state / "outcomes.sqlite", "operator", "publish", value, now=now.timestamp()
        )
        return value

    assert "off-host" in check()["items"][0]["reason"]
    receipt.write_text(name + " " + "0" * 64)
    assert not check()["metrics"]["offsite_verified"]
    receipt.write_text(
        name + " " + hashlib.sha256((dest / "manifest.json").read_bytes()).hexdigest()
    )
    assert not check()["items"]
    assert check()["metrics"]["local_verified"] == 1
    assert check()["metrics"]["offsite_verified"] == 1
    assert "overdue" in check(delayed=1)["items"][0]["reason"]
    late = check(NOW + timedelta(hours=49))
    assert late["metrics"]["concerns"] >= 3
    assert late["metrics"]["offsite_verified"] == 0
    (dest / "activity.sqlite").write_bytes(b"broken")
    assert check()["metrics"]["local_verified"] == 0


def test_learning_uses_distinct_owner_feedback_and_ignores_silence(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    stamp = NOW.timestamp()

    def run(action, **args):
        return outcomes.run(state / "outcomes.sqlite", "owner", action, args, now=stamp)

    run(
        "publish",
        feed="decisions",
        state="ok",
        items=[dict(key=str(i), title="Test", reason="A change") for i in range(5)],
    )
    run("reserve", token="batch")
    run("receipt", token="batch", event="suppressed")
    assert not checks.learning(tmp_path, now=NOW)["items"]
    for i in run("list")["items"][:3]:
        run("mark", event="irrelevant", id=i["id"], revision=i["revision"])
    data = checks.learning(tmp_path, now=NOW)
    assert data["metrics"]["irrelevant"] == 3
    assert data["metrics"]["batches_suppressed"] == 1
    assert data["metrics"]["batches_delivered"] == 0
    assert data["items"][0]["key"] == "noise-decisions"
    run("publish", **data)
    assert not checks.learning(tmp_path, now=NOW + timedelta(days=31))["items"]

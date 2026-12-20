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
        state, dest, None, now=NOW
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


def _make_state_and_status(tmp_path, monkeypatch):
    state = tmp_path / "state"
    (state / "files").mkdir(parents=True)
    with sqlite3.connect(state / "activity.sqlite") as db:
        db.execute("create table alive(k)")
    status = tmp_path / "status"
    status.mkdir()
    monkeypatch.setenv("HUB_STATUS_DIR", str(status))
    for k in checks.WORKERS:
        (status / f"{k}.json").write_text(
            json.dumps(dict(status="idle", last_success_at=NOW.isoformat()))
        )
    return state, status


def test_timezone_snapshots_with_metadata_verify_cleanly(tmp_path, monkeypatch):
    backup_mod = runpy.run_path(str(ROOT / "scripts/backup-personal-state.py"))
    # Asia/Tokyo (UTC+9) and America/Phoenix (UTC-7) local-time directory names
    for label, offset_hours in (("tokyo", 9), ("phoenix", -7)):
        home = tmp_path / label
        state, _ = _make_state_and_status(home, monkeypatch)
        local_tz = timezone(timedelta(hours=offset_hours))
        local_name = NOW.astimezone(local_tz).strftime("%Y%m%d-%H%M%S")
        dest = home / "snapshots" / local_name
        dest.mkdir(parents=True)
        backup_mod["snapshot"](state, dest, None, now=NOW)
        digest = hashlib.sha256((dest / "manifest.json").read_bytes()).hexdigest()
        (dest.parent / ".offsite-verified").write_text(f"{local_name} {digest}\n")
        (home / "offsite.enabled").touch()

        result = checks.operations(home, now=NOW, sql=lambda q: [json.dumps([0, 0])])
        assert result["state"] == "ok"
        assert not result["items"]
        assert result["metrics"]["local_verified"] == 1
        assert result["metrics"]["offsite_verified"] == 1
        assert result["metrics"]["snapshot_age_minutes"] == 0
        assert result["metrics"]["offsite_age_minutes"] == 0


def test_legacy_local_time_snapshot_reports_skew_without_false_corruption(
    tmp_path, monkeypatch
):
    backup_mod = runpy.run_path(str(ROOT / "scripts/backup-personal-state.py"))
    state, _ = _make_state_and_status(tmp_path, monkeypatch)
    tokyo_tz = timezone(timedelta(hours=9))
    local_name = NOW.astimezone(tokyo_tz).strftime("%Y%m%d-%H%M%S")
    dest = tmp_path / "snapshots" / local_name
    dest.mkdir(parents=True)
    backup_mod["snapshot"](state, dest, None, now=NOW)
    # Remove metadata.json to simulate a legacy snapshot created before UTC metadata existed.
    (dest / "metadata.json").unlink()
    digest = hashlib.sha256((dest / "manifest.json").read_bytes()).hexdigest()
    (dest.parent / ".offsite-verified").write_text(f"{local_name} {digest}\n")
    (tmp_path / "offsite.enabled").touch()

    result = checks.operations(tmp_path, now=NOW, sql=lambda q: [json.dumps([0, 0])])
    assert result["metrics"]["local_verified"] == 1
    assert result["metrics"]["offsite_verified"] == 0
    assert result["items"]
    prepared = result["items"][0]["prepared"]
    assert "future" in prepared.lower() or "skew" in prepared.lower()
    assert "integrity" not in prepared.lower()
    assert "does not match its snapshot manifest" not in prepared.lower()


def test_corrupted_snapshot_reports_integrity_failure(tmp_path, monkeypatch):
    backup_mod = runpy.run_path(str(ROOT / "scripts/backup-personal-state.py"))
    state, _ = _make_state_and_status(tmp_path, monkeypatch)
    name = NOW.strftime("%Y%m%d-%H%M%S")
    dest = tmp_path / "snapshots" / name
    dest.mkdir(parents=True)
    backup_mod["snapshot"](state, dest, None, now=NOW)
    (dest / "activity.sqlite").write_bytes(b"corrupted-sqlite-bytes")

    result = checks.operations(tmp_path, now=NOW, sql=lambda q: [json.dumps([0, 0])])
    assert result["metrics"]["local_verified"] == 0
    assert result["items"]
    prepared = result["items"][0]["prepared"]
    assert "checksum or sqlite integrity" in prepared.lower()
    assert "skew" not in prepared.lower()


def test_status_dir_discovered_from_dotenv_memory_data_dir(tmp_path, monkeypatch):
    backup_mod = runpy.run_path(str(ROOT / "scripts/backup-personal-state.py"))
    home = tmp_path / "home"
    state = home / "state"
    (state / "files").mkdir(parents=True)
    with sqlite3.connect(state / "activity.sqlite") as db:
        db.execute("create table alive(k)")
    name = NOW.strftime("%Y%m%d-%H%M%S")
    dest = home / "snapshots" / name
    dest.mkdir(parents=True)
    backup_mod["snapshot"](state, dest, None, now=NOW)

    data_dir = tmp_path / "memory-data"
    status_dir = data_dir / "status"
    status_dir.mkdir(parents=True)
    for k in checks.WORKERS:
        (status_dir / f"{k}.json").write_text(
            json.dumps(dict(status="idle", last_success_at=NOW.isoformat()))
        )
    # Failing database dump and stale email worker
    (status_dir / "backup.json").write_text(
        json.dumps(dict(status="error", last_success_at=NOW.isoformat()))
    )
    (status_dir / "email-worker.json").write_text(
        json.dumps(
            dict(
                status="idle",
                last_success_at=(NOW - timedelta(hours=5)).isoformat(),
            )
        )
    )
    env_file = tmp_path / ".env"
    env_file.write_text(f"MEMORY_DATA_DIR={data_dir}\n")

    monkeypatch.delenv("HUB_STATUS_DIR", raising=False)
    monkeypatch.delenv("MEMORY_DATA_DIR", raising=False)
    monkeypatch.setattr(checks, "ENV_FILE", env_file)
    monkeypatch.setattr(checks, "LEGACY_STATUS_DIR", tmp_path / "nonexistent-legacy")

    result = checks.operations(home, now=NOW, sql=lambda q: [json.dumps([0, 0])])
    assert result["state"] == "ok"
    assert result["items"]
    prepared = result["items"][0]["prepared"]
    assert "latest database dump failed" in prepared.lower()
    assert "email ingestion has no verified success" in prepared.lower()

    # Explicit HUB_STATUS_DIR overrides .env MEMORY_DATA_DIR
    override_status = tmp_path / "override-status"
    override_status.mkdir()
    for k in checks.WORKERS:
        (override_status / f"{k}.json").write_text(
            json.dumps(dict(status="idle", last_success_at=NOW.isoformat()))
        )
    monkeypatch.setenv("HUB_STATUS_DIR", str(override_status))
    overridden = checks.operations(home, now=NOW, sql=lambda q: [json.dumps([0, 0])])
    assert overridden["state"] == "ok"
    assert not overridden["items"]

    # Legacy ~/opt/appdata/memory-hub/status is used when present and neither HUB_STATUS_DIR nor MEMORY_DATA_DIR is set
    monkeypatch.delenv("HUB_STATUS_DIR", raising=False)
    monkeypatch.setattr(checks, "ENV_FILE", tmp_path / "missing.env")
    monkeypatch.setattr(checks, "LEGACY_STATUS_DIR", override_status)
    legacy = checks.operations(home, now=NOW, sql=lambda q: [json.dumps([0, 0])])
    assert legacy["state"] == "ok"
    assert not legacy["items"]


def test_missing_status_dir_returns_partial_and_preserves_prior_findings(
    tmp_path, monkeypatch
):
    backup_mod = runpy.run_path(str(ROOT / "scripts/backup-personal-state.py"))
    home = tmp_path / "home"
    state = home / "state"
    (state / "files").mkdir(parents=True)
    with sqlite3.connect(state / "activity.sqlite") as db:
        db.execute("create table alive(k)")
    name = NOW.strftime("%Y%m%d-%H%M%S")
    dest = home / "snapshots" / name
    dest.mkdir(parents=True)
    backup_mod["snapshot"](state, dest, None, now=NOW)

    # Publish an earlier finding into outcomes.sqlite
    outcomes.run(
        state / "outcomes.sqlite",
        "operator",
        "publish",
        dict(
            feed="operations",
            state="ok",
            items=[
                dict(
                    key="health",
                    revision="prior-rev",
                    title="Check recovery or source coverage",
                    priority=4,
                    reason="Prior database dump failure.",
                )
            ],
        ),
        now=(NOW - timedelta(minutes=30)).timestamp(),
    )

    monkeypatch.delenv("HUB_STATUS_DIR", raising=False)
    monkeypatch.delenv("MEMORY_DATA_DIR", raising=False)
    monkeypatch.setattr(checks, "ENV_FILE", tmp_path / "missing.env")
    monkeypatch.setattr(checks, "LEGACY_STATUS_DIR", tmp_path / "missing-legacy")

    result = checks.operations(home, now=NOW, sql=lambda q: [json.dumps([0, 0])])
    assert result["state"] == "partial"
    assert "skipped" in result["reason"].lower()
    assert "database dump" in result["reason"].lower()
    assert not result["items"]

    outcomes.run(
        state / "outcomes.sqlite",
        "operator",
        "publish",
        result,
        now=NOW.timestamp(),
    )
    listed = outcomes.run(
        state / "outcomes.sqlite",
        "owner",
        "list",
        {"feed": "operations", "all": True},
        now=NOW.timestamp(),
    )
    assert listed["total"] == 1
    assert listed["items"][0]["reason"] == "Prior database dump failure."
    assert listed["items"][0]["state"] != "withdrawn"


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

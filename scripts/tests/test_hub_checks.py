import hashlib
import json
import os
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
SNAPSHOT = runpy.run_path(str(ROOT / "scripts/backup-personal-state.py"))["snapshot"]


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


def _setup_snapshot_env(
    tmp_path,
    monkeypatch,
    when=NOW,
    *,
    include_journal=True,
    include_outcomes=True,
):
    state = tmp_path / "state"
    (state / "files").mkdir(parents=True, exist_ok=True)
    (state / "files/note.txt").write_text("hello snapshot\n")
    with sqlite3.connect(state / "activity.sqlite") as db:
        db.execute("create table if not exists alive(k)")
    if include_outcomes:
        with sqlite3.connect(state / "outcomes.sqlite") as db:
            db.execute("create table if not exists meta(k)")
    mail_dir = None
    if include_journal:
        mail_dir = tmp_path / "mail-journal"
        mail_dir.mkdir(exist_ok=True)
        with sqlite3.connect(mail_dir / "actions.sqlite") as db:
            db.execute("create table if not exists actions(k)")
    name = when.strftime("%Y%m%d-%H%M%S")
    dest = tmp_path / "snapshots" / name
    dest.mkdir(parents=True)
    SNAPSHOT(state, dest, mail_dir, now=when)
    status = tmp_path / "status"
    status.mkdir(exist_ok=True)
    monkeypatch.setenv("HUB_STATUS_DIR", str(status))
    for k in checks.WORKERS:
        (status / f"{k}.json").write_text(
            json.dumps(dict(status="idle", last_success_at=when.isoformat()))
        )
    return dest


def _count_verify(monkeypatch):
    calls = []
    real_verify = checks.VERIFY

    def counted(root):
        calls.append(root)
        return real_verify(root)

    monkeypatch.setattr(checks, "VERIFY", counted)
    return calls


def test_local_verification_cache_reuses_receipt_and_preserves_metrics(
    tmp_path, monkeypatch
):
    dest = _setup_snapshot_env(tmp_path, monkeypatch)
    calls = _count_verify(monkeypatch)
    receipt = dest.parent / ".local-verified"

    first = checks.operations(tmp_path, now=NOW, sql=lambda q: [json.dumps([0, 0])])
    assert len(calls) == 1
    assert receipt.is_file() and not receipt.is_symlink()
    assert first["metrics"]["local_verified"] == 1
    assert first["metrics"]["journal_included"] == 1
    assert first["metrics"]["outcomes_included"] == 1
    assert not first["items"]

    saved = json.loads(receipt.read_text())
    assert saved["snapshot"] == dest.name
    assert saved["manifest_sha256"] == hashlib.sha256(
        (dest / "manifest.json").read_bytes()
    ).hexdigest()
    assert set(saved["entries"]) == {
        "activity.sqlite",
        "outcomes.sqlite",
        "mail/actions.sqlite",
        "files/note.txt",
    }

    second = checks.operations(
        tmp_path,
        now=NOW + timedelta(minutes=15),
        sql=lambda q: [json.dumps([0, 0])],
    )
    assert len(calls) == 1
    assert second["metrics"]["local_verified"] == 1
    assert second["metrics"]["journal_included"] == 1
    assert second["metrics"]["outcomes_included"] == 1
    assert not second["items"]

    # Receipt older than 24 hours triggers full re-verification.
    expired = checks.operations(
        tmp_path,
        now=NOW + timedelta(hours=24, seconds=1),
        sql=lambda q: [json.dumps([0, 0])],
    )
    assert len(calls) == 2
    assert expired["metrics"]["local_verified"] == 1


def test_local_verification_cache_invalidates_on_mutations_and_new_snapshot(
    tmp_path, monkeypatch
):
    dest = _setup_snapshot_env(tmp_path, monkeypatch)
    calls = _count_verify(monkeypatch)
    receipt = dest.parent / ".local-verified"

    def run_ops(when=NOW):
        return checks.operations(tmp_path, now=when, sql=lambda q: [json.dumps([0, 0])])

    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 1
    assert receipt.exists()

    # 1. Changing manifest.json invalidates cache and triggers VERIFY.
    manifest_path = dest / "manifest.json"
    original_manifest = manifest_path.read_bytes()
    manifest_path.write_bytes(original_manifest + b"\n")
    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 2
    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 2

    # 2. Hardlinking an entry (st_nlink != 1) invalidates cache and fails VERIFY.
    note = dest / "files/note.txt"
    hardlink = tmp_path / "note-hardlink.txt"
    os.link(note, hardlink)
    try:
        res = run_ops()
        assert res["metrics"]["local_verified"] == 0
        assert len(calls) == 3
        assert not receipt.exists()
    finally:
        hardlink.unlink()

    # Re-populate valid cache.
    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 4
    assert receipt.exists()

    # 3. Replacing a file with a symlink invalidates cache and fails VERIFY.
    note_backup = tmp_path / "note-backup.txt"
    note_backup.write_bytes(note.read_bytes())
    note.unlink()
    note.symlink_to(note_backup)
    res = run_ops()
    assert res["metrics"]["local_verified"] == 0
    assert len(calls) == 5
    assert not receipt.exists()
    note.unlink()
    note.write_bytes(note_backup.read_bytes())

    # Re-populate valid cache.
    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 6
    assert receipt.exists()

    # 4. Modifying activity.sqlite in place invalidates cache and fails VERIFY.
    activity = dest / "activity.sqlite"
    activity_backup = activity.read_bytes()
    activity.write_bytes(b"corrupted")
    res = run_ops()
    assert res["metrics"]["local_verified"] == 0
    assert len(calls) == 7
    assert not receipt.exists()
    activity.write_bytes(activity_backup)

    # Re-populate valid cache.
    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 8

    # 5. Creating a newer snapshot invalidates cache and switches receipt to it.
    later = NOW + timedelta(minutes=30)
    newer = _setup_snapshot_env(tmp_path, monkeypatch, when=later)
    res = run_ops(when=later)
    assert res["metrics"]["local_verified"] == 1
    assert len(calls) == 9
    assert json.loads(receipt.read_text())["snapshot"] == newer.name
    # Subsequent call on newer snapshot hits cache.
    assert run_ops(when=later + timedelta(minutes=5))["metrics"]["local_verified"] == 1
    assert len(calls) == 9


def test_local_verification_corrupt_unreadable_symlink_and_readonly_fallbacks(
    tmp_path, monkeypatch
):
    dest = _setup_snapshot_env(tmp_path, monkeypatch)
    calls = _count_verify(monkeypatch)
    receipt = dest.parent / ".local-verified"

    def run_ops():
        return checks.operations(tmp_path, now=NOW, sql=lambda q: [json.dumps([0, 0])])

    # Corrupt receipt falls back cleanly to VERIFY and rewrites a valid receipt.
    receipt.write_text("{not-json")
    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 1
    assert json.loads(receipt.read_text())["snapshot"] == dest.name

    # Unreadable receipt falls back cleanly to VERIFY and replaces receipt.
    receipt.chmod(0o000)
    try:
        assert run_ops()["metrics"]["local_verified"] == 1
        assert len(calls) == 2
    finally:
        if receipt.exists():
            receipt.chmod(0o600)
    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 2

    # Symlinked receipt is rejected, falls back to VERIFY, and is replaced atomically.
    target = tmp_path / "external-receipt.json"
    target.write_bytes(receipt.read_bytes())
    receipt.unlink()
    receipt.symlink_to(target)
    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 3
    assert not receipt.is_symlink()

    # Read-only snapshots directory ignores OSError when writing or unlinking receipt.
    receipt.unlink()
    dest.parent.chmod(0o500)
    try:
        assert run_ops()["metrics"]["local_verified"] == 1
        assert len(calls) == 4
        assert not receipt.exists()
    finally:
        dest.parent.chmod(0o700)

    # Re-create receipt, corrupt activity.sqlite, and verify unlink OSError is ignored.
    assert run_ops()["metrics"]["local_verified"] == 1
    assert len(calls) == 5
    assert receipt.exists()
    (dest / "activity.sqlite").write_bytes(b"corrupted")
    dest.parent.chmod(0o500)
    try:
        assert run_ops()["metrics"]["local_verified"] == 0
        assert len(calls) == 6
    finally:
        dest.parent.chmod(0o700)


def test_local_verification_skips_caching_on_replacement_during_verify(
    tmp_path, monkeypatch
):
    dest = _setup_snapshot_env(tmp_path, monkeypatch)
    receipt = dest.parent / ".local-verified"
    real_verify = checks.VERIFY
    calls = []
    on_verify = []

    def hooked_verify(root):
        calls.append(root)
        manifest = real_verify(root)
        if on_verify:
            action = on_verify.pop(0)
            action(root)
        return manifest

    monkeypatch.setattr(checks, "VERIFY", hooked_verify)

    def run_ops(when=NOW):
        return checks.operations(tmp_path, now=when, sql=lambda q: [json.dumps([0, 0])])

    # 1. Atomic replacement of activity.sqlite during VERIFY must skip writing the receipt.
    activity = dest / "activity.sqlite"
    original_activity = activity.read_bytes()

    def replace_activity(root):
        replacement = root / "activity.sqlite.replacement"
        replacement.write_bytes(b"corrupted-during-verify")
        os.replace(replacement, root / "activity.sqlite")

    on_verify.append(replace_activity)
    first = run_ops()
    assert len(calls) == 1
    assert first["metrics"]["local_verified"] == 1
    assert not receipt.exists()

    # Next check must re-run VERIFY instead of trusting the replaced bytes.
    second = run_ops(NOW + timedelta(minutes=15))
    assert len(calls) == 2
    assert second["metrics"]["local_verified"] == 0
    assert not receipt.exists()
    assert "checksum or sqlite integrity" in second["items"][0]["prepared"].lower()

    # Restore valid activity.sqlite and verify replacing manifest.json during VERIFY also skips caching.
    activity.write_bytes(original_activity)

    def replace_manifest(root):
        manifest_path = root / "manifest.json"
        replacement = root / "manifest.json.replacement"
        replacement.write_bytes(manifest_path.read_bytes())
        os.replace(replacement, manifest_path)

    on_verify.append(replace_manifest)
    third = run_ops(NOW + timedelta(minutes=30))
    assert len(calls) == 3
    assert third["metrics"]["local_verified"] == 1
    assert not receipt.exists()

    # Unchanged run populates the receipt.
    fourth = run_ops(NOW + timedelta(minutes=45))
    assert len(calls) == 4
    assert fourth["metrics"]["local_verified"] == 1
    assert receipt.exists()

    # 2. Replacement during re-verification of an expired receipt unlinks the stale receipt.
    on_verify.append(replace_activity)
    expired = run_ops(NOW + timedelta(hours=25))
    assert len(calls) == 5
    assert expired["metrics"]["local_verified"] == 1
    assert not receipt.exists()

    after_expired = run_ops(NOW + timedelta(hours=25, minutes=15))
    assert len(calls) == 6
    assert after_expired["metrics"]["local_verified"] == 0
    assert not receipt.exists()



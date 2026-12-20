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
    SNAPSHOT(state, dest, mail_dir)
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


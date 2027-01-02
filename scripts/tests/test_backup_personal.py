import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys

import pytest

SCRIPTS_DIR = Path(__file__).parents[1]
BACKUP_SCRIPT = SCRIPTS_DIR / "backup-personal-state.py"
PULL_SCRIPT = SCRIPTS_DIR / "pull-personal-backup.sh"


def _run_backup(*args):
    return subprocess.run(
        [sys.executable, BACKUP_SCRIPT, *args],
        capture_output=True,
        text=True,
    )


def _create_state(root):
    (root / "files").mkdir(parents=True)
    (root / "files" / "notes.md").write_text("test")
    conn = sqlite3.connect(root / "activity.sqlite")
    conn.execute("create table example as select 1 as id")
    conn.commit()
    conn.close()


def _install_mock_ssh_scp(tmp_path, remote_home):
    mock_bin = tmp_path / "mock-bin"
    mock_bin.mkdir()
    log_file = tmp_path / "mock-ssh-scp.log"

    ssh_script = mock_bin / "ssh"
    ssh_script.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "ssh %s\\n" "$*" >> "$MOCK_LOG"\n'
        "while [[ $# -gt 0 ]]; do\n"
        "  case $1 in\n"
        "    -o) shift 2 ;;\n"
        "    --) shift; break ;;\n"
        "    -*) shift ;;\n"
        "    *) break ;;\n"
        "  esac\n"
        "done\n"
        "host=$1\n"
        "shift\n"
        'cd "$MOCK_REMOTE_HOME"\n'
        'HOME="$MOCK_REMOTE_HOME" /bin/sh -c "$1"\n'
    )
    ssh_script.chmod(0o755)

    scp_script = mock_bin / "scp"
    scp_script.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "scp %s\\n" "$*" >> "$MOCK_LOG"\n'
        "while [[ $# -gt 0 ]]; do\n"
        "  case $1 in\n"
        "    -o) shift 2 ;;\n"
        "    -q|-r) shift ;;\n"
        "    --) shift; break ;;\n"
        "    -*) shift ;;\n"
        "    *) break ;;\n"
        "  esac\n"
        "done\n"
        "src_spec=$1\n"
        "dst=$2\n"
        "remote_path=${src_spec#*:}\n"
        'if [[ $remote_path == /* ]]; then\n'
        '  src=$remote_path\n'
        "else\n"
        '  src="$MOCK_REMOTE_HOME/$remote_path"\n'
        "fi\n"
        'cp -r "$src" "$dst"\n'
    )
    scp_script.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
    env["MOCK_REMOTE_HOME"] = str(remote_home)
    env["MOCK_LOG"] = str(log_file)
    return env, log_file


def test_online_restore(tmp_path):
    def run(*args):
        return subprocess.run([sys.executable, Path(__file__).parents[1]/"backup-personal-state.py", *args],
                              capture_output=True)
    root, backup, restored = [tmp_path / item for item in ("state", "backup", "restore")]
    (root/"files").mkdir(parents=True)
    (root/"files"/"notes.md").write_text("test")
    (root/"private").write_text("secret")
    conn = sqlite3.connect(root/"activity.sqlite")
    conn.execute("pragma journal_mode=wal")
    conn.execute("create table example as select 1 as id")
    conn.commit()
    sqlite3.connect(root/"actions.sqlite").close()
    assert run("backup", root, backup, "--mail-journal", root).returncode == 0
    conn.close()
    assert not (backup/"private").exists()
    assert run("restore", backup, restored).returncode == 0
    assert (restored/"mail/actions.sqlite").exists()
    assert sqlite3.connect(restored/"activity.sqlite").execute("select id from example").fetchone() == (1,)
    assert run("restore", backup, restored).returncode != 0
    (backup/"files/notes.md").write_text("changed")
    assert run("verify", backup).returncode != 0
    (root/"files/bad.md").symlink_to(root/"private")
    assert run("backup", root, tmp_path/"unsafe").returncode != 0


def test_pull_personal_backup_default_path(tmp_path):
    state = tmp_path / "state"
    _create_state(state)
    remote_home = tmp_path / "remote-home"
    snapshot_dir = remote_home / ".local/share/personal-hub/snapshots/20261213-120000"
    assert _run_backup("backup", state, snapshot_dir).returncode == 0

    env, _ = _install_mock_ssh_scp(tmp_path, remote_home)
    dest = tmp_path / "offsite"
    result = subprocess.run(
        ["bash", str(PULL_SCRIPT), "backup@example", str(dest)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Restored and verified 20261213-120000" in result.stdout
    assert (dest / "20261213-120000/files/notes.md").read_text() == "test"
    receipt = snapshot_dir.parent / ".offsite-verified"
    assert not receipt.exists()
    env["PERSONAL_BACKUP_REPORT"] = "1"
    cmd = ["bash", str(PULL_SCRIPT), "backup@example", str(dest)]
    assert subprocess.run(cmd, env=env, capture_output=True).returncode == 0
    name, digest = receipt.read_text().split()
    assert name == snapshot_dir.name and len(digest) == 64
    assert receipt.stat().st_mode & 0o777 == 0o600
    receipt.unlink()
    (snapshot_dir / "manifest.json").write_text("{}")
    assert subprocess.run(cmd, env=env, capture_output=True).returncode != 0
    assert not receipt.exists()


def test_pull_personal_backup_custom_remote_paths(tmp_path):
    state = tmp_path / "state"
    _create_state(state)
    remote_home = tmp_path / "remote-home"
    rel_snap = remote_home / "custom-snapshots/20261213-120500"
    abs_snap_root = tmp_path / "abs-snapshots"
    abs_snap = abs_snap_root / "20261213-121000"
    assert _run_backup("backup", state, rel_snap).returncode == 0
    assert _run_backup("backup", state, abs_snap).returncode == 0

    env, _ = _install_mock_ssh_scp(tmp_path, remote_home)

    dest_arg = tmp_path / "offsite-arg"
    res_arg = subprocess.run(
        ["bash", str(PULL_SCRIPT), "backup@example", str(dest_arg), "~/custom-snapshots/"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_arg.returncode == 0, res_arg.stderr
    assert "Restored and verified 20261213-120500" in res_arg.stdout
    assert (dest_arg / "20261213-120500/files/notes.md").exists()

    dest_env = tmp_path / "offsite-env"
    env_custom = env.copy()
    env_custom["PERSONAL_BACKUP_REMOTE_DIR"] = str(abs_snap_root)
    res_env = subprocess.run(
        ["bash", str(PULL_SCRIPT), "backup@example", str(dest_env)],
        env=env_custom,
        capture_output=True,
        text=True,
    )
    assert res_env.returncode == 0, res_env.stderr
    assert "Restored and verified 20261213-121000" in res_env.stdout
    assert (dest_env / "20261213-121000/files/notes.md").exists()


def test_pull_personal_backup_ignores_check_folders(tmp_path):
    state = tmp_path / "state"
    _create_state(state)
    remote_home = tmp_path / "remote-home"
    snap_root = remote_home / ".local/share/personal-hub/snapshots"
    valid_snap = snap_root / "20261213-120000"
    check_snap = snap_root / "20261213-120000-check"
    assert _run_backup("backup", state, valid_snap).returncode == 0
    assert _run_backup("restore", valid_snap, check_snap).returncode == 0

    env, _ = _install_mock_ssh_scp(tmp_path, remote_home)
    dest = tmp_path / "offsite"
    result = subprocess.run(
        ["bash", str(PULL_SCRIPT), "backup@example", str(dest)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Restored and verified 20261213-120000" in result.stdout
    assert (dest / "20261213-120000").is_dir()
    assert not (dest / "20261213-120000-check").exists()


def test_pull_personal_backup_empty_directory_reports_diagnostics(tmp_path):
    remote_home = tmp_path / "remote-home"
    snap_root = remote_home / ".local/share/personal-hub/snapshots"
    snap_root.mkdir(parents=True)
    # Include a non-timestamped check folder to ensure it still fails cleanly
    (snap_root / "20261213-120000-check").mkdir()
    (snap_root / "20261213-120000-check/manifest.json").write_text("{}")

    env, _ = _install_mock_ssh_scp(tmp_path, remote_home)
    dest = tmp_path / "offsite"
    result = subprocess.run(
        ["bash", str(PULL_SCRIPT), "backup@example", str(dest)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "backup@example" in result.stderr
    assert ".local/share/personal-hub/snapshots" in result.stderr

    missing_res = subprocess.run(
        ["bash", str(PULL_SCRIPT), "backup@example", str(dest), "does-not-exist"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert missing_res.returncode == 1
    assert "backup@example" in missing_res.stderr
    assert "does-not-exist" in missing_res.stderr


@pytest.mark.parametrize(
    "bad_path",
    [
        "snapshots; touch pwned",
        "$(id)",
        "../escape",
        "-oProxyCommand=id",
        "snap'shot",
        "snap shot",
        "/",
    ],
)
def test_pull_personal_backup_rejects_unsafe_remote_path(tmp_path, bad_path):
    remote_home = tmp_path / "remote-home"
    remote_home.mkdir()
    env, log_file = _install_mock_ssh_scp(tmp_path, remote_home)
    dest = tmp_path / "offsite"
    result = subprocess.run(
        ["bash", str(PULL_SCRIPT), "backup@example", str(dest), bad_path],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "Invalid remote snapshot directory" in result.stderr
    assert not log_file.exists()


def test_backup_with_staged_mail_journal(tmp_path):
    state = tmp_path / "state"
    _create_state(state)
    staged_dir = tmp_path / "data/backups/mail-journal"
    staged_dir.mkdir(parents=True)
    staged_db = staged_dir / "actions.sqlite"
    conn = sqlite3.connect(staged_db)
    conn.execute("create table journal as select 'ok' as status")
    conn.commit()
    conn.close()
    staged_db.chmod(0o600)

    backup = tmp_path / "snapshot"
    restored = tmp_path / "restored"
    res = _run_backup("backup", state, backup, "--mail-journal", staged_dir)
    assert res.returncode == 0, res.stderr
    assert _run_backup("verify", backup).returncode == 0
    assert _run_backup("restore", backup, restored).returncode == 0
    with sqlite3.connect(restored / "mail/actions.sqlite") as check:
        assert check.execute("select status from journal").fetchone() == ("ok",)


def test_backup_mail_journal_missing_diagnostics(tmp_path):
    state = tmp_path / "state"
    _create_state(state)

    missing_dir = tmp_path / "missing-journal"
    res_dir = _run_backup("backup", state, tmp_path / "snap-missing-dir", "--mail-journal", missing_dir)
    assert res_dir.returncode == 1
    assert "$MEMORY_DATA_DIR/backups/mail-journal" in res_dir.stderr

    empty_dir = tmp_path / "empty-journal"
    empty_dir.mkdir()
    res_file = _run_backup("backup", state, tmp_path / "snap-missing-file", "--mail-journal", empty_dir)
    assert res_file.returncode == 1
    assert "$MEMORY_DATA_DIR/backups/mail-journal" in res_file.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="PermissionError tests require non-root user")
def test_backup_mail_journal_unreadable_diagnostics(tmp_path):
    state = tmp_path / "state"
    _create_state(state)

    journal_dir = tmp_path / "journal-unreadable-file"
    journal_dir.mkdir()
    db_path = journal_dir / "actions.sqlite"
    sqlite3.connect(db_path).close()
    db_path.chmod(0)
    try:
        res = _run_backup("backup", state, tmp_path / "snap-unreadable-file", "--mail-journal", journal_dir)
        assert res.returncode == 1
        assert "$MEMORY_DATA_DIR/backups/mail-journal" in res.stderr
    finally:
        db_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    locked_dir = tmp_path / "journal-unreadable-dir"
    locked_dir.mkdir()
    sqlite3.connect(locked_dir / "actions.sqlite").close()
    locked_dir.chmod(0)
    try:
        res_dir = _run_backup("backup", state, tmp_path / "snap-unreadable-dir", "--mail-journal", locked_dir)
        assert res_dir.returncode == 1
        assert "$MEMORY_DATA_DIR/backups/mail-journal" in res_dir.stderr
    finally:
        locked_dir.chmod(stat.S_IRWXU)


def test_backup_mail_journal_rejects_symlink_and_hardlink(tmp_path):
    state = tmp_path / "state"
    _create_state(state)
    real_db = tmp_path / "real-actions.sqlite"
    sqlite3.connect(real_db).close()

    symlink_dir = tmp_path / "journal-symlink"
    symlink_dir.mkdir()
    (symlink_dir / "actions.sqlite").symlink_to(real_db)
    res_sym = _run_backup("backup", state, tmp_path / "snap-symlink", "--mail-journal", symlink_dir)
    assert res_sym.returncode != 0

    hardlink_dir = tmp_path / "journal-hardlink"
    hardlink_dir.mkdir()
    os.link(real_db, hardlink_dir / "actions.sqlite")
    res_hard = _run_backup("backup", state, tmp_path / "snap-hardlink", "--mail-journal", hardlink_dir)
    assert res_hard.returncode != 0


def test_snapshot_writes_utc_metadata_and_restore_preserves_it(tmp_path):
    from datetime import datetime
    import json

    state = tmp_path / "state"
    _create_state(state)
    backup = tmp_path / "snapshot"
    restored = tmp_path / "restored"

    res = _run_backup("backup", state, backup)
    assert res.returncode == 0, res.stderr
    assert _run_backup("verify", backup).returncode == 0

    manifest = json.loads((backup / "manifest.json").read_text())
    assert "metadata.json" not in manifest
    assert set(manifest.keys()) == {"activity.sqlite", "files/notes.md"}

    metadata = json.loads((backup / "metadata.json").read_text())
    assert list(metadata.keys()) == ["created_at"]
    assert metadata["created_at"].endswith("Z")
    parsed = datetime.fromisoformat(metadata["created_at"].replace("Z", "+00:00"))
    assert parsed.tzinfo is not None

    assert _run_backup("restore", backup, restored).returncode == 0
    assert (restored / "metadata.json").read_text() == (backup / "metadata.json").read_text()

    # Legacy snapshots without metadata.json still verify and restore cleanly.
    (backup / "metadata.json").unlink()
    legacy_restored = tmp_path / "legacy-restored"
    assert _run_backup("verify", backup).returncode == 0
    assert _run_backup("restore", backup, legacy_restored).returncode == 0
    assert not (legacy_restored / "metadata.json").exists()

    # Symlinked metadata.json is rejected on restore.
    secret = tmp_path / "secret.json"
    secret.write_text('{"created_at":"2026-11-23T14:00:00Z"}')
    (backup / "metadata.json").symlink_to(secret)
    assert _run_backup("restore", backup, tmp_path / "symlink-restored").returncode != 0


def _load_backup_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("backup_personal_state", BACKUP_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_backup_never_publishes_a_short_write(tmp_path, monkeypatch):
    mod = _load_backup_module()
    state = tmp_path / "state"
    _create_state(state)
    real_open = Path.open

    class ShortWriter:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def write(self, data):
            self.stream.write(data[:-1])
            return len(data)

    def short_open(path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        return ShortWriter(stream) if mode == "wb" and path.name == "notes.md" else stream

    monkeypatch.setattr(Path, "open", short_open)
    stage = tmp_path / "stage"
    stage.mkdir()
    with pytest.raises(ValueError, match="checksum"):
        mod.snapshot(state, stage, None)


def test_restore_never_publishes_a_short_write(tmp_path, monkeypatch):
    mod = _load_backup_module()
    state = tmp_path / "state"
    _create_state(state)
    backup = tmp_path / "backup"
    assert _run_backup("backup", state, backup).returncode == 0
    real_copy = shutil.copyfile

    def short_copy(src, dst):
        real_copy(src, dst)
        if Path(dst).name == "notes.md":
            Path(dst).write_bytes(Path(dst).read_bytes()[:-1])

    monkeypatch.setattr(mod.shutil, "copyfile", short_copy)
    target = tmp_path / "restored"
    monkeypatch.setattr(sys, "argv", ["backup", "restore", str(backup), str(target)])
    with pytest.raises(ValueError, match="checksum"):
        mod.main()
    assert not target.exists()


def test_restore_rejects_corrupted_workspace_file_and_cleans_up(tmp_path):
    state = tmp_path / "state"
    _create_state(state)
    backup = tmp_path / "backup"
    assert _run_backup("backup", state, backup).returncode == 0

    (backup / "files" / "notes.md").write_text("corrupted")
    target = tmp_path / "restored"
    assert _run_backup("restore", backup, target).returncode != 0
    assert not target.exists()
    assert _run_backup("verify", backup).returncode != 0


def test_backup_and_restore_reject_corrupted_sqlite_database(tmp_path):
    import hashlib
    import json

    # 1) Corrupted SQLite file in source state fails backup.
    bad_state = tmp_path / "bad-state"
    (bad_state / "files").mkdir(parents=True)
    (bad_state / "files" / "notes.md").write_text("ok")
    (bad_state / "activity.sqlite").write_bytes(b"not a valid sqlite database")
    bad_backup = tmp_path / "bad-backup"
    assert _run_backup("backup", bad_state, bad_backup).returncode != 0
    assert not bad_backup.exists()

    # 2) Corrupted SQLite file inside a snapshot fails restore even if manifest digest matches.
    state = tmp_path / "good-state"
    _create_state(state)
    snap = tmp_path / "snap"
    assert _run_backup("backup", state, snap).returncode == 0

    corrupt_bytes = bytearray((snap / "activity.sqlite").read_bytes())
    # Corrupt the last page bytes so SQLite opens the file but PRAGMA integrity_check fails.
    for idx in range(len(corrupt_bytes) - 64, len(corrupt_bytes)):
        corrupt_bytes[idx] ^= 0xFF
    (snap / "activity.sqlite").write_bytes(bytes(corrupt_bytes))
    manifest = json.loads((snap / "manifest.json").read_text())
    manifest["activity.sqlite"] = hashlib.sha256(bytes(corrupt_bytes)).hexdigest()
    (snap / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))

    target = tmp_path / "restored-corrupt-db"
    assert _run_backup("restore", snap, target).returncode != 0
    assert not target.exists()
    assert _run_backup("verify", snap).returncode != 0


@pytest.mark.parametrize(
    "tamper_manifest",
    [
        lambda m: "{not-json",
        lambda m: "[]",
        lambda m: '{"files/notes.md": "' + m["files/notes.md"] + '"}',
        lambda m: '{'
        + f'"activity.sqlite": "{m["activity.sqlite"]}", "../escape": "{m["files/notes.md"]}"'
        + "}",
        lambda m: '{'
        + f'"activity.sqlite": "{m["activity.sqlite"]}", "files/.hidden": "{m["files/notes.md"]}"'
        + "}",
        lambda m: '{'
        + f'"activity.sqlite": "{m["activity.sqlite"]}", "private": "{m["files/notes.md"]}"'
        + "}",
        lambda m: '{'
        + f'"activity.sqlite": "{"0" * 64}", "files/notes.md": "{m["files/notes.md"]}"'
        + "}",
    ],
)
def test_restore_and_verify_reject_tampered_manifest(tmp_path, tamper_manifest):
    import json

    state = tmp_path / "state"
    _create_state(state)
    snap = tmp_path / "snap"
    assert _run_backup("backup", state, snap).returncode == 0

    manifest = json.loads((snap / "manifest.json").read_text())
    (snap / "manifest.json").write_text(tamper_manifest(manifest))

    target = tmp_path / "restored"
    assert _run_backup("restore", snap, target).returncode != 0
    assert not target.exists()
    assert _run_backup("verify", snap).returncode != 0


def test_backup_and_restore_reject_symlinks_and_hardlinks(tmp_path):
    # Backup rejects hardlinked workspace file and hardlinked/symlinked database.
    state_hl_file = tmp_path / "state-hl-file"
    _create_state(state_hl_file)
    os.link(state_hl_file / "files" / "notes.md", tmp_path / "extra-link-notes.md")
    assert _run_backup("backup", state_hl_file, tmp_path / "snap-hl-file").returncode != 0

    state_hl_db = tmp_path / "state-hl-db"
    _create_state(state_hl_db)
    os.link(state_hl_db / "activity.sqlite", tmp_path / "extra-link-activity.sqlite")
    assert _run_backup("backup", state_hl_db, tmp_path / "snap-hl-db").returncode != 0

    state_sym_db = tmp_path / "state-sym-db"
    _create_state(state_sym_db)
    real_db = tmp_path / "real-activity.sqlite"
    (state_sym_db / "activity.sqlite").rename(real_db)
    (state_sym_db / "activity.sqlite").symlink_to(real_db)
    assert _run_backup("backup", state_sym_db, tmp_path / "snap-sym-db").returncode != 0

    # Restore rejects symlinked/hardlinked manifest, snapshot entry, and files dir.
    state = tmp_path / "state"
    _create_state(state)
    base_snap = tmp_path / "base-snap"
    assert _run_backup("backup", state, base_snap).returncode == 0

    # Symlinked snapshot entry
    sym_entry_snap = tmp_path / "sym-entry-snap"
    assert _run_backup("restore", base_snap, sym_entry_snap).returncode == 0
    ext_file = tmp_path / "ext-notes.md"
    (sym_entry_snap / "files" / "notes.md").rename(ext_file)
    (sym_entry_snap / "files" / "notes.md").symlink_to(ext_file)
    assert _run_backup("restore", sym_entry_snap, tmp_path / "r-sym-entry").returncode != 0

    # Hardlinked snapshot entry
    hl_entry_snap = tmp_path / "hl-entry-snap"
    assert _run_backup("restore", base_snap, hl_entry_snap).returncode == 0
    os.link(hl_entry_snap / "files" / "notes.md", tmp_path / "hl-notes.md")
    assert _run_backup("restore", hl_entry_snap, tmp_path / "r-hl-entry").returncode != 0

    # Symlinked manifest.json
    sym_manifest_snap = tmp_path / "sym-manifest-snap"
    assert _run_backup("restore", base_snap, sym_manifest_snap).returncode == 0
    ext_manifest = tmp_path / "ext-manifest.json"
    (sym_manifest_snap / "manifest.json").rename(ext_manifest)
    (sym_manifest_snap / "manifest.json").symlink_to(ext_manifest)
    assert _run_backup("restore", sym_manifest_snap, tmp_path / "r-sym-manifest").returncode != 0

    # Hardlinked manifest.json
    hl_manifest_snap = tmp_path / "hl-manifest-snap"
    assert _run_backup("restore", base_snap, hl_manifest_snap).returncode == 0
    os.link(hl_manifest_snap / "manifest.json", tmp_path / "hl-manifest.json")
    assert _run_backup("restore", hl_manifest_snap, tmp_path / "r-hl-manifest").returncode != 0

    # Symlinked files/ directory inside snapshot
    sym_dir_snap = tmp_path / "sym-dir-snap"
    assert _run_backup("restore", base_snap, sym_dir_snap).returncode == 0
    ext_files_dir = tmp_path / "ext-files-dir"
    (sym_dir_snap / "files").rename(ext_files_dir)
    (sym_dir_snap / "files").symlink_to(ext_files_dir)
    assert _run_backup("restore", sym_dir_snap, tmp_path / "r-sym-dir").returncode != 0


def test_snapshot_hashes_each_staged_entry_once(tmp_path, monkeypatch):
    mod = _load_backup_module()
    state = tmp_path / "state"
    _create_state(state)
    (state / "files" / "extra.txt").write_text("more workspace content")
    conn = sqlite3.connect(state / "work.sqlite")
    conn.execute("create table items as select 42 as id")
    conn.commit()
    conn.close()
    mail_dir = tmp_path / "mail-journal"
    mail_dir.mkdir()
    sqlite3.connect(mail_dir / "actions.sqlite").close()

    checksum_calls = []
    real_checksum = mod.checksum

    def spy_checksum(path):
        checksum_calls.append(Path(path).resolve())
        return real_checksum(path)

    sha256_calls = 0
    real_sha256 = mod.hashlib.sha256

    def spy_sha256(*args, **kwargs):
        nonlocal sha256_calls
        sha256_calls += 1
        return real_sha256(*args, **kwargs)

    monkeypatch.setattr(mod, "checksum", spy_checksum)
    monkeypatch.setattr(mod.hashlib, "sha256", spy_sha256)

    stage = tmp_path / "stage"
    stage.mkdir()
    manifest = mod.snapshot(state, stage, mail_dir)

    expected_entries = {
        "files/notes.md",
        "files/extra.txt",
        "activity.sqlite",
        "work.sqlite",
        "mail/actions.sqlite",
    }
    assert set(manifest.keys()) == expected_entries
    assert len(checksum_calls) == len(expected_entries)
    assert len(set(checksum_calls)) == len(expected_entries)
    assert sha256_calls == len(expected_entries)
    expected_paths = {(stage / name).resolve() for name in expected_entries}
    assert set(checksum_calls) == expected_paths

    # Restoring spy and verifying the resulting snapshot confirms manifest validity.
    monkeypatch.undo()
    assert mod.verify(stage) == manifest


def test_pull_personal_backup_restores_once_for_new_and_existing_snapshots(tmp_path):
    state = tmp_path / "state"
    _create_state(state)
    remote_home = tmp_path / "remote-home"
    snapshot_dir = remote_home / ".local/share/personal-hub/snapshots/20261213-120000"
    assert _run_backup("backup", state, snapshot_dir).returncode == 0

    env, ssh_scp_log = _install_mock_ssh_scp(tmp_path, remote_home)
    mock_bin = Path(env["PATH"].split(":")[0])
    python_log = tmp_path / "mock-python.log"
    python_wrapper = mock_bin / "python3"
    python_wrapper.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$MOCK_PYTHON_LOG"\n'
        f'exec "{sys.executable}" "$@"\n'
    )
    python_wrapper.chmod(0o755)
    env["MOCK_PYTHON_LOG"] = str(python_log)

    dest = tmp_path / "offsite"

    # First run: newly downloaded snapshot runs scp once and restore once into $dest/$name.
    first = subprocess.run(
        ["bash", str(PULL_SCRIPT), "backup@example", str(dest)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert first.returncode == 0, first.stderr
    assert "Restored and verified 20261213-120000" in first.stdout
    first_restores = [ln for ln in python_log.read_text().splitlines() if " restore " in ln]
    assert len(first_restores) == 1
    assert first_restores[0].endswith(f" {dest / '20261213-120000'}")
    first_scps = [ln for ln in ssh_scp_log.read_text().splitlines() if ln.startswith("scp ")]
    assert len(first_scps) == 1

    # Second run: existing snapshot skips scp and runs one isolated test restore into $stage/restore.
    python_log.write_text("")
    ssh_scp_log.write_text("")
    second = subprocess.run(
        ["bash", str(PULL_SCRIPT), "backup@example", str(dest)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert second.returncode == 0, second.stderr
    assert "Restored and verified 20261213-120000" in second.stdout
    second_restores = [ln for ln in python_log.read_text().splitlines() if " restore " in ln]
    assert len(second_restores) == 1
    assert f" restore {dest / '20261213-120000'} " in second_restores[0]
    assert second_restores[0].endswith("/restore")
    second_scps = [ln for ln in ssh_scp_log.read_text().splitlines() if ln.startswith("scp ")]
    assert len(second_scps) == 0



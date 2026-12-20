import os
from pathlib import Path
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

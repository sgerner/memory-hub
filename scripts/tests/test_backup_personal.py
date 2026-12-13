from pathlib import Path
import subprocess
import sqlite3
import sys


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

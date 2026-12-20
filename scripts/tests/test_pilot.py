import json
from pathlib import Path
import runpy


def test_pilot_rerun(tmp_path):
    setup = runpy.run_path(str(Path(__file__).parents[1] / "pilot-setup.py"))
    policy = tmp_path / "private/agents.json"
    policy.parent.mkdir()
    (tmp_path / "clients").mkdir()
    env = tmp_path / ".env"
    env.write_text("A=1\n")
    policy.write_text(
        json.dumps(
            {
                name: {"allow": ["mail.list"], "categories": ["agent"]}
                for name in ["operator", "hermes", "hermes-watch"]
            }
        )
    )
    setup["configure"](tmp_path, env)
    before = env.read_bytes()
    setup["configure"](tmp_path, env)
    assert env.read_bytes() == before
    data = json.loads(policy.read_text())
    assert "mail.list" in data["hermes"]["allow"]
    assert "changes.review" not in data["hermes"]["allow"]
    assert "changes.review" in data["dashboard"]["allow"]
    assert "work.get" in data["dashboard"]["allow"]
    assert "mail.list" not in data["dashboard"]["allow"]
    assert "work.update" in data["dashboard"]["allow"]
    assert "outcomes.decide" in data["dashboard"]["allow"]
    assert "outcomes.publish" not in data["dashboard"]["allow"]
    assert "outcomes.decide" not in data["hermes"]["allow"]
    assert data["hermes-watch"]["allow"] == ["mail.list", "outcomes.brief", "outcomes.reserve", "radar.digest"]


def test_pilot_creates_missing_clients_dir(tmp_path):
    setup = runpy.run_path(str(Path(__file__).parents[1] / "pilot-setup.py"))
    policy = tmp_path / "private/agents.json"
    policy.parent.mkdir(mode=0o700)
    (tmp_path / "state").mkdir(mode=0o700)
    env = tmp_path / ".env"
    env.write_text("A=1\n")
    policy.write_text(
        json.dumps(
            {
                "operator": {"allow": ["mail.list"], "categories": ["agent"]},
            }
        )
    )
    assert not (tmp_path / "clients").exists()
    setup["configure"](tmp_path, env)
    clients_dir = tmp_path / "clients"
    client_file = clients_dir / "dashboard"
    assert clients_dir.is_dir()
    assert clients_dir.stat().st_mode & 0o777 == 0o700
    assert client_file.is_file()
    assert client_file.stat().st_mode & 0o777 == 0o600
    token = client_file.read_text().strip()
    assert f"HUB_DASHBOARD_TOKEN={token}" in env.read_text().splitlines()


def test_pilot_rerun_without_clients_dashboard_uses_env_token(tmp_path):
    import pytest

    setup = runpy.run_path(str(Path(__file__).parents[1] / "pilot-setup.py"))
    policy = tmp_path / "private/agents.json"
    policy.parent.mkdir(mode=0o700)
    env = tmp_path / ".env"
    env.write_text("A=1\n")
    policy.write_text(
        json.dumps(
            {
                "operator": {"allow": ["mail.list"], "categories": ["agent"]},
                "hermes": {"allow": [], "categories": ["agent"]},
            }
        )
    )
    setup["configure"](tmp_path, env)
    env_before = env.read_bytes()
    client_file = tmp_path / "clients/dashboard"
    token = client_file.read_text().strip()

    # Delete staging file and rerun: should honor matching HUB_DASHBOARD_TOKEN in .env.
    client_file.unlink()
    setup["configure"](tmp_path, env)
    assert not client_file.exists()
    assert env.read_bytes() == env_before

    # Mismatched token in .env must raise ValueError without leaking the token.
    wrong_token = "x" * 64
    env.write_text(f"A=1\nHUB_DASHBOARD_TOKEN={wrong_token}\n")
    with pytest.raises(ValueError) as exc_info:
        setup["configure"](tmp_path, env)
    assert wrong_token not in str(exc_info.value)
    assert token not in str(exc_info.value)
    assert "revoke dashboard" in str(exc_info.value)

    # Missing token in .env must also raise ValueError with recovery guidance.
    env.write_text("A=1\n")
    with pytest.raises(ValueError) as exc_info:
        setup["configure"](tmp_path, env)
    assert "HUB_DASHBOARD_TOKEN" in str(exc_info.value)
    assert "revoke dashboard" in str(exc_info.value)


def test_pilot_migrates_existing_v1_radar_store_and_preserves_missing(tmp_path):
    from contextlib import closing
    from datetime import datetime, timezone
    import sqlite3
    import sys

    root = Path(__file__).parents[2]
    for path in (str(root / "agent-gateway"), str(root / "scripts")):
        if path not in sys.path:
            sys.path.insert(0, path)
    import hub_commitments
    import radar
    import work_items

    setup = runpy.run_path(str(Path(__file__).parents[1] / "pilot-setup.py"))
    policy = tmp_path / "private/agents.json"
    policy.parent.mkdir(mode=0o700)
    (tmp_path / "state").mkdir(mode=0o700)
    env = tmp_path / ".env"
    env.write_text("A=1\n")
    policy.write_text(
        json.dumps({"operator": {"allow": ["mail.list"], "categories": ["agent"]}})
    )

    # Missing state/radar.sqlite must remain absent.
    radar_db = tmp_path / "state/radar.sqlite"
    setup["configure"](tmp_path, env)
    assert not radar_db.exists()

    # Existing v1 state/radar.sqlite is migrated in place to current schema and passes integrity_check.
    with closing(sqlite3.connect(radar_db)) as conn, conn:
        conn.executescript(radar._SCHEMA + "PRAGMA user_version=1;")
        conn.execute(
            "INSERT INTO radar_items "
            "(id,kind,title,dedup_key,status,created_by,created_at,reviewed_by,reviewed_at) "
            "VALUES ('acc-1','commitment','Please send terms by 2026-12-25.','k1','accepted','a',100,'owner',101)"
        )
        conn.execute(
            "INSERT INTO radar_evidence(item_id,category,source_id,source_title,excerpt) "
            "VALUES('acc-1','emails','1','Terms','Please send terms by 2026-12-25.')"
        )
    work_items.run(tmp_path / "state/work.sqlite", "fixture", "list", {})

    setup["configure"](tmp_path, env)
    with closing(sqlite3.connect(radar_db)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (radar.SCHEMA_VERSION,)
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]

    # Rerunning configure is idempotent, and proactive collection reports ok on both feeds.
    setup["configure"](tmp_path, env)
    snapshots = {
        s["feed"]: s
        for s in hub_commitments.collect(
            tmp_path, now=datetime(2026, 12, 19, 14, tzinfo=timezone.utc)
        )
    }
    assert snapshots["work"]["state"] == "ok"
    assert snapshots["radar"]["state"] == "ok"


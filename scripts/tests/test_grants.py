import hashlib
import json
import subprocess
import sys
from pathlib import Path


def test_grants(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    def run(*args):
        return subprocess.run([sys.executable, Path(__file__).parents[1] / "hub-grant.py", *args],
                              capture_output=True, text=True)
    issue = ("issue", "test", "--profile", "reader", "--category", "agent", "--days", "1")
    assert run(*issue).returncode == 0
    assert run(*issue).returncode != 0
    token = tmp_path / "clients/test"
    assert token.stat().st_mode & 0o777 == 0o600
    policy = tmp_path / "private/agents.json"
    grant = json.loads(policy.read_text())["test"]
    assert grant["sha256"] == hashlib.sha256(token.read_bytes()).hexdigest()
    assert "knowledge.thread" not in grant["allow"]
    assert grant["expires"] > 0
    listing = run("list").stdout
    assert "knowledge.read" in listing and token.read_text() not in listing and grant["sha256"] not in listing
    assert run("revoke", "test").returncode == 0
    assert not token.exists() and json.loads(policy.read_text()) == {}
    assert run("issue","../bad","--profile","monitor").returncode != 0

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


def test_install_creates_parent_dir_with_0700(tmp_path):
    import runpy

    grant = runpy.run_path(str(Path(__file__).parents[1] / "hub-grant.py"))
    target = tmp_path / "clients" / "demo"
    assert not target.parent.exists()
    grant["install"](target, "secret-value")
    assert target.parent.is_dir()
    assert target.parent.stat().st_mode & 0o777 == 0o700
    assert target.stat().st_mode & 0o777 == 0o600
    assert target.read_text() == "secret-value"



def test_custom_category_can_be_granted(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    monkeypatch.setenv("MEMORY_CATEGORIES", "agent,notes")
    def run(actor, category):
        return subprocess.run([sys.executable, Path(__file__).parents[1] / "hub-grant.py", "issue", actor,
                               "--profile", "reader", "--category", category], capture_output=True, text=True)
    assert run("custom", "notes").returncode == 0
    assert run("typo", "note").returncode != 0
    grants = json.loads((tmp_path / "private/agents.json").read_text())
    assert list(grants) == ["custom"] and grants["custom"]["categories"] == ["notes"]

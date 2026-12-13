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
    assert "mail.list" not in data["dashboard"]["allow"]
    assert data["hermes-watch"]["allow"] == ["mail.list", "radar.digest"]

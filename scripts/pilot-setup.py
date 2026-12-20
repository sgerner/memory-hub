#!/usr/bin/env python3
"""Wire existing personal bridge clients and issue a dashboard-only credential."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import secrets
import sys

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = str(ROOT / "agent-gateway")
if GATEWAY not in sys.path:
    sys.path.insert(0, GATEWAY)

import radar

install = runpy.run_path(str(Path(__file__).with_name("hub-grant.py")))["install"]

READ = """chronicle.asof chronicle.history focus.context focus.rate focus.metrics focus.preferences
atlas.sources atlas.people atlas.projects atlas.timeline atlas.facts atlas.opportunities
radar.digest radar.inbox radar.subscriptions radar.subscribe radar.unsubscribe
outcomes.brief outcomes.get outcomes.list outcomes.history outcomes.watches outcomes.summary work.resume focus.check"""
PROPOSE = "chronicle.assert changes.read changes.list changes.propose atlas.record"
REVIEW = "changes.pending changes.history changes.review radar.review work.create work.update outcomes.mark outcomes.decide outcomes.propose"
PUMP = "knowledge.search atlas.merge atlas.ingest atlas.forget radar.scan radar.forget radar.research"


def configure(home, env):
    with (home / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = home / "private/agents.json"
        policy = json.loads(path.read_text())
        for actor, actions in (
            ("operator", [READ, PROPOSE, REVIEW, PUMP, "outcomes.publish outcomes.receipt"]),
            ("hermes", [READ, PROPOSE, "outcomes.propose"]),
            ("hermes-watch", ["radar.digest outcomes.brief outcomes.reserve"]),
        ):
            if actor in policy:
                grant = policy[actor]
                grant["allow"] = sorted(set(grant["allow"] + " ".join(actions).split()))
        settings = env.read_text().splitlines()
        env_lines = [s for s in settings if s.startswith("HUB_DASHBOARD_TOKEN=")]
        client = home / "clients/dashboard"
        if client.exists():
            token = client.read_text().strip()
            digest = hashlib.sha256(token.encode()).hexdigest()
            if len(token) < 40 or (
                "dashboard" in policy and policy["dashboard"].get("sha256") != digest
            ):
                raise ValueError("Unexpected dashboard credential")
        elif "dashboard" in policy:
            if not env_lines:
                raise ValueError(
                    "Missing dashboard credential: restore clients/dashboard or set matching "
                    "HUB_DASHBOARD_TOKEN in .env, or run scripts/hub-grant.py revoke dashboard "
                    "before rerunning"
                )
            if len(set(env_lines)) > 1:
                raise ValueError("Resolve conflicting dashboard configuration")
            token = env_lines[0].split("=", 1)[1].strip()
            digest = hashlib.sha256(token.encode()).hexdigest()
            if len(token) < 40 or policy["dashboard"].get("sha256") != digest:
                raise ValueError(
                    "HUB_DASHBOARD_TOKEN in .env does not match dashboard grant; restore the "
                    "matching token in .env or clients/dashboard, or run "
                    "scripts/hub-grant.py revoke dashboard before rerunning"
                )
        else:
            if env_lines:
                raise ValueError("Resolve conflicting dashboard configuration")
            client.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            token = secrets.token_urlsafe(48)
            install(client, token)
            digest = hashlib.sha256(token.encode()).hexdigest()
        policy["dashboard"] = dict(
            sha256=digest,
            categories=policy["operator"]["categories"],
            allow=(
                READ + " " + REVIEW + " work.brief work.get knowledge.search operations.summary"
            ).split(),
        )
        line = "HUB_DASHBOARD_TOKEN=" + token
        if any(s != line for s in env_lines):
            raise ValueError("Resolve conflicting dashboard configuration")
        install(path, json.dumps(policy, indent=2))
        if line not in settings:
            install(env, "\n".join(settings + [line]) + "\n")
        radar_db = home / "state/radar.sqlite"
        if radar_db.exists():
            radar.migrate(radar_db)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, default=Path(".env"))
    args = parser.parse_args()
    os.umask(0o077)
    configure(
        Path(os.getenv("HUB_HOME", "~/.local/share/personal-hub")).expanduser(),
        args.env,
    )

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

install = runpy.run_path(str(Path(__file__).with_name("hub-grant.py")))["install"]

READ = """chronicle.asof chronicle.history focus.context focus.rate focus.metrics focus.preferences
atlas.sources atlas.people atlas.projects atlas.timeline atlas.facts atlas.opportunities
radar.digest radar.inbox radar.subscriptions radar.subscribe radar.unsubscribe"""
PROPOSE = "chronicle.assert changes.read changes.list changes.propose atlas.record"
REVIEW = "changes.pending changes.history changes.review radar.review work.create"
PUMP = "knowledge.search atlas.merge atlas.ingest atlas.forget radar.scan radar.forget radar.research"


def configure(home, env):
    with (home / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = home / "private/agents.json"
        policy = json.loads(path.read_text())
        for actor, actions in (
            ("operator", [READ, PROPOSE, REVIEW, PUMP]),
            ("hermes", [READ, PROPOSE]),
            ("hermes-watch", ["radar.digest"]),
        ):
            if actor in policy:
                grant = policy[actor]
                grant["allow"] = sorted(set(grant["allow"] + " ".join(actions).split()))
        client = home / "clients/dashboard"
        if not client.exists():
            if "dashboard" in policy:
                raise ValueError("Recover existing dashboard client before continuing")
            install(client, secrets.token_urlsafe(48))
        token = client.read_text().strip()
        digest = hashlib.sha256(token.encode()).hexdigest()
        if (
            len(token) < 40
            or policy.get("dashboard", {}).get("sha256", digest) != digest
        ):
            raise ValueError("Unexpected dashboard credential")
        policy["dashboard"] = dict(
            sha256=digest,
            categories=policy["operator"]["categories"],
            allow=(
                READ + " " + REVIEW + " work.brief knowledge.search operations.summary"
            ).split(),
        )
        settings = env.read_text().splitlines()
        line = "HUB_DASHBOARD_TOKEN=" + token
        if any(s.startswith("HUB_DASHBOARD_TOKEN=") and s != line for s in settings):
            raise ValueError("Resolve conflicting dashboard configuration")
        install(path, json.dumps(policy, indent=2))
        if line not in settings:
            install(env, "\n".join(settings + [line]) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, default=Path(".env"))
    args = parser.parse_args()
    os.umask(0o077)
    configure(
        Path(os.getenv("HUB_HOME", "~/.local/share/personal-hub")).expanduser(),
        args.env,
    )

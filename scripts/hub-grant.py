#!/usr/bin/env python3
"""Issue or revoke scoped bearer credentials without printing secrets."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import tempfile
import time

CATEGORIES = runpy.run_path(str(Path(__file__).with_name("hub-pump.py")))["CATEGORIES"]
PROFILES = {
    "reader": "focus.context focus.rate focus.metrics focus.preferences knowledge.search knowledge.read knowledge.open",
    "collaborator": "changes.list changes.read changes.propose work.brief work.list work.get work.history work.create work.update files.read files.list files.create files.replace files.append",
    "monitor": "operations.ready operations.queue operations.usage operations.feedback",
}
PROFILES["assistant"] = " ".join(PROFILES.values())
# Shared single-owner context is a separate, explicit opt-in. Ordinary reader
# and assistant grants must not gain cross-source briefings through an upgrade.
PROFILES["personal-brief"] = ("work.brief work.get work.history work.resume focus.check "
                              "outcomes.brief outcomes.get outcomes.list outcomes.summary "
                              "outcomes.history outcomes.watches")


def install(path, text):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        tmp.write(text)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.chmod(tmp.name, 0o600)
    os.replace(tmp.name, path)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("operation", choices=["issue", "revoke", "list"])
    cli.add_argument("actor", nargs="?")
    cli.add_argument("--profile", choices=PROFILES)
    cli.add_argument("--category", choices=sorted(CATEGORIES),
                     action="append", default=[])
    cli.add_argument("--days", type=int)
    args = cli.parse_args()
    if args.operation != "list" and not re.fullmatch("[A-Za-z0-9_-]{1,64}", args.actor or ""):
        cli.error("Provide a short alphanumeric agent ID")
    if args.days is not None and not 1 <= args.days <= 3650:
        cli.error("Choose 1–3650 days")
    home = Path(os.getenv("HUB_HOME", "~/.local/share/personal-hub")).expanduser()
    os.umask(0o077)
    for name in ("clients", "private", "state"):
        (home / name).mkdir(parents=True, exist_ok=True)
    policy = home / "private/agents.json"
    with (home / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        grants = json.loads(policy.read_text()) if policy.exists() else {}
        if args.operation == "list":
            for key, entry in grants.items():
                print(key, {k: entry[k] for k in ("categories", "allow", "expires") if k in entry})
            return
        token_path = home / "clients" / args.actor
        if args.operation == "revoke":
            if args.actor not in grants:
                cli.error("Unknown actor")
            del grants[args.actor]
            install(policy, json.dumps(grants, indent=2))
            token_path.unlink(missing_ok=True)
            return
        if args.actor in grants or token_path.exists():
            cli.error("Already exists. Revoke first or choose another name.")
        if not args.profile:
            cli.error("Choose a profile")
        allow = PROFILES[args.profile].split()
        if ("knowledge.search" in allow) != bool(args.category):
            cli.error("Supply categories only and always for reader and assistant")
        if "emails" in args.category:
            allow.append("knowledge.thread")
        token = secrets.token_urlsafe(48)
        grant = {"allow":allow, "categories":args.category, "sha256":hashlib.sha256(token.encode()).hexdigest()}
        if args.days:
            grant["expires"] = int(time.time()) + args.days * 86400
        grants[args.actor] = grant
        install(token_path, token)
        install(policy, json.dumps(grants, indent=2))
        print("Private credential file", token_path)


if __name__ == "__main__":
    main()

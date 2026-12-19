#!/usr/bin/env python3
"""One-way Farin intake evidence from a workstation to the personal host."""

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone, timedelta
import hmac
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlencode

import hub_routines as routines

MAX_BYTES = 1024 * 1024
MAX_AGE = 36 * 3600
TOKEN = re.compile(r"[0-9a-f]{32}")
STATES = {
    "posted": "posted",
    "uploaded": "intake",
    "classified": "pending",
    "pending": "pending",
    "failed": "failed",
}
REMOTE = "python3 -B ~/opt/stacks/memory-hub/scripts/hub_farin.py --receive"


def fetch(config, now, connection=HTTPSConnection):
    """Fixed host and path. Never follow a redirect carrying the tenant credential."""
    if config["host"].rstrip("/") != "https://farin.app" or not config["apiKey"]:
        raise ValueError
    start = now - timedelta(days=31)
    result = []
    for offset in range(0, 1000, 100):
        query = urlencode(
            dict(
                columns="status,source_ref,company_id,created_at",
                order="created_at:desc",
                limit=100,
                offset=offset,
            )
        )
        with closing(connection("farin.app", timeout=20)) as api:
            api.request(
                "GET",
                "/api/v1/accounting/expense-documents?" + query,
                headers={"Authorization": "Bearer " + config["apiKey"]},
            )
            response = api.getresponse()
            if response.status != 200:
                raise ValueError
            raw = response.read(MAX_BYTES * 4 + 1)
            if len(raw) > MAX_BYTES * 4:
                raise ValueError
            batch = json.loads(raw)
            if not isinstance(batch, list) or len(batch) > 100:
                raise ValueError
            if offset and batch and batch == result[-len(batch) :]:
                raise ValueError
        complete = len(batch) < 100
        for item in batch:
            created = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
            if created < start:
                complete = True
                continue
            result.append(item)
        if complete:
            return result
    raise ValueError


def _tag(key, *args):
    return hmac.digest(key, json.dumps(args).encode(), "sha256").hex()[:32]


def project(rows, now):
    """New salt per batch. No addresses, raw IDs, names, documents or finance fields cross SSH."""
    key = os.urandom(32)
    companies = defaultdict(set)
    matches = {}
    for row in rows:
        source = row.get("source_ref") or {}
        ingest = source.get("ingest") or {}
        dest = (ingest.get("to_address") or "").strip().casefold()
        mid = (ingest.get("external_event_id") or "").strip().strip("<>")
        company = row.get("company_id")
        if not routines.FARIN.fullmatch(dest) or not company:
            continue
        route = _tag(key, "route", dest)
        companies[route].add(str(company))
        state = STATES.get(row.get("status"))
        if not state or not re.fullmatch(r"[^\s<>]{1,998}", mid):
            continue
        ref = _tag(key, route, mid)
        prior = matches.get((route, ref), "unknown")
        matches[route, ref] = min((state, prior), key=routines.INTAKE.index)
    return dict(
        schema=1,
        as_of=int(now.timestamp()),
        salt=key.hex(),
        ambiguous=sum(len(v) > 1 for v in companies.values()),
        entries=[
            [route, ref, status]
            for (route, ref), status in sorted(matches.items())
            if len(companies[route]) == 1
        ],
    )


def validate(snapshot, now):
    if (
        set(snapshot) != {"schema", "as_of", "salt", "entries", "ambiguous"}
        or snapshot["schema"] != 1
        or type(snapshot["as_of"]) is not int
        or not -300 <= int(now.timestamp()) - snapshot["as_of"] <= MAX_AGE
        or type(snapshot["ambiguous"]) is not int
        or not 0 <= snapshot["ambiguous"] <= 1000
        or not re.fullmatch("[0-9a-f]{64}", snapshot["salt"])
        or not isinstance(snapshot["entries"], list)
        or len(snapshot["entries"]) > 1000
    ):
        raise ValueError
    seen = set()
    for entry in snapshot["entries"]:
        if not isinstance(entry, list) or len(entry) != 3:
            raise ValueError
        route, ref, state = entry
        if (
            not TOKEN.fullmatch(route)
            or not TOKEN.fullmatch(ref)
            or state not in STATES.values()
            or (route, ref) in seen
        ):
            raise ValueError
        seen.add((route, ref))


def receive(home, source, now):
    raw = source.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError
    data = json.loads(raw)
    validate(data, now)
    dest = home / "farin-intake.json"
    if dest.exists() and json.loads(dest.read_text())["as_of"] > data["as_of"]:
        raise ValueError
    with tempfile.NamedTemporaryFile(dir=home, mode="w", delete=False) as tmp:
        path = Path(tmp.name)
        try:
            json.dump(data, tmp, separators=(",", ":"))
            tmp.flush()
            os.fsync(tmp.fileno())
            path.replace(dest)
        finally:
            path.unlink(missing_ok=True)
    return len(data["entries"])


class Intake:
    """Resolve only exact approved mailbox and destination pairs in a fresh projection."""

    def __init__(self, data, allowed, now):
        validate(data, now)
        self.key = bytes.fromhex(data["salt"])
        self.allowed = set(allowed)
        self.by_route = defaultdict(dict)
        for route, mid, state in data["entries"]:
            self.by_route[route][mid] = state

    def get(self, pair):
        account, dest = pair
        route = _tag(self.key, "route", dest)
        if account in self.allowed and route in self.by_route:
            return route
        return None

    def __getitem__(self, pair):
        if route := self.get(pair):
            return route
        raise KeyError

    def lookup(self, route, mids):
        return {
            mid: self.by_route[route].get(_tag(self.key, route, mid), "unknown")
            for mid in mids
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--receive", action="store_true")
    mode.add_argument(
        "--check",
        action="store_true",
        help="Validate projection locally, without transfer",
    )
    mode.add_argument("--push", metavar="SSH_HOST")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    try:
        if args.receive:
            home = Path(
                os.getenv("HUB_HOME", "~/.local/share/personal-hub")
            ).expanduser()
            count = receive(home, sys.stdin.buffer, now)
        else:
            config = json.loads((Path.home() / ".config/wazi/config.json").read_text())
            data = project(fetch(config, now), now)
            validate(data, now)
            count = len(data["entries"])
            if args.push:
                subprocess.run(
                    [
                        "ssh",
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        "ConnectTimeout=10",
                        "--",
                        args.push,
                        REMOTE,
                    ],
                    check=True,
                    capture_output=True,
                    timeout=45,
                    input=json.dumps(data).encode(),
                )
        print("Farin intake references verified:", count)
    except Exception:
        print(
            "Farin intake snapshot unavailable. Previous evidence will expire normally.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

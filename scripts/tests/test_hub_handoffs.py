from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "agent-gateway")]

import hub_handoffs as h
import hub_farin as f
import outcomes

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
ACCOUNT = "box@example.test"
DEST = "shop-accounting@farin.app"


def row(mid, status="classified", company="store", dest=DEST):
    return dict(
        created_at=NOW.isoformat(),
        company_id=company,
        status=status,
        source_ref=dict(
            file="sensitive file",
            ingest=dict(
                to_address=dest,
                subject="private",
                external_event_id=f"<{mid}>",
                from_address=ACCOUNT,
            ),
        ),
    )


def headers():
    for i in range(1, 5):
        when = NOW - timedelta(days=12 - 2 * i)
        original = dict(
            id=i,
            folder="INBOX",
            account=ACCOUNT,
            sender="shop@example.test",
            receiver=ACCOUNT,
            subject=f"Invoice number {i}",
            message_id=f"orig{i}@example.test",
            date=when.isoformat(),
            created_at=str(when.timestamp()),
        )
        yield json.dumps(original)
        if i != 3:
            sent = when + timedelta(hours=1)
            yield json.dumps(
                dict(
                    original,
                    id=10 + i,
                    folder="[Gmail]/All Mail",
                    sender=ACCOUNT,
                    receiver=DEST,
                    subject=f"Fwd: Invoice number {i}",
                    message_id=f"sent{i}@example.test",
                    date=sent.isoformat(),
                    created_at=str(sent.timestamp()),
                )
            )


def test_project_omits_private_fields_and_excludes_ambiguous_destinations():
    rows = [
        row("sent1@example.test"),
        row("sent1@example.test", "posted"),
        row("sent2@example.test", dest="not@example.test"),
    ]
    data = f.project(rows, NOW)
    assert all(
        secret not in json.dumps(data)
        for secret in ("@", "sensitive", "private", "store", "sent1")
    )
    assert len(data["entries"]) == 1
    index = f.Intake(data, [ACCOUNT], NOW)
    match = index[ACCOUNT, DEST]
    assert index.lookup(match, ["sent1@example.test", "missing"]) == {
        "sent1@example.test": "posted",
        "missing": "unknown",
    }
    assert not index.get(("x", DEST))
    assert not index.get((ACCOUNT, "another-accounting@farin.app"))
    ambiguous = f.project(rows + [row("another", company="other")], NOW)
    assert ambiguous["ambiguous"] == 1 and not ambiguous["entries"]


def test_fetch_is_get_only_and_never_follows_redirect():
    calls = []

    class API:
        def __init__(self, host, timeout):
            assert host == "farin.app"

        def request(self, method, path, headers):
            calls.append((method, path))
            assert headers == {"Authorization": "Bearer token"}

        def getresponse(self):
            return self

        status = 302

        def read(self, size):
            return json.dumps([row("x")]).encode()

        def close(self):
            pass

    config = {"host": "https://farin.app", "apiKey": "token"}
    with pytest.raises(ValueError):
        f.fetch({"host": "https://somewhere.test", "apiKey": "token"}, NOW, API)
    with pytest.raises(ValueError):
        f.fetch(config, NOW, API)
    assert len(calls) == 1 and calls[0][0] == "GET"
    assert calls[0][1].startswith("/api/v1/accounting/expense-documents?")
    API.status = 200
    assert f.fetch(config, NOW, API) == [row("x")]


def test_receive_rejects_future_tampering_and_older_snapshots(tmp_path):
    data = f.project([row("x")], NOW)
    dest = tmp_path / "farin-intake.json"

    def install(**updates):
        return f.receive(
            tmp_path, BytesIO(json.dumps({**data, **updates}).encode()), NOW
        )

    assert install() == 1
    assert dest.stat().st_mode & 0o777 == 0o600
    saved = dest.read_bytes()
    for fields in (
        dict(extra=1),
        dict(entries=[[ACCOUNT, "x", "posted"]]),
        dict(as_of=data["as_of"] - 1),
        dict(as_of=data["as_of"] + 301),
        dict(entries=data["entries"] * 2),
    ):
        with pytest.raises(ValueError):
            install(**fields)
    assert dest.read_bytes() == saved and len(list(tmp_path.iterdir())) == 1


def test_owner_consent_and_intake_expiry(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "mail").mkdir()
    policy = dict(
        accounts={ACCOUNT: {}},
        agents={"hermes-replies": dict(accounts={ACCOUNT: ["list", "draft"]})},
    )
    (tmp_path / "mail/policy.json").write_text(json.dumps(policy))
    path = tmp_path / "state/outcomes.sqlite"
    data = f.project(
        [row("sent1@example.test"), row("sent4@example.test", "failed")], NOW
    )
    f.receive(tmp_path, BytesIO(json.dumps(data).encode()), NOW)

    def call(action, **args):
        return outcomes.run(path, "operator", action, args, now=NOW.timestamp())

    def collect(now=NOW):
        snapshots = h.collect(tmp_path, now=now, sql=lambda sql: list(headers()))
        for snap in snapshots:
            call("publish", **snap)
        return snapshots

    routine, intake = collect()
    assert routine["metrics"]["patterns"] == 1
    assert routine["metrics"]["days2_hits"] == 1
    assert intake["metrics"]["linked"] == 3
    assert intake["metrics"]["confirmed"] == 1
    assert intake["metrics"]["observed"] == 1
    assert not call("brief")["items"]
    (watch,) = call("watches")["items"]
    assert watch["state"] == "proposed" and "@" not in json.dumps(watch)
    call("decide", id=watch["id"], version=1, state="active")
    routines, intake = collect()
    assert routines["items"][0]["evidence"] == ["emails:3"]
    assert intake["items"][0]["evidence"] == ["emails:4", "emails:14"]
    assert len(call("brief")["items"]) == 2
    routines, intake = collect(NOW + timedelta(hours=37))
    assert intake["state"] == "offline" and intake["metrics"]["confirmed"] == 0
    assert call("brief")["total"] == 1
    call("decide", id=watch["id"], version=2, state="dismissed")
    collect()
    assert not call("watches")["items"]
    assert not call("brief")["items"]

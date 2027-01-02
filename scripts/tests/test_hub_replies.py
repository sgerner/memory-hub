from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import runpy
import sqlite3
import subprocess

import pytest

_REAL_SUBPROCESS_RUN = subprocess.run

ROOT = Path(__file__).parents[2]
api = runpy.run_path(str(ROOT / "scripts/hub_replies.py"))["collect"].__globals__
outcomes = runpy.run_path(str(ROOT / "agent-gateway/outcomes.py"))["run"]
NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
ONE = "primary@example.org"
TWO = "other@example.org"


def mail(mid, account=ONE, offset=1, **extra):
    received = NOW + timedelta(seconds=offset)
    row = dict(account=account, id=mid, folder="INBOX", date=received.isoformat(),
               sender="Sender <person@example.org>", message_id=f"m{mid}@example.org",
               created_at=str(received.timestamp() + 0.1), lifecycle_status="active")
    return dict(row, **extra)


def response(status, mid):
    row = dict(status=status, id=str(mid), reason="fixed")
    if status == "created":
        row.update(draft_id="draft-id", action_id="action-id")
    return row


class Host:
    def __init__(self, home):
        self.home = home
        self.path = home / "state/outcomes.sqlite"
        self.calls = []
        self.queries = []
        self.rows = []
        self.status = "created"
        self.policy(ONE)
        self.path.parent.mkdir()
        outcomes(self.path, "operator", "summary", {}, now=NOW.timestamp())

    def policy(self, *names):
        (self.home / "mail").mkdir(exist_ok=True)
        grants = {name: ["accounts", "list", "draft"] for name in names}
        data = dict(accounts=dict.fromkeys(names, {}), agents={"hermes-replies": {"accounts": grants}})
        (self.home / "mail/policy.json").write_text(json.dumps(data))

    def sql(self, query):
        self.queries.append(query)
        assert "FROM memory_emails" in query and "lifecycle_status" in query
        assert "(lifecycle_status IS NULL OR lifecycle_status = 'active')" in query
        assert "coalesce(lifecycle_status" not in query.lower()
        assert "document" not in query and "subject" not in query and ONE not in query
        assert "PARTITION BY account" in query and "created_at::double precision" in query
        return [json.dumps(row) for row in self.rows]

    def run(self, command, *, input, capture_output, timeout):
        assert command == ["docker", "exec", "-i", "-u", "hermes", "-w", "/opt/hermes",
                           "-e", "PYTHONPATH=/opt/hermes", "hermes-agent",
                           "/opt/hermes/.venv/bin/python", "/home/hermes/.hermes/scripts/personal_replies.py",
                           "--events"]
        assert capture_output and 0 < timeout <= 300
        events = json.loads(input)["events"]
        assert all(set(event) == {"account", "id"} for event in events)
        self.calls.append(events)
        if isinstance(self.status, Exception):
            raise self.status
        if self.status == "nonzero":
            return subprocess.CompletedProcess(command, 1, b"private", b"secret")
        rows = [response(self.status, event["id"]) for event in events]
        if self.status == "bad":
            rows[0] = response("created", "1000")
        counts = {status: sum(r["status"] == status for r in rows) for status in api["STATUSES"]}
        output = "private diagnostics\n" + json.dumps(dict(counts, results=rows)) + "\n"
        return subprocess.CompletedProcess(command, 0, output.encode(), b"")

    def tick(self, seconds=0, dispatch=True):
        return api["collect"](self.home, now=NOW + timedelta(seconds=seconds),
                              sql=self.sql, dispatch=dispatch)


@pytest.fixture
def host(tmp_path, monkeypatch):
    obj = Host(tmp_path)
    monkeypatch.setattr(subprocess, "run", obj.run)
    return obj


def test_first_enabled_tick_floor_ignores_backfill_and_unapproved_mail(host):
    assert host.tick(dispatch=False)["state"] == "unconfigured"
    assert not host.queries
    host.rows = [mail(1, offset=-50), mail(2, offset=0, created_at=str(NOW.timestamp()))]
    assert host.tick()["state"] == "ok"
    host.rows.extend([mail(3, offset=-500, created_at=str(NOW.timestamp() + 2)),
                      mail(4, TWO), mail(5, lifecycle_status="archived"),
                      mail(6, folder="Drafts"), mail(7, sender=ONE),
                      mail(8, created_at=str(NOW.timestamp() - 20)),
                      mail(9, sender="no-reply@example.org"), mail(10, offset=100)])
    assert host.tick(30)["metrics"]["dispatched"] == 0
    assert not host.calls
    host.rows.append(mail(11, folder="[Gmail]/All Mail"))
    host.tick(31, dispatch=False)
    assert len(host.queries) == 2 and not host.calls
    result = host.tick(32)
    assert host.calls == [[dict(account=ONE, id="11")]]
    assert result["metrics"]["created"] == 1
    assert host.tick(33)["items"] == host.tick(34, dispatch=False)["items"] == result["items"]
    assert len(host.calls) == 1
    assert ONE not in str(result) and "private" not in str(result)
    with sqlite3.connect(host.path) as db:
        dump = str(list(db.iterdump()))
        assert "@example.org" not in dump


def test_publish_created_then_retire_on_owner_reply(host):
    host.tick()
    host.rows = [mail(42)]
    result = host.tick(5)
    finding, = result["items"]
    assert finding["evidence"] == ["emails:42", "draft:draft-id"]
    assert "action-id" in finding["prepared"]
    def publish(snapshot, seconds):
        stamp = NOW.timestamp() + seconds
        outcomes(host.path, "operator", "publish", snapshot, now=stamp)
        return outcomes(host.path, "operator", "brief", {}, now=stamp)["items"]
    assert len(publish(result, 5)) == 1
    host.rows.extend([mail(43, offset=7, sender=ONE, folder="Sent", in_reply_to="m420@example.org"),
                      mail(44, offset=8, sender=ONE, folder="Drafts", in_reply_to="m42@example.org"),
                      mail(46, offset=9, sender=ONE, receiver="forward@example.com",
                           folder="Sent", in_reply_to="m42@example.org")])
    assert host.tick(10)["items"] == [finding]
    host.rows.append(mail(45, offset=11, folder="[Gmail]/All Mail", sender=ONE, receiver="person@example.org",
                          references_ids="some@other <m42@example.org>"))
    resolved = host.tick(12)
    assert resolved["metrics"]["retired"] == 1 and not publish(resolved, 12)
    assert len(host.calls) == 1


@pytest.mark.parametrize("status", ["retryable", "nonzero", FileNotFoundError("private")])
def test_definite_failures_have_bounded_backoff(host, status):
    host.tick()
    host.rows = [mail(1)]
    host.status = status
    assert host.tick(2)["metrics"]["retryable"] == 1
    host.tick(61)
    assert len(host.calls) == 1
    host.tick(62)
    host.tick(181)
    assert len(host.calls) == 2
    for time in (182, 422, 902, 3000):
        result = host.tick(time)
    assert result["metrics"]["failed"] == 1 and len(host.calls) == 5
    assert "private" not in str(result)


@pytest.mark.parametrize("status", ["bad", "uncertain", subprocess.TimeoutExpired("private", 5)])
def test_uncertain_completion_is_never_automatically_retried(host, status):
    host.tick()
    host.status = status
    host.rows = [mail(1)]
    result = host.tick(10)
    assert result["metrics"]["uncertain"] == 1
    assert "blocked" in result["items"][0]["reason"] and "private" not in str(result)
    host.status = "created"
    assert host.tick(999)["items"] == result["items"]
    assert not host.tick(90000)["items"]
    assert len(host.calls) == 1


def test_claim_survives_crash_and_overlapping_ticks(host, monkeypatch):
    host.tick()
    host.rows = [mail(1)]
    with (host.home / ".replies.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert host.tick(5)["state"] == "partial"
        assert not host.calls
    def crash(*args):
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setitem(api, "_dispatch", crash)
        with pytest.raises(KeyboardInterrupt):
            host.tick(10)
    assert host.tick(100)["metrics"]["uncertain"] == 1
    assert not host.calls


def test_mailbox_rotation_and_policy_changes(host):
    names = [f"box{i}@example.org" for i in range(6)]
    host.policy(*names)
    host.tick()
    host.rows = [mail(i * 10 + j, name) for i, name in enumerate(names) for j in range(1, 7)]
    host.status = "skipped"
    host.tick(10)
    host.tick(20)
    assert [len(batch) for batch in host.calls] == [4, 4]
    assert {r["account"] for batch in host.calls for r in batch} == set(names)
    host.policy()
    assert host.tick(30)["state"] == "unconfigured"
    host.policy(*names)
    assert host.tick(40)["metrics"]["dispatched"] == 0


def test_missing_inactive_and_partial_scans(host):
    host.tick()
    host.rows = [mail(1)]
    assert host.tick(5)["items"]
    host.rows = [mail(2, position=1001)]
    incomplete = host.tick(10)
    assert incomplete["state"] == "partial" and incomplete["items"]
    host.rows = [mail(1, lifecycle_status="archived")]
    assert host.tick(15)["items"] == []
    assert len(host.calls) == 1


def test_queue_capacity_across_mailboxes(host, monkeypatch):
    monkeypatch.setitem(api, "MAX_JOBS", 4)
    host.policy(ONE, TWO)
    host.tick()
    host.rows = [mail(i) for i in range(1, 6)] + [mail(7, TWO)]
    result = host.tick(4)
    assert result["state"] == "partial"
    assert result["metrics"]["dispatched"] == 4 and result["metrics"]["limited"] == 1
    assert {event["account"] for event in host.calls[0]} == {ONE, TWO}
    assert host.tick(5)["metrics"]["dispatched"] == 0


def test_outage_does_not_advance_floor_or_leak_diagnostics(host):
    def offline(_):
        raise subprocess.CalledProcessError(1, "private", stderr="credentials")
    before = host.sql
    host.sql = offline
    result = host.tick()
    assert result["state"] == "offline" and not host.calls
    assert "private" not in str(result) and "credentials" not in str(result)
    host.rows = [mail(1)]
    host.sql = before
    assert host.tick(5)["metrics"]["created"] == 1


def test_passive_read_is_non_mutating(host):
    host.tick()
    host.rows = [mail(1)]
    host.status = "retryable"
    host.tick(5)
    count = len(host.queries)
    before = host.path.read_bytes()
    assert host.tick(900, dispatch=False)["metrics"]["retryable"] == 1
    assert len(host.calls) == 1 and count == len(host.queries) and host.path.read_bytes() == before
    host.status = "created"
    assert host.tick(901)["metrics"]["created"] == 1


def test_outcomes_sqlite_unlocked_during_dispatch(host, monkeypatch):
    import sys

    host.tick()
    host.rows = [mail(1)]
    observed = {}
    real_dispatch = api["_dispatch"]

    def spy_dispatch(events):
        # Cross-process flock probe on state/outcomes.sqlite must succeed.
        probe_code = (
            "import fcntl, sys\n"
            "with open(sys.argv[1], 'a+b') as f:\n"
            "    try:\n"
            "        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "        print('ACQUIRED')\n"
            "    except BlockingIOError:\n"
            "        print('BlockingIOError')\n"
        )
        sqlite_probe = _REAL_SUBPROCESS_RUN(
            [sys.executable, "-c", probe_code, str(host.path)],
            capture_output=True,
            text=True,
            check=True,
        )
        observed["sqlite_flock"] = sqlite_probe.stdout.strip()

        replies_probe = _REAL_SUBPROCESS_RUN(
            [sys.executable, "-c", probe_code, str(host.home / ".replies.lock")],
            capture_output=True,
            text=True,
            check=True,
        )
        observed["replies_flock"] = replies_probe.stdout.strip()

        # Concurrent SQLite publish must succeed while _dispatch() is active.
        ack = outcomes(
            host.path,
            "operator",
            "publish",
            dict(feed="tasks", state="ok", items=[]),
            now=NOW.timestamp() + 5,
        )
        observed["concurrent_publish_state"] = ack["state"]

        # Concurrent active reply collect must return partial without re-dispatching.
        overlapping = host.tick(6, dispatch=True)
        observed["overlapping_state"] = overlapping["state"]
        return real_dispatch(events)

    with monkeypatch.context() as patch:
        patch.setitem(api, "_dispatch", spy_dispatch)
        result = host.tick(5)

    assert result["state"] == "ok"
    assert result["metrics"]["created"] == 1
    assert len(host.calls) == 1
    assert observed == {
        "sqlite_flock": "ACQUIRED",
        "replies_flock": "BlockingIOError",
        "concurrent_publish_state": "ok",
        "overlapping_state": "partial",
    }

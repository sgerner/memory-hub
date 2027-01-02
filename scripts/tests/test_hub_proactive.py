from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import runpy
import subprocess
import threading
import time

import pytest

runner = runpy.run_path(str(Path(__file__).parents[1] / "hub-proactive.py"))
NOW = datetime(2026, 12, 10, 16, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def harness(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    calls = []

    def setup(module, method, feeds, single=False):
        def collect(*args, **kwargs):
            calls.append((feeds[0], kwargs.get("dispatch")))
            items = [
                dict(
                    feed=f,
                    state="ok",
                    items=[dict(key="one", title="private", reason="private")],
                )
                for f in feeds
            ]
            return items[0] if single else items

        monkeypatch.setattr(runner[module], method, collect)

    setup("hub_calendar", "collect", ["calendar"], True)
    setup("hub_commitments", "collect", ["radar", "work"])
    setup("hub_signals", "collect", ["decisions", "opportunities", "renewals"])
    setup("hub_handoffs", "collect", ["accounting", "routines"])
    setup("hub_replies", "collect", ["replies"], True)
    setup("hub_tasks", "collect", ["tasks"], True)
    for check in ("operations", "learning"):
        setup("hub_checks", check, [check], True)

    def tick(t=0, **kwargs):
        return runner["tick"](
            tmp_path, now=NOW + timedelta(seconds=t), sql=lambda q: [], **kwargs
        )

    def get(action, **args):
        return runner["outcomes"].run(
            tmp_path / "state/outcomes.sqlite",
            "test",
            action,
            args,
            now=NOW.timestamp(),
        )

    return calls, tick, get


def test_coverage_quiet_intervals_and_changed_watch(harness):
    calls, tick, get = harness
    first = tick()
    assert set(first["checked"]) == runner["outcomes"].FEEDS and not first["errors"]
    assert ("replies", False) in calls
    assert not tick(20)["checked"]
    assert set(tick(60, drafts=True)["checked"]) == {"radar", "work", "replies"}
    assert ("replies", True) in calls
    get("propose", title="Test", query="plan", kind="change", request_id="x")
    assert set(tick(120)["checked"]) == {
        "radar",
        "work",
        "replies",
        "renewals",
        "opportunities",
        "decisions",
        "accounting",
        "routines",
    }
    assert get("list")["total"] == len(runner["outcomes"].FEEDS)


def test_source_failure_quarantines_pending_work_without_losing_history(harness):
    calls, tick, get = harness
    tick()
    calls.clear()
    report = tick(60, pump_ok=False, drafts=True)
    assert ("replies", True) not in calls
    assert all(report["checked"][f][0] == "offline" for f in runner["INDEXED"])
    assert get("list", all=True)["total"] == len(runner["outcomes"].FEEDS)
    assert not get("list", feed="work")["items"]
    tick(240)
    assert get("list", feed="work")["items"]


def test_provider_failures_logged_by_type_only(harness, monkeypatch):
    calls, tick, get = harness
    tick()

    def bad(*a, **kw):
        raise RuntimeError("sensitive")

    monkeypatch.setattr(runner["hub_signals"], "collect", bad)
    monkeypatch.setattr(
        runner["hub_calendar"],
        "collect",
        lambda *a, **kw: dict(feed="calendar", state="ok", items=[{}]),
    )
    report = tick(61, force=True)
    assert "sensitive" not in json.dumps(report) and "private" not in json.dumps(report)
    assert report["errors"] == {"decisions": "RuntimeError", "calendar": "KeyError"}
    assert report["checked"]["calendar"] == ["offline", 0]
    assert report["checked"]["opportunities"] == ["offline", 0]
    assert get("list", feed="calendar", all=True)["total"] == 1
    assert get("list", feed="calendar")["total"] == 0
    assert get("list", feed="work")["total"] == 1


def test_renderer_obeys_process_lock_and_draft_marker(harness, monkeypatch, tmp_path):
    calls, _, _ = harness
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    main = runner["main"]
    with (tmp_path / ".proactive.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert main([]) == 0
        assert not calls
    assert main(["--force"]) == 0 and ("replies", False) in calls
    calls.clear()
    (tmp_path / "drafts.enabled").touch()
    assert main(["--force", "--no-drafts"]) == 0 and ("replies", True) not in calls
    assert main(["--force"]) == 0 and ("replies", True) in calls


def test_runner_uses_bounded_read_only_transactions(monkeypatch):
    query = runner["query"]

    def fake(q):
        assert (
            "BEGIN READ ONLY" in q
            and "statement_timeout" in q
            and q.endswith("COMMIT;")
        )
        return ["1"]

    monkeypatch.setitem(query.__globals__, "pump_sql", fake)
    assert query("SELECT 1;") == ["1"]


def test_event_script_preserves_pump_errors(tmp_path):
    import os, shutil

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    path = shutil.copy(Path(__file__).parents[1] / "pilot-jobs.sh", scripts)
    (scripts / "hub-pump.py").write_text("import sys; sys.exit(7)")
    (scripts / "hub-proactive.py").write_text("import sys;print(sys.argv[1:])")
    env = {**os.environ, "HUB_HOME": str(tmp_path)}

    def run():
        p = subprocess.run(
            ["bash", path, "events"], text=True, env=env, capture_output=True
        )
        assert p.returncode == 7
        return p.stdout

    assert not run()
    (tmp_path / "proactive.enabled").touch()
    assert "--pump-failed" in run() and "--no-drafts" in run()


def test_event_script_exports_hub_status_dir_from_dotenv(tmp_path):
    import os, shutil

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    path = shutil.copy(Path(__file__).parents[1] / "pilot-jobs.sh", scripts)
    (scripts / "hub-pump.py").write_text("import sys; sys.exit(0)")
    (scripts / "hub-proactive.py").write_text(
        "import os; print(os.environ.get('HUB_STATUS_DIR', ''))"
    )
    (tmp_path / "proactive.enabled").touch()
    data_dir = tmp_path / "memory-data"
    (tmp_path / ".env").write_text(f"MEMORY_DATA_DIR={data_dir}\n")

    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("HUB_STATUS_DIR", "MEMORY_DATA_DIR")
    }
    base_env["HUB_HOME"] = str(tmp_path)

    res = subprocess.run(
        ["bash", path, "events"], text=True, env=base_env, capture_output=True
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(data_dir / "status")

    override_env = {**base_env, "HUB_STATUS_DIR": str(tmp_path / "explicit-status")}
    res_override = subprocess.run(
        ["bash", path, "events"], text=True, env=override_env, capture_output=True
    )
    assert res_override.returncode == 0, res_override.stderr
    assert res_override.stdout.strip() == str(tmp_path / "explicit-status")


def test_due_collectors_run_concurrently_and_publish_in_interval_order(
    harness, monkeypatch
):
    _, tick, _ = harness
    max_workers = runner["MAX_WORKERS"]
    barrier = threading.Barrier(max_workers, timeout=5)
    lock = threading.Lock()
    active = 0
    peak_active = 0
    published = []
    publish_threads = set()
    main_thread = threading.get_ident()

    # The first MAX_WORKERS groups in INTERVALS are submitted together and must
    # all be executing concurrently to cross the barrier.
    barrier_groups = {feeds[0] for feeds in list(runner["INTERVALS"])[:max_workers]}
    # Add staggered delays after the barrier so earlier-ordered groups finish
    # after later-ordered ones, verifying publish order stays deterministic.
    post_delays = {"radar": 0.08, "calendar": 0.04, "tasks": 0.0, "decisions": 0.0}

    def wrap(module, method, group):
        original = getattr(runner[module], method)

        def tracked(*args, **kwargs):
            nonlocal active, peak_active
            with lock:
                active += 1
                peak_active = max(peak_active, active)
            try:
                if group in barrier_groups:
                    barrier.wait()
                delay = post_delays.get(group, 0.0)
                if delay:
                    time.sleep(delay)
                return original(*args, **kwargs)
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(runner[module], method, tracked)

    wrap("hub_commitments", "collect", "radar")
    wrap("hub_calendar", "collect", "calendar")
    wrap("hub_tasks", "collect", "tasks")
    wrap("hub_signals", "collect", "decisions")
    wrap("hub_handoffs", "collect", "routines")
    wrap("hub_checks", "operations", "operations")
    wrap("hub_checks", "learning", "learning")
    wrap("hub_replies", "collect", "replies")

    real_run = runner["outcomes"].run

    def spy_run(path, actor, action, args, **kwargs):
        if action == "publish":
            published.append(args["feed"])
            publish_threads.add(threading.get_ident())
        return real_run(path, actor, action, args, **kwargs)

    monkeypatch.setattr(runner["outcomes"], "run", spy_run)

    report = tick()
    expected_order = [feed for feeds in runner["INTERVALS"] for feed in feeds]
    assert not report["errors"]
    assert peak_active == max_workers
    assert published == expected_order
    assert list(report["checked"]) == expected_order
    assert publish_threads == {main_thread}


def test_concurrent_collector_exception_isolated_to_type_only(harness, monkeypatch):
    _, tick, get = harness
    barrier = threading.Barrier(3, timeout=5)

    real_calendar = runner["hub_calendar"].collect

    def failing_signals(*args, **kwargs):
        barrier.wait()
        raise RuntimeError("sensitive-concurrent-error")

    def slow_calendar(*args, **kwargs):
        barrier.wait()
        time.sleep(0.03)
        return real_calendar(*args, **kwargs)

    def invalid_tasks(*args, **kwargs):
        barrier.wait()
        return dict(feed="wrong-feed", state="ok", items=[])

    monkeypatch.setattr(runner["hub_signals"], "collect", failing_signals)
    monkeypatch.setattr(runner["hub_calendar"], "collect", slow_calendar)
    monkeypatch.setattr(runner["hub_tasks"], "collect", invalid_tasks)

    report = tick()
    assert "sensitive-concurrent-error" not in json.dumps(report)
    assert report["errors"] == {"tasks": "ValueError", "decisions": "RuntimeError"}
    for failed_feed in ("tasks", "decisions", "opportunities", "renewals"):
        assert report["checked"][failed_feed][0] == "offline"
    for healthy_feed in (
        "radar",
        "work",
        "calendar",
        "routines",
        "accounting",
        "operations",
        "learning",
        "replies",
    ):
        assert report["checked"][healthy_feed][0] == "ok"
    assert get("list", feed="calendar")["total"] == 1
    assert get("list", feed="decisions")["total"] == 0
    assert get("list", feed="tasks")["total"] == 0


def test_earlier_feeds_publish_before_replies_runs_on_the_main_thread(
    harness, monkeypatch
):
    _, tick, get = harness
    seen = {}

    def replies(*args, **kwargs):
        # A slow Hermes dispatch must not hold back the other feeds, and no
        # pool thread may still be using outcomes.sqlite.
        seen["published"] = {c["feed"] for c in get("summary")["coverage"]}
        seen["thread"] = threading.current_thread()
        return dict(feed="replies", state="ok", items=[])

    monkeypatch.setattr(runner["hub_replies"], "collect", replies)
    assert not tick()["errors"]
    every = {feed for feeds in runner["INTERVALS"] for feed in feeds}
    assert seen["published"] >= every - {"replies"}
    assert seen["thread"] is threading.main_thread()


def _setup_full_tick_home(home):
    import sqlite3

    (home / "state").mkdir(exist_ok=True)
    (home / "mail").mkdir(exist_ok=True)
    (home / "mail/policy.json").write_text(
        json.dumps(
            {
                "accounts": {"me@example.org": {}},
                "agents": {
                    "hermes-replies": {
                        "accounts": {"me@example.org": ["accounts", "list", "draft"]}
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    # Create an empty Atlas DB so calendar falls back to memory_emails invitations.
    db = sqlite3.connect(home / "state/atlas.sqlite")
    db.execute("CREATE TABLE sources(category,id,title,text,occurred_at)")
    db.execute(
        "CREATE TABLE records(id,kind,title,source_category,source_id,occurred_at)"
    )
    db.commit()
    db.close()

    # Add an active code-scoped watch so hub_signals queries both obsidian and code.
    path = home / "state/outcomes.sqlite"
    watch = runner["outcomes"].run(
        path,
        "test",
        "propose",
        dict(
            title="Code watch",
            query="Export API",
            kind="change",
            scope="code",
            request_id="req-code",
        ),
        now=NOW.timestamp(),
    )
    runner["outcomes"].run(
        path,
        "test",
        "decide",
        dict(id=watch["id"], version=watch["version"], state="active"),
        now=NOW.timestamp(),
    )


def _write_fake_psql(path, log_path, *, fail_on=None):
    path.write_text(
        "import json, sys\n"
        f"LOG = {str(log_path)!r}\n"
        f"FAIL_ON = {fail_on!r}\n"
        "buf = []\n"
        "for line in sys.stdin:\n"
        "    if line.startswith('\\\\echo '):\n"
        "        sql_text = ''.join(buf).strip()\n"
        "        buf.clear()\n"
        "        with open(LOG, 'a', encoding='utf-8') as f:\n"
        "            f.write(json.dumps(sql_text) + '\\n')\n"
        "        if FAIL_ON and FAIL_ON in sql_text:\n"
        "            sys.stderr.write('ERROR: canceling statement due to statement timeout\\n')\n"
        "            sys.stderr.flush()\n"
        "            sys.exit(3)\n"
        "        if 'pg_attribute' in sql_text:\n"
        "            for row in (\n"
        "                'obsidian|id', 'obsidian|document', 'obsidian|mtime', 'obsidian|title', 'obsidian|lifecycle_status',\n"
        "                'code|id', 'code|document', 'code|created_at', 'code|title', 'code|type', 'code|lifecycle_status',\n"
        "                'emails|calendar_invite', 'emails|lifecycle_status',\n"
        "            ):\n"
        "                sys.stdout.write(row + '\\n')\n"
        "        elif 'FROM hub_pending' in sql_text:\n"
        "            sys.stdout.write('[0, 0]\\n')\n"
        "        elif 'calendar_invite' in sql_text:\n"
        "            sys.stdout.write(json.dumps([11, json.dumps({'uid': 'u1', 'dtstart': '20261210T180000Z', 'summary': 'Sync'})]) + '\\n')\n"
        "        sys.stdout.write(line[6:])\n"
        "        sys.stdout.flush()\n"
        "    else:\n"
        "        buf.append(line)\n",
        encoding="utf-8",
    )


def test_full_tick_reuses_single_psql_session_and_batches_schema_check(
    tmp_path, monkeypatch
):
    import sys

    _setup_full_tick_home(tmp_path)
    fake_psql = tmp_path / "fake_psql.py"
    log_path = tmp_path / "queries.jsonl"
    _write_fake_psql(fake_psql, log_path)

    real_popen = subprocess.Popen
    popen_calls = []

    def fake_popen(cmd, **kwargs):
        popen_calls.append(cmd)
        return real_popen([sys.executable, "-u", str(fake_psql)], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: pytest.fail("unpooled subprocess.run fallback must not be used"),
    )

    report = runner["tick"](tmp_path, now=NOW, force=True, drafts=True)
    assert not report["errors"]
    assert len(popen_calls) == 1
    assert runner["pump"]["sql"].__globals__["_SQL_SESSION"] is None

    queries = [json.loads(line) for line in log_path.read_text().splitlines()]
    for stmt in queries:
        assert "BEGIN READ ONLY; SET LOCAL statement_timeout='20s';" in stmt
        assert stmt.endswith("COMMIT;")
    schema_queries = [q for q in queries if "pg_attribute" in q]
    data_queries = [q for q in queries if "pg_attribute" not in q]
    assert len(schema_queries) == 1
    assert all(
        f"to_regclass('memory_{cat}')" in schema_queries[0]
        for cat in ("obsidian", "code", "emails")
    )
    assert len(data_queries) == 6
    assert report["checked"]["calendar"][0] == "ok"


def test_lazy_session_spawns_zero_processes_when_no_sql_collector_runs(
    harness, tmp_path, monkeypatch
):
    _, _, _ = harness
    popen_calls = []
    session_entries = []

    real_session = runner["pump"]["sql_session"]

    def spy_session():
        session_entries.append(True)
        return real_session()

    monkeypatch.setitem(runner["pump"], "sql_session", spy_session)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *a, **kw: (popen_calls.append(a), pytest.fail("unexpected Popen")),
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: pytest.fail("unexpected subprocess.run"),
    )

    # Custom sql= dependency injection must never enter pump['sql_session']().
    report = runner["tick"](tmp_path, now=NOW, sql=lambda q: [])
    assert not report["errors"]
    assert len(session_entries) == 0
    assert len(popen_calls) == 0

    # Default sql=query enters sql_session lazily, spawning 0 processes when no SQL runs.
    quiet = runner["tick"](tmp_path, now=NOW + timedelta(seconds=10))
    assert not quiet["checked"]
    assert len(session_entries) == 1
    assert len(popen_calls) == 0
    assert runner["pump"]["sql"].__globals__["_SQL_SESSION"] is None


def test_parallel_sql_error_isolated_and_session_recovers(tmp_path, monkeypatch):
    import sys

    _setup_full_tick_home(tmp_path)
    fake_psql = tmp_path / "fake_psql_fail.py"
    log_path = tmp_path / "queries_fail.jsonl"
    _write_fake_psql(fake_psql, log_path, fail_on="FROM hub_pending")

    real_popen = subprocess.Popen
    popen_calls = []

    def fake_popen(cmd, **kwargs):
        popen_calls.append(cmd)
        return real_popen([sys.executable, "-u", str(fake_psql)], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    report = runner["tick"](tmp_path, now=NOW, force=True, drafts=True)
    assert report["errors"] == {"operations": "CalledProcessError"}
    assert "statement timeout" not in json.dumps(report)
    assert report["checked"]["operations"] == ["offline", 0]
    assert report["checked"]["calendar"][0] == "ok"
    assert report["checked"]["decisions"][0] == "ok"
    assert report["checked"]["replies"][0] == "ok"
    # Initial session failed on operations and recovered cleanly for remaining queries.
    assert len(popen_calls) == 2
    assert runner["pump"]["sql"].__globals__["_SQL_SESSION"] is None


def test_proactive_lock_released_before_reply_dispatch(
    harness, monkeypatch, tmp_path
):
    calls, _, get = harness
    real_replies_ns = runpy.run_path(
        str(Path(__file__).parents[1] / "hub_replies.py")
    )["collect"].__globals__
    monkeypatch.setattr(
        runner["hub_replies"], "collect", real_replies_ns["collect"]
    )
    monkeypatch.setenv("HUB_HOME", str(tmp_path))

    (tmp_path / "mail").mkdir(exist_ok=True)
    account = "owner@example.org"
    (tmp_path / "mail/policy.json").write_text(
        json.dumps(
            {
                "accounts": {account: {}},
                "agents": {
                    "hermes-replies": {
                        "accounts": {account: ["accounts", "list", "draft"]}
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "drafts.enabled").touch()

    now = datetime.now(timezone.utc)
    # Initialize outcomes DB and set reply_mailboxes floor in the past.
    get("summary")
    real_replies_ns["collect"](
        tmp_path, now=now - timedelta(seconds=120), sql=lambda q: [], dispatch=True
    )

    mail_ts = now - timedelta(seconds=10)
    email_row = json.dumps(
        {
            "account": account,
            "id": 77,
            "folder": "INBOX",
            "date": mail_ts.isoformat(),
            "sender": "Sender <person@example.org>",
            "message_id": "m77@example.org",
            "created_at": str(mail_ts.timestamp() + 0.1),
            "lifecycle_status": "active",
        }
    )
    monkeypatch.setitem(
        runner["query"].__globals__, "pump_sql", lambda q: [email_row]
    )

    entered_dispatch = threading.Barrier(2, timeout=10)
    release_dispatch = threading.Barrier(2, timeout=10)
    dispatch_calls = []

    def blocked_dispatch(events):
        dispatch_calls.append(events)
        entered_dispatch.wait()
        release_dispatch.wait()
        return [
            dict(status="created", id=e["id"], draft_id="d-77", action_id="a-77")
            for e in events
        ]

    monkeypatch.setitem(real_replies_ns, "_dispatch", blocked_dispatch)

    tick1 = {}

    def run_tick1():
        tick1["rc"] = runner["main"](["--force"])

    thread = threading.Thread(target=run_tick1)
    thread.start()
    try:
        entered_dispatch.wait()

        # Tick 1 is blocked inside _dispatch(); .proactive.lock must be free.
        calls.clear()
        assert runner["main"](["--force"]) == 0
        expected_non_reply = {
            "radar",
            "calendar",
            "tasks",
            "decisions",
            "accounting",
            "operations",
            "learning",
        }
        assert len(expected_non_reply) == 7
        assert {group for group, _ in calls} == expected_non_reply

        # The in-flight dispatch owns the replies feed: overlapping ticks must not
        # publish "already running" coverage, or (passive) report claimed jobs as
        # unconfirmed drafts.
        for argv in (["--force"], ["--force", "--no-drafts"]):
            assert runner["main"](argv) == 0
            report = get("summary")
            assert "replies" not in {c["feed"] for c in report["coverage"]}
            assert "reply" not in json.dumps(get("list", all=True)["items"])

        # Concurrent --pump-failed --no-drafts must quarantine all indexed feeds immediately.
        assert runner["main"](["--pump-failed", "--no-drafts"]) == 0
        coverage = {c["feed"]: c["state"] for c in get("summary")["coverage"]}
        assert all(coverage[feed] == "offline" for feed in runner["INDEXED"])

        # Direct concurrent reply dispatch must return partial without launching Hermes twice.
        overlapping = real_replies_ns["collect"](
            tmp_path,
            now=datetime.now(timezone.utc),
            sql=lambda q: [email_row],
            dispatch=True,
        )
        assert overlapping["state"] == "partial"
    finally:
        release_dispatch.wait()
        thread.join(timeout=10)

    assert not thread.is_alive()
    assert tick1["rc"] == 0
    assert len(dispatch_calls) == 1
    final_coverage = {c["feed"]: c["state"] for c in get("summary")["coverage"]}
    assert final_coverage["replies"] == "ok"

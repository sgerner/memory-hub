from pathlib import Path
import runpy
import shutil


def test_review_wakes_daily_only(tmp_path):
    root = tmp_path / "scripts"
    root.mkdir()
    (tmp_path/".watch-token").write_text("fake")
    src = Path(__file__).with_name("personal_watch.py")
    shutil.copyfile(src,root/src.name)
    run = runpy.run_path(str(root/src.name))["run"]
    def call(tool,action,**args):
        return {"mail":{"accounts":[]}, "radar":{"counts":{"review":1},
                "items":[{"title":"follow up","kind":"follow_up"}]},
                "work":{"unresolved":0},"operations":{"status":"ok"}}[tool]
    run.__globals__["call"] = call
    assert run("morning",dry=True)["wakeAgent"]
    assert not run("alert",dry=True)["wakeAgent"]
    assert run("morning")["wakeAgent"]
    assert not run("afternoon")["wakeAgent"]
    assert "follow up" not in (tmp_path / ".watch-reviews").read_text()


def test_alert_overflow_is_available_next_run(tmp_path):
    root = tmp_path / "scripts"
    root.mkdir()
    (tmp_path / ".watch-token").write_text("fake")
    src = Path(__file__).with_name("personal_watch.py")
    shutil.copyfile(src, root / src.name)
    run = runpy.run_path(str(root / src.name))["run"]
    run.__globals__["call"] = lambda *args: {"accounts": ["a", "b"]}
    run.__globals__["inbox"] = lambda account: [
        (f"{account}{i}", {"seen": False, "hours_old": i, "id": f"{account}{i}"})
        for i in range(15)
    ]
    first = run("alert")["untrusted_headers"]
    second = run("alert")["untrusted_headers"]
    assert len(first) == 24
    assert len(second) == 6
    assert len({row["id"] for row in first + second}) == 30
    assert not run("alert")["wakeAgent"]


def test_call_reuses_keepalive_connections(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    import threading

    class CountingServer(ThreadingHTTPServer):
        allow_reuse_address = True

        def __init__(self, addr, handler_cls):
            super().__init__(addr, handler_cls)
            self.tcp_connections = 0

        def get_request(self):
            sock, addr = super().get_request()
            self.tcp_connections += 1
            return sock, addr

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

    root = tmp_path / "scripts"
    root.mkdir()
    (tmp_path / ".watch-token").write_text("fake")
    src = Path(__file__).with_name("personal_watch.py")
    shutil.copyfile(src, root / src.name)
    api = runpy.run_path(str(root / src.name))["call"].__globals__
    server = CountingServer(("127.0.0.1", 0), Handler)
    api["HUB_URL"] = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for _ in range(5):
            assert api["call"]("mail", "accounts") == {"ok": True}
        assert server.tcp_connections == 1
    finally:
        api["_HTTP_POOL"].close()
        server.shutdown()
        server.server_close()


def _load_watch(tmp_path):
    root = tmp_path / "scripts"
    root.mkdir()
    (tmp_path / ".watch-token").write_text("fake")
    src = Path(__file__).with_name("personal_watch.py")
    shutil.copyfile(src, root / src.name)
    return runpy.run_path(str(root / src.name))


def test_standard_briefing_overlaps_mail_and_briefing_calls(tmp_path):
    import threading
    import time

    mod = _load_watch(tmp_path)
    run = mod["run"]
    barrier = threading.Barrier(4, timeout=2.0)

    def call(tool, action, **args):
        barrier.wait()
        time.sleep(0.1)
        if tool == "mail" and action == "accounts":
            return {"accounts": ["a", "b", "c"]}
        if tool == "radar" and action == "digest":
            return {
                "counts": {"review": 1},
                "items": [{"id": "r1", "title": "follow up", "kind": "follow_up"}],
            }
        if tool == "work" and action == "brief":
            return {"unresolved": 1}
        if tool == "operations" and action == "ready":
            return {"status": "ok"}
        raise AssertionError(f"unexpected call: {tool}.{action}")

    def inbox(account):
        time.sleep(0.1)
        return [
            (
                f"{account}-1",
                {
                    "account": account,
                    "sender": "s",
                    "subject": f"sub-{account}",
                    "hours_old": 1.0,
                    "seen": False,
                    "id": f"{account}-1",
                },
            )
        ]

    run.__globals__["call"] = call
    run.__globals__["inbox"] = inbox

    started = time.monotonic()
    result = run("morning", dry=True)
    elapsed = time.monotonic() - started

    assert elapsed < 0.35, f"expected 2 overlapped waves (~0.2s), took {elapsed:.3f}s"
    assert [row["account"] for row in result["untrusted_headers"]] == ["a", "b", "c"]
    assert result["reviews"] == 1
    assert result["untrusted_suggestions"] == [
        {"title": "follow up", "kind": "follow_up"}
    ]
    assert result["work"] == {"unresolved": 1}
    assert result["ready"] == "ok"
    assert result["unavailable"] == []
    assert result["wakeAgent"] is True


def test_outcome_brief_overlaps_mail_and_outcomes_calls(tmp_path):
    import threading
    import time

    (tmp_path / ".outcome-brief").touch()
    mod = _load_watch(tmp_path)
    run = mod["run"]
    barrier = threading.Barrier(2, timeout=2.0)

    def call(tool, action, **args):
        barrier.wait()
        time.sleep(0.1)
        if tool == "mail" and action == "accounts":
            return {"accounts": ["a", "b", "c"]}
        if tool == "outcomes" and action == "brief":
            return {
                "items": [
                    {
                        "title": "Review change",
                        "feed": "work",
                        "priority": 1,
                        "reason": "Date changed",
                        "next_step": "Check",
                        "due_date": None,
                    }
                ]
            }
        raise AssertionError(f"unexpected call: {tool}.{action}")

    def inbox(account):
        time.sleep(0.1)
        return [
            (
                f"{account}-1",
                {
                    "account": account,
                    "sender": "s",
                    "subject": f"sub-{account}",
                    "hours_old": 1.0,
                    "seen": False,
                    "id": f"{account}-1",
                },
            )
        ]

    run.__globals__["call"] = call
    run.__globals__["inbox"] = inbox

    started = time.monotonic()
    result = run("morning", dry=True)
    elapsed = time.monotonic() - started

    assert elapsed < 0.28, f"expected 2 overlapped waves (~0.2s), took {elapsed:.3f}s"
    assert result["reviews"] == 1
    assert len(result["untrusted_headers"]) == 2
    assert result["filtered_count"] == 3
    assert result["unavailable"] == []
    assert result["wakeAgent"] is True


def test_partial_and_accounts_failures_preserve_unavailable_order(tmp_path):
    mod = _load_watch(tmp_path)
    run = mod["run"]

    def partial_call(tool, action, **args):
        if tool == "mail":
            return {"accounts": ["a", "b", "c"]}
        if tool == "radar":
            raise OSError("radar down")
        if tool == "work":
            return {"unresolved": 0}
        if tool == "operations":
            raise OSError("ops down")
        raise AssertionError(f"unexpected call: {tool}.{action}")

    def partial_inbox(account):
        if account == "b":
            return None
        return [
            (
                f"{account}-1",
                {"seen": False, "hours_old": 1.0, "account": account, "id": account},
            )
        ]

    run.__globals__["call"] = partial_call
    run.__globals__["inbox"] = partial_inbox
    result = run("morning", dry=True)
    assert result["unavailable"] == ["b", "review queue", "gateway"]
    assert result["work"] == {"unresolved": 0}
    assert result["wakeAgent"] is True

    def accounts_down_call(tool, action, **args):
        if tool == "mail":
            raise OSError("mail down")
        if tool == "radar":
            return {"items": [{"id": "r1", "title": "check", "kind": "follow_up"}]}
        if tool == "work":
            raise OSError("work down")
        if tool == "operations":
            return {"status": "degraded"}
        raise AssertionError(f"unexpected call: {tool}.{action}")

    run.__globals__["call"] = accounts_down_call
    result2 = run("morning", dry=False)
    assert result2["unavailable"] == ["mail service", "work"]
    assert result2["reviews"] == 1
    assert result2["ready"] == "degraded"
    assert (tmp_path / ".watch-reviews").exists()

    (tmp_path / ".outcome-brief").touch()

    def outcome_down_call(tool, action, **args):
        if tool == "mail":
            raise OSError("mail down")
        if tool == "outcomes":
            raise OSError("outcomes down")
        raise AssertionError(f"unexpected call: {tool}.{action}")

    run.__globals__["call"] = outcome_down_call
    result3 = run("morning", dry=True)
    assert result3["unavailable"] == ["mail service", "personal updates"]
    assert result3["wakeAgent"] is True


def test_urgent_alert_skips_all_briefing_calls(tmp_path):
    (tmp_path / ".outcome-brief").touch()
    mod = _load_watch(tmp_path)
    run = mod["run"]
    seen_tools = []

    def call(tool, action, **args):
        seen_tools.append((tool, action))
        if tool == "mail" and action == "accounts":
            return {"accounts": ["a"]}
        raise AssertionError(f"urgent mode should not call {tool}.{action}")

    run.__globals__["call"] = call
    run.__globals__["inbox"] = lambda account: []
    result = run("alert", dry=True)
    assert seen_tools == [("mail", "accounts")]
    assert result["wakeAgent"] is False


def test_briefing_direct_call_backward_compatible(tmp_path):
    import time

    mod = _load_watch(tmp_path)
    briefing = mod["briefing"]

    def call(tool, action, **args):
        assert (tool, action) == ("outcomes", "brief")
        return {
            "items": [
                {
                    "title": "Direct item",
                    "feed": "work",
                    "priority": 1,
                    "reason": "Updated",
                    "next_step": "Review",
                    "due_date": None,
                }
            ]
        }

    briefing.__globals__["call"] = call
    out = {"mode": "morning", "untrusted_headers": [], "unavailable": []}
    candidates = [("k1", {"seen": False, "hours_old": 1.0, "subject": "hi"})]
    result = briefing("morning", True, time.time(), out, candidates)
    assert result["reviews"] == 1
    assert result["untrusted_headers"] == [candidates[0][1]]
    assert result["wakeAgent"] is True


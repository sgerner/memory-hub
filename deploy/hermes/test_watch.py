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

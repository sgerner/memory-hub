"""Tests for scripts/hub-agent.py against a real loopback fake bridge.

Runnable from agent-gateway/ with:
    /tmp/tmp.TRh88nHAr1/venv/bin/python -m pytest ../scripts/tests/test_hub_agent.py
"""

import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "hub-agent.py"
TOKEN = "test-token-XYZ-secret"

_spec = importlib.util.spec_from_file_location("hub_agent", SCRIPT)
hub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hub)


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep test output clean
        pass

    def _record(self, body):
        self.server.records.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "accept": self.headers.get("Accept"),
                "content_type": self.headers.get("Content-Type"),
                "cookie": self.headers.get("Cookie"),
                "body": body,
                "json": json.loads(body) if body else None,
            }
        )

    def _send(self, status, payload=None, content_type="application/json", raw=None, headers=None):
        data = raw if raw is not None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def do_GET(self):
        self._record(b"")
        if getattr(self.server, "drop_next_get", False):
            self.server.drop_next_get = False
            self.close_connection = True
            return
        if self.path == "/capabilities":
            self._send(200, {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]})
        else:
            self._send(404, {"detail": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self._record(body)
        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            payload = {}
        if self.path == "/tools/echo":
            self._send(200, {"ok": True, "action": payload.get("action"), "args": payload.get("args")})
        elif self.path == "/tools/fail":
            # Deliberately echo the credential upstream: the client must scrub it.
            auth = self.headers.get("Authorization") or ""
            self._send(500, {"detail": f"boom for {auth}"})
        elif self.path == "/tools/redir":
            self._send(302, raw=b"", headers={"Location": "/tools/echo"})
        elif self.path == "/tools/big":
            self._send(200, raw=b'{"data":"' + (b"x" * 2048) + b'"}')
        elif self.path == "/tools/cookie":
            self._send(200, {"ok": True}, headers={"Set-Cookie": "sid=should-not-replay; Path=/"})
        elif self.path == "/tools/drop-after":
            self._send(200, {"ok": True})
            # Simulate server closing an idle keep-alive socket without sending Connection: close.
            self.close_connection = True
        elif self.path == "/tools/drop-before":
            self.close_connection = True
            return
        elif self.path == "/mcp":
            self._mcp(payload)
        else:
            self._send(404, {"detail": "not found"})

    def _mcp(self, payload):
        hook = getattr(self.server, "mcp_hook", None)
        if hook is not None:
            hook(payload)
        method = payload.get("method")
        req_id = payload.get("id")
        mode = getattr(self.server, "mcp_mode", "json")
        if method == "notifications/initialized":
            self._send(202, raw=b"")
            return
        if mode == "drop-before":
            self.close_connection = True
            return
        if mode == "redirect":
            self._send(302, raw=b"", headers={"Location": "/mcp"})
            return
        if mode == "error" and method == "ping":
            auth = self.headers.get("Authorization") or ""
            self._send(500, {"detail": f"mcp boom for {auth}"})
            return
        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-bridge", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": "echo"}]}
        elif method == "ping":
            result = {}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "hi"}]}
        else:
            self._send(200, {"jsonrpc": "2.0", "id": req_id,
                             "error": {"code": -32601, "message": "method not found"}})
            return
        message = {"jsonrpc": "2.0", "id": req_id, "result": result}
        if mode == "sse" and method == "ping":
            raw = f"data: {json.dumps(message)}\n\n".encode()
            self._send(200, raw=raw, content_type="text/event-stream")
            return
        self._send(200, message)


class CountingThreadingHTTPServer(ThreadingHTTPServer):
    def __init__(self, server_address, handler_cls):
        super().__init__(server_address, handler_cls)
        self._conn_lock = threading.Lock()
        self._close_cond = threading.Condition(self._conn_lock)
        self.connection_count = 0
        self.closed_count = 0

    def get_request(self):
        sock, addr = super().get_request()
        with self._conn_lock:
            self.connection_count += 1
        return sock, addr

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            with self._close_cond:
                self.closed_count += 1
                self._close_cond.notify_all()

    def wait_closed(self, expected: int, timeout: float = 2.0) -> bool:
        with self._close_cond:
            return self._close_cond.wait_for(
                lambda: self.closed_count >= expected, timeout=timeout
            )


@pytest.fixture()
def bridge():
    server = CountingThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
    server.records = []
    server.mcp_mode = "json"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield server, base_url
    finally:
        server.shutdown()
        server.server_close()


def env_for(base_url, token=TOKEN):
    return {"HUB_AGENT_URL": base_url, "HUB_AGENT_TOKEN": token}


def run_main(argv, base_url, stdin_text="", token=TOKEN):
    out, err = io.StringIO(), io.StringIO()
    code = hub.main(
        argv, stdin=io.StringIO(stdin_text), stdout=out, stderr=err, env=env_for(base_url, token)
    )
    return code, out.getvalue(), err.getvalue()


# -- URL validation ---------------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:3122",
        "http://127.0.0.1:3122/",
        "http://localhost:3122",
        "http://[::1]:3122",
        "https://bridge.example.com",
        "https://bridge.example.com:8443/prefix/",
        "http://127.9.9.9:3122",
    ],
)
def test_validate_base_url_accepts(url):
    normalized = hub.validate_base_url(url)
    assert normalized == url.rstrip("/")
    assert normalized.startswith(("http://", "https://"))


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com:3122",          # plain HTTP off loopback
        "http://192.168.1.20:3122",         # plain HTTP to a LAN host
        "ftp://127.0.0.1:3122",
        "http://user:pass@127.0.0.1:3122",  # credentials in URL
        "http://127.0.0.1:3122?token=x",    # query string
        "http://127.0.0.1:3122#frag",
        "127.0.0.1:3122",                   # no scheme
        "http://",                          # no host
        "http://127.0.0.1:notaport",
    ],
)
def test_validate_base_url_rejects(url):
    with pytest.raises(hub.HubError):
        hub.validate_base_url(url)


def test_default_url():
    assert hub.validate_base_url("") == "http://127.0.0.1:3122"
    assert hub.validate_base_url(None) == "http://127.0.0.1:3122"


# -- CLI: capabilities / tool calls ----------------------------------------

def test_cli_capabilities(bridge):
    server, base_url = bridge
    code, out, err = run_main(["capabilities"], base_url)
    assert code == 0, err
    assert json.loads(out) == {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
    assert TOKEN not in out and TOKEN not in err
    (record,) = server.records
    assert record["method"] == "GET" and record["path"] == "/capabilities"
    assert record["authorization"] == f"Bearer {TOKEN}"


def test_cli_tool_call_with_stdin_json(bridge):
    server, base_url = bridge
    code, out, err = run_main(["echo", "say",], base_url, '{"text": "hello"}')
    assert code == 0, err
    assert json.loads(out) == {"ok": True, "action": "say", "args": {"text": "hello"}}
    (record,) = server.records
    assert record["method"] == "POST" and record["path"] == "/tools/echo"
    assert record["json"] == {"action": "say", "args": {"text": "hello"}}
    assert record["content_type"] == "application/json"


def test_cli_tool_call_empty_stdin_means_empty_args(bridge):
    server, base_url = bridge
    code, out, err = run_main(["echo", "ping"], base_url, "  \n")
    assert code == 0, err
    assert json.loads(out)["args"] == {}
    assert server.records[0]["json"] == {"action": "ping", "args": {}}


def test_cli_invalid_stdin_json_makes_no_request(bridge):
    server, base_url = bridge
    code, out, err = run_main(["echo", "say"], base_url, '{"secret": "SUPERSECRET",}')
    assert code == 2
    assert "SUPERSECRET" not in err and "SUPERSECRET" not in out
    assert server.records == []


def test_cli_non_object_stdin_json_rejected(bridge):
    server, base_url = bridge
    code, out, err = run_main(["echo", "say"], base_url, '["not", "an", "object"]')
    assert code == 2
    assert server.records == []


def test_cli_upstream_error_exit1_and_no_token_leak(bridge):
    server, base_url = bridge
    code, out, err = run_main(["fail", "explode"], base_url)
    assert code == 1
    assert "500" in err
    assert TOKEN not in err and TOKEN not in out


def test_cli_redirect_not_followed(bridge):
    server, base_url = bridge
    code, out, err = run_main(["redir", "go"], base_url)
    assert code == 1
    assert "302" in err
    # Exactly one request: the redirect target was never contacted.
    assert [r["path"] for r in server.records] == ["/tools/redir"]
    assert TOKEN not in err


def test_cli_rejects_non_loopback_http_without_request(bridge):
    server, base_url = bridge
    out, err = io.StringIO(), io.StringIO()
    code = hub.main(
        ["capabilities"],
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
        env={"HUB_AGENT_URL": "http://example.com:3122", "HUB_AGENT_TOKEN": TOKEN},
    )
    assert code == 2
    assert TOKEN not in err.getvalue()
    assert server.records == []


def test_cli_no_token_sends_no_authorization(bridge):
    server, base_url = bridge
    code, out, err = run_main(["capabilities"], base_url, token="")
    assert code == 0, err
    assert server.records[0]["authorization"] is None


def test_usage_errors():
    out, err = io.StringIO(), io.StringIO()
    env = {"HUB_AGENT_URL": "http://127.0.0.1:3122"}
    assert hub.main([], stdin=io.StringIO(""), stdout=out, stderr=err, env=env) == 2
    assert hub.main(["only-one"], stdin=io.StringIO(""), stdout=out, stderr=err, env=env) == 2
    assert hub.main(["a", "b", "c"], stdin=io.StringIO(""), stdout=out, stderr=err, env=env) == 2


def test_subprocess_capabilities(bridge):
    server, base_url = bridge
    env = {**os.environ, **env_for(base_url)}
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "capabilities"],
        input="", capture_output=True, text=True, env=env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["tools"][0]["name"] == "echo"
    assert TOKEN not in proc.stdout and TOKEN not in proc.stderr


# -- MCP stdio proxy ----------------------------------------------------------

def mcp_lines(server, base_url, lines, *, out=None):
    if out is None:
        out = io.StringIO()
    err = io.StringIO()
    code = hub.main(
        ["mcp"],
        stdin=io.StringIO("\n".join(lines) + "\n"),
        stdout=out,
        stderr=err,
        env=env_for(base_url),
    )
    assert code == 0, err.getvalue()
    assert err.getvalue() == ""
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def test_mcp_stdio_proxy_forwards_and_stays_silent_for_notifications(bridge):
    server, base_url = bridge
    responses = mcp_lines(
        server,
        base_url,
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "1"}}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": "call-3", "method": "tools/call",
                        "params": {"name": "echo", "arguments": {}}}),
        ],
    )
    # Notification produced no output; initialize is first, post-handshake ids round-trip untouched.
    assert responses[0]["id"] == 1
    assert {r["id"] for r in responses[1:]} == {2, "call-3"}
    assert len(responses) == 3
    by_id = {r["id"]: r for r in responses}
    assert by_id[1]["result"]["serverInfo"]["name"] == "fake-bridge"
    assert by_id[2]["result"]["tools"] == [{"name": "echo"}]
    # Every line was POSTed to /mcp with auth + JSON accept, bodies intact.
    assert [r["path"] for r in server.records] == ["/mcp"] * 4
    assert all(r["authorization"] == f"Bearer {TOKEN}" for r in server.records)
    assert all("application/json" in (r["accept"] or "") for r in server.records)
    assert server.records[0]["json"]["method"] == "initialize"
    assert server.records[1]["json"] == {"jsonrpc": "2.0", "method": "notifications/initialized"}


def test_mcp_stdio_parse_error_then_recovers(bridge):
    server, base_url = bridge
    responses = mcp_lines(
        server,
        base_url,
        ["this is not json", json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"})],
    )
    assert responses[0] == {
        "jsonrpc": "2.0", "id": None,
        "error": {"code": -32700, "message": "Parse error"},
    }
    assert responses[1]["id"] == 9 and responses[1]["result"] == {}
    assert len(server.records) == 1  # malformed line was never forwarded


def test_mcp_stdio_upstream_error_becomes_rpc_error(bridge):
    server, base_url = bridge
    server.mcp_mode = "error"
    responses = mcp_lines(
        server, base_url,
        [json.dumps({"jsonrpc": "2.0", "id": 5, "method": "ping"})],
    )
    (response,) = responses
    assert response["id"] == 5
    assert response["error"]["code"] == -32603
    assert "500" in response["error"]["message"]
    assert TOKEN not in json.dumps(response)


def test_mcp_stdio_redirect_not_followed(bridge):
    server, base_url = bridge
    server.mcp_mode = "redirect"
    responses = mcp_lines(
        server, base_url,
        [json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"})],
    )
    assert responses[0]["id"] == 7
    assert responses[0]["error"]["code"] == -32603
    assert len(server.records) == 1


def test_mcp_stdio_sse_response_is_translated_to_one_line(bridge):
    server, base_url = bridge
    server.mcp_mode = "sse"
    responses = mcp_lines(
        server, base_url,
        [json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"})],
    )
    assert responses == [{"jsonrpc": "2.0", "id": 3, "result": {}}]


def test_mcp_alias_stdio(bridge):
    server, base_url = bridge
    out, err = io.StringIO(), io.StringIO()
    code = hub.main(
        ["stdio"],
        stdin=io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"),
        stdout=out, stderr=err, env=env_for(base_url),
    )
    assert code == 0 and json.loads(out.getvalue())["id"] == 1


def test_mcp_stdio_concurrent_out_of_order_completion_and_no_interleaving(bridge):
    server, base_url = bridge
    fast_written = threading.Event()

    class RecordingOutput(io.StringIO):
        def write(self, chunk):
            count = super().write(chunk)
            if json.loads(chunk).get("id") == "fast":
                fast_written.set()
            return count

    def hook(payload):
        if payload.get("id") == "slow":
            # Receiving the fast request does not guarantee its response has reached stdout.
            assert fast_written.wait(timeout=5.0), "run_mcp_stdio executed serially"

    server.mcp_hook = hook
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": "slow", "method": "tools/call", "params": {"name": "slow", "arguments": {}}}),
        json.dumps({"jsonrpc": "2.0", "id": "fast", "method": "tools/call", "params": {"name": "fast", "arguments": {}}}),
    ]
    # Also mix in several extra concurrent calls to check stdout line integrity.
    for i in range(6):
        lines.append(
            json.dumps({"jsonrpc": "2.0", "id": f"extra-{i}", "method": "tools/call", "params": {"name": "echo", "arguments": {"n": i}}})
        )
    responses = mcp_lines(server, base_url, lines, out=RecordingOutput())
    assert all("result" in response for response in responses)
    assert len(responses) == 8
    ids = [r["id"] for r in responses]
    assert ids.index("fast") < ids.index("slow")
    assert set(ids) == {"slow", "fast", *(f"extra-{i}" for i in range(6))}


def test_mcp_stdio_handshake_runs_synchronously_before_concurrent_requests():
    events: list[tuple[str, str, object]] = []
    events_lock = threading.Lock()

    def transport(method, url, headers, body, timeout):
        payload = json.loads(body.decode("utf-8"))
        rpc_method = payload["method"]
        req_id = payload.get("id")
        with events_lock:
            events.append(("start", rpc_method, req_id))
        if rpc_method in ("initialize", "notifications/initialized"):
            time.sleep(0.03)
        else:
            time.sleep(0.02)
        with events_lock:
            events.append(("end", rpc_method, req_id))
        if rpc_method == "notifications/initialized":
            return 202, "application/json", b""
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"method": rpc_method}}
        return 200, "application/json", json.dumps(resp).encode("utf-8")

    client = hub.HubClient("http://127.0.0.1:3122", TOKEN, transport=transport)
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 5, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 6, "method": "ping", "params": {}}),
    ]
    out, err = io.StringIO(), io.StringIO()
    code = hub.run_mcp_stdio(client, io.StringIO("\n".join(lines) + "\n"), out, err)
    assert code == 0 and err.getvalue() == ""
    # Initial handshake must complete strictly in order before any tools/call starts.
    assert events[:4] == [
        ("start", "initialize", 1),
        ("end", "initialize", 1),
        ("start", "notifications/initialized", None),
        ("end", "notifications/initialized", None),
    ]
    # All prior tools/call requests must finish before the second initialize starts.
    reinit_start = events.index(("start", "initialize", 5))
    reinit_end = events.index(("end", "initialize", 5))
    for req_id in (2, 3, 4):
        assert events.index(("end", "tools/call", req_id)) < reinit_start
    # Subsequent ping must start only after the second initialize finishes.
    assert reinit_end < events.index(("start", "ping", 6))


def test_mcp_stdio_drains_in_flight_on_eof_and_closes_pool(bridge):
    server, base_url = bridge
    server.mcp_hook = lambda payload: time.sleep(0.04)
    client = hub.HubClient(base_url, TOKEN)
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {}})
        for i in range(4)
    ]
    out, err = io.StringIO(), io.StringIO()
    code = hub.run_mcp_stdio(client, io.StringIO("\n".join(lines) + "\n"), out, err)
    assert code == 0
    assert err.getvalue() == ""
    responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert {r["id"] for r in responses} == {0, 1, 2, 3}
    # All pooled keep-alive sockets opened during the session must be closed on exit.
    assert server.connection_count >= 1
    assert server.wait_closed(server.connection_count, timeout=2.0)


def test_mcp_stdio_local_errors_do_not_block_on_busy_workers():
    workers_busy = threading.Barrier(2, timeout=2.0)
    release_workers = threading.Event()
    local_errors_written = threading.Event()

    def transport(method, url, headers, body, timeout):
        payload = json.loads(body.decode("utf-8"))
        workers_busy.wait()
        assert release_workers.wait(timeout=2.0)
        resp = {"jsonrpc": "2.0", "id": payload["id"], "result": {"ok": True}}
        return 200, "application/json", json.dumps(resp).encode("utf-8")

    class TrackingStdout:
        def __init__(self):
            self.lines = []

        def write(self, data):
            self.lines.append(data)
            if len(self.lines) >= 2:
                local_errors_written.set()
            return len(data)

        def flush(self):
            pass

    def stdin_gen():
        yield json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call"}) + "\n"
        yield json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call"}) + "\n"
        yield "not valid json\n"
        yield json.dumps({"jsonrpc": "2.0", "id": "bad"}) + "\n"
        # Local errors must be written while both workers are still blocked.
        assert local_errors_written.wait(timeout=2.0)
        release_workers.set()

    client = hub.HubClient("http://127.0.0.1:3122", TOKEN, transport=transport)
    out, err = TrackingStdout(), io.StringIO()
    code = hub.run_mcp_stdio(client, stdin_gen(), out, err, max_workers=2)
    assert code == 0 and err.getvalue() == ""
    responses = [json.loads(line) for line in out.lines]
    assert responses[0] == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": "Parse error"},
    }
    assert responses[1] == {
        "jsonrpc": "2.0",
        "id": "bad",
        "error": {"code": -32600, "message": "Invalid Request"},
    }
    assert {r["id"] for r in responses[2:]} == {1, 2}


def test_mcp_stdio_backpressure_bounds_in_flight_requests():
    lock = threading.Lock()
    in_flight = 0
    peak_in_flight = 0

    def transport(method, url, headers, body, timeout):
        nonlocal in_flight, peak_in_flight
        payload = json.loads(body.decode("utf-8"))
        with lock:
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
        try:
            time.sleep(0.02)
            resp = {"jsonrpc": "2.0", "id": payload["id"], "result": {}}
            return 200, "application/json", json.dumps(resp).encode("utf-8")
        finally:
            with lock:
                in_flight -= 1

    client = hub.HubClient("http://127.0.0.1:3122", TOKEN, transport=transport)
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {}})
        for i in range(12)
    ]
    out, err = io.StringIO(), io.StringIO()
    code = hub.run_mcp_stdio(client, io.StringIO("\n".join(lines) + "\n"), out, err, max_workers=3)
    assert code == 0 and err.getvalue() == ""
    responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert {r["id"] for r in responses} == set(range(12))
    assert 2 <= peak_in_flight <= 3


def test_mcp_stdio_broken_pipe_stops_reading_and_leaks_nothing():
    first_write_failed = threading.Event()
    write_attempts = 0

    class BrokenStdout:
        def write(self, data):
            nonlocal write_attempts
            write_attempts += 1
            first_write_failed.set()
            raise BrokenPipeError(f"broken pipe for Bearer {TOKEN}")

        def flush(self):
            pass

    def transport(method, url, headers, body, timeout):
        payload = json.loads(body.decode("utf-8"))
        if payload["id"] == 2:
            # Ensure worker 2 reaches stdout only after worker 1 triggered BrokenPipeError.
            first_write_failed.wait(timeout=2.0)
        resp = {"jsonrpc": "2.0", "id": payload["id"], "result": {}}
        return 200, "application/json", json.dumps(resp).encode("utf-8")

    lines_read = 0

    def stdin_gen():
        nonlocal lines_read
        for i in range(1, 10):
            lines_read += 1
            yield json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call"}) + "\n"
            if i == 2:
                first_write_failed.wait(timeout=2.0)

    client = hub.HubClient("http://127.0.0.1:3122", TOKEN, transport=transport)
    err = io.StringIO()
    code = hub.run_mcp_stdio(client, stdin_gen(), BrokenStdout(), err, max_workers=4)
    assert code == 1
    assert err.getvalue() == ""
    assert TOKEN not in err.getvalue()
    # Reader stopped before consuming all 9 lines; worker 2 skipped writing after BrokenPipeError.
    assert lines_read < 9
    assert write_attempts == 1


# -- Connection pooling & transport security ----------------------------------

def test_hub_client_reuses_persistent_connections(bridge):
    server, base_url = bridge
    client = hub.HubClient(base_url, TOKEN)
    try:
        for i in range(10):
            res = client.call_tool("echo", "ping", {"n": i})
            assert res == {"ok": True, "action": "ping", "args": {"n": i}}
        assert len(server.records) == 10
        # Regression check: sequential calls must reuse one keep-alive TCP socket.
        assert server.connection_count == 1
    finally:
        client.close()


def test_hub_client_pool_is_thread_safe_and_bounded(bridge):
    server, base_url = bridge
    client = hub.HubClient(base_url, TOKEN, pool_size=4)
    try:
        def invoke(i):
            return client.call_tool("echo", "ping", {"n": i})

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(invoke, range(24)))
        assert len(results) == 24
        assert all(r["ok"] for r in results)
        assert len(server.records) == 24
        assert 1 <= server.connection_count <= 4
    finally:
        client.close()


def test_hub_client_reconnects_on_stale_idle_socket(bridge):
    server, base_url = bridge
    client = hub.HubClient(base_url, TOKEN)
    try:
        assert client.call_tool("drop-after", "ping", {}) == {"ok": True}
        assert server.connection_count == 1
        assert server.wait_closed(1)
        # The server closed the idle socket after the first response; _acquire()
        # must detect the closed socket and open a fresh connection before sending.
        res = client.call_tool("echo", "ping", {"after": "stale"})
        assert res == {"ok": True, "action": "ping", "args": {"after": "stale"}}
        assert server.connection_count == 2
        assert [r["path"] for r in server.records] == ["/tools/drop-after", "/tools/echo"]
    finally:
        client.close()


def test_hub_client_retries_safe_get_on_reused_connection_drop(bridge):
    server, base_url = bridge
    client = hub.HubClient(base_url, TOKEN)
    try:
        caps = client.get_capabilities()
        assert caps["tools"][0]["name"] == "echo"
        assert server.connection_count == 1
        # Simulate the reused connection dropping after acquire, before GET response arrives.
        server.drop_next_get = True
        caps_after = client.get_capabilities()
        assert caps_after["tools"][0]["name"] == "echo"
        assert server.connection_count == 2
        assert [r["path"] for r in server.records] == [
            "/capabilities",
            "/capabilities",
            "/capabilities",
        ]
    finally:
        client.close()


def test_hub_client_does_not_replay_post_on_reused_connection_drop(bridge):
    server, base_url = bridge
    client = hub.HubClient(base_url, TOKEN)
    try:
        # Warm up a persistent keep-alive connection in the pool.
        assert client.call_tool("echo", "warmup", {}) == {
            "ok": True,
            "action": "warmup",
            "args": {},
        }
        assert server.connection_count == 1
        # Server accepts the POST on the reused connection and closes before responding.
        with pytest.raises(
            hub.HubError,
            match="Upstream disconnected during POST before responding; request outcome is unknown",
        ) as exc_info:
            client.call_tool("drop-before", "mutate", {"id": 42})
        assert exc_info.value.status is None
        # Must NOT retry the POST on a new connection: server sees only one POST.
        assert server.connection_count == 1
        assert [r["path"] for r in server.records] == ["/tools/echo", "/tools/drop-before"]
        # Subsequent requests recover cleanly on a new connection.
        assert client.call_tool("echo", "after", {})["ok"] is True
        assert server.connection_count == 2
    finally:
        client.close()


def test_hub_client_does_not_replay_mcp_post_on_reused_connection_drop(bridge):
    server, base_url = bridge
    client = hub.HubClient(base_url, TOKEN)
    try:
        warmup = hub.process_mcp_line(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}), client
        )
        assert warmup == [{"jsonrpc": "2.0", "id": 1, "result": {}}]
        assert server.connection_count == 1

        server.mcp_mode = "drop-before"
        responses = hub.process_mcp_line(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "write_note", "arguments": {"id": 1}},
                }
            ),
            client,
        )
        assert len(responses) == 1
        assert responses[0]["id"] == 2
        assert responses[0]["error"]["code"] == -32603
        assert "Upstream disconnected during POST before responding" in responses[0]["error"]["message"]
        # Server must see only the single tools/call POST (plus initial ping).
        assert server.connection_count == 1
        assert [r["json"]["method"] for r in server.records] == ["ping", "tools/call"]
    finally:
        client.close()


def test_hub_client_does_not_retry_fresh_connection_drop(bridge):
    server, base_url = bridge
    client = hub.HubClient(base_url, TOKEN)
    try:
        with pytest.raises(
            hub.HubError,
            match="Upstream disconnected during POST before responding; request outcome is unknown",
        ):
            client.call_tool("drop-before", "mutate", {"id": 1})
        # Fresh connection failure must not be retried blindly.
        assert server.connection_count == 1
        assert len(server.records) == 1
    finally:
        client.close()


def test_hub_client_ignores_proxy_env_vars(bridge, monkeypatch):
    server, base_url = bridge
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    client = hub.HubClient(base_url, TOKEN)
    try:
        res = client.call_tool("echo", "direct", {})
        assert res["ok"] is True
        assert server.connection_count == 1
    finally:
        client.close()


def test_hub_client_enforces_max_response_bytes_and_discards_socket(bridge, monkeypatch):
    server, base_url = bridge
    monkeypatch.setattr(hub, "MAX_RESPONSE_BYTES", 128)
    client = hub.HubClient(base_url, TOKEN)
    try:
        with pytest.raises(hub.HubError, match="Upstream response too large") as exc_info:
            client.call_tool("big", "fetch", {})
        assert exc_info.value.status == 200
        # The oversized socket must have been closed, not returned to the pool,
        # so the next normal request succeeds cleanly on a fresh connection.
        res = client.call_tool("echo", "ok", {})
        assert res["ok"] is True
        assert server.connection_count == 2
    finally:
        client.close()


def test_hub_client_does_not_replay_cookies_and_rejects_redirects(bridge):
    server, base_url = bridge
    client = hub.HubClient(base_url, TOKEN)
    try:
        assert client.call_tool("cookie", "set", {}) == {"ok": True}
        assert client.call_tool("echo", "check", {})["ok"] is True
        assert server.records[-1]["cookie"] is None
        with pytest.raises(hub.HubError, match="302") as exc_info:
            client.call_tool("redir", "go", {})
        assert exc_info.value.status == 302
        assert [r["path"] for r in server.records] == [
            "/tools/cookie",
            "/tools/echo",
            "/tools/redir",
        ]
    finally:
        client.close()

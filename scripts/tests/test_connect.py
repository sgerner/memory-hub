import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "hub-connect.py"
spec = importlib.util.spec_from_file_location("hub_connect", SCRIPT)
connect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(connect)


def test_portable_stdio_entries_cover_supported_clients(tmp_path):
    for client in connect.CLIENTS:
        cfg = connect.server_config(
            client, python="/usr/bin/python3", script=tmp_path / "hub-agent.py"
        )
        assert "mcp" in cfg.get("args", cfg.get("command", []))
        assert "token" not in json.dumps(cfg).casefold()
        assert "env" not in cfg
    assert connect.server_config("vscode", python="python3")["type"] == "stdio"
    assert connect.server_config("opencode", python="python3")["type"] == "local"


def test_json_setup_is_idempotent_and_preserves_other_secrets(tmp_path):
    path = tmp_path / "mcp.json"
    original = {
        "existing": {"credential": "keep-this-secret"},
        "mcpServers": {"other": {"env": {"API_KEY": "keep-this-secret"}}},
    }
    path.write_text(json.dumps(original), encoding="utf-8")
    assert (
        connect.install(
            "cursor", path, python="python3", script=tmp_path / "hub-agent.py"
        )
        == "created"
    )
    updated = json.loads(path.read_text(encoding="utf-8"))
    assert updated["existing"] == original["existing"]
    assert updated["mcpServers"]["other"] == original["mcpServers"]["other"]
    assert updated["mcpServers"]["memory-hub"]["args"][-1] == "mcp"
    assert (
        connect.install(
            "cursor", path, python="python3", script=tmp_path / "hub-agent.py"
        )
        == "unchanged"
    )


def test_json_conflict_requires_explicit_replace(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"mcpServers": {"memory-hub": {"env": {"TOKEN": "keep"}}}})
    )
    original = path.read_text()
    with pytest.raises(ValueError, match="--replace"):
        connect.install("claude", path, python="python3")
    assert path.read_text() == original
    connect.install("claude", path, replace=True, python="python3")
    assert "keep" not in path.read_text()


def test_codex_toml_merge_preserves_other_sections_and_protects_existing_entry(
    tmp_path,
):
    path = tmp_path / "config.toml"
    original = '# operator note\n[model]\nname = "keep-this-secret"\n[mcp_servers.memory-hub]\ncommand = "old-client"\n[mcp_servers.other]\ncommand = "other"\n'
    path.write_text(original)
    with pytest.raises(ValueError, match="--replace"):
        connect.install("codex", path, python="python3")
    assert path.read_text() == original
    assert (
        connect.install(
            "codex",
            path,
            replace=True,
            python="python3",
            script=tmp_path / "hub-agent.py",
        )
        == "updated"
    )
    text = path.read_text()
    assert 'name = "keep-this-secret"' in text
    assert "[mcp_servers.other]" in text
    assert '"old-client"' not in text
    assert "[mcp_servers.memory-hub]" in text


class MCPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(size))
        self.server.methods.append(payload.get("method"))
        self.server.auth_headers.append(self.headers.get("Authorization"))
        method = payload["method"]
        request_id = payload.get("id")
        if method == "notifications/initialized":
            body = b""
            status = 202
        else:
            if method == "initialize":
                token = (
                    self.headers.get("Authorization") or "Bearer pilot"
                ).removeprefix("Bearer ")
                result = {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": token, "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": [{"name": "knowledge"}, {"name": "work"}]}
            elif method == "ping":
                result = {}
            else:
                result = {}
            body = json.dumps(
                {"jsonrpc": "2.0", "id": request_id, "result": result}
            ).encode()
            status = 200
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)


@pytest.fixture
def mcp_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
    server.methods, server.auth_headers = [], []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def test_doctor_runs_real_handshake_through_hub_agent(mcp_server):
    token = "doctor-test-secret"
    base = f"http://127.0.0.1:{mcp_server.server_address[1]}"
    result = connect.doctor({"HUB_AGENT_URL": base, "HUB_AGENT_TOKEN": token})
    assert result["ok"] is True
    assert result["protocolVersion"] == "2025-03-26"
    assert result["tools"] == ["knowledge", "work"]
    assert mcp_server.methods[:2] == [
        "initialize",
        "notifications/initialized",
    ]
    assert set(mcp_server.methods[2:]) == {"tools/list", "ping"}
    assert len(mcp_server.methods) == 4
    assert all(value == f"Bearer {token}" for value in mcp_server.auth_headers)
    assert token not in json.dumps(result)


def test_config_paths_are_overrideable(tmp_path):
    assert (
        connect.config_path("codex", home=tmp_path) == tmp_path / ".codex/config.toml"
    )
    assert (
        connect.config_path("vscode", home=tmp_path, platform="linux", env={})
        == tmp_path / ".config/Code/User/mcp.json"
    )

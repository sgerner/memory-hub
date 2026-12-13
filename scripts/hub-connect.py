#!/usr/bin/env python3
"""Install a Memory Hub stdio MCP entry and check its real handshake."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HUB_AGENT = ROOT / "hub-agent.py"
SERVER_NAME = "memory-hub"
CLIENTS = ("claude", "codex", "cursor", "vscode", "opencode", "gemini", "windsurf")


def config_path(client: str, home: Path | None = None, env=None, platform=None) -> Path:
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    platform = sys.platform if platform is None else platform
    if client == "claude":
        if platform == "win32":
            return (
                Path(env.get("APPDATA", str(home / "AppData/Roaming")))
                / "Claude/claude_desktop_config.json"
            )
        if platform == "darwin":
            return (
                home / "Library/Application Support/Claude/claude_desktop_config.json"
            )
        return (
            Path(env.get("XDG_CONFIG_HOME", str(home / ".config")))
            / "Claude/claude_desktop_config.json"
        )
    if client == "codex":
        return home / ".codex/config.toml"
    if client == "cursor":
        return home / ".cursor/mcp.json"
    if client == "vscode":
        if platform == "win32":
            base = Path(env.get("APPDATA", str(home / "AppData/Roaming"))) / "Code/User"
        elif platform == "darwin":
            base = home / "Library/Application Support/Code/User"
        else:
            base = Path(env.get("XDG_CONFIG_HOME", str(home / ".config"))) / "Code/User"
        return base / "mcp.json"
    if client == "opencode":
        return (
            Path(env.get("XDG_CONFIG_HOME", str(home / ".config")))
            / "opencode/opencode.json"
        )
    if client == "gemini":
        return home / ".gemini/settings.json"
    if client == "windsurf":
        return home / ".codeium/windsurf/mcp_config.json"
    raise ValueError(f"Unsupported client: {client}")


def server_config(
    client: str, python: str | None = None, script: Path = HUB_AGENT
) -> dict:
    command = python or sys.executable
    args = [str(script.resolve()), "mcp"]
    if client == "opencode":
        return {"type": "local", "command": [command, *args], "enabled": True}
    config = {"command": command, "args": args}
    if client == "vscode":
        config["type"] = "stdio"
    return config


def codex_block(python: str | None = None, script: Path = HUB_AGENT) -> str:
    cfg = server_config("codex", python, script)
    return (
        f"[mcp_servers.{SERVER_NAME}]\n"
        f"command = {json.dumps(cfg['command'])}\n"
        f"args = {json.dumps(cfg['args'])}\n"
    )


def _json_write(path: Path, client: str, config: dict, replace: bool) -> str:
    if path.exists():
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Cannot read {path}: expected valid JSON") from exc
        mode = stat.S_IMODE(path.stat().st_mode)
    else:
        document, mode = {}, 0o600
    if not isinstance(document, dict):
        raise TypeError(f"Cannot update {path}: top-level JSON value must be an object")
    root_key = (
        "mcp"
        if client == "opencode"
        else ("servers" if client == "vscode" else "mcpServers")
    )
    servers = document.get(root_key)
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise TypeError(f"Cannot update {path}: {root_key} must be an object")
    old = servers.get(SERVER_NAME)
    if old is not None:
        if old == config:
            return "unchanged"
        if not replace:
            raise ValueError(
                f"{path} already has a different {SERVER_NAME} entry; use --replace to change only that entry"
            )
    servers[SERVER_NAME] = config
    document[root_key] = servers
    _atomic_write(path, json.dumps(document, indent=2, ensure_ascii=False) + "\n", mode)
    return "updated" if old is not None else "created"


def _section_name(line: str) -> str | None:
    match = re.match(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$", line)
    return match.group(1).strip() if match else None


def _is_hub_section(name: str | None) -> bool:
    if name is None:
        return False
    normalized = re.sub(r'"([^"]+)"', r"\1", name).replace(" ", "")
    return normalized == f"mcp_servers.{SERVER_NAME}" or normalized.startswith(
        f"mcp_servers.{SERVER_NAME}."
    )


def _codex_write(path: Path, python: str | None, script: Path, replace: bool) -> str:
    block = codex_block(python, script)
    if path.exists():
        try:
            original = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Cannot read {path} as UTF-8") from exc
        mode = stat.S_IMODE(path.stat().st_mode)
    else:
        original, mode = "", 0o600

    lines = original.splitlines(keepends=True)
    spans, start = [], None
    for i, line in enumerate(lines):
        name = _section_name(line)
        if _is_hub_section(name):
            if start is not None:
                spans.append((start, i))
            start = i
        elif name is not None and start is not None:
            spans.append((start, i))
            start = None
    if start is not None:
        spans.append((start, len(lines)))

    if spans:
        current = "".join("".join(lines[a:b]) for a, b in spans)
        if current.strip() == block.strip():
            return "unchanged"
        if not replace:
            raise ValueError(
                f"{path} already has a different {SERVER_NAME} section; use --replace to change only that section"
            )
        remove = {i for a, b in spans for i in range(a, b)}
        original = "".join(line for i, line in enumerate(lines) if i not in remove)
    addition = ("\n" if original and not original.endswith("\n\n") else "") + block
    _atomic_write(path, original + addition, mode)
    return "updated" if spans else "created"


def _atomic_write(path: Path, text: str, mode: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def install(
    client: str,
    path: Path | None = None,
    *,
    replace=False,
    python=None,
    script=HUB_AGENT,
) -> str:
    path = config_path(client) if path is None else Path(path)
    if client == "codex":
        return _codex_write(path, python, script, replace)
    return _json_write(path, client, server_config(client, python, script), replace)


def _rpc(method: str, req_id: int | None = None, params=None) -> dict:
    message = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        message["id"] = req_id
    if params is not None:
        message["params"] = params
    return message


def doctor(env=None, timeout=45) -> dict:
    """Run initialize, initialized, tools/list and ping through hub-agent.py."""
    env = os.environ.copy() if env is None else dict(env)
    token = (env.get("HUB_AGENT_TOKEN") or "").strip()

    def safe(value):
        if not isinstance(value, str):
            return value
        value = re.sub(r"(?i)bearer\s+\S+", "Bearer ***", value)
        return value.replace(token, "***") if token else value

    initialize = _rpc(
        "initialize",
        1,
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "memory-hub-connect", "version": "1.0"},
        },
    )
    payloads = [
        initialize,
        _rpc("notifications/initialized"),
        _rpc("tools/list", 2, {}),
        _rpc("ping", 3, {}),
    ]
    wire = "".join(json.dumps(item, separators=(",", ":")) + "\n" for item in payloads)
    try:
        completed = subprocess.run(
            [sys.executable, str(HUB_AGENT), "mcp"],
            input=wire,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("MCP handshake timed out") from exc
    responses = []
    for line in completed.stdout.splitlines():
        try:
            responses.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError("hub-agent.py returned invalid MCP JSON") from exc
    by_id = {
        item.get("id"): item
        for item in responses
        if isinstance(item, dict) and "id" in item
    }
    for req_id, label in ((1, "initialize"), (2, "tools/list"), (3, "ping")):
        response = by_id.get(req_id)
        if not response:
            raise ValueError(
                f"MCP {label} did not return a response (hub-agent.py exit {completed.returncode})"
            )
        if "error" in response:
            message = (
                response["error"].get("message", "request failed")
                if isinstance(response["error"], dict)
                else "request failed"
            )
            raise ValueError(f"MCP {label} failed: {safe(str(message))[:240]}")
    init_result = by_id[1].get("result")
    list_result = by_id[2].get("result")
    if not isinstance(init_result, dict) or not isinstance(
        init_result.get("protocolVersion"), str
    ):
        raise TypeError("MCP initialize response is missing protocolVersion")
    if not isinstance(list_result, dict) or not isinstance(
        list_result.get("tools"), list
    ):
        raise TypeError("MCP tools/list response is missing tools")
    tools = [
        safe(tool.get("name"))
        for tool in list_result["tools"]
        if isinstance(tool, dict) and isinstance(tool.get("name"), str)
    ]
    info = init_result.get("serverInfo")
    if isinstance(info, dict):
        info = {
            key: safe(info[key])
            for key in ("name", "version")
            if isinstance(info.get(key), str)
        }
    else:
        info = None
    return {
        "ok": True,
        "protocolVersion": safe(init_result["protocolVersion"]),
        "serverInfo": info,
        "toolCount": len(tools),
        "tools": tools,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser(
        "setup", help="merge a stdio MCP entry into an agent config"
    )
    setup.add_argument("--client", choices=CLIENTS, required=True)
    setup.add_argument(
        "--replace",
        action="store_true",
        help="replace only the existing memory-hub entry",
    )
    setup.add_argument("--config", type=Path, help="override the client config path")
    setup.add_argument("--python", help="Python executable used to launch hub-agent.py")
    doctor_parser = commands.add_parser(
        "doctor", help="perform a live MCP initialize/list/ping handshake"
    )
    doctor_parser.add_argument("--timeout", type=int, default=45)
    args = parser.parse_args(argv)
    try:
        if args.command == "setup":
            result = install(
                args.client, args.config, replace=args.replace, python=args.python
            )
            print(
                json.dumps(
                    {
                        "client": args.client,
                        "status": result,
                        "config": str(args.config or config_path(args.client)),
                    }
                )
            )
            return 0
        print(json.dumps(doctor(timeout=args.timeout), ensure_ascii=False))
        return 0
    except (TypeError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

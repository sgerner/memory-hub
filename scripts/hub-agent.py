#!/usr/bin/env python3
"""Personal bridge client: CLI + stdio MCP adapter (stdlib only).

Usage:
  hub-agent.py capabilities
      GET  {HUB_AGENT_URL}/capabilities
      -> prints {"tools": [...]} as JSON

  hub-agent.py TOOL ACTION          (optional JSON object on stdin = args)
      POST {HUB_AGENT_URL}/tools/{TOOL}   body: {"action": ACTION, "args": {...}}
      e.g.  echo '{"query": "project decisions"}' | hub-agent.py knowledge search
      Empty stdin means args = {}.

  hub-agent.py mcp
      Stdio MCP proxy: newline-delimited JSON-RPC on stdin/stdout is
      forwarded concurrently (after synchronous handshake) to the stateless
      streamable-HTTP endpoint  POST {HUB_AGENT_URL}/mcp  (JSON responses;
      SSE responses are also understood).  No session id / cookies are kept.

Environment:
  HUB_AGENT_URL    Base URL. Default: http://127.0.0.1:3122
                   HTTPS anywhere, or HTTP only to a loopback host.
                   URLs with embedded credentials, a query, or a fragment
                   are rejected.
  HUB_AGENT_TOKEN  Optional bearer token. Sent only as an
                   "Authorization: Bearer ..." header to the configured
                   origin; never in a URL, never printed, never forwarded
                   on a redirect (redirects are not followed at all).

Exit codes (CLI): 0 ok, 1 upstream/network error, 2 usage/config/input error.
The MCP proxy never writes anything except JSON-RPC to stdout; diagnostics
go to stderr and per-message failures become JSON-RPC errors, not crashes.
"""

from __future__ import annotations

import concurrent.futures
import http.client
import ipaddress
import json
import os
import queue
import re
import select
import ssl
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any, Callable

DEFAULT_URL = "http://127.0.0.1:3122"
DEFAULT_TIMEOUT = 80.0
DEFAULT_POOL_SIZE = 8
MAX_RESPONSE_BYTES = 10 * 1024 * 1024

MCP_COMMANDS = frozenset(
    {"mcp", "--mcp", "stdio", "stdio-mcp", "mcp-stdio", "serve-mcp", "--stdio"}
)

HELP_TEXT = """\
Usage:
  hub-agent.py capabilities
      GET /capabilities and print the {"tools": [...]} document.

  hub-agent.py TOOL ACTION
      POST /tools/{TOOL} with {"action": ACTION, "args": <JSON object from stdin>}.
      Stdin may be empty (args = {}), e.g.:
        echo '{"query": "project decisions"}' | hub-agent.py knowledge search

  hub-agent.py mcp
      Stdio MCP proxy to streamable HTTP POST /mcp (stateless JSON).

Environment:
  HUB_AGENT_URL    Default http://127.0.0.1:3122 (HTTPS, or loopback HTTP only)
  HUB_AGENT_TOKEN  Optional bearer token (header only, never printed)
"""

_BEARER_RE = re.compile(r"(?i)bearer\s+\S+")


class HubError(Exception):
    """An upstream, network, or payload error safe to show to the user."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def scrub(text: str, token: str | None = None) -> str:
    """Remove credentials from text destined for stdout/stderr/logs."""
    text = _BEARER_RE.sub("Bearer ***", text)
    if token:
        text = text.replace(token, "***")
    return text


def _is_loopback_host(host: str) -> bool:
    host = host.strip().lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_base_url(raw: str | None) -> str:
    """Normalise and validate HUB_AGENT_URL.

    HTTPS is allowed for any host; HTTP only for loopback hosts.
    Userinfo, query strings, and fragments are rejected so a credential
    can never be smuggled in (or echoed back via) the base URL.
    Returns the base URL with no trailing slash and no path suffix added.
    """
    if raw is None or not str(raw).strip():
        raw = DEFAULT_URL
    raw = str(raw).strip()
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise HubError("HUB_AGENT_URL contains whitespace or control characters")
    try:
        parsed = urllib.parse.urlparse(raw)
        port = parsed.port  # raises ValueError for a malformed port
    except ValueError:
        raise HubError("HUB_AGENT_URL is not a valid URL") from None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise HubError("HUB_AGENT_URL must use http or https")
    host = parsed.hostname
    if not host:
        raise HubError("HUB_AGENT_URL must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise HubError("HUB_AGENT_URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise HubError("HUB_AGENT_URL must not contain a query or fragment")
    if scheme == "http" and not _is_loopback_host(host):
        raise HubError(
            "HUB_AGENT_URL must use HTTPS, or HTTP only for a loopback host"
        )
    host_display = f"[{host}]" if ":" in host else host
    netloc = f"{host_display}:{port}" if port is not None else host_display
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def get_token(env: Mapping[str, str]) -> str | None:
    token = (env.get("HUB_AGENT_TOKEN") or "").strip()
    if not token:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise HubError("HUB_AGENT_TOKEN contains whitespace or control characters")
    return token


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: no second request, no credential forwarding."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


# transport(method, url, headers, body, timeout) -> (status, content_type, body)
Transport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, str, bytes]]


def _urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
) -> tuple[int, str, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    # ProxyHandler({}) disables environment proxies, which could otherwise
    # receive the Authorization header or reroute the request.
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirectHandler()
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
            content_type = response.headers.get("Content-Type", "") if response.headers else ""
            return response.status, content_type, data
    except urllib.error.HTTPError as exc:
        try:
            data = exc.read(MAX_RESPONSE_BYTES + 1)
        except Exception:
            data = b""
        content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        return exc.code, content_type, data
    except Exception:
        # URLError / timeout / malformed HTTP response. The underlying
        # message may embed the URL, so expose only a generic failure.
        raise HubError("Upstream unavailable") from None


_DEFAULT_URLLIB_TRANSPORT = _urllib_transport

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def _is_connection_stale(conn: http.client.HTTPConnection) -> bool:
    """Return True if an idle pooled socket is closed, errored, or has unread data."""
    sock = conn.sock
    if sock is None:
        return True
    try:
        if hasattr(sock, "pending") and sock.pending() > 0:
            return True
        fd = sock.fileno()
        if fd < 0:
            return True
        if hasattr(select, "poll"):
            poller = select.poll()
            poller.register(fd, select.POLLIN | select.POLLERR | select.POLLHUP)
            return bool(poller.poll(0))
        readable, _, errored = select.select([sock], [], [sock], 0.0)
        return bool(readable or errored)
    except Exception:
        return True


class _HTTPConnectionPool:
    """Thread-safe pool of stdlib http.client keep-alive connections for one origin.

    Security invariants:
    - Connects directly to (host, port), ignoring HTTP(S)_PROXY env vars.
    - Never follows HTTP redirects (3xx responses are returned directly).
    - Uses default verified TLS context (ssl.create_default_context()) for HTTPS.
    - Never stores or replays Set-Cookie headers.
    - Enforces MAX_RESPONSE_BYTES and discards any oversized or unclosed socket.
    - Proactively discards closed/stale idle sockets before sending any request.
    - Only retries once on a stale pooled socket for safe HTTP methods
      (GET/HEAD/OPTIONS/TRACE); never replays non-safe methods (e.g. POST)
      on disconnect, and never retries timeouts or fresh connections.
    """

    def __init__(self, max_size: int = DEFAULT_POOL_SIZE) -> None:
        self._max_size = max(1, int(max_size))
        self._pool: queue.LifoQueue[tuple[tuple[str, str, int], http.client.HTTPConnection]] = (
            queue.LifoQueue(maxsize=self._max_size)
        )
        self._ssl_context: ssl.SSLContext | None = None

    def _get_ssl_context(self) -> ssl.SSLContext:
        if self._ssl_context is None:
            self._ssl_context = ssl.create_default_context()
        return self._ssl_context

    def _new_connection(
        self, scheme: str, host: str, port: int, timeout: float
    ) -> http.client.HTTPConnection:
        if scheme == "https":
            return http.client.HTTPSConnection(
                host, port, timeout=timeout, context=self._get_ssl_context()
            )
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _acquire(
        self, origin: tuple[str, str, int], timeout: float
    ) -> tuple[http.client.HTTPConnection, bool]:
        scheme, host, port = origin
        while True:
            try:
                pooled_origin, conn = self._pool.get_nowait()
            except queue.Empty:
                return self._new_connection(scheme, host, port, timeout), False
            if pooled_origin != origin or _is_connection_stale(conn):
                try:
                    conn.close()
                except Exception:
                    pass
                continue
            conn.timeout = timeout
            try:
                conn.sock.settimeout(timeout)
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                continue
            return conn, True

    def _release(
        self, origin: tuple[str, str, int], conn: http.client.HTTPConnection
    ) -> None:
        try:
            self._pool.put_nowait((origin, conn))
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        while True:
            try:
                _origin, conn = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, str, bytes]:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if scheme not in ("http", "https") or not host:
            raise HubError("Upstream unavailable")
        port = parsed.port or (443 if scheme == "https" else 80)
        origin = (scheme, host, port)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        method_upper = method.upper()
        is_safe = method_upper in _SAFE_METHODS
        conn, reused = self._acquire(origin, timeout)
        while True:
            try:
                conn.request(method_upper, target, body=body, headers=headers)
                response = conn.getresponse()
            except _STALE_CONN_ERRORS:
                try:
                    conn.close()
                except Exception:
                    pass
                if reused and is_safe:
                    conn = self._new_connection(scheme, host, port, timeout)
                    reused = False
                    continue
                if not is_safe:
                    raise HubError(
                        f"Upstream disconnected during {method_upper} before responding; "
                        "request outcome is unknown"
                    ) from None
                raise HubError("Upstream unavailable") from None
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise HubError("Upstream unavailable") from None

            try:
                data = response.read(MAX_RESPONSE_BYTES + 1)
                status = response.status
                content_type = response.getheader("Content-Type", "") or ""
                reusable = (
                    len(data) <= MAX_RESPONSE_BYTES
                    and not response.will_close
                    and response.isclosed()
                    and conn.sock is not None
                )
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise HubError("Upstream unavailable") from None

            if reusable:
                self._release(origin, conn)
            else:
                try:
                    conn.close()
                except Exception:
                    pass
            return status, content_type, data


def _upstream_detail(body: bytes, token: str | None) -> str:
    """Extract a short, scrubbed detail string from an error body."""
    if not body:
        return ""
    text = ""
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        for key in ("detail", "message", "error"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                text = value
                break
            if value is not None and not isinstance(value, str):
                text = json.dumps(value, ensure_ascii=False)
                break
    if not text:
        text = body.decode("utf-8", errors="replace")
    text = " ".join(scrub(text, token).split())
    return text[:500]


class HubClient:
    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        transport: Transport | None = None,
        pool_size: int = DEFAULT_POOL_SIZE,
    ) -> None:
        self.base_url = validate_base_url(base_url)
        self.token = token
        self.timeout = timeout
        self._pool: _HTTPConnectionPool | None = None
        if transport is not None:
            self._transport: Transport = transport
        elif _urllib_transport is not _DEFAULT_URLLIB_TRANSPORT:
            self._transport = _urllib_transport
        else:
            self._pool = _HTTPConnectionPool(max_size=pool_size)
            self._transport = self._pool.request

    def close(self) -> None:
        """Close all idle keep-alive connections held by this client."""
        if self._pool is not None:
            self._pool.close()

    # -- low level -----------------------------------------------------
    def request_raw(
        self,
        method: str,
        path: str,
        payload: Any = None,
        *,
        accept: str = "application/json",
    ) -> tuple[int, str, bytes]:
        """Send one request; return (status, content_type, body) for any HTTP status.

        Redirects are returned as their 3xx status (never followed).
        Raises HubError only for network failures / oversized responses.
        """
        headers = {"Accept": accept}
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        status, content_type, data = self._transport(
            method, self.base_url + path, headers, body, self.timeout
        )
        if len(data) > MAX_RESPONSE_BYTES:
            raise HubError("Upstream response too large", status=status)
        return status, content_type, data

    def request_json(self, method: str, path: str, payload: Any = None) -> Any:
        """Send one request and parse a JSON body, mapping HTTP errors."""
        status, _content_type, body = self.request_raw(method, path, payload)
        self._raise_for_status(status, body)
        if not body.strip():
            return None
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise HubError("Upstream returned invalid JSON", status=status) from None

    def _raise_for_status(self, status: int, body: bytes) -> None:
        if 300 <= status < 400:
            raise HubError(
                f"Upstream redirect (HTTP {status}) was not followed", status=status
            )
        if status >= 400:
            detail = _upstream_detail(body, self.token)
            message = f"Upstream HTTP {status}"
            if detail:
                message += f": {detail}"
            raise HubError(message, status=status)

    # -- bridge API ------------------------------------------------------
    def get_capabilities(self) -> dict[str, Any]:
        result = self.request_json("GET", "/capabilities")
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise HubError(
                "Invalid capabilities response: expected an object with a 'tools' list"
            )
        return result

    def call_tool(self, tool: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        path = "/tools/" + urllib.parse.quote(tool, safe="")
        result = self.request_json("POST", path, {"action": action, "args": args})
        if not isinstance(result, dict):
            raise HubError("Invalid tool response: expected a JSON object")
        return result

    def mcp_request(self, payload: dict[str, Any]) -> tuple[int, str, bytes]:
        """One stateless streamable-HTTP JSON-RPC round trip to /mcp."""
        return self.request_raw(
            "POST",
            "/mcp",
            payload,
            accept="application/json, text/event-stream",
        )


def parse_stdin_args(text: str) -> dict[str, Any]:
    """Parse the optional stdin JSON for a tool call. Empty means {}.

    The raw input is never echoed in error messages: it may hold secrets.
    """
    if not text.strip():
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise HubError(
            f"Invalid JSON on stdin (line {exc.lineno}, column {exc.colno})"
        ) from None
    if not isinstance(parsed, dict):
        raise HubError("Stdin JSON must be an object of tool arguments")
    return parsed


def read_stdin_text(stream: Any) -> str:
    """Read all of stdin, treating an interactive terminal as empty input."""
    try:
        if stream.isatty():
            return ""
    except Exception:
        pass
    return stream.read() or ""


# ---------------------------------------------------------------------------
# MCP stdio proxy
# ---------------------------------------------------------------------------

def _rpc_id(payload: dict[str, Any]) -> Any:
    """The JSON-RPC id to use in a locally generated error (or None)."""
    value = payload.get("id")
    if isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool)):
        return value
    return None


def _rpc_error(req_id: Any, code: int, message: str, token: str | None = None) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": scrub(message, token)},
    }


def parse_sse_messages(body: bytes) -> list[Any]:
    """Collect JSON messages from a text/event-stream body.

    Raises HubError if a data payload is not valid JSON.
    """
    text = body.decode("utf-8", errors="replace")
    events: list[str] = []
    data_lines: list[str] = []
    for line in text.splitlines():
        if line == "":
            if data_lines:
                events.append("\n".join(data_lines))
                data_lines = []
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    if data_lines:
        events.append("\n".join(data_lines))
    messages: list[Any] = []
    for event in events:
        if not event.strip() or event.strip() == "[DONE]":
            continue
        try:
            messages.append(json.loads(event))
        except ValueError:
            raise HubError("Upstream returned invalid data in event stream") from None
    return messages


_HANDSHAKE_METHODS = frozenset({"initialize", "notifications/initialized"})


def _parse_mcp_line(
    line: str, token: str | None
) -> tuple[dict[str, Any] | None, list[Any] | None]:
    """Validate one stdio JSON-RPC line locally without touching the network."""
    try:
        payload = json.loads(line)
    except ValueError:
        return None, [_rpc_error(None, -32700, "Parse error", token)]
    if not isinstance(payload, dict):
        return None, [_rpc_error(None, -32600, "Invalid Request", token)]
    req_id = _rpc_id(payload)
    method = payload.get("method")
    if not isinstance(method, str) or not method:
        return None, [_rpc_error(req_id, -32600, "Invalid Request", token)]
    return payload, None


def _process_mcp_payload(payload: dict[str, Any], client: HubClient) -> list[Any]:
    """Forward a validated JSON-RPC payload to /mcp and return response messages."""
    token = client.token
    req_id = _rpc_id(payload)
    is_notification = "id" not in payload

    try:
        status, content_type, body = client.mcp_request(payload)
    except HubError as exc:
        return [_rpc_error(req_id, -32603, str(exc), token)]
    except Exception:
        return [_rpc_error(req_id, -32603, "Upstream unavailable", token)]

    if 300 <= status < 400:
        return [
            _rpc_error(
                req_id, -32603, f"Upstream redirect (HTTP {status}) was not followed", token
            )
        ]
    if status >= 400:
        detail = _upstream_detail(body, token)
        message = f"Upstream HTTP {status}"
        if detail:
            message += f": {detail}"
        return [_rpc_error(req_id, -32603, message, token)]

    if not body.strip():
        if is_notification:
            return []
        return [_rpc_error(req_id, -32603, "Upstream returned an empty response", token)]

    content_type = content_type.lower()
    head = body.lstrip()
    if "text/event-stream" in content_type or head.startswith((b"data:", b"event:", b"id:")):
        try:
            messages = parse_sse_messages(body)
        except HubError as exc:
            return [_rpc_error(req_id, -32603, str(exc), token)]
        if not messages:
            if is_notification:
                return []
            return [_rpc_error(req_id, -32603, "Upstream returned an empty response", token)]
        return messages

    try:
        return [json.loads(body.decode("utf-8"))]
    except (UnicodeDecodeError, ValueError):
        return [_rpc_error(req_id, -32603, "Upstream returned invalid JSON", token)]


def process_mcp_line(line: str, client: HubClient) -> list[Any]:
    """Handle one stdio line; return the JSON-RPC messages to write back."""
    payload, error_messages = _parse_mcp_line(line, client.token)
    if error_messages is not None:
        return error_messages
    assert payload is not None
    return _process_mcp_payload(payload, client)


def run_mcp_stdio(
    client: HubClient,
    stdin: Any,
    stdout: Any,
    stderr: Any = None,
    *,
    max_workers: int = DEFAULT_POOL_SIZE,
) -> int:
    workers = max(1, int(max_workers))
    stdout_lock = threading.Lock()
    in_flight_lock = threading.Lock()
    error_lock = threading.Lock()
    broken_pipe = threading.Event()
    stop_event = threading.Event()
    semaphore = threading.Semaphore(workers)
    in_flight: set[concurrent.futures.Future[None]] = set()
    fatal_error: str | None = None

    def record_fatal_error(exc: Exception) -> None:
        nonlocal fatal_error
        with error_lock:
            if fatal_error is None:
                fatal_error = scrub(str(exc), client.token)
        stop_event.set()

    def write_messages(messages: list[Any]) -> None:
        if not messages or stop_event.is_set():
            return
        serialized = [
            json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
            for message in messages
        ]
        with stdout_lock:
            if stop_event.is_set():
                return
            try:
                for chunk in serialized:
                    stdout.write(chunk)
                    stdout.flush()
            except BrokenPipeError:
                broken_pipe.set()
                stop_event.set()
            except Exception as exc:
                record_fatal_error(exc)

    def drain_in_flight() -> None:
        with in_flight_lock:
            pending = list(in_flight)
        if pending:
            concurrent.futures.wait(pending)

    def on_done(fut: concurrent.futures.Future[None]) -> None:
        with in_flight_lock:
            in_flight.discard(fut)
        semaphore.release()

    def worker(payload: dict[str, Any]) -> None:
        if stop_event.is_set():
            return
        try:
            messages = _process_mcp_payload(payload, client)
            write_messages(messages)
        except BrokenPipeError:
            broken_pipe.set()
            stop_event.set()
        except Exception as exc:
            record_fatal_error(exc)

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        try:
            for raw_line in stdin:
                if stop_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                payload, error_messages = _parse_mcp_line(line, client.token)
                if error_messages is not None:
                    write_messages(error_messages)
                    if stop_event.is_set():
                        break
                    continue
                assert payload is not None
                if payload["method"] in _HANDSHAKE_METHODS:
                    drain_in_flight()
                    if stop_event.is_set():
                        break
                    write_messages(_process_mcp_payload(payload, client))
                    if stop_event.is_set():
                        break
                    continue
                semaphore.acquire()
                if stop_event.is_set():
                    semaphore.release()
                    break
                try:
                    fut = executor.submit(worker, payload)
                except Exception:
                    semaphore.release()
                    raise
                with in_flight_lock:
                    in_flight.add(fut)
                fut.add_done_callback(on_done)
        except BrokenPipeError:
            broken_pipe.set()
            stop_event.set()
        except Exception as exc:  # never leak a traceback (or token) to stdout
            record_fatal_error(exc)
        finally:
            if stop_event.is_set():
                executor.shutdown(wait=True, cancel_futures=True)
            else:
                executor.shutdown(wait=True)
    finally:
        client.close()

    if broken_pipe.is_set():
        return 1
    if fatal_error is not None:
        if stderr is not None:
            stderr.write(f"error: {fatal_error}\n")
        return 1
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _valid_name(value: str) -> bool:
    return bool(value) and not any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value
    )


def _write_error(stderr: Any, message: str, token: str | None) -> None:
    stderr.write(f"error: {scrub(message, token)}\n")


def main(
    argv: list[str] | None = None,
    *,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    env: Mapping[str, str] | None = None,
) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    env = os.environ if env is None else env

    if args in (["-h"], ["--help"], ["help"]):
        stdout.write(HELP_TEXT)
        return 0
    if not args:
        stderr.write(HELP_TEXT)
        return 2

    is_mcp = len(args) == 1 and args[0] in MCP_COMMANDS
    is_capabilities = args == ["capabilities"]
    if not (is_mcp or is_capabilities or len(args) == 2):
        stderr.write(HELP_TEXT)
        return 2

    token: str | None = None
    try:
        token = get_token(env)
        client = HubClient(env.get("HUB_AGENT_URL") or DEFAULT_URL, token)
    except HubError as exc:
        _write_error(stderr, str(exc), token)
        return 2

    if is_mcp:
        return run_mcp_stdio(client, stdin, stdout, stderr)

    if is_capabilities:
        try:
            result = client.get_capabilities()
        except HubError as exc:
            _write_error(stderr, str(exc), token)
            return 1
        stdout.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
        return 0

    tool, action = args
    if not _valid_name(tool) or not _valid_name(action):
        _write_error(stderr, "TOOL and ACTION must be non-empty and contain no whitespace", token)
        return 2
    try:
        tool_args = parse_stdin_args(read_stdin_text(stdin))
    except HubError as exc:
        _write_error(stderr, str(exc), token)
        return 2
    try:
        result = client.call_tool(tool, action, tool_args)
    except HubError as exc:
        _write_error(stderr, str(exc), token)
        return 1
    stdout.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(1) from None

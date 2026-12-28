#!/usr/bin/env python3
"""Evaluate real hub retrieval quality against labelled local JSONL cases.

Each case is sent to ``POST /tools/knowledge`` with
``{"action":"search","args":{"query": ..., "limit": 3}}`` and the returned
``{"results":[{"category": ..., "id": ...}]}`` are scored against the
expected IDs in the case file. Cases marked ``abstain`` must return no
results at all.

The report is privacy-safe by construction: it contains only opaque case
IDs, expected/retrieved ``category:id`` references, counts, scores,
latency and byte counts. Queries, result text, error response bodies and
the bearer token are never written to the report or to stderr.

Standard library only. See docs/replay.md.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import math
import os
import queue
import re
import select
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Iterable, TextIO

DEFAULT_BASE_URL = "http://127.0.0.1:3122"
DEFAULT_LIMIT = 3
DEFAULT_TIMEOUT = 30.0
DEFAULT_CONCURRENCY = 1
MAX_CONCURRENCY = 32
MAX_RESPONSE_BYTES = 2_000_000
MAX_QUERY_CHARS = 10_000
CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
CATEGORY_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
CATEGORY_ID_RE = re.compile(r"^([a-z][a-z0-9_]{0,62}):(\S.*)$")
ENDPOINT_PATH = "/tools/knowledge"

# Field aliases accepted in case files. The first name in each group is the
# canonical spelling documented in docs/replay.md; the rest are tolerated so
# that hand-written case files in slightly different styles still load.
CASE_ID_FIELDS = ("case_id", "id", "task_id")
QUERY_FIELDS = ("query", "q")
ABSTAIN_FIELDS = ("abstain", "expect_abstain", "should_abstain")
EXPECTED_LIST_FIELDS = ("expected_ids", "expected", "expected_refs")
EXPECTED_SINGLE_FIELDS = ("expected_id", "expected_ref")


class ReplayError(ValueError):
    """Harness, configuration or per-case transport error.

    ``kind`` is a short machine-readable label (e.g. ``http_503``,
    ``timeout``) that is safe to put in a report. Messages must never
    contain a query, result text, a response body, or the token.
    """

    def __init__(self, message: str, *, kind: str = "error",
                 latency_ms: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.latency_ms = latency_ms


@dataclass(frozen=True)
class MemoryRef:
    """One memory reference: an optional category plus an id (as text)."""

    category: str | None
    id: str

    def label(self) -> str:
        return f"{self.category}:{self.id}" if self.category else self.id


# Backwards-friendly alias: expected and retrieved refs are the same shape.
ExpectedRef = MemoryRef


@dataclass(frozen=True)
class Case:
    case_id: str
    query: str
    expected: tuple[MemoryRef, ...]
    abstain: bool


@dataclass(frozen=True)
class FetchResult:
    results: tuple[MemoryRef, ...]
    latency_ms: float
    context_bytes: int


# --------------------------------------------------------------------------
# URL handling: https anywhere, or http only to loopback. No redirects.
# --------------------------------------------------------------------------

def _is_loopback_host(hostname: str) -> bool:
    host = hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def build_endpoint_url(base_url: str) -> str:
    """Validate *base_url* and return the full ``/tools/knowledge`` URL.

    A base that already ends in ``/tools/knowledge`` is used as-is.
    Raises ReplayError for non-https/non-loopback URLs, embedded
    credentials, query strings, or fragments.
    """
    if not isinstance(base_url, str) or not base_url.strip():
        raise ReplayError("hub agent URL must be a non-empty string", kind="invalid_url")
    parsed = urllib.parse.urlsplit(base_url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ReplayError("hub agent URL must use https, or http on loopback",
                          kind="invalid_url")
    if parsed.username or parsed.password:
        raise ReplayError("hub agent URL must not embed credentials", kind="invalid_url")
    if parsed.query or parsed.fragment:
        raise ReplayError("hub agent URL must not contain a query or fragment",
                          kind="invalid_url")
    hostname = parsed.hostname
    if not hostname:
        raise ReplayError("hub agent URL must contain a host", kind="invalid_url")
    try:
        parsed.port  # raises ValueError for a malformed port
    except ValueError as exc:
        raise ReplayError("hub agent URL has an invalid port", kind="invalid_url") from exc
    if parsed.scheme == "http" and not _is_loopback_host(hostname):
        raise ReplayError(
            "plain http hub agent URLs are only allowed on loopback; use https",
            kind="invalid_url",
        )
    path = parsed.path.rstrip("/")
    if path.endswith(ENDPOINT_PATH):
        endpoint_path = path
    else:
        endpoint_path = f"{path}{ENDPOINT_PATH}"
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, endpoint_path, "", "")
    )


validate_base_url = build_endpoint_url


def resolve_endpoint_url(explicit: str | None = None,
                         environ: dict[str, str] | None = None) -> str:
    """Endpoint URL from --url, else $HUB_AGENT_URL, else the loopback default."""
    env = os.environ if environ is None else environ
    base = explicit or env.get("HUB_AGENT_URL") or DEFAULT_BASE_URL
    return build_endpoint_url(base)


# --------------------------------------------------------------------------
# Case loading
# --------------------------------------------------------------------------

def _id_to_str(value: Any, line: int, field: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ReplayError(f"line {line}: {field} must be an integer or string id")
    text = str(value).strip()
    if not text:
        raise ReplayError(f"line {line}: {field} must not be empty")
    return text


def _parse_expected_entry(entry: Any, line: int) -> MemoryRef:
    if isinstance(entry, bool):
        raise ReplayError(f"line {line}: expected ids must be ids, references, or category:id strings")
    if isinstance(entry, int):
        return MemoryRef(None, str(entry))
    if isinstance(entry, str):
        text = entry.strip()
        if not text:
            raise ReplayError(f"line {line}: expected ids must not be empty")
        match = CATEGORY_ID_RE.match(text)
        if match:
            return MemoryRef(match.group(1), match.group(2).strip())
        return MemoryRef(None, text)
    if isinstance(entry, dict):
        raw_id = entry.get("id", entry.get("memory_id"))
        if raw_id is None:
            raise ReplayError(f"line {line}: expected reference objects need an id")
        category = entry.get("category")
        if category is not None:
            if not isinstance(category, str) or not CATEGORY_RE.fullmatch(category):
                raise ReplayError(f"line {line}: expected category must be a short lowercase name")
        return MemoryRef(category, _id_to_str(raw_id, line, "expected id"))
    raise ReplayError(f"line {line}: expected ids must be ids, references, or category:id strings")


def _load_expected(row: dict[str, Any], line: int) -> tuple[MemoryRef, ...]:
    present = [field for field in EXPECTED_LIST_FIELDS if field in row]
    single_present = [field for field in EXPECTED_SINGLE_FIELDS if field in row]
    if len(present) > 1 or (present and single_present):
        raise ReplayError(f"line {line}: use only one expected-ids field")
    if present:
        raw = row[present[0]]
        entries = raw if isinstance(raw, list) else [raw]
    elif single_present:
        entries = [row[single_present[0]]]
    else:
        raise ReplayError(
            f"line {line}: case needs expected_ids (or abstain: true)")
    if not entries:
        raise ReplayError(f"line {line}: expected_ids must not be empty unless abstain is true")
    refs = tuple(_parse_expected_entry(entry, line) for entry in entries)
    labels = [ref.label() for ref in refs]
    if len(set(labels)) != len(labels):
        raise ReplayError(f"line {line}: duplicate expected ids")
    return refs


def load_cases(stream: TextIO) -> list[Case]:
    """Load labelled JSONL cases. Unknown fields are ignored, never echoed."""
    cases: list[Case] = []
    seen_ids: set[str] = set()
    for line_number, raw_line in enumerate(stream, 1):
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise ReplayError(f"line {line_number}: invalid JSON ({exc.msg})") from exc
        if not isinstance(row, dict):
            raise ReplayError(f"line {line_number}: each JSONL value must be an object")

        query_fields = [field for field in QUERY_FIELDS if field in row]
        if not query_fields:
            raise ReplayError(f"line {line_number}: case needs a query field")
        query = row[query_fields[0]]
        if not isinstance(query, str) or not query.strip():
            raise ReplayError(f"line {line_number}: query must be a non-empty string")
        if len(query) > MAX_QUERY_CHARS:
            raise ReplayError(f"line {line_number}: query exceeds {MAX_QUERY_CHARS} characters")

        abstain_values = [row[field] for field in ABSTAIN_FIELDS if field in row]
        if any(not isinstance(value, bool) for value in abstain_values):
            raise ReplayError(f"line {line_number}: abstain must be boolean")
        if len(set(abstain_values)) > 1:
            raise ReplayError(f"line {line_number}: conflicting abstain fields")
        abstain = bool(abstain_values and abstain_values[0])

        has_expected = any(field in row for field in (*EXPECTED_LIST_FIELDS, *EXPECTED_SINGLE_FIELDS))
        if abstain:
            if has_expected:
                # An explicit empty expected list alongside abstain is fine;
                # a non-empty one contradicts it.
                raw_expected = next(
                    (row[field] for field in EXPECTED_LIST_FIELDS if field in row), None)
                single = next(
                    (row[field] for field in EXPECTED_SINGLE_FIELDS if field in row), None)
                if single is not None or (raw_expected is not None and raw_expected != []):
                    raise ReplayError(
                        f"line {line_number}: abstain cases must not list expected ids")
            expected: tuple[MemoryRef, ...] = ()
        else:
            expected = _load_expected(row, line_number)

        case_id: str | None = None
        for field in CASE_ID_FIELDS:
            if field in row:
                raw_case_id = row[field]
                if isinstance(raw_case_id, bool) or not isinstance(raw_case_id, (int, str)):
                    raise ReplayError(f"line {line_number}: case id must be an integer or string")
                case_id = str(raw_case_id).strip()
                if not CASE_ID_RE.fullmatch(case_id):
                    raise ReplayError(
                        f"line {line_number}: case id must be an opaque 1-64 character ID")
                break
        if case_id is None:
            case_id = f"case-{line_number:03d}"
        if case_id in seen_ids:
            raise ReplayError(f"line {line_number}: duplicate case id")
        seen_ids.add(case_id)
        cases.append(Case(case_id=case_id, query=query, expected=expected, abstain=abstain))

    if not cases:
        raise ReplayError("input contains no cases")
    return cases


# --------------------------------------------------------------------------
# Response handling
# --------------------------------------------------------------------------

def _require_complete(payload: dict[str, Any]) -> None:
    """Never count an incomplete search as evidence for or against retrieval."""
    if (payload.get("partial", False) is not False
            or payload.get("complete", True) is not True
            or payload.get("failed_categories") or payload.get("timed_out_categories")
            or ("searched_categories" in payload and not payload["searched_categories"])
            or payload.get("status") in ("partial", "incomplete", "timeout")):
        raise ReplayError("search coverage is incomplete", kind="partial_search")
    if (payload.get("ok", True) is not True or payload.get("success", True) is not True
            or payload.get("error") or payload.get("errors") or payload.get("failed")
            or payload.get("status") in ("error", "failed")):
        raise ReplayError("search failed", kind="failed_search")


def parse_results(payload: Any) -> tuple[MemoryRef, ...]:
    """Validate coverage before extracting references from a search response."""
    if not isinstance(payload, dict):
        raise ReplayError("response is not a JSON object", kind="invalid_response")
    _require_complete(payload)
    results = payload.get("results")
    if not isinstance(results, list):
        raise ReplayError("response results must be a list", kind="invalid_response")
    refs: list[MemoryRef] = []
    for entry in results:
        if not isinstance(entry, dict) or "id" not in entry:
            raise ReplayError("each result needs an id", kind="invalid_response")
        _require_complete(entry)
        raw_id = entry["id"]
        if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)) \
                or not str(raw_id).strip():
            raise ReplayError("result id must be a non-empty integer or string",
                              kind="invalid_response")
        category = entry.get("category")
        if category is not None and (not isinstance(category, str) or not category.strip()):
            raise ReplayError("result category must be a string", kind="invalid_response")
        refs.append(MemoryRef(category.strip() if isinstance(category, str) else None,
                              str(raw_id).strip()))
    return tuple(refs)


def context_bytes_for(results: Any) -> int:
    """Bytes of the results array as compact UTF-8 JSON (the context payload)."""
    return len(json.dumps(results, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: Any,
                         headers: Any, newurl: str) -> Any:
        raise ReplayError("hub agent refused to follow a redirect",
                          kind="redirect_refused")


def build_opener() -> urllib.request.OpenerDirector:
    # ProxyHandler({}): never honour *_proxy environment variables, so a
    # query or token cannot be sent to an ambient proxy. Redirects refused.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirectHandler())


_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def _set_tcp_nodelay(sock: socket.socket | None) -> None:
    """Disable Nagle's algorithm to avoid 40 ms delayed-ACK stalls on keep-alive POSTs."""
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


class _NoDelayHTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        super().connect()
        _set_tcp_nodelay(self.sock)


class _NoDelayHTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        super().connect()
        _set_tcp_nodelay(self.sock)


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


def _close_quietly(conn: http.client.HTTPConnection) -> None:
    try:
        conn.close()
    except Exception:
        pass


class _HTTPConnectionPool:
    """Thread-safe pool of stdlib http.client keep-alive connections.

    Security invariants:
    - Connects directly to (host, port), ignoring HTTP(S)_PROXY env vars.
    - Never follows HTTP redirects (3xx raises ReplayError(kind="redirect_refused")).
    - Uses default verified TLS context (ssl.create_default_context()) for HTTPS.
    - Never reads HTTP 4xx/5xx error bodies or stores cookies.
    - Enforces MAX_RESPONSE_BYTES and closes any oversized, errored, or dirty socket.
    - Proactively discards stale idle sockets and retries once on a fresh socket
      when a reused connection raises a stale-disconnect error (never retries
      timeouts or fresh connections).
    """

    def __init__(self, max_size: int = DEFAULT_CONCURRENCY) -> None:
        self._max_size = max(1, int(max_size))
        self._pool: queue.LifoQueue[tuple[tuple[str, str, int], http.client.HTTPConnection]] = (
            queue.LifoQueue(maxsize=self._max_size)
        )
        self._ssl_context: ssl.SSLContext | None = None
        self._ssl_lock = threading.Lock()

    def _get_ssl_context(self) -> ssl.SSLContext:
        ctx = self._ssl_context
        if ctx is None:
            with self._ssl_lock:
                ctx = self._ssl_context
                if ctx is None:
                    ctx = ssl.create_default_context()
                    self._ssl_context = ctx
        return ctx

    def _new_connection(
        self, scheme: str, host: str, port: int, timeout: float
    ) -> http.client.HTTPConnection:
        if scheme == "https":
            return _NoDelayHTTPSConnection(
                host, port, timeout=timeout, context=self._get_ssl_context()
            )
        return _NoDelayHTTPConnection(host, port, timeout=timeout)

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
                _close_quietly(conn)
                continue
            conn.timeout = timeout
            try:
                assert conn.sock is not None
                conn.sock.settimeout(timeout)
            except Exception:
                _close_quietly(conn)
                continue
            return conn, True

    def _release(
        self, origin: tuple[str, str, int], conn: http.client.HTTPConnection
    ) -> None:
        try:
            self._pool.put_nowait((origin, conn))
        except queue.Full:
            _close_quietly(conn)

    def close(self) -> None:
        while True:
            try:
                _origin, conn = self._pool.get_nowait()
            except queue.Empty:
                break
            _close_quietly(conn)

    def post(
        self,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout: float,
    ) -> bytes:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if scheme not in ("http", "https") or not host:
            raise ReplayError("hub agent request failed", kind="transport")
        port = parsed.port or (443 if scheme == "https" else 80)
        origin = (scheme, host, port)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        conn, reused = self._acquire(origin, timeout)
        while True:
            try:
                conn.request("POST", target, body=body, headers=headers)
                response = conn.getresponse()
            except TimeoutError:
                _close_quietly(conn)
                raise ReplayError("hub agent request timed out", kind="timeout") from None
            except _STALE_CONN_ERRORS:
                _close_quietly(conn)
                if reused:
                    conn = self._new_connection(scheme, host, port, timeout)
                    reused = False
                    continue
                raise ReplayError("hub agent request failed", kind="transport") from None
            except (http.client.HTTPException, OSError):
                _close_quietly(conn)
                raise ReplayError("hub agent request failed", kind="transport") from None

            status = response.status
            if 300 <= status < 400:
                _close_quietly(conn)
                raise ReplayError("hub agent refused to follow a redirect",
                                  kind="redirect_refused")
            if status == 206:
                _close_quietly(conn)
                raise ReplayError("search coverage is incomplete", kind="partial_search")
            if status >= 400:
                # Deliberately do not read the error body: it may echo query/result text.
                _close_quietly(conn)
                raise ReplayError(f"hub agent returned HTTP {status}", kind=f"http_{status}")

            try:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                reusable = (
                    len(raw) <= MAX_RESPONSE_BYTES
                    and not response.will_close
                    and response.isclosed()
                    and conn.sock is not None
                )
            except TimeoutError:
                _close_quietly(conn)
                raise ReplayError("hub agent request timed out", kind="timeout") from None
            except (http.client.HTTPException, OSError):
                _close_quietly(conn)
                raise ReplayError("hub agent request failed", kind="transport") from None

            if len(raw) > MAX_RESPONSE_BYTES:
                _close_quietly(conn)
                raise ReplayError("hub agent response is too large", kind="invalid_response")

            if reusable:
                self._release(origin, conn)
            else:
                _close_quietly(conn)
            return raw


def search_knowledge(endpoint_url: str, token: str | None, query: str, *,
                     limit: int = DEFAULT_LIMIT, min_score: float | None = None,
                     timeout: float = DEFAULT_TIMEOUT,
                     opener: Any | None = None,
                     pool: _HTTPConnectionPool | None = None) -> FetchResult:
    """POST one search request and return parsed refs, latency, context bytes.

    Raises ReplayError with a report-safe ``kind``; response bodies are
    never included in the exception.
    """
    search_args: dict[str, Any] = {"query": query, "limit": limit}
    if min_score is not None:
        if isinstance(min_score, bool) or not isinstance(min_score, (int, float)):
            raise ReplayError("min_score must be between 0.0 and 1.0", kind="invalid_argument")
        cutoff = float(min_score)
        if not math.isfinite(cutoff) or not 0.0 <= cutoff <= 1.0:
            raise ReplayError("min_score must be between 0.0 and 1.0", kind="invalid_argument")
        search_args["min_score"] = cutoff
    body = json.dumps(
        {"action": "search", "args": search_args},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def elapsed_ms() -> float:
        return round((time.perf_counter() - started) * 1000, 3)

    started = time.perf_counter()
    if opener is not None:
        request = urllib.request.Request(endpoint_url, data=body, headers=headers, method="POST")
        try:
            with opener.open(request, timeout=timeout) as response:
                if getattr(response, "status", None) == 206:
                    raise ReplayError("search coverage is incomplete", kind="partial_search")
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except ReplayError as exc:
            if exc.latency_ms is None:
                exc.latency_ms = elapsed_ms()
            raise
        except urllib.error.HTTPError as exc:
            # Deliberately do not read exc.body: it may echo query/result text.
            raise ReplayError(f"hub agent returned HTTP {exc.code}",
                              kind=f"http_{exc.code}", latency_ms=elapsed_ms()) from None
        except TimeoutError:
            raise ReplayError("hub agent request timed out", kind="timeout",
                              latency_ms=elapsed_ms()) from None
        except urllib.error.URLError as exc:
            kind = "timeout" if isinstance(exc.reason, TimeoutError) else "transport"
            raise ReplayError("hub agent request failed", kind=kind,
                              latency_ms=elapsed_ms()) from None
        except OSError:
            raise ReplayError("hub agent request failed", kind="transport",
                              latency_ms=elapsed_ms()) from None
    else:
        owned_pool = pool is None
        active_pool = _HTTPConnectionPool(max_size=1) if owned_pool else pool
        try:
            raw = active_pool.post(endpoint_url, headers, body, timeout)
        except ReplayError as exc:
            if exc.latency_ms is None:
                exc.latency_ms = elapsed_ms()
            raise
        finally:
            if owned_pool:
                active_pool.close()

    if len(raw) > MAX_RESPONSE_BYTES:
        raise ReplayError("hub agent response is too large", kind="invalid_response",
                          latency_ms=elapsed_ms())
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ReplayError("hub agent response is not valid JSON",
                          kind="invalid_response", latency_ms=elapsed_ms()) from None
    try:
        results = parse_results(payload)
    except ReplayError as exc:
        if exc.latency_ms is None:
            exc.latency_ms = elapsed_ms()
        raise
    return FetchResult(results=results, latency_ms=elapsed_ms(),
                       context_bytes=context_bytes_for(payload["results"]))


# --------------------------------------------------------------------------
# Scoring and report
# --------------------------------------------------------------------------

def _matches(expected: MemoryRef, retrieved: MemoryRef) -> bool:
    return expected.id == retrieved.id and (
        expected.category is None or expected.category == retrieved.category)


def _mean(values: Iterable[float]) -> float | None:
    values = list(values)
    return round(sum(values) / len(values), 3) if values else None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(pct / 100 * len(ordered)) - 1))
    return round(float(ordered[index]), 3)


def _score_case(case: Case, fetched: FetchResult) -> dict[str, Any]:
    retrieved = tuple(dict.fromkeys(fetched.results))  # dedupe, keep rank order
    base: dict[str, Any] = {
        "case_id": case.case_id,
        "expected_ids": [ref.label() for ref in case.expected],
        "retrieved_ids": [ref.label() for ref in retrieved],
        "expected_count": len(case.expected),
        "retrieved_count": len(retrieved),
        "matched_count": 0,
        "recall": None,
        "precision": None,
        "reciprocal_rank": None,
        "latency_ms": fetched.latency_ms,
        "context_bytes": fetched.context_bytes,
        "error_kind": None,
    }
    if case.abstain:
        base["status"] = "abstain_correct" if not retrieved else "abstain_false_positive"
        return base

    matched = sum(
        any(_matches(expected, ref) for ref in retrieved) for expected in case.expected)
    first_rank = next(
        (index for index, ref in enumerate(retrieved, 1)
         if any(_matches(expected, ref) for expected in case.expected)),
        None,
    )
    base.update(
        status="hit" if matched else "miss",
        matched_count=matched,
        recall=round(matched / len(case.expected), 3) if case.expected else None,
        precision=round(matched / len(retrieved), 3) if retrieved else 0.0,
        reciprocal_rank=round(1 / first_rank, 3) if first_rank else 0.0,
    )
    return base


def _error_case(case: Case, kind: str, latency_ms: float | None) -> dict[str, Any]:
    unknown = kind in ("partial_search", "failed_search")
    return {
        "case_id": case.case_id,
        "status": "unknown" if unknown else "error",
        "expected_ids": [ref.label() for ref in case.expected],
        "retrieved_ids": [],
        "expected_count": len(case.expected),
        "retrieved_count": None if unknown else 0,
        "matched_count": None if unknown else 0,
        "recall": None,
        "precision": None,
        "reciprocal_rank": None,
        "latency_ms": latency_ms,
        "context_bytes": None,
        "error_kind": kind,
    }


def _evaluate_one(case: Case, fetch: Callable[[str], FetchResult]) -> dict[str, Any]:
    try:
        fetched = fetch(case.query)
    except ReplayError as exc:
        return _error_case(case, exc.kind, exc.latency_ms)
    except TimeoutError:
        return _error_case(case, "timeout", None)
    except OSError:
        return _error_case(case, "transport", None)
    return _score_case(case, fetched)


def evaluate_cases(cases: list[Case], fetch: Callable[[str], FetchResult],
                   *, limit: int = DEFAULT_LIMIT,
                   concurrency: int = DEFAULT_CONCURRENCY) -> dict[str, Any]:
    """Run *fetch(query)* per case and build the aggregate+per-case report."""
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 1:
        raise ReplayError("concurrency must be a positive integer", kind="invalid_argument")
    if concurrency == 1 or len(cases) <= 1:
        per_case = [_evaluate_one(case, fetch) for case in cases]
    else:
        workers = min(concurrency, len(cases))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            per_case = list(executor.map(lambda case: _evaluate_one(case, fetch), cases))
    return build_report(per_case, limit=limit)


evaluate = evaluate_cases


def build_report(per_case: list[dict[str, Any]], *, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    evaluated = [row for row in per_case
                 if row["status"] in ("hit", "miss")]
    abstains = [row for row in per_case
                if row["status"] in ("abstain_correct", "abstain_false_positive")]
    hits = sum(row["status"] == "hit" for row in per_case)
    abstain_correct = sum(row["status"] == "abstain_correct" for row in per_case)
    latencies = [float(row["latency_ms"]) for row in per_case
                 if row["latency_ms"] is not None]
    contexts = [int(row["context_bytes"]) for row in per_case
                if row["context_bytes"] is not None]
    mean_recall = _mean(float(row["recall"]) for row in evaluated
                        if row["recall"] is not None)
    latency_stats = {
        "mean": _mean(latencies),
        "p50": _percentile(latencies, 50),
        "p95": _percentile(latencies, 95),
        "min": round(min(latencies), 3) if latencies else None,
        "max": round(max(latencies), 3) if latencies else None,
        "runs": len(latencies),
    }
    context_stats = {
        "mean": _mean([float(value) for value in contexts]),
        "p50": _percentile([float(value) for value in contexts], 50),
        "p95": _percentile([float(value) for value in contexts], 95),
        "total": sum(contexts),
        "runs": len(contexts),
    }
    return {
        "limit": limit,
        "cases": len(per_case),
        "errors": sum(row["status"] == "error" for row in per_case),
        "unknowns": sum(row["status"] == "unknown" for row in per_case),
        "evaluated": len(evaluated),
        "hits": hits,
        "misses": len(evaluated) - hits,
        "hit_rate": round(hits / len(evaluated), 3) if evaluated else None,
        "mean_recall": mean_recall,
        "mean_recall_at_k": mean_recall,
        "mean_precision": _mean(float(row["precision"]) for row in evaluated
                                if row["precision"] is not None),
        "mrr": _mean(float(row["reciprocal_rank"]) for row in evaluated
                     if row["reciprocal_rank"] is not None),
        "mean_reciprocal_rank": _mean(float(row["reciprocal_rank"]) for row in evaluated
                                      if row["reciprocal_rank"] is not None),
        "abstain_total": len(abstains),
        "abstain_correct": abstain_correct,
        "abstain_accuracy": round(abstain_correct / len(abstains), 3) if abstains else None,
        "mean_latency_ms": latency_stats["mean"],
        "latency_ms": latency_stats,
        "mean_context_bytes": context_stats["mean"],
        "context_bytes": context_stats,
        "per_case": per_case,
    }


summarize = build_report


def _fmt(value: Any) -> str:
    return "n/a" if value is None else f"{value:g}"


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Hub replay evaluation",
        "",
        f"{report['cases']} cases (limit {report['limit']}): "
        f"{report['hits']} hits, {report['misses']} misses, "
        f"{report['unknowns']} unknown, {report['errors']} errors, "
        f"{report['abstain_correct']}/{report['abstain_total']} correct abstentions.",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Hit rate | {_fmt(report['hit_rate'])} |",
        f"| Mean recall@{report['limit']} | {_fmt(report['mean_recall'])} |",
        f"| Mean precision@{report['limit']} | {_fmt(report['mean_precision'])} |",
        f"| MRR | {_fmt(report['mrr'])} |",
        f"| Abstain accuracy | {_fmt(report['abstain_accuracy'])} |",
        f"| Mean latency (ms) | {_fmt(report['mean_latency_ms'])} |",
        f"| P95 latency (ms) | {_fmt(report['latency_ms']['p95'])} |",
        f"| Mean context bytes | {_fmt(report['mean_context_bytes'])} |",
        f"| Total context bytes | {report['context_bytes']['total']} |",
        "",
        "## Per case",
        "",
        "| Case | Status | Matched/Expected | Retrieved | Reciprocal rank | Latency (ms) | Context bytes |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for row in report["per_case"]:
        status = row["status"]
        if row["error_kind"] is not None:
            status += f":{row['error_kind']}"
        lines.append(
            f"| {row['case_id']} | {status} | {_fmt(row['matched_count'])}/{row['expected_count']} | "
            f"{_fmt(row['retrieved_count'])} | {_fmt(row['reciprocal_rank'])} | "
            f"{_fmt(row['latency_ms'])} | {_fmt(row['context_bytes'])} |"
        )
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay labelled cases against POST /tools/knowledge and "
                    "report privacy-safe retrieval quality metrics.")
    parser.add_argument("cases", nargs="?", default="-",
                        help="JSONL case file (default: stdin)")
    parser.add_argument("--cases", "--input", dest="cases_option", default=None,
                        help="JSONL case file (alternative to the positional argument)")
    parser.add_argument("--url", "--base-url", dest="url", default=None,
                        help="hub agent base URL (default: $HUB_AGENT_URL or "
                             f"{DEFAULT_BASE_URL})")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help=f"results per search (default: {DEFAULT_LIMIT})")
    parser.add_argument("--min-score", type=float, default=None,
                        help="optional minimum score cutoff between 0.0 and 1.0")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help=f"per-request timeout in seconds (default: {DEFAULT_TIMEOUT:g})")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY,
                        help=f"concurrent requests (1-{MAX_CONCURRENCY}, "
                             f"default: {DEFAULT_CONCURRENCY})")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--output", "-o", default=None,
                        help="write the report to this file instead of stdout")
    parser.add_argument("--no-fail", action="store_true",
                        help="exit 0 whenever a report was produced, even on misses/errors")
    args = parser.parse_args(argv)

    if args.cases_option is not None and args.cases != "-":
        parser.error("give the case file positionally or with --cases, not both")
    if not 1 <= args.limit <= 50:
        parser.error("--limit must be between 1 and 50")
    if args.min_score is not None and (not math.isfinite(args.min_score) or not 0.0 <= args.min_score <= 1.0):
        parser.error("--min-score must be between 0.0 and 1.0")
    if not 0 < args.timeout <= 300:
        parser.error("--timeout must be greater than 0 and at most 300 seconds")
    if not 1 <= args.concurrency <= MAX_CONCURRENCY:
        parser.error(f"--concurrency must be between 1 and {MAX_CONCURRENCY}")

    token = os.environ.get("HUB_AGENT_TOKEN", "")
    if token and any(char.isspace() for char in token):
        print("hub-replay: HUB_AGENT_TOKEN must not contain whitespace", file=sys.stderr)
        return 2

    try:
        endpoint_url = resolve_endpoint_url(args.url)
        cases_path = args.cases_option or args.cases
        if cases_path == "-":
            cases = load_cases(sys.stdin)
        else:
            with open(cases_path, encoding="utf-8") as stream:
                cases = load_cases(stream)
    except ReplayError as exc:
        print(f"hub-replay: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"hub-replay: cannot read cases: {exc.strerror or 'read error'}", file=sys.stderr)
        return 2

    pool = _HTTPConnectionPool(max_size=args.concurrency)

    def fetch(query: str) -> FetchResult:
        return search_knowledge(endpoint_url, token or None, query,
                                limit=args.limit, min_score=args.min_score,
                                timeout=args.timeout, pool=pool)

    try:
        report = evaluate_cases(cases, fetch, limit=args.limit,
                                concurrency=args.concurrency)
    finally:
        pool.close()

    text = (json.dumps(report, indent=2, sort_keys=True) if args.format == "json"
            else render_markdown(report))
    try:
        if args.output:
            with open(args.output, "w", encoding="utf-8") as stream:
                stream.write(text + "\n")
        else:
            print(text)
    except OSError as exc:
        print(f"hub-replay: cannot write report: {exc.strerror or 'write error'}",
              file=sys.stderr)
        return 2

    failed = report["misses"] > 0 or report["errors"] > 0 or report["unknowns"] > 0 \
        or report["abstain_correct"] < report["abstain_total"]
    if failed and not args.no_fail:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

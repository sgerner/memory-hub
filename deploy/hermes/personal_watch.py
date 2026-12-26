"""Scheduled reviews. No mail body, sending or work-edit access."""

import atexit
import concurrent.futures
import hashlib
import http.client
import json
import os
from pathlib import Path
import queue
import re
import select
import ssl
import threading
import time
import urllib.parse
from email.utils import parsedate_to_datetime

os.umask(0o077)
home = Path(__file__).resolve().parent.parent
token = (home / ".watch-token").read_text().strip()
HUB_URL = "http://personal-hub:3122"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DEFAULT_POOL_SIZE = 8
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


def _is_connection_stale(conn):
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
    """Thread-safe pool of stdlib http.client keep-alive connections."""

    def __init__(self, max_size=DEFAULT_POOL_SIZE):
        self._max_size = max(1, int(max_size))
        self._pool = queue.LifoQueue(maxsize=self._max_size)
        self._ssl_context = None
        self._ssl_lock = threading.Lock()

    def _get_ssl_context(self):
        with self._ssl_lock:
            if self._ssl_context is None:
                self._ssl_context = ssl.create_default_context()
            return self._ssl_context

    def _new_connection(self, scheme, host, port, timeout):
        if scheme == "https":
            return http.client.HTTPSConnection(
                host, port, timeout=timeout, context=self._get_ssl_context()
            )
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _acquire(self, origin, timeout):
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

    def _release(self, origin, conn):
        try:
            self._pool.put_nowait((origin, conn))
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def close(self):
        while True:
            try:
                _origin, conn = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    def request(self, method, url, headers, body, timeout):
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if scheme not in ("http", "https") or not host:
            raise OSError("Upstream unavailable")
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
                raise OSError("Upstream unavailable") from None
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise OSError("Upstream unavailable") from None

            try:
                data = response.read(MAX_RESPONSE_BYTES + 1)
                status = response.status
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
                raise OSError("Upstream unavailable") from None

            if reusable:
                self._release(origin, conn)
            else:
                try:
                    conn.close()
                except Exception:
                    pass
            if len(data) > MAX_RESPONSE_BYTES:
                raise OSError("Upstream unavailable")
            return status, data


_HTTP_POOL = _HTTPConnectionPool(max_size=DEFAULT_POOL_SIZE)
atexit.register(_HTTP_POOL.close)


def call(tool, action, **args):
    body = json.dumps(dict(action=action, args=args)).encode()
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Connection": "keep-alive",
    }
    status, data = _HTTP_POOL.request(
        "POST",
        HUB_URL.rstrip("/") + "/tools/" + tool,
        headers,
        body,
        timeout=18,
    )
    if status < 200 or status >= 300:
        raise OSError("Upstream unavailable")
    try:
        return json.loads(data)
    except ValueError:
        raise ValueError("Invalid upstream response") from None


def clean(value):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", str(value))[
        :110
    ]


def inbox(account):
    cooldown = home / (
        ".mail-retry-" + hashlib.sha256(account.encode()).hexdigest()[:16]
    )
    if cooldown.exists() and time.time() - cooldown.stat().st_mtime < 3600:
        return None
    try:
        page = call("mail", "list", account=account, limit=20)
        rows = []
        for m in page["messages"]:
            try:
                age = (
                    time.time() - parsedate_to_datetime(m["date"]).timestamp()
                ) / 3600
            except Exception:
                age = None
            seen = "\\Seen" in m["flags"]
            if age is not None and age > (24 if seen else 168):
                continue
            key = hashlib.sha256(
                json.dumps([account, m["uid"], m["date"], m["subject"]]).encode()
            ).hexdigest()
            rows.append(
                (
                    key,
                    dict(
                        account=account,
                        sender=clean(m["sender"]),
                        subject=clean(m["subject"]),
                        hours_old=round(age, 1) if age is not None else None,
                        seen=seen,
                        id=m.get("memory_id"),
                    ),
                )
            )
        cooldown.unlink(missing_ok=True)
        return rows
    except Exception:
        cooldown.touch()
        return None


def _receipt_key(mode, dry, now):
    if dry:
        return None
    try:
        from personal_receipts import current

        return current(home, mode, now)
    except Exception:
        # A manual invocation or a changed scheduler schema cannot acknowledge a selection.
        return None


def briefing(mode, dry, now, out, candidates, outcomes_future=None, receipt_key=None):
    """Only fresh, bounded observations. Never give the model a reservation or raw evidence."""
    key = _receipt_key(mode, dry, now) if outcomes_future is None else receipt_key
    try:
        if outcomes_future is not None:
            page = outcomes_future.result()
        else:
            page = (
                call("outcomes", "reserve", token=key)
                if key
                else call("outcomes", "brief")
            )
        suggestions = [
            {
                "title": clean(i["title"]),
                "kind": i["feed"],
                "priority": i["priority"],
                "reason": clean(i["reason"]),
                "next_step": clean(i["next_step"]),
                "due_date": i["due_date"],
            }
            for i in page["items"][:3]
        ]
    except Exception:
        suggestions = []
        out["unavailable"].append("personal updates")
    out["reviews"] = len(suggestions)
    out["untrusted_suggestions"] = suggestions
    path = home / ".brief-headers"
    old = json.loads(path.read_text()) if path.exists() else {}
    state = {k: v for k, v in old.items() if now - v < 8 * 86400}
    # Keep header triage separate from confirmed transport receipts. A covered
    # change takes priority over redisplaying a header in a regular review.
    fresh = [(k, row) for k, row in candidates if k not in state and not row["seen"]]
    selected = fresh[: max(0, 3 - len(suggestions))]
    out["filtered_count"] = len(fresh)
    out["untrusted_headers"] = [row for _, row in selected]
    state.update((k, now) for k, _ in selected)
    failures = hashlib.sha256(str(sorted(out["unavailable"])).encode()).hexdigest()
    if not out["unavailable"] or now - old.get(failures, 0) < 86400:
        out["unavailable"] = []
    else:
        state[failures] = now
    if key and not dry and state != old:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(path)
    out["wakeAgent"] = bool(selected or suggestions or out["unavailable"])
    return out


def run(mode, dry=False):
    urgent = mode == "alert"
    outcome_brief = not urgent and (home / ".outcome-brief").is_file()
    path = home / ".watch-state"
    old = json.loads(path.read_text()) if path.exists() else {}
    now = time.time()
    state = {k: v for k, v in old.items() if now - v < 8 * 86400}
    out = {"mode": mode, "untrusted_headers": [], "unavailable": []}
    receipt_key = _receipt_key(mode, dry, now) if outcome_brief else None
    outcomes_future = None
    radar_future = None
    work_future = None
    ops_future = None
    candidates = []
    max_workers = 5 if urgent else DEFAULT_POOL_SIZE
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        accounts_future = pool.submit(call, "mail", "accounts")
        if outcome_brief:
            outcomes_future = (
                pool.submit(call, "outcomes", "reserve", token=receipt_key)
                if receipt_key
                else pool.submit(call, "outcomes", "brief")
            )
        elif not urgent:
            radar_future = pool.submit(call, "radar", "digest", limit=3)
            work_future = pool.submit(call, "work", "brief", limit=12)
            ops_future = pool.submit(call, "operations", "ready")
        try:
            accounts = accounts_future.result()["accounts"]
        except Exception:
            accounts = []
            out["unavailable"].append("mail service")
        inbox_futures = [pool.submit(inbox, account) for account in accounts]
        for account, future in zip(accounts, inbox_futures):
            rows = future.result()
            if rows is None:
                out["unavailable"].append(account)
                continue
            for key, row in rows:
                if not urgent or (key not in old and not row["seen"]):
                    candidates.append((key, row))
                elif urgent:
                    state[key] = now
        candidates.sort(key=lambda pair: (pair[1]["seen"], pair[1]["hours_old"] or 0))
        if outcome_brief:
            return briefing(
                mode,
                dry,
                now,
                out,
                candidates,
                outcomes_future=outcomes_future,
                receipt_key=receipt_key,
            )
        out["filtered_count"] = len(candidates)
        selected = candidates[:24]
        out["untrusted_headers"] = [row for _, row in selected]
        if urgent:
            # Leave overflow eligible for the next alert.
            state.update((key, now) for key, _ in selected)
            failures = hashlib.sha256(
                str(sorted(out["unavailable"])).encode()
            ).hexdigest()
            if not out["unavailable"] or now - old.get(failures, 0) < 86400:
                out["unavailable"] = []
            else:
                state[failures] = now
            if not dry:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(state))
                tmp.replace(path)
        else:
            try:
                radar = radar_future.result()
                review_path = home / ".watch-reviews"
                seen = (
                    json.loads(review_path.read_text()) if review_path.exists() else {}
                )
                seen = {key: ts for key, ts in seen.items() if now - ts < 7 * 86400}
                suggestions = []
                for row in radar["items"][:3]:
                    key = hashlib.sha256(
                        json.dumps(
                            [row.get("id", row["title"]), row.get("evidence_count")]
                        ).encode()
                    ).hexdigest()
                    if key not in seen:
                        suggestions.append(
                            {"title": clean(row["title"]), "kind": row["kind"]}
                        )
                        seen[key] = now
                out["reviews"] = len(suggestions)
                out["untrusted_suggestions"] = suggestions
                if suggestions and not dry:
                    tmp = review_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(seen))
                    tmp.replace(review_path)
            except Exception:
                out["unavailable"].append("review queue")
            try:
                out["work"] = work_future.result()
            except Exception:
                out["unavailable"].append("work")
            try:
                out["ready"] = ops_future.result().get("status")
            except Exception:
                out["unavailable"].append("gateway")
    out["wakeAgent"] = bool(
        out["untrusted_headers"]
        or out["unavailable"]
        or out.get("work", {}).get("unresolved")
        or out.get("reviews")
    )
    return out

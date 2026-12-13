#!/usr/bin/env python3
"""Authenticated, read-only internal HTTP service for original emails.

Endpoints (all require ``Authorization: Bearer $AGENTMEMORY_TOKEN``):
  GET /emails/{memory_id}/original
  GET /emails/{memory_id}/attachments/{index}
  GET /emails/{memory_id}/attachments
      -> {"attachments": [{"index": int, "name": str, "size": int}]}

The active email record is resolved from the backend, then the original
message is fetched read-only from IMAP only after strict checks of
account, folder, UIDVALIDITY, UID and Message-ID. Responses are bounded
in size. Run with: ``python source_server.py`` (port 3120 by default).
"""
import argparse
import email
import hmac
import json
import logging
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen

import ingest_emails as worker

logger = logging.getLogger(__name__)


def _env_int(name, default):
    try:
        value = int(str(os.getenv(name, "")).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


HOST = os.getenv("SOURCE_HOST", "0.0.0.0")
PORT = _env_int("SOURCE_PORT", _env_int("EMAIL_SOURCE_PORT", 3120))
AGENTMEMORY_URL = worker.AGENTMEMORY_URL
AGENTMEMORY_TOKEN = worker.AGENTMEMORY_TOKEN
ACCOUNTS_PATH = worker.ACCOUNTS_PATH
MAX_ORIGINAL_BYTES = _env_int("MAX_ORIGINAL_BYTES", 25 * 1024 * 1024)
MAX_ATTACHMENT_BYTES = _env_int("MAX_ATTACHMENT_BYTES", MAX_ORIGINAL_BYTES)
BACKEND_TIMEOUT_SECONDS = 10.0
_MAX_BACKEND_RESPONSE_BYTES = 10 * 1024 * 1024

class SourceError(Exception):
    status = 500

    def __init__(self, detail, status=None):
        super().__init__(detail)
        self.detail = detail
        if status is not None:
            self.status = status


class SourceNotFound(SourceError):
    status = 404


class IdentityMismatch(SourceError):
    status = 409


class SourceTooLarge(SourceError):
    status = 413


class UpstreamError(SourceError):
    status = 502


def is_authorized(authorization_header):
    token = AGENTMEMORY_TOKEN
    if not token or not authorization_header:
        return False
    parts = str(authorization_header).split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    provided = parts[1].strip()
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), str(token).encode("utf-8"))


def parse_memory_id(raw):
    """Normalize a numeric id (optionally 'emails:<id>') or raise 400."""
    text = unquote(str(raw or "")).strip()
    for prefix in ("emails:", "emails/"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):].strip()
            break
    if not re.fullmatch(r"\d+", text or ""):
        raise SourceError("invalid memory id", status=400)
    try:
        value = int(text)
    except ValueError:
        raise SourceError("invalid memory id", status=400)
    if value <= 0 or value > 2147483647:
        raise SourceError("invalid memory id", status=400)
    return str(value)


def _parse_attachment_index(raw):
    text = unquote(str(raw or "")).strip()
    if not re.fullmatch(r"\d{1,9}", text or ""):
        raise SourceError("invalid attachment index", status=400)
    return int(text)


def fetch_memory_from_backend(memory_id):
    """Return the backend memory dict, or None when it does not exist."""
    url = f"{AGENTMEMORY_URL.rstrip('/')}/memories/emails/{quote(str(memory_id), safe='')}"
    request = Request(
        url,
        headers={
            "Authorization": f"Bearer {AGENTMEMORY_TOKEN or ''}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urlopen(request, timeout=BACKEND_TIMEOUT_SECONDS) as resp:
            raw = resp.read(_MAX_BACKEND_RESPONSE_BYTES + 1)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise UpstreamError("backend memory fetch failed")
    except (URLError, TimeoutError, OSError):
        raise UpstreamError("backend memory fetch failed")
    if len(raw) > _MAX_BACKEND_RESPONSE_BYTES:
        raise UpstreamError("backend memory response too large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise UpstreamError("backend memory fetch failed")
    memory = payload.get("memory") if isinstance(payload, dict) else None
    if not isinstance(memory, dict):
        raise UpstreamError("backend memory fetch failed")
    return memory


def _selected_uidvalidity(selected):
    value = None
    if hasattr(selected, "get"):
        value = selected.get(b"UIDVALIDITY")
        if value is None:
            value = selected.get("UIDVALIDITY")
    if value is None:
        try:
            value = selected[b"UIDVALIDITY"]
        except Exception:
            raise UpstreamError("IMAP folder selection did not report UIDVALIDITY")
    return worker.sanitize_str(value).strip()


def _load_account(identity):
    try:
        accounts = worker.load_accounts(ACCOUNTS_PATH)
    except Exception:
        raise UpstreamError("could not load IMAP account configuration")
    for account in accounts:
        if account.get("name") == identity["account"]:
            if not account.get("host") or not account.get("user") or not account.get("password"):
                raise UpstreamError("IMAP account configuration is incomplete")
            return account
    raise IdentityMismatch("email account is not configured")


def fetch_original(metadata):
    """Fetch and identity-check the original RFC822 bytes; return (bytes, msg)."""
    identity = worker._email_identity_from_metadata(metadata)
    if identity is None:
        raise IdentityMismatch("email identity is incomplete")
    account = _load_account(identity)
    try:
        port = int(account.get("port") or 993)
    except (TypeError, ValueError):
        raise UpstreamError("IMAP account configuration is invalid")
    use_ssl = worker.parse_bool(account.get("ssl"), True)
    try:
        validated_host = worker.validate_imap_host(account["host"], port)
        with worker.IMAPClient(
                validated_host, port=port, ssl=use_ssl,
                timeout=worker.IMAP_TIMEOUT_SECONDS) as client:
            client.login(account["user"], account["password"])
            selected = client.select_folder(identity["folder"], readonly=True)
            if not worker._same_uidvalidity(_selected_uidvalidity(selected), identity["uidvalidity"]):
                raise IdentityMismatch("UIDVALIDITY mismatch")
            uid = identity["uid"]
            sizes = client.fetch([uid], ["RFC822.SIZE"])
            size = sizes.get(uid, {}).get(b"RFC822.SIZE")
            if size is None:
                raise SourceNotFound("message size unavailable")
            if int(size) > MAX_ORIGINAL_BYTES:
                raise SourceTooLarge("original message exceeds size limit")
            fetched = client.fetch([uid], worker.BODY_FETCH_ITEMS)
            data = None
            if isinstance(fetched, dict):
                data = fetched.get(identity["uid"])
                if data is None:
                    data = fetched.get(str(identity["uid"]))
            if not isinstance(data, dict):
                raise SourceNotFound("message not found in mailbox")
            raw = data.get(b"RFC822")
            if raw is None:
                raw = data.get("RFC822")
            if raw is None:
                raise SourceNotFound("message not found in mailbox")
            if isinstance(raw, str):
                raw = raw.encode("utf-8", errors="ignore")
            if len(raw) > MAX_ORIGINAL_BYTES:
                raise SourceTooLarge("original message exceeds size limit")
            selected = client.select_folder(identity["folder"], readonly=True)
            if not worker._same_uidvalidity(_selected_uidvalidity(selected), identity["uidvalidity"]):
                raise IdentityMismatch("UIDVALIDITY mismatch")
    except SourceError:
        raise
    except Exception:
        raise UpstreamError("IMAP fetch failed")
    msg = email.message_from_bytes(raw)
    if worker.normalize_message_id(msg.get("Message-ID")) != identity["message_id"]:
        raise IdentityMismatch("Message-ID mismatch")
    return raw, msg


def _attachment_parts(msg):
    """Return [(part, decoded_name, decoded_bytes)] for attachment parts."""
    result = []
    for part in msg.walk():
        try:
            if part.is_multipart():
                continue
            disposition = str(part.get("Content-Disposition", "") or "")
            filename = part.get_filename()
        except Exception:
            continue
        if "attachment" not in disposition.lower() and not filename:
            continue
        name = worker.decode_header_value(filename) if filename else ""
        name = worker.sanitize_str(name).strip()
        if not name:
            name = f"attachment-{len(result)}"
        try:
            payload = part.get_payload(decode=True)
        except Exception:
            payload = None
        if payload is None:
            payload = b""
        elif isinstance(payload, str):
            payload = payload.encode("utf-8", errors="ignore")
        result.append((part, name, payload))
    return result


def attachments_payload(msg):
    return {
        "attachments": [
            {"index": index, "name": name, "size": len(payload)}
            for index, (_part, name, payload) in enumerate(_attachment_parts(msg))
        ]
    }


class SourceHandler(BaseHTTPRequestHandler):
    server_version = "EmailSource/1.0"

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        logger.debug("%s - %s", self.address_string(), format % args)

    # -- helpers ---------------------------------------------------------
    def _send_json(self, status, payload, extra_headers=None):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_bytes(self, status, body, content_type, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authorized(self):
        if is_authorized(self.headers.get("Authorization")):
            return True
        self._send_json(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
        return False

    def _resolve_active(self, raw_memory_id):
        memory_id = parse_memory_id(raw_memory_id)
        memory = fetch_memory_from_backend(memory_id)
        if memory is None or str(memory.get("id")) != memory_id:
            raise SourceNotFound("memory not found")
        metadata = memory.get("metadata")
        if not isinstance(metadata, dict) or not worker.is_active_memory_metadata(metadata):
            raise SourceNotFound("memory not found")
        return memory_id, metadata

    # -- routing ---------------------------------------------------------
    def do_GET(self):
        if not self._authorized():
            return
        segments = [unquote(p) for p in urlparse(self.path).path.split("/") if p != ""]
        try:
            if len(segments) == 3 and segments[0] == "emails" and segments[2] == "original":
                _memory_id, metadata = self._resolve_active(segments[1])
                raw, _msg = fetch_original(metadata)
                self._send_bytes(200, raw, "message/rfc822")
            elif len(segments) == 3 and segments[0] == "emails" and segments[2] == "attachments":
                _memory_id, metadata = self._resolve_active(segments[1])
                _raw, msg = fetch_original(metadata)
                self._send_json(200, attachments_payload(msg))
            elif len(segments) == 4 and segments[0] == "emails" and segments[2] == "attachments":
                index = _parse_attachment_index(segments[3])
                _memory_id, metadata = self._resolve_active(segments[1])
                _raw, msg = fetch_original(metadata)
                parts = _attachment_parts(msg)
                if index >= len(parts):
                    raise SourceNotFound("attachment not found")
                part, name, payload = parts[index]
                if len(payload) > MAX_ATTACHMENT_BYTES:
                    raise SourceTooLarge("attachment exceeds size limit")
                try:
                    content_type = part.get_content_type() or "application/octet-stream"
                except Exception:
                    content_type = "application/octet-stream"
                fallback = name.encode("ascii", "ignore").decode("ascii")
                fallback = re.sub(r'[\r\n";]', "_", fallback) or "attachment"
                disposition = (
                    f'attachment; filename="{fallback}"; '
                    f"filename*=UTF-8''{quote(name, safe='')}"
                )
                self._send_bytes(200, payload, content_type,
                                 {"Content-Disposition": disposition})
            else:
                raise SourceNotFound("not found")
        except SourceError as error:
            self._send_json(error.status, {"error": error.detail})
        except Exception:
            logger.warning("source request failed with an internal error")
            self._send_json(500, {"error": "internal error"})

    def _reject_method(self):
        if not self._authorized():
            return
        self._send_json(405, {"error": "method not allowed"}, {"Allow": "GET"})

    do_POST = _reject_method
    do_PUT = _reject_method
    do_PATCH = _reject_method
    do_DELETE = _reject_method
    do_OPTIONS = _reject_method
    do_HEAD = _reject_method


def make_server(host=None, port=None):
    server = ThreadingHTTPServer(
        (HOST if host is None else host, PORT if port is None else port),
        SourceHandler,
    )
    server.daemon_threads = True
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="source_server.py",
        description="Authenticated read-only original-email HTTP service (default port 3120).",
    )
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    if not AGENTMEMORY_TOKEN:
        logger.warning("AGENTMEMORY_TOKEN is not set; all requests will be rejected")
    server = make_server(args.host, args.port)
    logger.info("Email source server listening on %s:%s", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

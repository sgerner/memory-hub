#!/usr/bin/env python3
"""Authenticated, read-only internal HTTP service for original emails.

Endpoints (all require ``Authorization: Bearer $AGENTMEMORY_TOKEN``):
  GET /emails/{memory_id}/original
  GET /emails/{memory_id}/attachments/{index}
  GET /emails/{memory_id}/attachments
      -> {"attachments": [{"index": int, "name": str, "size": int | null,
                           "size_exact": bool, ...}]}
         When exact decoded size is known (fallback decode or 7bit/8bit/binary
         BODYSTRUCTURE), ``size`` is an int and ``size_exact`` is true.
         When exact decoded size cannot be determined from BODYSTRUCTURE alone
         (e.g. base64/quoted-printable), ``size`` is null, ``size_exact`` is
         false, and ``estimated_size`` / ``encoded_size`` provide wire-derived
         bounds.

The active email record is resolved from the backend, then the original
message is fetched read-only from IMAP only after strict checks of
account, folder, UIDVALIDITY, UID and Message-ID. Responses are bounded
in size. Run with: ``python source_server.py`` (port 3120 by default).
"""
import argparse
import base64
import binascii
import email
import hashlib
import hmac
import json
import logging
import os
import quopri
import re
import threading
import time
from contextlib import contextmanager
from email import utils as email_utils
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlparse

import requests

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
MESSAGE_ID_HEADER_FETCH_ITEM = "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"
ATTACHMENT_META_FETCH_ITEMS = [MESSAGE_ID_HEADER_FETCH_ITEM, "BODYSTRUCTURE"]

_REAL_IMAPCLIENT = getattr(worker, "_REAL_IMAPCLIENT", getattr(worker, "IMAPClient", None))
_REAL_OPEN_IMAP_CLIENT = getattr(worker, "open_imap_client", None)
_REAL_LOAD_ACCOUNTS = getattr(worker, "load_accounts", None)

_POOL_MAX_IDLE_PER_KEY = 2
_POOL_IDLE_TTL_SECONDS = 45.0
_IMAP_POOL = {}
_IMAP_POOL_LOCK = threading.Lock()

_ACCOUNTS_CACHE_LOCK = threading.Lock()
_ACCOUNTS_CACHE_KEY = None
_ACCOUNTS_CACHE_VALUE = None


class _BodyStructureFallback(Exception):
    """Internal signal to fall back to fetch_original when BODYSTRUCTURE cannot be used."""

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
    url = f"{AGENTMEMORY_URL.rstrip('/')}/memories/emails/{quote(str(memory_id), safe='')}?include_document=false"
    try:
        with worker.session.get(
            url,
            headers={
                "Authorization": f"Bearer {AGENTMEMORY_TOKEN or ''}",
                "Accept": "application/json",
            },
            timeout=BACKEND_TIMEOUT_SECONDS,
            stream=True,
        ) as resp:
            if resp.status_code == 404:
                return None
            if resp.status_code < 200 or resp.status_code >= 300:
                raise UpstreamError("backend memory fetch failed")
            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > _MAX_BACKEND_RESPONSE_BYTES:
                    raise UpstreamError("backend memory response too large")
                chunks.append(chunk)
            raw = b"".join(chunks)
    except UpstreamError:
        raise
    except (requests.RequestException, TimeoutError, OSError):
        raise UpstreamError("backend memory fetch failed")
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


def _close_imap_connection(ctx, client, entered):
    try:
        if entered and hasattr(ctx, "__exit__"):
            ctx.__exit__(None, None, None)
        elif hasattr(client, "logout"):
            client.logout()
    except Exception:
        pass


def close_pooled_connections():
    with _IMAP_POOL_LOCK:
        to_close = [entry for bucket in _IMAP_POOL.values() for entry in bucket]
        _IMAP_POOL.clear()
    for _last_used, client, ctx, entered in to_close:
        _close_imap_connection(ctx, client, entered)


def _use_pool():
    client_cls = getattr(worker, "IMAPClient", None)
    open_client = getattr(worker, "open_imap_client", None)
    return (
        _REAL_IMAPCLIENT is not None
        and client_cls is _REAL_IMAPCLIENT
        and _REAL_OPEN_IMAP_CLIENT is not None
        and open_client is _REAL_OPEN_IMAP_CLIENT
    )


def _pool_key_for_account(account, port, use_ssl):
    pw_digest = hashlib.sha256(str(account["password"]).encode("utf-8")).hexdigest()
    return (account["name"], account["host"], port, account["user"], use_ssl, pw_digest)


def _load_cached_accounts():
    global _ACCOUNTS_CACHE_KEY, _ACCOUNTS_CACHE_VALUE
    path = ACCOUNTS_PATH
    load_fn = getattr(worker, "load_accounts", None)
    if _REAL_LOAD_ACCOUNTS is None or load_fn is not _REAL_LOAD_ACCOUNTS:
        return load_fn(path)
    with _ACCOUNTS_CACHE_LOCK:
        st = os.stat(path)
        cache_key = (path, st.st_mtime_ns, st.st_size)
        if _ACCOUNTS_CACHE_KEY == cache_key and _ACCOUNTS_CACHE_VALUE is not None:
            return _ACCOUNTS_CACHE_VALUE
        accounts = load_fn(path)
        _ACCOUNTS_CACHE_KEY = cache_key
        _ACCOUNTS_CACHE_VALUE = accounts
        return accounts


def _load_account(identity):
    try:
        accounts = _load_cached_accounts()
    except Exception:
        raise UpstreamError("could not load IMAP account configuration")
    for account in accounts:
        if account.get("name") == identity["account"]:
            if not account.get("host") or not account.get("user") or not account.get("password"):
                raise UpstreamError("IMAP account configuration is incomplete")
            return account
    raise IdentityMismatch("email account is not configured")


@contextmanager
def _imap_session(metadata):
    """Open a read-only IMAP mailbox session with before-and-after UIDVALIDITY checks."""
    identity = worker._email_identity_from_metadata(metadata)
    if identity is None:
        raise IdentityMismatch("email identity is incomplete")
    account = _load_account(identity)
    try:
        port = int(account.get("port") or 993)
    except (TypeError, ValueError):
        raise UpstreamError("IMAP account configuration is invalid")
    use_ssl = worker.parse_bool(account.get("ssl"), True)
    use_pool = _use_pool()
    pool_key = _pool_key_for_account(account, port, use_ssl) if use_pool else None

    ctx = client = None
    entered = False
    if use_pool:
        while True:
            now = time.monotonic()
            expired = []
            candidate = None
            with _IMAP_POOL_LOCK:
                bucket = _IMAP_POOL.get(pool_key)
                if bucket:
                    fresh = []
                    for item in bucket:
                        if _POOL_IDLE_TTL_SECONDS <= 0 or now - item[0] > _POOL_IDLE_TTL_SECONDS:
                            expired.append(item)
                        else:
                            fresh.append(item)
                    if fresh:
                        candidate = fresh.pop()
                        if fresh:
                            _IMAP_POOL[pool_key] = fresh
                        else:
                            _IMAP_POOL.pop(pool_key, None)
                    else:
                        _IMAP_POOL.pop(pool_key, None)
            for _ts, exp_client, exp_ctx, exp_entered in expired:
                _close_imap_connection(exp_ctx, exp_client, exp_entered)
            if candidate is None:
                break
            _ts, cand_client, cand_ctx, cand_entered = candidate
            try:
                cand_client.noop()
            except Exception:
                _close_imap_connection(cand_ctx, cand_client, cand_entered)
                continue
            ctx, client, entered = cand_ctx, cand_client, cand_entered
            break

    if client is None:
        try:
            ctx = worker.open_imap_client(
                account["host"], port, ssl=use_ssl,
                timeout=worker.IMAP_TIMEOUT_SECONDS,
            )
            client = ctx
            if hasattr(ctx, "__enter__"):
                client = ctx.__enter__()
                entered = True
            client.login(account["user"], account["password"])
        except SourceError:
            _close_imap_connection(ctx, client, entered)
            raise
        except BaseException as exc:
            _close_imap_connection(ctx, client, entered)
            if isinstance(exc, Exception):
                raise UpstreamError("IMAP fetch failed")
            raise

    reusable = False
    try:
        selected = client.select_folder(identity["folder"], readonly=True)
        if not worker._same_uidvalidity(_selected_uidvalidity(selected), identity["uidvalidity"]):
            raise IdentityMismatch("UIDVALIDITY mismatch")
        yield client, identity
        selected = client.select_folder(identity["folder"], readonly=True)
        if not worker._same_uidvalidity(_selected_uidvalidity(selected), identity["uidvalidity"]):
            raise IdentityMismatch("UIDVALIDITY mismatch")
        reusable = True
    except (SourceError, _BodyStructureFallback):
        raise
    except Exception:
        raise UpstreamError("IMAP fetch failed")
    finally:
        if use_pool and reusable:
            now = time.monotonic()
            to_close = []
            with _IMAP_POOL_LOCK:
                bucket = _IMAP_POOL.setdefault(pool_key, [])
                fresh = []
                for item in bucket:
                    if _POOL_IDLE_TTL_SECONDS <= 0 or now - item[0] > _POOL_IDLE_TTL_SECONDS:
                        to_close.append(item)
                    else:
                        fresh.append(item)
                if len(fresh) < _POOL_MAX_IDLE_PER_KEY:
                    fresh.append((now, client, ctx, entered))
                else:
                    to_close.append((now, client, ctx, entered))
                _IMAP_POOL[pool_key] = fresh
            for _ts, old_client, old_ctx, old_entered in to_close:
                _close_imap_connection(old_ctx, old_client, old_entered)
        else:
            _close_imap_connection(ctx, client, entered)


def _fetch_uid_data(fetched, uid):
    data = None
    if isinstance(fetched, dict):
        data = fetched.get(uid)
        if data is None:
            data = fetched.get(str(uid))
    if not isinstance(data, dict):
        raise SourceNotFound("message not found in mailbox")
    return data


def _lookup_fetch_item(data, *candidates):
    for key in candidates:
        if key in data:
            return data[key]
    normalized = {
        (k.decode("latin-1") if isinstance(k, bytes) else str(k)).strip().upper()
        for k in candidates
    }
    for key, value in data.items():
        key_text = (key.decode("latin-1") if isinstance(key, bytes) else str(key)).strip().upper()
        if key_text in normalized:
            return value
    return None


def _verify_message_id_header(raw_header, expected_message_id):
    if isinstance(raw_header, str):
        raw_header = raw_header.encode("utf-8", errors="ignore")
    header_msg = email.message_from_bytes(raw_header)
    if worker.normalize_message_id(header_msg.get("Message-ID")) != expected_message_id:
        raise IdentityMismatch("Message-ID mismatch")


def _fetch_original_in_session(client, identity):
    """Fetch bounded raw RFC822 bytes on an already-selected IMAP client."""
    uid = identity["uid"]
    sizes = client.fetch([uid], ["RFC822.SIZE"])
    size = sizes.get(uid, {}).get(b"RFC822.SIZE")
    if size is None:
        size = sizes.get(uid, {}).get("RFC822.SIZE")
    if size is None:
        raise SourceNotFound("message size unavailable")
    if int(size) > MAX_ORIGINAL_BYTES:
        raise SourceTooLarge("original message exceeds size limit")
    fetched = client.fetch([uid], worker.BODY_FETCH_ITEMS)
    data = _fetch_uid_data(fetched, uid)
    raw = _lookup_fetch_item(data, b"RFC822", "RFC822")
    if raw is None:
        raise SourceNotFound("message not found in mailbox")
    if isinstance(raw, str):
        raw = raw.encode("utf-8", errors="ignore")
    if len(raw) > MAX_ORIGINAL_BYTES:
        raise SourceTooLarge("original message exceeds size limit")
    return raw


def _parse_verified_original(raw, expected_message_id):
    msg = email.message_from_bytes(raw)
    if worker.normalize_message_id(msg.get("Message-ID")) != expected_message_id:
        raise IdentityMismatch("Message-ID mismatch")
    return msg


def fetch_original(metadata):
    """Fetch and identity-check the original RFC822 bytes; return (bytes, msg)."""
    with _imap_session(metadata) as (client, identity):
        raw = _fetch_original_in_session(client, identity)
    msg = _parse_verified_original(raw, identity["message_id"])
    return raw, msg


def _bs_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("latin-1")
    if isinstance(value, str):
        return value
    raise _BodyStructureFallback("unexpected non-scalar BODYSTRUCTURE value")


def _parse_nonneg_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, bytes):
        value = value.decode("latin-1", errors="ignore")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _parse_bs_params(raw_params):
    if raw_params is None:
        return {}
    if not isinstance(raw_params, (list, tuple)) or len(raw_params) % 2 != 0:
        raise _BodyStructureFallback("malformed BODYSTRUCTURE parameter list")
    if not raw_params:
        return {}
    pairs = []
    for i in range(0, len(raw_params), 2):
        key = _bs_text(raw_params[i])
        val = _bs_text(raw_params[i + 1])
        pairs.append((key, val))
    decoded = email_utils.decode_params([("", "")] + pairs)[1:]
    result = {}
    for key, val in decoded:
        if isinstance(val, tuple):
            text = email_utils.unquote(email_utils.collapse_rfc2231_value(val))
        else:
            text = email_utils.unquote(str(val))
        result[key.lower()] = text
    return result


_EXACT_SIZE_ENCODINGS = frozenset({"", "7bit", "8bit", "binary"})


def _estimate_decoded_size(encoded_octets, encoding):
    if (encoding or "").strip().lower() == "base64":
        return (encoded_octets * 3) // 4
    return encoded_octets


def _max_encoded_bytes_for(limit, encoding):
    cte = (encoding or "").strip().lower()
    if cte == "base64":
        raw_b64 = ((limit + 2) // 3) * 4
        # Allow CRLF line wrapping as short as 16 base64 chars plus framing whitespace.
        return raw_b64 + ((raw_b64 + 15) // 16) * 2 + 16
    if cte == "quoted-printable":
        raw_qp = limit * 3
        # Allow soft line breaks (=\r\n) as short as 32 chars plus framing whitespace.
        return raw_qp + ((raw_qp + 31) // 32) * 3 + 16
    if cte in ("x-uuencode", "uuencode", "uue", "x-uue"):
        raw_uu = ((limit + 2) // 3) * 4
        lines = (limit + 44) // 45
        return raw_uu + lines * 3 + 512
    return limit


def _walk_bodystructure(node, section="", attachments=None):
    if attachments is None:
        attachments = []
    if not isinstance(node, (list, tuple)) or len(node) < 2:
        raise _BodyStructureFallback("malformed BODYSTRUCTURE node")

    if isinstance(node[0], list):
        for idx, child in enumerate(node[0], start=1):
            child_section = f"{section}.{idx}" if section else str(idx)
            _walk_bodystructure(child, child_section, attachments)
        return attachments

    if len(node) < 7:
        raise _BodyStructureFallback("incomplete single-part BODYSTRUCTURE")

    media_type = _bs_text(node[0]).strip().lower()
    media_subtype = _bs_text(node[1]).strip().lower()
    if not media_type or not media_subtype:
        raise _BodyStructureFallback("missing media type in BODYSTRUCTURE")
    if media_type == "message" and media_subtype == "rfc822":
        raise _BodyStructureFallback("nested message/rfc822 requires full-message fallback")

    body_params = _parse_bs_params(node[2])
    encoding = _bs_text(node[5]).strip().lower()
    encoded_octets = _parse_nonneg_int(node[6])
    if encoded_octets is None:
        raise _BodyStructureFallback("invalid body size in BODYSTRUCTURE")

    disp_idx = 9 if media_type == "text" else 8
    disp_type = ""
    disp_params = {}
    if len(node) > disp_idx and node[disp_idx] is not None:
        disp = node[disp_idx]
        if not isinstance(disp, (list, tuple)) or len(disp) < 2:
            raise _BodyStructureFallback("malformed disposition in BODYSTRUCTURE")
        disp_type = _bs_text(disp[0]).strip().lower()
        disp_params = _parse_bs_params(disp[1])

    filename = disp_params.get("filename") or body_params.get("name") or ""
    if "attachment" not in disp_type and not filename:
        return attachments

    name = worker.decode_header_value(filename) if filename else ""
    name = worker.sanitize_str(name).strip()
    if not name:
        name = f"attachment-{len(attachments)}"

    size_exact = encoding in _EXACT_SIZE_ENCODINGS
    exact_size = encoded_octets if size_exact else None
    estimated_size = None if size_exact else _estimate_decoded_size(encoded_octets, encoding)
    attachments.append({
        "index": len(attachments),
        "section": section or "1",
        "name": name,
        "size": exact_size,
        "size_exact": size_exact,
        "estimated_size": estimated_size,
        "encoded_size": encoded_octets,
        "encoding": encoding,
        "content_type": f"{media_type}/{media_subtype}",
    })
    return attachments


def _decode_section_payload(raw, encoding):
    if raw is None:
        return b""
    if isinstance(raw, str):
        raw = raw.encode("utf-8", errors="ignore")
    cte = (encoding or "").strip().lower()
    if cte == "quoted-printable":
        return quopri.decodestring(raw)
    if cte == "base64":
        compact = b"".join(raw.split())
        if not compact:
            return b""
        pad = (-len(compact)) % 4
        if pad:
            compact += b"=" * pad
        try:
            return base64.b64decode(compact)
        except (ValueError, binascii.Error):
            return raw
    if cte in ("x-uuencode", "uuencode", "uue", "x-uue"):
        msg = email.message.Message()
        msg["Content-Transfer-Encoding"] = cte
        msg.set_payload(raw.decode("latin-1"))
        decoded = msg.get_payload(decode=True)
        return decoded if isinstance(decoded, bytes) else raw
    return raw


def _fetch_verified_bodystructure(client, identity):
    uid = identity["uid"]
    fetched = client.fetch([uid], ATTACHMENT_META_FETCH_ITEMS)
    data = _fetch_uid_data(fetched, uid)
    raw_header = _lookup_fetch_item(
        data,
        b"BODY[HEADER.FIELDS (MESSAGE-ID)]",
        "BODY[HEADER.FIELDS (MESSAGE-ID)]",
        b"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]",
        "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]",
    )
    if raw_header is None:
        raise _BodyStructureFallback("Message-ID header not returned")
    _verify_message_id_header(raw_header, identity["message_id"])
    bodystructure = _lookup_fetch_item(data, b"BODYSTRUCTURE", "BODYSTRUCTURE")
    if bodystructure is None:
        raise _BodyStructureFallback("BODYSTRUCTURE not returned")
    return _walk_bodystructure(bodystructure)


def _attachment_list_entry(item):
    entry = {
        "index": item["index"],
        "name": item["name"],
        "size": item["size"],
        "size_exact": item["size_exact"],
    }
    if not item["size_exact"]:
        entry["estimated_size"] = item["estimated_size"]
        entry["encoded_size"] = item["encoded_size"]
    return entry


def fetch_attachments_list(metadata):
    """Return {"attachments": [...]} using BODYSTRUCTURE when available."""
    fallback_raw = None
    with _imap_session(metadata) as (client, identity):
        try:
            entries = _fetch_verified_bodystructure(client, identity)
        except _BodyStructureFallback:
            fallback_raw = _fetch_original_in_session(client, identity)
    if fallback_raw is not None:
        msg = _parse_verified_original(fallback_raw, identity["message_id"])
        return attachments_payload(msg)
    return {"attachments": [_attachment_list_entry(item) for item in entries]}


def fetch_attachment(metadata, index):
    """Fetch and decode a single attachment by index; return (content_type, name, payload)."""
    fallback_raw = None
    with _imap_session(metadata) as (client, identity):
        try:
            entries = _fetch_verified_bodystructure(client, identity)
        except _BodyStructureFallback:
            fallback_raw = _fetch_original_in_session(client, identity)
        else:
            if index >= len(entries):
                raise SourceNotFound("attachment not found")
            entry = entries[index]
            max_wire = _max_encoded_bytes_for(MAX_ATTACHMENT_BYTES, entry["encoding"])
            if entry["encoded_size"] > max_wire:
                raise SourceTooLarge("attachment exceeds size limit")
            section = entry["section"]
            fetch_item = f"BODY.PEEK[{section}]"
            fetched = client.fetch([identity["uid"]], [fetch_item])
            data = _fetch_uid_data(fetched, identity["uid"])
            raw_section = _lookup_fetch_item(
                data,
                f"BODY[{section}]".encode("ascii"),
                f"BODY[{section}]",
                fetch_item.encode("ascii"),
                fetch_item,
            )
            if raw_section is None:
                raise SourceNotFound("attachment not found")
            if isinstance(raw_section, str):
                raw_section = raw_section.encode("utf-8", errors="ignore")
            if len(raw_section) > max_wire:
                raise SourceTooLarge("attachment exceeds size limit")
            payload = _decode_section_payload(raw_section, entry["encoding"])
            if len(payload) > MAX_ATTACHMENT_BYTES:
                raise SourceTooLarge("attachment exceeds size limit")
            return entry["content_type"] or "application/octet-stream", entry["name"], payload
    msg = _parse_verified_original(fallback_raw, identity["message_id"])
    selected = _attachment_parts(msg, target_index=index)
    if not selected:
        raise SourceNotFound("attachment not found")
    part, name, payload = selected[0]
    if len(payload) > MAX_ATTACHMENT_BYTES:
        raise SourceTooLarge("attachment exceeds size limit")
    try:
        content_type = part.get_content_type() or "application/octet-stream"
    except Exception:
        content_type = "application/octet-stream"
    return content_type, name, payload


def _iter_attachment_parts(msg):
    """Yield (index, part, decoded_name) for attachment parts without decoding payloads."""
    index = 0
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
            name = f"attachment-{index}"
        yield index, part, name
        index += 1


def _decode_message_part(part):
    try:
        payload = part.get_payload(decode=True)
    except Exception:
        payload = None
    if payload is None:
        return b""
    if isinstance(payload, str):
        return payload.encode("utf-8", errors="ignore")
    return payload


def _attachment_parts(msg, target_index=None):
    """Return [(part, decoded_name, decoded_bytes)] for all attachments or a single target_index."""
    if target_index is not None:
        for index, part, name in _iter_attachment_parts(msg):
            if index == target_index:
                return [(part, name, _decode_message_part(part))]
        return []
    return [
        (part, name, _decode_message_part(part))
        for _index, part, name in _iter_attachment_parts(msg)
    ]


def attachments_payload(msg):
    return {
        "attachments": [
            {
                "index": index,
                "name": name,
                "size": len(_decode_message_part(part)),
                "size_exact": True,
            }
            for index, part, name in _iter_attachment_parts(msg)
        ]
    }


class SourceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "EmailSource/1.0"

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        logger.debug("%s - %s", self.address_string(), format % args)

    # -- helpers ---------------------------------------------------------
    def _has_unconsumed_body(self):
        # Bodies are never read here, so only an absent or zero length is safe.
        if self.headers.get_all("Transfer-Encoding"):
            return True
        lengths = [v.strip() for v in self.headers.get_all("Content-Length") or []]
        return lengths not in ([], ["0"])

    def _send_json(self, status, payload, extra_headers=None, close=False):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        if close or self._has_unconsumed_body():
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_bytes(self, status, body, content_type, extra_headers=None, close=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        if close or self._has_unconsumed_body():
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authorized(self):
        if is_authorized(self.headers.get("Authorization")):
            return True
        self._send_json(
            401,
            {"error": "unauthorized"},
            {"WWW-Authenticate": "Bearer"},
            close=True,
        )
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
                self._send_json(200, fetch_attachments_list(metadata))
            elif len(segments) == 4 and segments[0] == "emails" and segments[2] == "attachments":
                index = _parse_attachment_index(segments[3])
                _memory_id, metadata = self._resolve_active(segments[1])
                content_type, name, payload = fetch_attachment(metadata, index)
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
        self._send_json(
            405,
            {"error": "method not allowed"},
            {"Allow": "GET"},
            close=True,
        )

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
        close_pooled_connections()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

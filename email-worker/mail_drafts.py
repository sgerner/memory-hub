"""IMAP draft storage and reviewed-version SMTP sending for one email account.

This module is deliberately small and transport-only: authentication and
idempotency (``request_id`` handling) are implemented by the caller/gateway,
and this class performs no approvals of its own.  The three public methods
mirror the gateway contract:

* ``draft(to, subject, body, reply_identity=None, draft_id=None)``
  -> ``{"draft_id": str, "version": str}``
* ``preview(draft_id)``
  -> ``{"to": str, "subject": str, "body": str, "version": str,
  "draft_id": str}``
* ``send(draft_id, version)`` -> ``{"status": "sent", "draft_id": str,
  "version": str}`` (plus ``"draft_deleted": False`` only when the sent
  draft could not be removed from the mailbox afterwards).

Safety properties
-----------------
* Drafts are stored only in the account's Drafts folder (discovered via
  SPECIAL-USE ``\\Drafts`` or configured explicitly), appended with the
  ``\\Draft`` flag.  The UID of the appended message is taken from the
  UIDPLUS ``APPENDUID`` response when the server provides one, otherwise
  the new message is located by its unique Message-ID.
* ``draft_id`` is an opaque token encoding a stable managed-draft UUID,
  the Drafts folder name, its UIDVALIDITY and the current UID.  A token
  naming any other folder is rejected, and the stored message must carry
  matching ``X-MemoryHub-Draft-Id`` / ``X-MemoryHub-Draft-Version``
  headers.  A pre-existing message that this class did not create (for
  example a draft written by another mail client) therefore cannot be
  previewed, edited or sent through this API.
* ``version`` is a SHA-256 hash of the canonical draft content
  (recipient, subject, body and reply threading).  ``preview`` recomputes
  it from the stored message; ``send`` refuses to touch SMTP unless the
  caller-supplied version matches the stored draft exactly.  The message
  actually sent is then rebuilt from the fetched fields - never taken
  from raw stored bytes - so smuggled headers (e.g. an injected ``Bcc``)
  are dropped and the envelope is exactly one configured sender and the
  single reviewed recipient.  There is no API here to send arbitrary
  content: ``send`` accepts only a ``draft_id`` and ``version``.
* Editing a draft is a safe replace: the new version is appended and
  verified first, and only then is the old message removed (flagged
  ``\\Deleted`` and expunged by UID via UIDPLUS).  If the append or the
  verification fails, the previous draft is untouched.  Editing with
  identical content is a no-op.
* After a successful SMTP submission the stored draft is deleted.  If
  SMTP fails or refuses the recipient, the draft is left intact.  If SMTP
  succeeded but the IMAP cleanup fails, ``send`` still reports success
  (with ``draft_deleted: False``) rather than provoking a duplicate send
  by reporting failure.

Account configuration
---------------------
The account is the same dict used by ``ingest_emails`` (one entry of
``email-worker/accounts.json``), with optional SMTP additions:

IMAP (existing keys):
  ``name``        account name (used to bound reply identities)
  ``host``        IMAP host (required)
  ``port``        IMAP port, default 993
  ``ssl``         truthy default True (aliases: ``imap_ssl``, ``use_ssl``)
  ``user``        IMAP user (required)
  ``password``    IMAP password (required)

Drafts / SMTP (new, all optional except ``smtp_host`` when sending):
  ``drafts_folder``   explicit Drafts folder name; when absent the
                      folder is discovered via SPECIAL-USE ``\\Drafts``,
                      then by folder name (``Drafts``, ``[Gmail]/Drafts``,
                      ``INBOX.Drafts`` ...).
  ``from_address``    sender address for drafts and sending.  When absent,
                      a valid ``smtp_user``/``user`` address is used.
                      (Aliases: ``from``, ``sender``, ``from_email``.)
  ``smtp_host``       SMTP host (required for ``send``; alias
                      ``smtp_server``).  A nested ``smtp`` dict with the
                      same keys is also honoured.
  ``smtp_port``       default 587 for STARTTLS, 465 for implicit TLS.
  ``smtp_security``   ``"starttls"`` (default) or ``"ssl"`` (implicit
                      TLS).  Plain SMTP is rejected: submission must use
                      TLS, matching the gateway's provider gate.
  ``smtp_user``       default ``user``; ``smtp_password`` default
                      ``password``.  Login is used when a user is set.
  ``smtp_timeout``    seconds (alias ``timeout``/``imap_timeout``);
                      default is the worker IMAP timeout (30s).

Errors raise :class:`DraftError` subclasses carrying ``status`` (HTTP
status) and ``detail`` attributes so the gateway can render
``{"detail": ...}`` JSON.  Upstream messages are sanitised: passwords and
raw server banners are never included.
"""

import base64
import hashlib
import hmac
import imaplib
import json
import logging
import re
import smtplib
import ssl
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.headerregistry import Address
from email.mime.text import MIMEText
from email.parser import BytesParser
from email.utils import formatdate, getaddresses

try:  # Reuse the ingestion worker's helpers when running inside email-worker.
    import ingest_emails as worker
except Exception:  # pragma: no cover - exercised only outside email-worker
    worker = None

try:
    from imapclient import IMAPClient
    from imapclient.exceptions import IMAPClientError
except Exception:  # pragma: no cover - imapclient is a hard dependency normally
    IMAPClient = None
    IMAPClientError = Exception

logger = logging.getLogger(__name__)

SMTP = smtplib.SMTP
SMTP_SSL = smtplib.SMTP_SSL

__all__ = [
    "Drafts",
    "DraftError",
    "DraftValidationError",
    "DraftNotFound",
    "DraftConflict",
    "DraftConfigError",
    "DraftUpstreamError",
    "SubmissionNotStarted",
]

_DRAFT_ID_PREFIX = "mh-draft-v1."
_DRAFT_ID_MAX_LENGTH = 1024
_STABLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
_APPENDUID_RE = re.compile(r"APPENDUID\s+(\d+)\s+(\d+)", re.IGNORECASE)
_MESSAGE_ID_ANGLE_RE = re.compile(r"<([^<>\s]+)>")


class DraftError(Exception):
    """Base error with an HTTP ``status`` and a safe ``detail`` message."""

    status = 500

    def __init__(self, detail, status=None):
        super().__init__(detail)
        self.detail = str(detail)
        if status is not None:
            self.status = status


class DraftValidationError(DraftError, ValueError):
    status = 400


class DraftNotFound(DraftError, LookupError):
    status = 404


class DraftConflict(DraftError):
    status = 409


class DraftConfigError(DraftError):
    status = 500


class DraftUpstreamError(DraftError, RuntimeError):
    status = 502


class SubmissionNotStarted(DraftUpstreamError):
    """SMTP failed before the first attempt to submit message data."""


# --------------------------------------------------------------------------
# Small shared helpers (worker-backed when available, local fallbacks else)
# --------------------------------------------------------------------------

def _sanitize_label(value):
    text = str(value or "").replace("\r", " ").replace("\n", " ").replace("\x00", "").strip()
    return text[:128] or "email account"


def _parse_bool(value, default=True):
    if worker is not None and hasattr(worker, "parse_bool"):
        try:
            return bool(worker.parse_bool(value, default))
        except Exception:
            pass
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "ssl", "ssl/tls"}:
        return True
    if text in {"0", "false", "no", "off", "plain", "starttls"}:
        return False
    return default


def _normalize_message_id(value):
    if worker is not None and hasattr(worker, "normalize_message_id"):
        return worker.normalize_message_id(value)
    text = str(value or "").replace("\x00", "").strip()
    if not text:
        return ""
    match = _MESSAGE_ID_ANGLE_RE.search(text)
    if match:
        return match.group(1).strip()
    text = re.sub(r"\(.*?\)", " ", text).strip()
    tokens = text.split()
    return tokens[0].strip("<>,;\"'") if tokens else ""


def _normalize_message_ids(value):
    if worker is not None and hasattr(worker, "normalize_message_ids"):
        return worker.normalize_message_ids(value)
    text = str(value or "")
    ids = _MESSAGE_ID_ANGLE_RE.findall(text)
    if not ids:
        ids = [token.strip("<>,;\"'") for token in re.sub(r"\(.*?\)", " ", text).split()]
    seen = []
    for mid in ids:
        mid = mid.strip()
        if mid and mid not in seen:
            seen.append(mid)
    return seen


def _same_uidvalidity(left, right):
    a = str(left or "").strip()
    b = str(right or "").strip()
    if a.isdigit() and b.isdigit():
        return int(a) == int(b)
    return a == b


def _validate_host(host, port):
    """Validate a mail host for connection (worker SSRF checks when present)."""
    if worker is not None and hasattr(worker, "validate_imap_host"):
        return worker.validate_imap_host(host, port)
    raw = str(host or "").strip()
    unwrapped = raw[1:-1].strip() if raw.startswith("[") and raw.endswith("]") else raw
    if not unwrapped or any(ch.isspace() for ch in unwrapped) or "://" in unwrapped or "/" in unwrapped:
        raise DraftConfigError("mail host is not configured correctly")
    return unwrapped


_REAL_VALIDATE_HOST = _validate_host


def _validate_single_address(value, field="to"):
    """Return a bare addr-spec (exactly one address, no display name), or raise 400."""
    if not isinstance(value, str):
        raise DraftValidationError(f"{field} must be a single email address string")
    text = value.strip()
    if not text or "\r" in text or "\n" in text or "\x00" in text:
        raise DraftValidationError(f"{field} must be a single email address string")
    if "," in text or ";" in text:
        raise DraftValidationError(f"{field} must be a single email address")
    if len(text) > 320:
        raise DraftValidationError(f"{field} address is too long")
    parsed = getaddresses([text])
    if len(parsed) != 1:
        raise DraftValidationError(f"{field} must be a single email address")
    display, addr = parsed[0]
    addr = str(addr or "").strip()
    # Bare address only: a display name, comment or angle-bracket form is
    # not a single addr-spec (mirrors the gateway's other mail provider).
    if display.strip() or addr != text:
        raise DraftValidationError(f"{field} must be a single email address")
    if not addr or any(ch.isspace() or ord(ch) < 32 for ch in addr):
        raise DraftValidationError(f"{field} must be a single email address")
    try:
        return Address(addr_spec=addr).addr_spec
    except Exception:
        raise DraftValidationError(f"{field} must be a single email address") from None


def _compute_version(to_addr, subject, body, reply_message_id):
    canonical = {
        "v": 1,
        "to": to_addr,
        "subject": subject,
        "body": body,
        "in_reply_to": reply_message_id or "",
        "references": [reply_message_id] if reply_message_id else [],
    }
    payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _encode_draft_id(stable_id, folder, uidvalidity, uid):
    payload = {
        "v": 1,
        "id": stable_id,
        "folder": folder,
        "uidvalidity": str(uidvalidity),
        "uid": int(uid),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return _DRAFT_ID_PREFIX + token


def _decode_draft_id(value):
    if not isinstance(value, str):
        raise DraftValidationError("draft_id must be a string")
    text = value.strip()
    if not text or len(text) > _DRAFT_ID_MAX_LENGTH or not text.startswith(_DRAFT_ID_PREFIX):
        raise DraftValidationError("draft_id is invalid")
    token = text[len(_DRAFT_ID_PREFIX):]
    if not token:
        raise DraftValidationError("draft_id is invalid")
    token += "=" * (-len(token) % 4)
    try:
        raw = base64.b64decode(token.encode("ascii"), altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise DraftValidationError("draft_id is invalid") from None
    if not isinstance(payload, dict):
        raise DraftValidationError("draft_id is invalid")
    stable_id = payload.get("id")
    folder = payload.get("folder")
    uidvalidity = payload.get("uidvalidity")
    uid = payload.get("uid")
    if payload.get("v") != 1:
        raise DraftValidationError("draft_id is invalid")
    if not isinstance(stable_id, str) or not _STABLE_ID_RE.match(stable_id):
        raise DraftValidationError("draft_id is invalid")
    if not isinstance(folder, str) or not folder.strip() or len(folder) > 256 or "\r" in folder or "\n" in folder:
        raise DraftValidationError("draft_id is invalid")
    if isinstance(uidvalidity, bool) or uidvalidity is None or not str(uidvalidity).strip():
        raise DraftValidationError("draft_id is invalid")
    if isinstance(uid, bool):
        raise DraftValidationError("draft_id is invalid")
    try:
        uid_int = int(uid)
    except (TypeError, ValueError):
        raise DraftValidationError("draft_id is invalid") from None
    if uid_int <= 0:
        raise DraftValidationError("draft_id is invalid")
    return {
        "v": 1,
        "id": stable_id,
        "folder": folder.strip(),
        "uidvalidity": str(uidvalidity).strip(),
        "uid": uid_int,
    }


def _parse_append_uid(result, expected_uidvalidity):
    """Extract the UID from a UIDPLUS APPENDUID response, if present."""
    if isinstance(result, bool):
        return None
    if isinstance(result, int):
        return result if result > 0 else None
    if isinstance(result, (list, tuple)) and len(result) == 2:
        validity, uid = result
        try:
            if expected_uidvalidity and not _same_uidvalidity(validity, expected_uidvalidity):
                return None
            uid_int = int(uid)
            return uid_int if uid_int > 0 else None
        except (TypeError, ValueError):
            return None
    if isinstance(result, bytes):
        text = result.decode("utf-8", errors="ignore")
    else:
        text = str(result or "")
    match = _APPENDUID_RE.search(text)
    if not match:
        return None
    validity, uid = match.group(1), match.group(2)
    if expected_uidvalidity and not _same_uidvalidity(validity, expected_uidvalidity):
        return None
    uid_int = int(uid)
    return uid_int if uid_int > 0 else None


# --------------------------------------------------------------------------
# Drafts
# --------------------------------------------------------------------------

class Drafts:
    """Create, preview/edit and send exactly-reviewed drafts for one account.

    Instances hold only the account dict; every method opens its own IMAP
    connection, so one instance is safe to reuse sequentially.  No global
    state is kept between calls.
    """

    def __init__(self, account):
        if not isinstance(account, dict):
            raise DraftValidationError("account must be a dict")
        self.account = dict(account)
        if isinstance(self.account.get("smtp"), dict):
            self.account["smtp"] = dict(self.account["smtp"])
        self._account_name = _sanitize_label(self.account.get("name"))

    # -- configuration helpers -------------------------------------------

    def _cfg(self, *keys):
        for key in keys:
            if key in self.account:
                value = self.account[key]
                if value is not None and value != "":
                    return value
        return None

    def _smtp_cfg(self, *keys):
        section = self.account.get("smtp")
        if isinstance(section, dict):
            for key in keys:
                if key in section:
                    value = section[key]
                    if value is not None and value != "":
                        return value
        for key in keys:
            if key in self.account:
                value = self.account[key]
                if value is not None and value != "":
                    return value
        return None

    def _int_setting(self, value, default, label, minimum=1, maximum=65535):
        if value is None or value == "":
            return default
        if isinstance(value, bool):
            raise DraftConfigError(f"{label} configuration is invalid")
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise DraftConfigError(f"{label} configuration is invalid") from None
        if not minimum <= number <= maximum:
            raise DraftConfigError(f"{label} configuration is invalid")
        return number

    def _timeout_setting(self, *keys):
        value = self._cfg(*keys)
        if value is None:
            value = self._smtp_cfg(*keys) if "smtp_timeout" in keys else None
        if value is None or value == "":
            if worker is not None and hasattr(worker, "IMAP_TIMEOUT_SECONDS"):
                try:
                    return float(worker.IMAP_TIMEOUT_SECONDS)
                except (TypeError, ValueError):
                    pass
            return 30.0
        if isinstance(value, bool):
            raise DraftConfigError("timeout configuration is invalid")
        try:
            timeout = float(value)
        except (TypeError, ValueError):
            raise DraftConfigError("timeout configuration is invalid") from None
        if timeout <= 0:
            raise DraftConfigError("timeout configuration is invalid")
        return timeout

    def _imap_error_message(self, exc):
        if worker is not None and hasattr(worker, "sanitize_worker_error"):
            try:
                message = worker.sanitize_worker_error(self._account_name, exc)
                return message.replace("IMAP sync failed", "IMAP operation failed")
            except Exception:
                pass
        return f"IMAP operation failed for account: {self._account_name}"

    # -- IMAP plumbing -----------------------------------------------------

    @contextmanager
    def _imap(self):
        host_value = self._cfg("host", "imap_host", "imap_server")
        user_value = self._cfg("user", "imap_user", "username")
        password = self.account.get("password")
        if password is None or password == "":
            password = self._cfg("imap_password")
        if not host_value or not str(host_value).strip() or not user_value or not str(user_value).strip() \
                or password is None or password == "":
            raise DraftConfigError("IMAP account configuration is incomplete")
        host = str(host_value).strip()
        user = str(user_value).strip()
        port = self._int_setting(self._cfg("port", "imap_port"), 993, "IMAP port")
        ssl_value = None
        for key in ("ssl", "imap_ssl", "use_ssl"):
            if key in self.account and self.account[key] is not None and self.account[key] != "":
                ssl_value = self.account[key]
                break
        use_ssl = _parse_bool(ssl_value, True)
        timeout = self._timeout_setting("imap_timeout", "timeout")
        factory = IMAPClient
        if factory is None and worker is not None:
            factory = getattr(worker, "IMAPClient", None)
        if factory is None:
            raise DraftConfigError("IMAP client is unavailable")
        open_client = getattr(worker, "open_imap_client", None) if worker is not None else None
        validator = None if _validate_host is _REAL_VALIDATE_HOST else _validate_host
        ctx = None
        client = None
        try:
            if callable(open_client):
                ctx = open_client(
                    host, port, ssl=use_ssl, timeout=timeout,
                    client_factory=factory, validator=validator)
            else:
                validated_host = _validate_host(host, port)
                ctx = factory(validated_host, port=port, ssl=use_ssl, timeout=timeout)
            client = ctx.__enter__()
            client.login(user, password)
        except DraftError:
            raise
        except Exception as exc:
            logger.warning("IMAP connect failed for account %s (%s)",
                           self._account_name, type(exc).__name__)
            if ctx is not None:
                try:
                    ctx.__exit__(None, None, None)
                except Exception:
                    pass
            raise DraftUpstreamError(self._imap_error_message(exc)) from None
        try:
            yield client
        except DraftError:
            raise
        except Exception as exc:
            logger.warning("IMAP operation failed for account %s (%s)",
                           self._account_name, type(exc).__name__)
            raise DraftUpstreamError(self._imap_error_message(exc)) from None
        finally:
            try:
                ctx.__exit__(None, None, None)
            except Exception:
                try:
                    client.shutdown()
                except Exception:
                    pass

    def _discover_drafts_folder(self, client):
        configured = self._cfg("drafts_folder", "draft_folder")
        entries = []
        for item in client.list_folders() or []:
            try:
                flags, delimiter, name = item
            except (TypeError, ValueError):
                continue
            if isinstance(name, bytes):
                name = name.decode("utf-8", errors="ignore")
            name = str(name or "")
            if not name:
                continue
            flag_set = set()
            for flag in flags or []:
                if isinstance(flag, bytes):
                    flag = flag.decode("ascii", "ignore")
                flag_set.add(str(flag).strip().lower())
            if "\\noselect" in flag_set:
                continue
            if isinstance(delimiter, bytes):
                delimiter = delimiter.decode("ascii", "ignore")
            entries.append((flag_set, str(delimiter or ""), name))

        if configured is not None and str(configured).strip():
            wanted = str(configured).strip()
            if "\r" in wanted or "\n" in wanted:
                raise DraftConfigError("configured drafts folder is invalid")
            for _flags, _delim, name in entries:
                if name == wanted:
                    return name
            for _flags, _delim, name in entries:
                if name.lower() == wanted.lower():
                    return name
            raise DraftConfigError("configured drafts folder was not found on the server")

        for flag_set, _delim, name in entries:
            if "\\drafts" in flag_set:
                return name
        for _flags, delimiter, name in entries:
            if delimiter:
                leaf = name.rsplit(delimiter, 1)[-1]
            else:
                leaf = re.split(r"[/.]", name)[-1]
            if leaf.strip().lower() in {"draft", "drafts"}:
                return name
        known = {name for _f, _d, name in entries}
        for candidate in ("Drafts", "[Gmail]/Drafts", "INBOX.Drafts", "INBOX/Drafts"):
            if candidate in known:
                return candidate
        raise DraftConfigError(
            "drafts folder was not found on the server; configure drafts_folder")

    @staticmethod
    def _selected_uidvalidity(selected):
        value = None
        if hasattr(selected, "get"):
            value = selected.get(b"UIDVALIDITY")
            if value is None:
                value = selected.get("UIDVALIDITY")
        if value is None and selected is not None:
            try:
                value = selected[b"UIDVALIDITY"]
            except Exception:
                value = None
        text = str(value or "").strip() if value is not None else ""
        if not text:
            raise DraftUpstreamError("IMAP folder selection did not report UIDVALIDITY")
        return text

    def _select_drafts_folder(self, client, folder, readonly):
        selected = client.select_folder(folder, readonly=readonly)
        return self._selected_uidvalidity(selected)

    # -- message construction / parsing ------------------------------------

    def _sender_address(self, required=False):
        # Explicit sender settings win; a present-but-invalid explicit value
        # is a configuration error rather than a silent fallback.
        explicit_keys = ("from_address", "from_addr", "from_email",
                         "sender_address", "sender", "from")
        for source in (self.account.get("smtp"), self.account):
            if not isinstance(source, dict):
                continue
            for key in explicit_keys:
                if key in source and source[key] is not None and source[key] != "":
                    try:
                        return _validate_single_address(str(source[key]).strip(), "from")
                    except DraftValidationError:
                        raise DraftConfigError("configured sender address is invalid") from None
        for key in ("smtp_user", "smtp_username", "user", "imap_user", "username"):
            for source in (self.account.get("smtp"), self.account):
                if not isinstance(source, dict) or key not in source:
                    continue
                candidate = source[key]
                if candidate is None or candidate == "":
                    continue
                text = str(candidate).strip()
                if "@" not in text:
                    continue
                try:
                    return _validate_single_address(text, "from")
                except DraftValidationError:
                    continue
        if required:
            raise DraftConfigError(
                "sender address is not configured; set from_address or use an email user")
        return ""

    @staticmethod
    def _build_message(*, to_addr, subject, body, sender, reply_message_id,
                       stable_id=None, version=None):
        message = MIMEText(body, "plain", "utf-8")
        if sender:
            message["From"] = sender
        message["To"] = to_addr
        message["Subject"] = subject
        message["Date"] = formatdate(datetime.now(timezone.utc).timestamp(), usegmt=True)
        domain = "memory-hub.invalid"
        if sender and "@" in sender:
            candidate_domain = sender.rsplit("@", 1)[-1].strip().strip("[]")
            if candidate_domain and all(ch.isalnum() or ch in ".-" for ch in candidate_domain):
                domain = candidate_domain
        message_id = f"{uuid.uuid4().hex}@{domain}"
        message["Message-ID"] = f"<{message_id}>"
        if reply_message_id:
            message["In-Reply-To"] = f"<{reply_message_id}>"
            message["References"] = f"<{reply_message_id}>"
        if stable_id is not None:
            message["X-MemoryHub-Draft-Id"] = stable_id
        if version is not None:
            message["X-MemoryHub-Draft-Version"] = version
        return message, message_id

    @staticmethod
    def _extract_text_body(msg):
        if msg.is_multipart():
            for part in msg.walk():
                if part.is_multipart():
                    continue
                if part.get_content_type() != "text/plain":
                    continue
                disposition = str(part.get("Content-Disposition", "") or "")
                if "attachment" in disposition.lower() or part.get_filename():
                    continue
                content = part.get_content()
                if isinstance(content, bytes):
                    charset = part.get_content_charset() or "utf-8"
                    return content.decode(charset, errors="replace")
                return str(content)
            raise DraftConflict("stored draft has no text body")
        if msg.get_content_type() != "text/plain":
            raise DraftConflict("stored draft is not a plain-text draft")
        content = msg.get_content()
        if isinstance(content, bytes):
            charset = msg.get_content_charset() or "utf-8"
            return content.decode(charset, errors="replace")
        return str(content)

    def _parse_managed(self, raw, expected_stable_id):
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        managed_id = str(msg.get("X-MemoryHub-Draft-Id") or "").strip()
        if not managed_id or not hmac.compare_digest(managed_id, str(expected_stable_id)):
            raise DraftConflict("message is not a managed draft")
        try:
            to_addr = _validate_single_address(str(msg.get("To") or ""), "to")
        except DraftValidationError:
            raise DraftConflict("stored draft recipient is invalid") from None
        subject = str(msg["Subject"]) if msg.get("Subject") is not None else ""
        if "\r" in subject or "\n" in subject:
            raise DraftConflict("stored draft subject is invalid")
        body = self._extract_text_body(msg)
        in_reply_to = _normalize_message_id(msg.get("In-Reply-To"))
        references = _normalize_message_ids(msg.get("References"))
        expected_references = [in_reply_to] if in_reply_to else []
        if references != expected_references:
            raise DraftConflict("stored draft threading headers are inconsistent")
        version = _compute_version(to_addr, subject, body, in_reply_to)
        stored_version = str(msg.get("X-MemoryHub-Draft-Version") or "").strip()
        if not stored_version or not hmac.compare_digest(stored_version, version):
            raise DraftConflict("stored draft version does not match its content")
        return {
            "to": to_addr,
            "subject": subject,
            "body": body,
            "version": version,
            "reply_message_id": in_reply_to,
        }

    def _fetch_managed(self, client, decoded):
        uid = decoded["uid"]
        data = client.fetch([uid], ["RFC822", "FLAGS"])
        entry = None
        if isinstance(data, dict):
            entry = data.get(uid)
            if entry is None:
                entry = data.get(str(uid))
        if not isinstance(entry, dict):
            raise DraftNotFound("draft not found")
        raw = entry.get(b"RFC822")
        if raw is None:
            raw = entry.get("RFC822")
        if raw is None:
            raise DraftNotFound("draft not found")
        if isinstance(raw, str):
            raw = raw.encode("utf-8", errors="ignore")
        parsed = self._parse_managed(raw, decoded["id"])
        parsed["uid"] = uid
        return parsed

    def _find_uid_by_message_id(self, client, message_id_bare):
        """Fallback locator when the server returns no APPENDUID."""
        candidates = []
        try:
            found = client.search(["HEADER", "Message-ID", message_id_bare])
            for item in found or []:
                try:
                    candidates.append(int(item))
                except (TypeError, ValueError):
                    continue
        except Exception:
            candidates = []
        if candidates:
            matches = []
            for uid in candidates:
                try:
                    data = client.fetch([uid], ["RFC822.HEADER"])
                except Exception:
                    continue
                entry = data.get(uid) if isinstance(data, dict) else None
                if entry is None and isinstance(data, dict):
                    entry = data.get(str(uid))
                if not isinstance(entry, dict):
                    continue
                raw = entry.get(b"RFC822.HEADER")
                if raw is None:
                    raw = entry.get("RFC822.HEADER")
                if raw is None:
                    continue
                if isinstance(raw, str):
                    raw = raw.encode("utf-8", errors="ignore")
                parsed = BytesParser(policy=policy.default).parsebytes(raw)
                if _normalize_message_id(parsed.get("Message-ID")) == message_id_bare:
                    matches.append(uid)
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise DraftUpstreamError("appended draft could not be identified unambiguously")
            # Fall through to a full scan if the header search was imprecise.

        try:
            all_uids = client.search("ALL")
        except Exception:
            return None
        uids = []
        for item in all_uids or []:
            try:
                uids.append(int(item))
            except (TypeError, ValueError):
                continue
        matches = []
        for start in range(0, len(uids), 50):
            chunk = uids[start:start + 50]
            data = client.fetch(chunk, ["RFC822.HEADER"])
            if not isinstance(data, dict):
                continue
            for uid in chunk:
                entry = data.get(uid)
                if entry is None:
                    entry = data.get(str(uid))
                if not isinstance(entry, dict):
                    continue
                raw = entry.get(b"RFC822.HEADER")
                if raw is None:
                    raw = entry.get("RFC822.HEADER")
                if raw is None:
                    continue
                if isinstance(raw, str):
                    raw = raw.encode("utf-8", errors="ignore")
                parsed = BytesParser(policy=policy.default).parsebytes(raw)
                if _normalize_message_id(parsed.get("Message-ID")) == message_id_bare:
                    matches.append(uid)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise DraftUpstreamError("appended draft could not be identified unambiguously")
        return None

    def _delete_draft_uid(self, client, uid):
        """Flag one UID deleted and expunge just it (UIDPLUS when available)."""
        delete_messages = getattr(client, "delete_messages", None)
        if callable(delete_messages):
            delete_messages([uid])
        else:
            client.add_flags([uid], ["\\Deleted"])
        expunge_error = None
        use_uidplus = False
        has_capability = getattr(client, "has_capability", None)
        if callable(has_capability):
            try:
                use_uidplus = bool(has_capability("UIDPLUS"))
            except Exception:
                use_uidplus = False
        if use_uidplus and hasattr(client, "uid_expunge"):
            try:
                client.uid_expunge([uid])
                return
            except Exception as exc:  # fall back to UID EXPUNGE below
                expunge_error = exc
        try:
            client.expunge([uid])
        except Exception:
            if expunge_error is not None:
                raise expunge_error
            raise

    def _restore_deleted_flag(self, client, uid):
        remove_flags = getattr(client, "remove_flags", None)
        if callable(remove_flags):
            try:
                remove_flags([uid], ["\\Deleted"])
            except Exception:
                pass

    # -- validation ---------------------------------------------------------

    @staticmethod
    def _validate_subject(subject):
        if not isinstance(subject, str):
            raise DraftValidationError("subject must be a string")
        if "\r" in subject or "\n" in subject or "\x00" in subject:
            raise DraftValidationError("subject must be a single line of text")
        return subject.strip()

    @staticmethod
    def _validate_body(body):
        if not isinstance(body, str):
            raise DraftValidationError("body must be a string")
        if "\x00" in body:
            raise DraftValidationError("body contains invalid characters")
        return body

    def _validate_reply_identity(self, reply_identity):
        """Validate a ``worker._email_identity_from_metadata`` dict.

        Returns the normalized parent Message-ID (bare) or ``""``.
        Structural validation only: resolving ``reply_to_id`` to this
        identity (and thereby proving the memory exists) is the caller's
        job; here we ensure the shape and that it belongs to this account.
        """
        if reply_identity is None:
            return ""
        if not isinstance(reply_identity, dict):
            raise DraftValidationError("reply_identity must be a dict or null")
        expected_keys = {"account", "folder", "uid", "uidvalidity", "message_id"}
        if set(reply_identity.keys()) != expected_keys:
            raise DraftValidationError("reply_identity has an unexpected shape")
        normalized = None
        if worker is not None and hasattr(worker, "_email_identity_from_metadata"):
            normalized = worker._email_identity_from_metadata(reply_identity)
        if normalized is None:
            # Local equivalent of _email_identity_from_metadata.
            account = str(reply_identity.get("account") or "")
            folder = str(reply_identity.get("folder") or "")
            uid_raw = str(reply_identity.get("uid") or "").strip()
            uidvalidity = str(reply_identity.get("uidvalidity") or "").strip()
            message_id = _normalize_message_id(reply_identity.get("message_id"))
            if not account.strip() or not folder.strip() or not uidvalidity or not message_id:
                raise DraftValidationError("reply_identity is incomplete")
            try:
                uid = int(uid_raw)
            except (TypeError, ValueError):
                raise DraftValidationError("reply_identity uid is invalid") from None
            if uid <= 0:
                raise DraftValidationError("reply_identity uid is invalid")
            normalized = {
                "account": account,
                "folder": folder,
                "uid": uid,
                "uidvalidity": uidvalidity,
                "message_id": message_id,
            }
        folder = str(normalized.get("folder") or "")
        if "\r" in folder or "\n" in folder or "\x00" in folder or not folder.strip():
            raise DraftValidationError("reply_identity folder is invalid")
        uidvalidity = str(normalized.get("uidvalidity") or "")
        if "\r" in uidvalidity or "\n" in uidvalidity or any(ch.isspace() for ch in uidvalidity):
            raise DraftValidationError("reply_identity uidvalidity is invalid")
        configured_name = self.account.get("name")
        if configured_name is not None and str(configured_name).strip():
            if str(normalized.get("account") or "").strip() != str(configured_name).strip():
                raise DraftValidationError("reply_identity belongs to a different account")
        return normalized["message_id"]

    # -- SMTP ----------------------------------------------------------------

    def _smtp_settings(self):
        host_value = self._smtp_cfg("smtp_host", "smtp_server")
        if host_value is None or not str(host_value).strip():
            raise DraftConfigError("SMTP host is not configured for this account")
        host = str(host_value).strip()
        raw_port = self._smtp_cfg("smtp_port", "smtpPort")
        raw_security = self._smtp_cfg("smtp_security", "smtp_tls", "security")
        if raw_security is None:
            security = "ssl" if raw_port == 465 or raw_port == "465" else "starttls"
        elif isinstance(raw_security, bool):
            if not raw_security:
                raise DraftConfigError("SMTP TLS is required for this account")
            security = "starttls"
        else:
            text = str(raw_security).strip().lower()
            if text in {"starttls", "tls", "true", "1", "yes", "on"}:
                security = "starttls"
            elif text in {"ssl", "smtps", "implicit", "ssl/tls"}:
                security = "ssl"
            elif text in {"none", "plain", "off", "false", "0", "no"}:
                raise DraftConfigError("SMTP TLS is required for this account")
            else:
                raise DraftConfigError("SMTP security configuration is invalid")
        default_port = {"ssl": 465, "starttls": 587}[security]
        port = self._int_setting(raw_port, default_port, "SMTP port")
        user_value = self._smtp_cfg("smtp_user", "smtp_username")
        password = self._smtp_cfg("smtp_password", "smtp_pass")
        if password is None:
            password = self.account.get("password")
        user = str(user_value).strip() if user_value is not None and str(user_value).strip() else None
        if (user is None) != (password is None or password == ""):
            raise DraftConfigError("SMTP credentials are incomplete for this account")
        timeout = self._timeout_setting("smtp_timeout", "timeout", "imap_timeout")
        return {
            "host": host,
            "port": port,
            "security": security,
            "user": user,
            "password": password,
            "timeout": timeout,
        }

    def _send_via_smtp(self, message, sender, to_addr):
        settings = self._smtp_settings()
        context = ssl.create_default_context()
        open_smtp = getattr(worker, "open_smtp_client", None) if worker is not None else None
        validator = None if _validate_host is _REAL_VALIDATE_HOST else _validate_host
        submitting = False
        try:
            if callable(open_smtp):
                smtp_ctx = open_smtp(
                    settings["host"], settings["port"],
                    security=settings["security"], timeout=settings["timeout"],
                    context=context, smtp_cls=SMTP, smtp_ssl_cls=SMTP_SSL,
                    validator=validator)
            else:
                validated_host = _validate_host(settings["host"], settings["port"])
                if settings["security"] == "ssl":
                    smtp_ctx = SMTP_SSL(validated_host, port=settings["port"],
                                        timeout=settings["timeout"], context=context)
                else:
                    smtp_ctx = SMTP(validated_host, port=settings["port"],
                                    timeout=settings["timeout"])
            with smtp_ctx as server:
                if settings["security"] == "starttls":
                    server.ehlo()
                    server.starttls(context=context)
                    server.ehlo()
                if settings["user"] is not None:
                    server.login(settings["user"], settings["password"])
                submitting = True
                refused = server.send_message(message, from_addr=sender,
                                              to_addrs=[to_addr])
        except DraftError:
            raise
        except Exception as exc:
            logger.warning("SMTP send failed for account %s (%s)",
                           self._account_name, type(exc).__name__)
            error = DraftUpstreamError if submitting else SubmissionNotStarted
            raise error(
                f"SMTP send failed for account: {self._account_name}") from None
        if refused:
            raise DraftUpstreamError(
                f"SMTP server refused the recipient for account: {self._account_name}")

    # -- public API -----------------------------------------------------------

    def draft(self, to, subject, body, reply_identity=None, draft_id=None):
        """Create a draft, or safely replace the draft named by ``draft_id``."""
        to_addr = _validate_single_address(to, "to")
        subject_clean = self._validate_subject(subject)
        body_clean = self._validate_body(body)
        reply_message_id = self._validate_reply_identity(reply_identity)
        version = _compute_version(to_addr, subject_clean, body_clean, reply_message_id)
        decoded_edit = _decode_draft_id(draft_id) if draft_id is not None else None

        with self._imap() as client:
            drafts_folder = self._discover_drafts_folder(client)
            if decoded_edit is not None and decoded_edit["folder"] != drafts_folder:
                raise DraftConflict("draft_id does not refer to the drafts folder")
            uidvalidity = self._select_drafts_folder(client, drafts_folder, readonly=False)

            existing = None
            if decoded_edit is not None:
                if not _same_uidvalidity(uidvalidity, decoded_edit["uidvalidity"]):
                    raise DraftConflict("draft_id UIDVALIDITY does not match the drafts folder")
                existing = self._fetch_managed(client, decoded_edit)
                if existing["version"] == version:
                    return {
                        "draft_id": _encode_draft_id(decoded_edit["id"], drafts_folder,
                                                     uidvalidity, decoded_edit["uid"]),
                        "version": version,
                    }
                stable_id = decoded_edit["id"]
            else:
                stable_id = uuid.uuid4().hex

            sender = self._sender_address(required=False)
            message, message_id_bare = self._build_message(
                to_addr=to_addr, subject=subject_clean, body=body_clean,
                sender=sender, reply_message_id=reply_message_id,
                stable_id=stable_id, version=version)
            raw = message.as_bytes()
            append_result = client.append(drafts_folder, raw, flags=("\\Draft",))
            new_uid = _parse_append_uid(append_result, uidvalidity)
            if new_uid is None:
                new_uid = self._find_uid_by_message_id(client, message_id_bare)
            if new_uid is None:
                raise DraftUpstreamError(
                    "IMAP server did not return a UID for the appended draft")

            new_decoded = {
                "v": 1, "id": stable_id, "folder": drafts_folder,
                "uidvalidity": uidvalidity, "uid": new_uid,
            }
            try:
                verified = self._fetch_managed(client, new_decoded)
            except Exception:
                try:
                    self._delete_draft_uid(client, new_uid)
                except Exception:
                    pass
                raise DraftUpstreamError("appended draft could not be verified") from None
            if (verified["version"] != version or verified["to"] != to_addr
                    or verified["subject"] != subject_clean
                    or verified["body"] != body_clean
                    or verified["reply_message_id"] != reply_message_id):
                try:
                    self._delete_draft_uid(client, new_uid)
                except Exception:
                    pass
                raise DraftUpstreamError("appended draft could not be verified")

            if existing is not None:
                try:
                    self._delete_draft_uid(client, decoded_edit["uid"])
                except Exception:
                    self._restore_deleted_flag(client, decoded_edit["uid"])
                    try:
                        self._delete_draft_uid(client, new_uid)
                    except Exception:
                        pass
                    raise DraftUpstreamError(
                        "replacing the draft failed; the previous draft was retained") from None

            return {
                "draft_id": _encode_draft_id(stable_id, drafts_folder, uidvalidity, new_uid),
                "version": version,
            }

    def preview(self, draft_id):
        """Return the exact stored content of a managed draft."""
        decoded = _decode_draft_id(draft_id)
        with self._imap() as client:
            drafts_folder = self._discover_drafts_folder(client)
            if decoded["folder"] != drafts_folder:
                raise DraftConflict("draft_id does not refer to the drafts folder")
            uidvalidity = self._select_drafts_folder(client, drafts_folder, readonly=True)
            if not _same_uidvalidity(uidvalidity, decoded["uidvalidity"]):
                raise DraftConflict("draft_id UIDVALIDITY does not match the drafts folder")
            fetched = self._fetch_managed(client, decoded)
            return {
                "to": fetched["to"],
                "subject": fetched["subject"],
                "body": fetched["body"],
                "version": fetched["version"],
                **({"reply_message_id": fetched["reply_message_id"]} if fetched["reply_message_id"] else {}),
                "draft_id": _encode_draft_id(decoded["id"], drafts_folder,
                                             uidvalidity, decoded["uid"]),
            }

    def send(self, draft_id, version):
        """Send a managed draft only if ``version`` matches it exactly.

        The draft is re-fetched and its version recomputed here; the caller
        cannot supply or alter any content through this method.  On SMTP
        success the stored draft is removed.
        """
        if not isinstance(version, str) or not version.strip():
            raise DraftValidationError("version must be a non-empty string")
        supplied_version = version.strip()
        decoded = _decode_draft_id(draft_id)
        smtp_started = False
        try:
            with self._imap() as client:
                drafts_folder = self._discover_drafts_folder(client)
                if decoded["folder"] != drafts_folder:
                    raise DraftConflict("draft_id does not refer to the drafts folder")
                uidvalidity = self._select_drafts_folder(client, drafts_folder, readonly=False)
                if not _same_uidvalidity(uidvalidity, decoded["uidvalidity"]):
                    raise DraftConflict("draft_id UIDVALIDITY does not match the drafts folder")
                fetched = self._fetch_managed(client, decoded)
                if not hmac.compare_digest(supplied_version, fetched["version"]):
                    raise DraftConflict("draft version does not match the stored draft")

                sender = self._sender_address(required=True)
                message, _message_id = self._build_message(
                    to_addr=fetched["to"], subject=fetched["subject"],
                    body=fetched["body"], sender=sender,
                    reply_message_id=fetched["reply_message_id"])
                smtp_started = True
                self._send_via_smtp(message, sender, fetched["to"])

                draft_deleted = True
                try:
                    self._delete_draft_uid(client, decoded["uid"])
                except Exception as exc:
                    draft_deleted = False
                    logger.warning("sent draft cleanup failed for account %s (%s)",
                                   self._account_name, type(exc).__name__)
                    self._restore_deleted_flag(client, decoded["uid"])

                result = {
                    "status": "sent",
                    "draft_id": _encode_draft_id(decoded["id"], drafts_folder,
                                                 uidvalidity, decoded["uid"]),
                    "version": fetched["version"],
                }
                if not draft_deleted:
                    result["draft_deleted"] = False
                return result
        except SubmissionNotStarted:
            raise
        except DraftUpstreamError as exc:
            if not smtp_started:
                raise SubmissionNotStarted(exc.detail, status=exc.status) from None
            raise

import os
import re
import signal
import ssl
import sys
import time
import json
import socket
import smtplib
import argparse
import imaplib
import logging
import ipaddress
import email
from email.header import decode_header
from email.utils import parsedate_to_datetime
from imapclient import IMAPClient, imap4 as imapclient_imap4, tls as imapclient_tls
from imapclient.exceptions import IMAPClientError, LoginError

_REAL_IMAPCLIENT = IMAPClient
from bs4 import BeautifulSoup
import html2text
import requests
import io
from pypdf import PdfReader
import docx2txt
from dotenv import load_dotenv
from datetime import datetime, timezone

load_dotenv()

# Setup Logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Configuration
AGENTMEMORY_URL = os.getenv("AGENTMEMORY_URL", "http://agentmemory:3111")
AGENTMEMORY_TOKEN = os.getenv("AGENTMEMORY_TOKEN")
DEFAULT_BATCH_SIZE = int(os.getenv("BATCH_SIZE", os.getenv("INGEST_BATCH_SIZE", "200")))
DEFAULT_SLEEP_INTERVAL = int(os.getenv("SLEEP_INTERVAL", os.getenv("INGEST_SLEEP_INTERVAL", "900")))
IMAP_TIMEOUT_SECONDS = float(os.getenv("IMAP_TIMEOUT_SECONDS", "30"))


def _parse_positive_int_env(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return default


def _parse_non_negative_float_env(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return default


STATE_FLUSH_INTERVAL = _parse_positive_int_env("STATE_FLUSH_INTERVAL", 50)
STATE_FLUSH_MAX_SECONDS = _parse_non_negative_float_env("STATE_FLUSH_MAX_SECONDS", 5.0)
_shutdown_requested = False


def _handle_shutdown_signal(signum, _frame):
    global _shutdown_requested
    logger.info("Received signal %s; finishing current item and shutting down...", signum)
    _shutdown_requested = True


def _install_signal_handlers():
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)


def _sleep_interruptible(seconds):
    deadline = time.monotonic() + max(0.0, float(seconds))
    while not _shutdown_requested:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(remaining, 1.0))
STATE_PATH = "/app/config/state.json"
ACCOUNTS_PATH = "/app/config/accounts.json"
SETTINGS_PATH = "/app/config/settings.json"
HEADER_REPAIR_STATE_PATH = os.getenv("HEADER_REPAIR_STATE_PATH", "/app/config/header-repair-state.json")
STATUS_PATH = os.getenv("STATUS_PATH", "/app/status/email-worker.json")
QUARANTINE_FLAGS = {'\\trash', '\\spam', '\\junk', '\\deleted'}
QUARANTINE_NAMES = {'spam', 'junk', 'junk e-mail', 'trash', 'deleted', 'deleted items', 'deleted messages', 'bulk mail'}
DRAFT_FLAGS = {'\\drafts'}
DRAFT_NAMES = {'draft', 'drafts'}
HEADER_FETCH_ITEMS = ['RFC822.HEADER', 'INTERNALDATE']
BODY_FETCH_ITEMS = ['RFC822', 'INTERNALDATE']
DEFAULT_BODY_FETCH_CHUNK_SIZE = 20
THREAD_HEADERS_VERSION = 1
BACKFILL_PAGE_SIZE = 250
BACKFILL_FETCH_CHUNK_SIZE = 50
_MAX_REFERENCES = 200

session = requests.Session()
session.headers.update({"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"})


class DisallowedIMAPHostError(ValueError):
    """Raised when an IMAP host resolves to a non-global address without allowlisting."""


def _normalize_host_token(raw_host):
    text = str(raw_host or "").strip().lower()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    return text.rstrip(".")


def get_allowed_internal_hosts():
    raw = os.getenv("EMAIL_ALLOWED_INTERNAL_HOSTS", "")
    if not raw.strip():
        return set()
    return {
        _normalize_host_token(entry)
        for entry in re.split(r"[\s,]+", raw)
        if _normalize_host_token(entry)
    }


def _is_disallowed_ip(ip_obj):
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_private
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def resolve_validated_mail_host(host, port):
    """Validate host and return (hostname, validated_addrs) from a single DNS lookup.

    ``validated_addrs`` is a tuple of ``(family, socktype, proto, sockaddr)`` tuples
    for non-allowlisted hosts, or ``None`` when the host is explicitly allowlisted via
    ``EMAIL_ALLOWED_INTERNAL_HOSTS``.
    """
    raw_host = str(host or "").strip()
    if not raw_host or any(ch.isspace() for ch in raw_host) or "://" in raw_host:
        raise DisallowedIMAPHostError("Invalid IMAP host format")

    unwrapped = raw_host[1:-1].strip() if raw_host.startswith("[") and raw_host.endswith("]") else raw_host
    normalized = _normalize_host_token(raw_host)
    if not unwrapped or not normalized:
        raise DisallowedIMAPHostError("IMAP host is empty")

    if normalized in get_allowed_internal_hosts():
        return unwrapped, None

    addrinfo = socket.getaddrinfo(unwrapped, port, type=socket.SOCK_STREAM)
    if not addrinfo:
        raise socket.gaierror(f"No addresses returned for {unwrapped}")

    validated_addrs = []
    for family, socktype, proto, _canonname, sockaddr in addrinfo:
        ip_str = sockaddr[0].split("%", 1)[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if _is_disallowed_ip(ip_obj):
            raise DisallowedIMAPHostError(
                f"Resolved address {ip_obj} for IMAP host {unwrapped} is not globally routable"
            )
        validated_addrs.append((family, socktype, proto, sockaddr))

    return unwrapped, tuple(validated_addrs)


def validate_imap_host(host, port):
    validated_host, _ = resolve_validated_mail_host(host, port)
    return validated_host


_REAL_VALIDATE_IMAP_HOST = validate_imap_host


def _resolve_mail_host(host, port, validator=None):
    active_validator = validate_imap_host if validator is None else validator
    if active_validator is _REAL_VALIDATE_IMAP_HOST:
        return resolve_validated_mail_host(host, port)
    result = active_validator(host, port)
    if isinstance(result, tuple) and len(result) == 2:
        return result
    return result, None


def _connect_pinned_addresses(validated_addrs, timeout=None, source_address=None):
    err = None
    for family, socktype, proto, sockaddr in validated_addrs:
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not None and timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            err = None
            return sock
        except OSError as exc:
            err = exc
            if sock is not None:
                sock.close()
    if err is not None:
        try:
            raise err
        finally:
            err = None
    raise OSError("getaddrinfo returns an empty list")


class _PinnedIMAP4_TLS(imapclient_tls.IMAP4_TLS):
    def __init__(self, host, port, validated_addrs, ssl_context=None, timeout=None):
        self._validated_addrs = tuple(validated_addrs)
        super().__init__(host, port, ssl_context, timeout)

    def _create_socket(self, timeout=None):
        effective_timeout = self._timeout if timeout is None else timeout
        sock = _connect_pinned_addresses(self._validated_addrs, timeout=effective_timeout)
        try:
            return imapclient_tls.wrap_socket(sock, self.ssl_context, self.host)
        except BaseException:
            sock.close()
            raise


class _PinnedIMAP4WithTimeout(imapclient_imap4.IMAP4WithTimeout):
    def __init__(self, address, port, validated_addrs, timeout=None):
        self._validated_addrs = tuple(validated_addrs)
        super().__init__(address, port, timeout)

    def _create_socket(self, timeout=None):
        effective_timeout = timeout if timeout is not None else self._timeout
        return _connect_pinned_addresses(self._validated_addrs, timeout=effective_timeout)


class PinnedIMAPClient(_REAL_IMAPCLIENT):
    def __init__(
        self,
        host,
        validated_addrs,
        port=None,
        use_uid=True,
        ssl=True,
        stream=False,
        ssl_context=None,
        timeout=None,
    ):
        self._validated_addrs = tuple(validated_addrs)
        super().__init__(
            host,
            port=port,
            use_uid=use_uid,
            ssl=ssl,
            stream=stream,
            ssl_context=ssl_context,
            timeout=timeout,
        )

    def _create_IMAP4(self):
        if self.stream:
            return imaplib.IMAP4_stream(self.host)
        connect_timeout = getattr(self._timeout, "connect", None)
        if self.ssl:
            return _PinnedIMAP4_TLS(
                self.host,
                self.port,
                self._validated_addrs,
                self.ssl_context,
                connect_timeout,
            )
        return _PinnedIMAP4WithTimeout(
            self.host,
            self.port,
            self._validated_addrs,
            connect_timeout,
        )


class PinnedSMTP(smtplib.SMTP):
    def __init__(
        self,
        host,
        validated_addrs,
        port=0,
        local_hostname=None,
        timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address=None,
    ):
        self._validated_addrs = tuple(validated_addrs)
        super().__init__(
            host=host,
            port=port,
            local_hostname=local_hostname,
            timeout=timeout,
            source_address=source_address,
        )

    def _get_socket(self, host, port, timeout):
        if timeout is not None and not timeout:
            raise ValueError("Non-blocking socket (timeout=0) is not supported")
        if self.debuglevel > 0:
            self._print_debug("connect: to", (host, port), self.source_address)
        return _connect_pinned_addresses(
            self._validated_addrs,
            timeout=timeout,
            source_address=self.source_address,
        )


class PinnedSMTP_SSL(smtplib.SMTP_SSL):
    def __init__(
        self,
        host,
        validated_addrs,
        port=0,
        local_hostname=None,
        timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address=None,
        context=None,
    ):
        self._validated_addrs = tuple(validated_addrs)
        if context is None:
            context = ssl.create_default_context()
        super().__init__(
            host=host,
            port=port,
            local_hostname=local_hostname,
            timeout=timeout,
            source_address=source_address,
            context=context,
        )

    def _get_socket(self, host, port, timeout):
        if timeout is not None and not timeout:
            raise ValueError("Non-blocking socket (timeout=0) is not supported")
        if self.debuglevel > 0:
            self._print_debug("connect:", (host, port))
        new_socket = _connect_pinned_addresses(
            self._validated_addrs,
            timeout=timeout,
            source_address=self.source_address,
        )
        try:
            return self.context.wrap_socket(new_socket, server_hostname=self._host)
        except BaseException:
            new_socket.close()
            raise


def open_imap_client(
    host,
    port,
    *,
    ssl=True,
    timeout=None,
    ssl_context=None,
    client_factory=None,
    validator=None,
):
    validated_host, validated_addrs = _resolve_mail_host(host, port, validator=validator)
    factory = IMAPClient if client_factory is None else client_factory
    if factory is _REAL_IMAPCLIENT and validated_addrs is not None:
        return PinnedIMAPClient(
            validated_host,
            validated_addrs,
            port=port,
            ssl=ssl,
            ssl_context=ssl_context,
            timeout=timeout,
        )
    kwargs = {"port": port, "ssl": ssl, "timeout": timeout}
    if ssl_context is not None:
        kwargs["ssl_context"] = ssl_context
    return factory(validated_host, **kwargs)


def open_smtp_client(
    host,
    port,
    *,
    security="starttls",
    timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
    context=None,
    smtp_cls=None,
    smtp_ssl_cls=None,
    validator=None,
):
    validated_host, validated_addrs = _resolve_mail_host(host, port, validator=validator)
    if security == "ssl":
        cls = smtplib.SMTP_SSL if smtp_ssl_cls is None else smtp_ssl_cls
        if cls is smtplib.SMTP_SSL and validated_addrs is not None:
            return PinnedSMTP_SSL(
                validated_host,
                validated_addrs,
                port=port,
                timeout=timeout,
                context=context,
            )
        return cls(validated_host, port=port, timeout=timeout, context=context)

    cls = smtplib.SMTP if smtp_cls is None else smtp_cls
    if cls is smtplib.SMTP and validated_addrs is not None:
        return PinnedSMTP(
            validated_host,
            validated_addrs,
            port=port,
            timeout=timeout,
        )
    return cls(validated_host, port=port, timeout=timeout)


def sanitize_worker_error(account_name, error):
    error_str = str(error)
    upper_error = error_str.upper()
    if isinstance(error, DisallowedIMAPHostError):
        return (
            f"IMAP host is not allowed for account: {account_name}. "
            "Use a public IMAP server or allowlist it via EMAIL_ALLOWED_INTERNAL_HOSTS."
        )
    if isinstance(error, LoginError) or "AUTHENTICATIONFAILED" in upper_error or "INVALID CREDENTIALS" in upper_error:
        return f"Invalid password for account: {account_name}"
    if isinstance(error, (TimeoutError, socket.timeout)):
        return f"IMAP connection timed out for account: {account_name}."
    if isinstance(error, socket.gaierror):
        return f"Could not resolve IMAP host for account: {account_name}."
    if isinstance(error, ssl.SSLError):
        return f"IMAP TLS/SSL handshake failed for account: {account_name}."
    if isinstance(error, (ConnectionError, OSError)):
        return f"Could not connect to IMAP server for account: {account_name}."
    if isinstance(error, (IMAPClientError, imaplib.IMAP4.error)):
        return f"IMAP server error for account: {account_name}."
    return f"IMAP sync failed for account: {account_name}."


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def parse_bool(value, default=True):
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


def save_status(status):
    os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
    temp_path = f"{STATUS_PATH}.tmp"
    with open(temp_path, 'w', encoding='utf-8') as f:
        json.dump(status, f)
    os.replace(temp_path, STATUS_PATH)

def load_settings():
    settings = {
        "batch_size": DEFAULT_BATCH_SIZE,
        "sleep_interval": DEFAULT_SLEEP_INTERVAL,
        "attachment_text_limit": 50000
    }
    try:
        with open(SETTINGS_PATH, 'r', encoding='utf-8') as f:
            configured = json.load(f)
        settings.update({key: int(configured[key]) for key in settings if key in configured})
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as e:
        logger.error(f"Could not load settings: {e}")
    return settings

class ReconciliationError(RuntimeError):
    """Raised when email state loading or reconciliation against /memories/emails fails."""


def _reconcile_marker_path():
    return f"{STATE_PATH}.reconcile"


def _mark_reconcile_needed():
    marker = _reconcile_marker_path()
    marker_dir = os.path.dirname(marker)
    if marker_dir:
        os.makedirs(marker_dir, exist_ok=True)
    with open(marker, "w", encoding="utf-8") as handle:
        handle.write(utc_now())


def _clear_reconcile_marker():
    marker = _reconcile_marker_path()
    try:
        os.remove(marker)
    except FileNotFoundError:
        pass


def quarantine_corrupt_state():
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = f"{STATE_PATH}.{timestamp}.corrupt"
    suffix = 1
    while os.path.exists(backup_path):
        backup_path = f"{STATE_PATH}.{timestamp}.{suffix}.corrupt"
        suffix += 1
    # Mark first: a crash between the rename and the marker would otherwise
    # lose the rebuild signal and silently re-ingest mailboxes from scratch.
    _mark_reconcile_needed()
    os.replace(STATE_PATH, backup_path)
    logger.error("Quarantined corrupt state file to %s", backup_path)
    return backup_path


def rebuild_state_from_memories(page_limit=BACKFILL_PAGE_SIZE):
    effective_limit = max(1, min(int(page_limit), 250))
    tracked = {}
    before_id = None

    while True:
        try:
            memories = fetch_backend_memories_page(
                before_id=before_id,
                limit=effective_limit,
                document_max_chars=1,
            )
        except ReconciliationError:
            raise
        except Exception as exc:
            raise ReconciliationError(
                f"Failed to reconcile state from /memories/emails: {exc}"
            ) from exc

        if not memories:
            break

        page_ids = []
        for item in memories:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            numeric_id = None
            if raw_id is not None and not isinstance(raw_id, bool):
                try:
                    numeric_id = int(raw_id)
                except (TypeError, ValueError):
                    numeric_id = None
            if numeric_id is not None:
                page_ids.append(numeric_id)

            metadata = item.get("metadata") or {}
            if not isinstance(metadata, dict):
                continue

            raw_account = metadata.get("account")
            raw_folder = metadata.get("folder")
            raw_uid = metadata.get("uid")
            raw_uidvalidity = metadata.get("uidvalidity")
            if (
                not raw_account
                or not raw_folder
                or raw_uid is None
                or isinstance(raw_uid, bool)
                or raw_uidvalidity is None
                or isinstance(raw_uidvalidity, bool)
            ):
                continue

            account = str(raw_account)
            folder = str(raw_folder)
            uidvalidity = str(raw_uidvalidity).strip()
            if not account.strip() or not folder.strip() or not uidvalidity:
                continue

            try:
                uid = int(str(raw_uid).strip())
            except (TypeError, ValueError):
                continue
            if uid <= 0:
                continue

            key = (account, folder)
            existing = tracked.get(key)
            if existing is None:
                tracked[key] = [numeric_id, uidvalidity, uid]
            else:
                best_id, best_uidvalidity, best_uid = existing
                if uidvalidity == best_uidvalidity:
                    if uid > best_uid:
                        existing[2] = uid
                    if numeric_id is not None and (best_id is None or numeric_id > best_id):
                        existing[0] = numeric_id
                elif numeric_id is not None and (best_id is None or numeric_id > best_id):
                    tracked[key] = [numeric_id, uidvalidity, uid]

        if len(memories) < effective_limit:
            break

        if not page_ids:
            raise ReconciliationError(
                "Cannot advance before_id cursor for /memories/emails: missing numeric IDs"
            )
        next_before_id = min(page_ids)
        if before_id is not None and next_before_id >= before_id:
            raise ReconciliationError(
                f"Cursor before_id did not advance for /memories/emails: {next_before_id} >= {before_id}"
            )
        before_id = next_before_id

    rebuilt = {}
    for (account, folder), (_best_id, uidvalidity, max_uid) in tracked.items():
        rebuilt.setdefault(account, {})[folder] = {
            "uid": max_uid,
            "uidvalidity": uidvalidity,
        }
    return rebuilt


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise json.JSONDecodeError("State root must be a JSON object", "", 0)
        return data
    except FileNotFoundError:
        if os.path.exists(_reconcile_marker_path()):
            logger.warning(
                "State file missing with pending reconciliation marker; rebuilding from /memories/emails"
            )
            rebuilt = rebuild_state_from_memories()
            save_state(rebuilt)
            _clear_reconcile_marker()
            return rebuilt
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.error("Corrupt state file %s: %s", STATE_PATH, exc)
        quarantine_corrupt_state()
        rebuilt = rebuild_state_from_memories()
        save_state(rebuilt)
        _clear_reconcile_marker()
        logger.info("Rebuilt email state with %d account(s) from /memories/emails", len(rebuilt))
        return rebuilt
    except OSError as exc:
        logger.error("Could not load state %s: %s", STATE_PATH, exc)
        raise ReconciliationError(f"Could not load state file: {exc}") from exc


def save_state(state):
    state_dir = os.path.dirname(STATE_PATH)
    if state_dir:
        os.makedirs(state_dir, exist_ok=True)
    temp_path = f"{STATE_PATH}.tmp"
    payload = json.dumps(state)
    with open(temp_path, 'w', encoding='utf-8') as f:
        f.write(payload)
    os.replace(temp_path, STATE_PATH)


class StateCheckpointer:
    def __init__(self, state, flush_interval=None, flush_max_seconds=None):
        self.state = state
        raw_interval = STATE_FLUSH_INTERVAL if flush_interval is None else flush_interval
        raw_max_seconds = STATE_FLUSH_MAX_SECONDS if flush_max_seconds is None else flush_max_seconds
        self.flush_interval = max(1, int(raw_interval))
        self.flush_max_seconds = max(0.0, float(raw_max_seconds))
        self.dirty_count = 0
        self.last_flush_monotonic = time.monotonic()

    def mark_dirty(self, count=1):
        self.dirty_count += count
        if self.should_flush():
            self.flush()

    def should_flush(self):
        if self.dirty_count <= 0:
            return False
        if self.dirty_count >= self.flush_interval:
            return True
        if (time.monotonic() - self.last_flush_monotonic) >= self.flush_max_seconds:
            return True
        return False

    def flush(self, force=False):
        if self.dirty_count <= 0 and not force:
            return False
        save_state(self.state)
        self.dirty_count = 0
        self.last_flush_monotonic = time.monotonic()
        return True

def clean_text(html_content):
    try:
        h = html2text.HTML2Text()
        h.ignore_links = True
        h.ignore_images = True
        return h.handle(html_content)
    except:
        return html_content

def sanitize_str(val):
    if val is None:
        return ""
    # Postgres string literals cannot contain NUL (0x00) characters
    return str(val).replace('\x00', '')

_MESSAGE_ID_ANGLE_RE = re.compile(r"<([^<>\s]+)>")


def normalize_message_id(val):
    """Return a single Message-ID without angle brackets/comments, or ''."""
    text = sanitize_str(val).strip()
    if not text:
        return ""
    match = _MESSAGE_ID_ANGLE_RE.search(text)
    if match:
        return match.group(1).strip()
    text = re.sub(r"\(.*?\)", " ", text).strip()
    tokens = text.split()
    if not tokens:
        return ""
    return tokens[0].strip("<>,;\"'")


def normalize_message_ids(val):
    """Return de-duplicated Message-IDs from a References-style value.

    Accepts a header string, a space-separated string of already-normalized
    IDs, or an iterable of either. Order is preserved.
    """
    if val is None:
        return []
    if isinstance(val, (list, tuple)):
        ids = []
        for item in val:
            ids.extend(normalize_message_ids(item))
    else:
        text = sanitize_str(val).strip()
        if not text:
            return []
        angle_ids = _MESSAGE_ID_ANGLE_RE.findall(text)
        if angle_ids:
            ids = angle_ids
        else:
            cleaned = re.sub(r"\(.*?\)", " ", text)
            ids = [token.strip("<>,;\"'") for token in cleaned.split()]
    seen = set()
    result = []
    for mid in ids:
        mid = sanitize_str(mid).strip()
        if mid and mid not in seen:
            seen.add(mid)
            result.append(mid)
            if len(result) >= _MAX_REFERENCES:
                break
    return result


def parse_sent_at_epoch(val):
    """Parse an RFC 5322 Date header to epoch seconds (0 if unknown)."""
    text = sanitize_str(val).strip()
    if not text:
        return 0
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return 0
    if parsed is None:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        epoch = int(parsed.timestamp())
    except (OSError, OverflowError, ValueError):
        return 0
    return epoch if epoch > 0 else 0


def extract_thread_headers(msg):
    """Extract normalized threading/sent fields from a parsed message."""
    references = []
    for raw in msg.get_all("References", []) or []:
        references.extend(normalize_message_ids(raw))
    # De-duplicate across multiple References headers, preserving order.
    references = normalize_message_ids(references)
    return {
        "in_reply_to": normalize_message_id(msg.get("In-Reply-To")),
        "references_ids": " ".join(references),
        "sent_at_epoch": parse_sent_at_epoch(msg.get("Date")),
        "thread_headers_version": THREAD_HEADERS_VERSION,
    }


def _epoch_str(val):
    try:
        epoch = int(val)
    except (TypeError, ValueError, OverflowError):
        try:
            epoch = int(float(val))
        except (TypeError, ValueError, OverflowError):
            epoch = 0
    return str(epoch) if epoch > 0 else "0"


def thread_metadata_fields(email_data):
    """String metadata values for the thread-header fields (backend columns are text)."""
    version = email_data.get("thread_headers_version")
    if version in (None, ""):
        version = THREAD_HEADERS_VERSION
    return {
        "in_reply_to": normalize_message_id(email_data.get("in_reply_to")),
        "references_ids": " ".join(normalize_message_ids(email_data.get("references_ids"))),
        "sent_at_epoch": _epoch_str(email_data.get("sent_at_epoch")),
        "thread_headers_version": sanitize_str(version),
    }


def is_active_memory_metadata(metadata):
    """True unless the record carries a non-active lifecycle_status."""
    if not isinstance(metadata, dict):
        return False
    status = metadata.get("lifecycle_status")
    return status is None or str(status).strip() == "" or str(status).strip().lower() == "active"


def _same_uidvalidity(left, right):
    left_text = sanitize_str(left).strip()
    right_text = sanitize_str(right).strip()
    if left_text.isdigit() and right_text.isdigit():
        return int(left_text) == int(right_text)
    return left_text == right_text


def decode_header_value(value):
    """Decode all RFC 2047 header fragments without downloading the message body."""
    if value is None:
        return ""
    decoded = []
    for fragment, encoding in decode_header(str(value)):
        if isinstance(fragment, bytes):
            decoded.append(fragment.decode(encoding or "utf-8", errors="replace"))
        else:
            decoded.append(str(fragment))
    return "".join(decoded)


def is_all_mail_folder(flags, folder_name):
    """Return whether a folder is the provider's canonical all-mail view."""
    norm_flags = {
        flag.decode('ascii', 'ignore').lower() if isinstance(flag, bytes) else str(flag).lower()
        for flag in flags
    }
    normalized_name = sanitize_str(folder_name).strip().lower()
    return "\\all" in norm_flags or normalized_name in {
        "all mail",
        "[gmail]/all mail",
        "[google mail]/all mail",
    }


def parse_message_headers(uid, msg_data):
    """Extract the fields needed for deduplication from RFC822 headers only."""
    raw_headers = msg_data.get(b'RFC822.HEADER') or msg_data.get('RFC822.HEADER') or b''
    msg = email.message_from_bytes(raw_headers)
    summary = {
        "uid": uid,
        "subject": decode_header_value(msg.get("Subject", "No Subject")),
        "from": sanitize_str(msg.get("From")),
        "to": sanitize_str(msg.get("To")),
        "date": str(msg_data.get(b'INTERNALDATE') or msg_data.get('INTERNALDATE') or ""),
        "date_header": sanitize_str(msg.get("Date")),
        "message_id": normalize_message_id(msg.get("Message-ID")),
    }
    summary.update(extract_thread_headers(msg))
    return summary


def fetch_message_headers(client, uids):
    """Fetch small headers for a group of messages, never their bodies or attachments."""
    if not uids:
        return {}
    fetched = client.fetch(uids, HEADER_FETCH_ITEMS)
    return {
        uid: parse_message_headers(uid, msg_data)
        for uid, msg_data in fetched.items()
    }


def fetch_message_bodies(client, uids):
    """Fetch full RFC822 message bodies for a bounded group of UIDs."""
    if not uids:
        return {}
    return client.fetch(uids, BODY_FETCH_ITEMS)


def message_dedupe_key(summary):
    """Use Message-ID only; missing IDs must not cause unrelated mail to be merged."""
    message_id = normalize_message_id(summary.get("message_id"))
    return message_id or None


def new_uids_after(last_uid, search_results):
    """Discard IMAP's wildcard fallback when the requested UID is past the mailbox end.

    A UID sequence such as ``101:*`` can still include UID 100 when 100 is the
    mailbox's highest UID because ``*`` resolves to 100. Filtering client-side
    prevents the newest message from being processed again on every cycle.
    """
    return sorted(uid for uid in search_results if int(uid) > last_uid)

def classify_folder(flags, folder_name, delimiter=None, special_use_flags=()):
    norm_flags = {f.decode('ascii', 'ignore').lower() if isinstance(f, bytes) else str(f).lower() for f in flags}
    # Explicit server flags take precedence over names, including user labels.
    if norm_flags & DRAFT_FLAGS:
        return "draft"
    if norm_flags & QUARANTINE_FLAGS:
        return "quarantine"
    if isinstance(delimiter, bytes):
        delimiter = delimiter.decode('ascii', 'ignore')
    leaf = sanitize_str(folder_name).rsplit(delimiter, 1)[-1] if delimiter else sanitize_str(folder_name)
    leaf = leaf.lower()
    if not set(special_use_flags) & DRAFT_FLAGS and leaf in DRAFT_NAMES:
        return "draft"
    if not set(special_use_flags) & QUARANTINE_FLAGS and leaf in QUARANTINE_NAMES:
        return "quarantine"
    return "normal"

def push_to_memory(email_data):
    try:
        # Construct content
        content = f"Subject: {sanitize_str(email_data['subject'])}\n"
        content += f"From: {sanitize_str(email_data['from'])}\n"
        content += f"Date: {sanitize_str(email_data['date'])}\n\n"
        
        body_clean = sanitize_str(email_data['body'])
        content += f"Body:\n{body_clean}"

        payload = {
            "content": content,
            "category": "emails",
            "metadata": {
                "subject": sanitize_str(email_data['subject']),
                "sender": sanitize_str(email_data['from']),
                "receiver": sanitize_str(email_data['to']),
                "date": sanitize_str(email_data['date']),
                "account": sanitize_str(email_data['account_name']),
                "uid": sanitize_str(email_data['uid']),
                "uidvalidity": sanitize_str(email_data['uidvalidity']),
                "message_id": normalize_message_id(email_data.get('message_id')),
                "needs_enrichment": "True", # Store as string for metadata filter reliability
                "source": "email",
                "folder": sanitize_str(email_data.get('folder', 'unknown')),
                **thread_metadata_fields(email_data),
            }
        }

        resp = session.post(f"{AGENTMEMORY_URL}/remember", json=payload, timeout=35)
        if resp.status_code not in [200, 201]:
            logger.error(f"Agentmemory error {resp.status_code}: {resp.text}")
            return False
        try:
            result = resp.json()
        except (AttributeError, ValueError):
            result = None
        memory = result.get("memory") if isinstance(result, dict) else None
        if isinstance(memory, dict) and memory.get("deduplicated"):
            memory_id = memory.get("id")
            if memory_id is not None and not reconcile_deduplicated_email(memory_id, email_data):
                return False
        return True
    except Exception as e:
        logger.error(f"Failed to push to memory: {e}")
        return False

def delete_from_memory(email_data):
    try:
        payload = {
            "account": sanitize_str(email_data['account_name']),
            "folder": sanitize_str(email_data.get('folder', '')),
            "uid": sanitize_str(email_data.get('uid', '')),
            "uidvalidity": sanitize_str(email_data['uidvalidity']),
            "message_id": normalize_message_id(email_data.get('message_id')),
            "subject": sanitize_str(email_data.get('subject')),
            "sender": sanitize_str(email_data.get('from')),
            "receiver": sanitize_str(email_data.get('to')),
            "date": sanitize_str(email_data.get('date')),
            "reason": sanitize_str(email_data.get('reason', 'quarantine folder')),
        }
        resp = session.post(f"{AGENTMEMORY_URL}/delete-email", json=payload, timeout=35)
        if resp.status_code not in [200, 201, 204]:
            logger.error(f"Agentmemory delete error {resp.status_code}: {resp.text}")
            return False
        return True
    except Exception as e:
        logger.error(f"Failed to delete memory: {e}")
        return False

def save_account_cursor(state, account_name, account_state, folder_name, uid, uidvalidity, checkpointer=None):
    account_state[folder_name] = {"uid": int(uid), "uidvalidity": str(uidvalidity)}
    state[account_name] = account_state
    if checkpointer is not None:
        checkpointer.mark_dirty()
    else:
        save_state(state)


def deferred_status(account_name, started_at, folders_seen, items_processed, items_total, deduplicated, reason=None):
    save_status({
        "service": "email-worker",
        "status": "deferred",
        "current_account": account_name,
        "last_cycle_started_at": started_at,
        "last_cycle_finished_at": utc_now(),
        "last_error": reason or "Memory backend is unavailable; remaining email messages were deferred.",
        "items_processed": items_processed,
        "items_total": items_total,
        "details": {
            "folders_seen": folders_seen,
            "headers_fetched": items_total,
            "deduplicated": deduplicated,
        },
        "updated_at": utc_now(),
    })


def process_account(account, settings):
    name = account['name']
    host = account['host']
    port = int(account.get('port') or 993)
    use_ssl = parse_bool(account.get('ssl'), True)
    user = account['user']
    password = account['password']

    logger.info(f"Processing account: {name} ({host}:{port}, ssl={use_ssl})")
    started_at = utc_now()
    messages_processed = 0
    folders_seen = 0
    headers_fetched = 0
    deduplicated = 0

    save_status({
        "service": "email-worker",
        "status": "running",
        "current_account": name,
        "last_cycle_started_at": started_at,
        "updated_at": started_at,
    })

    try:
        state = load_state()
    except (ReconciliationError, OSError) as error:
        logger.error("Deferring account %s because state could not be loaded: %s", name, error)
        deferred_status(
            name,
            started_at,
            folders_seen,
            messages_processed,
            headers_fetched,
            deduplicated,
            str(error),
        )
        return True

    account_state = state.get(name, {})
    if not isinstance(account_state, dict):
        account_state = {}

    checkpointer = StateCheckpointer(state)

    try:
        try:
            with open_imap_client(host, port, ssl=use_ssl, timeout=IMAP_TIMEOUT_SECONDS) as client:
                client.login(user, password)
                folders = client.list_folders()
                special_use_flags = {
                    flag.decode('ascii', 'ignore').lower() if isinstance(flag, bytes) else str(flag).lower()
                    for flags, _, _ in folders for flag in flags
                }
                all_mail_folder = next(
                    (
                        folder_name
                        for flags, _delimiter, folder_name in folders
                        if b'\\Noselect' not in flags and is_all_mail_folder(flags, folder_name)
                    ),
                    None,
                )
                if all_mail_folder:
                    logger.info(
                        "Using %s as the canonical normal-mail folder; other normal folders will only advance their cursors.",
                        all_mail_folder,
                    )

                candidates = []
                blocked_folders = {}
                blocked_from_uid = {}
                for flags, delimiter, folder_name in folders:
                    if _shutdown_requested:
                        break
                    if b'\\Noselect' in flags:
                        continue

                    folder_kind = classify_folder(flags, folder_name, delimiter, special_use_flags)
                    folders_seen += 1
                    try:
                        selected = client.select_folder(folder_name, readonly=True)
                        uidvalidity = str(selected[b'UIDVALIDITY'])
                        cursor = account_state.get(folder_name)
                        # Legacy bare UIDs have no trusted epoch: rescan once safely.
                        last_uid = int(cursor.get("uid", 0)) if isinstance(cursor, dict) and str(cursor.get("uidvalidity")) == uidvalidity else 0
                        if cursor is not None and last_uid == 0:
                            logger.info("Resetting cursor for %s: UIDVALIDITY changed or was not recorded", folder_name)
                        uids = new_uids_after(
                            last_uid,
                            client.search(['UID', f'{last_uid + 1}:*']),
                        )
                    except Exception as error:
                        logger.warning("Could not scan folder %s: %s", folder_name, error)
                        continue

                    if not uids:
                        continue

                    # Drafts are intentionally ignored. With a canonical All Mail folder,
                    # every other normal folder is also redundant for ingestion. Advancing
                    # those cursors prevents an expensive repeat search on every cycle.
                    if folder_kind == "draft" or (
                        folder_kind == "normal" and all_mail_folder and folder_name != all_mail_folder
                    ):
                        save_account_cursor(state, name, account_state, folder_name, uids[-1], uidvalidity, checkpointer=checkpointer)
                        logger.info("Skipped %s pending messages from redundant folder %s", len(uids), folder_name)
                        continue

                    uids_to_process = uids[:settings["batch_size"]]
                    logger.info(
                        "%s %s messages from %s using header-first deduplication",
                        "Purging" if folder_kind == "quarantine" else "Reviewing",
                        len(uids_to_process),
                        folder_name,
                    )
                    try:
                        header_map = fetch_message_headers(client, uids_to_process)
                    except Exception as error:
                        logger.warning("Could not fetch headers from folder %s: %s", folder_name, error)
                        continue
                    headers_fetched += len(header_map)

                    # Header fetches can overlap a mailbox reset. Recheck before using
                    # the UID/header pairs or advancing any cursor for this epoch.
                    selected = client.select_folder(folder_name, readonly=True)
                    if str(selected[b'UIDVALIDITY']) != uidvalidity:
                        logger.warning("UIDVALIDITY changed while scanning %s; deferring account", folder_name)
                        checkpointer.flush()
                        deferred_status(
                            name, started_at, folders_seen, messages_processed, headers_fetched, deduplicated,
                            "UIDVALIDITY changed during scan; remaining email messages were deferred.",
                        )
                        return True

                    for uid in uids_to_process:
                        summary = header_map.get(uid)
                        if summary is None:
                            logger.warning(
                                "Missing header for UID %s in %s; halting folder cursor advancement",
                                uid,
                                folder_name,
                            )
                            blocked_folders[folder_name] = f"missing header for UID {uid}"
                            blocked_from_uid[folder_name] = uid
                            break
                        candidates.append({
                            "folder": folder_name,
                            "kind": folder_kind,
                            "uidvalidity": uidvalidity,
                            "summary": summary,
                        })

                quarantine_keys = {
                    message_dedupe_key(candidate["summary"])
                    for candidate in candidates
                    if candidate["kind"] == "quarantine" and message_dedupe_key(candidate["summary"])
                }
                seen_message_ids = set()
                purged_message_ids = set()
                selected_folder = None
                body_cache = {}
                batch_disabled = set()

                # Process quarantine headers first so a message that exists in both a
                # quarantine folder and a normal folder is not re-added to memory.
                ordered_candidates = sorted(
                    candidates,
                    key=lambda candidate: candidate["kind"] != "quarantine",
                )
                for candidate_index, candidate in enumerate(ordered_candidates):
                    if _shutdown_requested:
                        break
                    folder_name = candidate["folder"]
                    folder_kind = candidate["kind"]
                    summary = candidate["summary"]
                    uid = summary["uid"]
                    uidvalidity = candidate["uidvalidity"]
                    if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                        continue
                    key = message_dedupe_key(summary)

                    if folder_kind == "quarantine":
                        if key and key in purged_message_ids:
                            save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                            deduplicated += 1
                            continue
                        if delete_from_memory({
                            "account_name": name,
                            "uid": uid,
                            "uidvalidity": uidvalidity,
                            "subject": summary["subject"],
                            "from": summary["from"],
                            "to": summary["to"],
                            "date": summary["date"],
                            "folder": folder_name,
                            "message_id": summary["message_id"],
                            "reason": "quarantine folder",
                        }):
                            save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                            if key:
                                purged_message_ids.add(key)
                            messages_processed += 1
                            continue

                        checkpointer.flush()
                        deferred_status(name, started_at, folders_seen, messages_processed, headers_fetched, deduplicated)
                        return True

                    if key and (key in seen_message_ids or key in quarantine_keys):
                        save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                        deduplicated += 1
                        continue

                    if selected_folder != folder_name:
                        selected = client.select_folder(folder_name, readonly=True)
                        if str(selected[b'UIDVALIDITY']) != uidvalidity:
                            logger.warning("UIDVALIDITY changed during scan of %s; deferring account", folder_name)
                            checkpointer.flush()
                            deferred_status(
                                name, started_at, folders_seen, messages_processed, headers_fetched, deduplicated,
                                "UIDVALIDITY changed during scan; remaining email messages were deferred.",
                            )
                            return True
                        selected_folder = folder_name
                        body_cache.clear()

                    if uid not in body_cache and folder_name not in batch_disabled:
                        chunk_uids = []
                        planned_keys = set()
                        for upcoming in ordered_candidates[candidate_index:]:
                            if upcoming["kind"] != "normal" or upcoming["folder"] != folder_name:
                                break
                            upcoming_summary = upcoming["summary"]
                            upcoming_uid = upcoming_summary["uid"]
                            upcoming_key = message_dedupe_key(upcoming_summary)
                            if upcoming_key and (
                                upcoming_key in seen_message_ids
                                or upcoming_key in quarantine_keys
                                or upcoming_key in planned_keys
                            ):
                                continue
                            if upcoming_uid in body_cache:
                                continue
                            chunk_uids.append(upcoming_uid)
                            if upcoming_key:
                                planned_keys.add(upcoming_key)
                            if len(chunk_uids) >= DEFAULT_BODY_FETCH_CHUNK_SIZE:
                                break

                        if len(chunk_uids) > 1:
                            try:
                                fetched_bodies = fetch_message_bodies(client, chunk_uids)
                                if isinstance(fetched_bodies, dict):
                                    body_cache.update(fetched_bodies)
                            except Exception as error:
                                batch_disabled.add(folder_name)
                                logger.warning(
                                    "Batched body fetch failed for %s UIDs in %s; falling back to per-UID fetch: %s",
                                    len(chunk_uids),
                                    folder_name,
                                    type(error).__name__,
                                )

                    try:
                        msg_data = body_cache.pop(uid, None)
                        if msg_data is None:
                            msg_data = client.fetch([uid], BODY_FETCH_ITEMS)[uid]
                        raw_email = msg_data[b'RFC822']
                        msg = email.message_from_bytes(raw_email)
                        subject = decode_header_value(msg.get("Subject", "No Subject"))
                        from_ = msg.get("From")
                        to_ = msg.get("To")
                        date_ = str(msg_data[b'INTERNALDATE'])
                        message_id = normalize_message_id(msg.get("Message-ID"))
                        thread_headers = extract_thread_headers(msg)

                        body = ""
                        attachments = []
                        if msg.is_multipart():
                            for part in msg.walk():
                                content_disposition = str(part.get("Content-Disposition", ""))
                                if "attachment" in content_disposition or part.get_filename():
                                    filename = part.get_filename()
                                    if filename:
                                        filename_str = decode_header_value(filename)
                                        attachments.append(filename_str)

                                        payload_bytes = part.get_payload(decode=True)
                                        if payload_bytes:
                                            ext = filename_str.lower().split('.')[-1]
                                            extracted_text = ""
                                            try:
                                                if ext == 'txt':
                                                    extracted_text = payload_bytes.decode(errors='ignore')
                                                elif ext == 'pdf':
                                                    pdf_file = io.BytesIO(payload_bytes)
                                                    reader = PdfReader(pdf_file)
                                                    extracted_text = "\n".join(
                                                        page.extract_text() or "" for page in reader.pages
                                                    )
                                                elif ext == 'docx':
                                                    docx_file = io.BytesIO(payload_bytes)
                                                    extracted_text = docx2txt.process(docx_file)
                                            except Exception:
                                                pass

                                            if extracted_text.strip():
                                                body += f"\n\n--- Attachment Content: {filename_str} ---\n"
                                                body += extracted_text[:settings["attachment_text_limit"]]
                                                body += "\n--- End Attachment ---"
                                    continue

                                if part.get_content_type() == "text/plain" and not body:
                                    try:
                                        body = part.get_payload(decode=True).decode(errors='ignore')
                                    except Exception:
                                        pass
                                elif part.get_content_type() == "text/html" and not body:
                                    try:
                                        html_body = part.get_payload(decode=True).decode(errors='ignore')
                                        body = clean_text(html_body)
                                    except Exception:
                                        pass
                        else:
                            try:
                                body = msg.get_payload(decode=True).decode(errors='ignore')
                            except Exception:
                                pass

                        if attachments:
                            body += "\n\nAttachments: " + ", ".join(attachments)

                        if push_to_memory({
                            "account_name": name,
                            "uid": uid,
                            "uidvalidity": uidvalidity,
                            "subject": subject,
                            "from": from_,
                            "to": to_,
                            "date": date_,
                            "body": body,
                            "folder": folder_name,
                            "message_id": message_id,
                            **thread_headers,
                        }):
                            save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                            if key or message_id:
                                seen_message_ids.add(key or message_id)
                            messages_processed += 1
                        else:
                            checkpointer.flush()
                            deferred_status(name, started_at, folders_seen, messages_processed, headers_fetched, deduplicated)
                            return True
                    except Exception as error:
                        logger.error("Error processing email UID %s in %s: %s", uid, folder_name, type(error).__name__)
                        blocked_folders[folder_name] = f"UID {uid}: {sanitize_worker_error(name, error)}"
                        blocked_from_uid[folder_name] = uid

        except Exception as error:
            checkpointer.flush()
            human_error = sanitize_worker_error(name, error)
            logger.error("Error connecting to account %s: %s", name, error)
            save_status({
                "service": "email-worker",
                "status": "error",
                "current_account": name,
                "last_cycle_started_at": started_at,
                "last_cycle_finished_at": utc_now(),
                "last_error": human_error,
                "items_processed": messages_processed,
                "details": {
                    "folders_seen": folders_seen,
                    "headers_fetched": headers_fetched,
                    "deduplicated": deduplicated,
                },
                "updated_at": utc_now(),
            })
            return False

        checkpointer.flush()

        if blocked_folders:
            summary_text = "; ".join(
                f"{folder} ({reason})" for folder, reason in blocked_folders.items()
            )
            deferred_status(
                name,
                started_at,
                folders_seen,
                messages_processed,
                headers_fetched,
                deduplicated,
                f"Halted folder cursor advancement due to per-UID errors: {summary_text}",
            )
            return True

        save_status({
            "service": "email-worker",
            "status": "idle",
            "current_account": name,
            "last_cycle_started_at": started_at,
            "last_cycle_finished_at": utc_now(),
            "last_success_at": utc_now(),
            "items_processed": messages_processed,
            "details": {
                "folders_seen": folders_seen,
                "headers_fetched": headers_fetched,
                "deduplicated": deduplicated,
            },
            "updated_at": utc_now(),
        })
        return True
    finally:
        checkpointer.flush()

def load_accounts(path=None):
    accounts_path = path or ACCOUNTS_PATH
    with open(accounts_path, 'r', encoding='utf-8') as f:
        accounts = json.load(f)
    if not isinstance(accounts, list):
        raise ValueError("Accounts file must contain a list")
    return [account for account in accounts if isinstance(account, dict)]


def _backend_headers():
    return {"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"}


def fetch_backend_memories_page(before_id=None, limit=BACKFILL_PAGE_SIZE, document_max_chars=None):
    """Fetch one page of email memories (active only) from the backend."""
    params = {"limit": max(1, min(int(limit), 250)), "include_inactive": "false"}
    if before_id is not None:
        params["before_id"] = before_id
    if document_max_chars is not None:
        params["document_max_chars"] = int(document_max_chars)
    resp = session.get(
        f"{AGENTMEMORY_URL}/memories/emails",
        params=params,
        headers=_backend_headers(),
        timeout=35,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Backend memory list failed with status {resp.status_code}")
    payload = resp.json()
    memories = payload.get("memories") if isinstance(payload, dict) else None
    if not isinstance(memories, list):
        raise RuntimeError("Backend memory list returned an unexpected payload")
    return memories


def fetch_backend_memory(memory_id):
    """Fetch one email memory by numeric id, or None when it does not exist."""
    resp = session.get(
        f"{AGENTMEMORY_URL}/memories/emails/{memory_id}",
        headers=_backend_headers(),
        timeout=35,
    )
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise RuntimeError(f"Backend memory fetch failed with status {resp.status_code}")
    payload = resp.json()
    memory = payload.get("memory") if isinstance(payload, dict) else None
    if not isinstance(memory, dict):
        raise RuntimeError("Backend memory fetch returned an unexpected payload")
    return memory


def update_backend_thread_headers(memory_id, fields, expected):
    """Metadata-only update (never sends content, so no re-embedding is queued)."""
    payload = {
        "id": str(memory_id),
        "category": "emails",
        "metadata": dict(fields),
        "expected_mail": {key: expected.get(key) for key in (
            "account", "folder", "uid", "uidvalidity", "message_id",
            "sender", "subject", "date", "thread_headers_version")},
    }
    resp = session.post(
        f"{AGENTMEMORY_URL}/update",
        json=payload,
        headers=_backend_headers(),
        timeout=35,
    )
    if resp.status_code not in (200, 201):
        logger.warning("Backend thread-header update failed with status %s", resp.status_code)
        return False
    return True


def reconcile_deduplicated_email(memory_id, email_data):
    """Refresh a deduplicated row's live IMAP identity after a mailbox reset.

    ``/remember`` deduplicates by account + Message-ID but deliberately returns
    the existing row. A changed UIDVALIDITY means its saved UID may now refer to
    a different message, so confirm the row and update only metadata.
    """
    try:
        current = fetch_backend_memory(memory_id)
    except Exception as error:
        logger.warning("Could not verify deduplicated email %s (%s)", memory_id, type(error).__name__)
        return False
    metadata = current.get("metadata") if isinstance(current, dict) else None
    incoming_account = sanitize_str(email_data.get("account_name")).strip()
    incoming_folder = sanitize_str(email_data.get("folder")).strip()
    incoming_uid = sanitize_str(email_data.get("uid")).strip()
    incoming_validity = sanitize_str(email_data.get("uidvalidity")).strip()
    incoming_message_id = normalize_message_id(email_data.get("message_id"))
    if not is_active_memory_metadata(metadata):
        return True
    if (
        not incoming_account or not incoming_folder or not incoming_uid.isdigit()
        or not incoming_validity or not incoming_message_id
        or sanitize_str(metadata.get("account")).strip() != incoming_account
        or normalize_message_id(metadata.get("message_id")) != incoming_message_id
    ):
        # The backend's dedupe response did not identify the same active email;
        # leave the row alone and let normal ingestion continue.
        return True

    old_uid = sanitize_str(metadata.get("uid")).strip()
    old_folder = sanitize_str(metadata.get("folder")).strip()
    old_validity = sanitize_str(metadata.get("uidvalidity")).strip()
    if (
        old_folder == incoming_folder and old_uid == incoming_uid
        and old_validity and _same_uidvalidity(old_validity, incoming_validity)
    ):
        return True

    fields = {
        "account": incoming_account,
        "folder": incoming_folder,
        "uid": incoming_uid,
        "uidvalidity": incoming_validity,
        "message_id": incoming_message_id,
        **thread_metadata_fields(email_data),
    }
    try:
        return update_backend_thread_headers(memory_id, fields, metadata)
    except Exception as error:
        logger.warning("Could not reconcile deduplicated email %s (%s)", memory_id, type(error).__name__)
        return False


def _email_identity_from_metadata(metadata, *, require_uidvalidity=True, require_message_id=True):
    if not isinstance(metadata, dict):
        return None
    account = sanitize_str(metadata.get("account"))
    folder = sanitize_str(metadata.get("folder"))
    uid_raw = sanitize_str(metadata.get("uid")).strip()
    uidvalidity = sanitize_str(metadata.get("uidvalidity")).strip()
    message_id = normalize_message_id(metadata.get("message_id"))
    if (
        not account.strip() or not folder.strip()
        or (require_uidvalidity and not uidvalidity)
        or (require_message_id and not message_id)
    ):
        return None
    try:
        uid = int(uid_raw)
    except (TypeError, ValueError):
        return None
    if uid <= 0:
        return None
    return {
        "account": account,
        "folder": folder,
        "uid": uid,
        "uidvalidity": uidvalidity,
        "message_id": message_id,
    }


def _identity_matches_metadata(identity, metadata):
    if not isinstance(metadata, dict):
        return False
    current = _email_identity_from_metadata(metadata)
    if current is None:
        return False
    return (
        current["account"] == identity["account"]
        and current["folder"] == identity["folder"]
        and current["uid"] == identity["uid"]
        and _same_uidvalidity(current["uidvalidity"], identity["uidvalidity"])
        and current["message_id"] == identity["message_id"]
    )


def _backfill_identity_matches(identity, metadata):
    """Compare a backfill snapshot, allowing its legacy UIDVALIDITY to be absent."""
    current = _email_identity_from_metadata(
        metadata, require_uidvalidity=False, require_message_id=False)
    if current is None:
        return False
    return (
        current["account"] == identity["account"]
        and current["folder"] == identity["folder"]
        and current["uid"] == identity["uid"]
        and current["uidvalidity"] == identity["uidvalidity"]
        and current["message_id"] == identity["message_id"]
    )


def _normalize_header_identity_value(value):
    return " ".join(sanitize_str(value).split())


def _same_internal_date(left, right):
    left_text = sanitize_str(left).strip()
    right_text = sanitize_str(right).strip()
    if not left_text or not right_text:
        return False
    parsed = []
    for value in (left_text, right_text):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            parsed.append(dt.timestamp())
        except (TypeError, ValueError, OverflowError):
            try:
                dt = parsedate_to_datetime(value)
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    parsed.append(dt.timestamp())
                else:
                    parsed.append(None)
            except (TypeError, ValueError, OverflowError):
                parsed.append(None)
    if parsed[0] is not None and parsed[1] is not None:
        return parsed[0] == parsed[1]
    return left_text == right_text


def _matches_legacy_header_fingerprint(summary, metadata):
    """Require exact sender, subject, and internal date when Message-ID is absent."""
    return (
        _normalize_header_identity_value(summary.get("subject"))
        == _normalize_header_identity_value(metadata.get("subject"))
        and _normalize_header_identity_value(summary.get("from"))
        == _normalize_header_identity_value(metadata.get("sender"))
        and _same_internal_date(summary.get("date"), metadata.get("date"))
    )


def _backfill_candidate(record, account_name, stats):
    metadata = record.get("metadata") if isinstance(record, dict) else None
    if not isinstance(metadata, dict):
        stats["skipped"] += 1
        return None
    record_id = sanitize_str(record.get("id")).strip()
    try:
        record_id_int = int(record_id)
    except (TypeError, ValueError):
        stats["skipped"] += 1
        return None
    if record_id_int <= 0:
        stats["skipped"] += 1
        return None
    if sanitize_str(metadata.get("thread_headers_version")).strip() == str(THREAD_HEADERS_VERSION):
        stats["skipped"] += 1
        return None
    if not is_active_memory_metadata(metadata):
        stats["skipped"] += 1
        return None
    identity = _email_identity_from_metadata(
        metadata, require_uidvalidity=False, require_message_id=False)
    if identity is None:
        stats["skipped"] += 1
        return None
    if account_name and identity["account"] != account_name:
        stats["skipped"] += 1
        return None
    if not identity["message_id"] and not all(
        sanitize_str(metadata.get(key)).strip() for key in ("subject", "sender", "date")
    ):
        # A bare UID is not enough to identify a legacy message safely.
        stats["skipped"] += 1
        return None
    stats["eligible"] += 1
    return {"id": str(record_id_int), "metadata": metadata, "identity": identity}


def _collect_backfill_candidates(*, limit, account_name, memory_id, page_size, stats):
    if memory_id is not None:
        record = fetch_backend_memory(memory_id)
        stats["scanned"] += 1
        if record is None:
            stats["skipped"] += 1
            return []
        candidate = _backfill_candidate(record, account_name, stats)
        return [candidate] if candidate else []

    candidates = []
    before_id = None
    while limit is None or len(candidates) < limit:
        page = fetch_backend_memories_page(before_id=before_id, limit=page_size)
        if not page:
            break
        last_id = None
        for record in page:
            stats["scanned"] += 1
            candidate = _backfill_candidate(record, account_name, stats)
            if candidate:
                candidates.append(candidate)
            if isinstance(record, dict):
                try:
                    last_id = int(sanitize_str(record.get("id")).strip())
                except (TypeError, ValueError):
                    pass
            if limit is not None and len(candidates) >= limit:
                break
        if last_id is None or (before_id is not None and last_id >= before_id):
            break
        before_id = last_id
        if len(page) < page_size:
            break
    return candidates


def _load_header_repair_state(state_file, account_name):
    try:
        with open(state_file, "r", encoding="utf-8") as source:
            state = json.load(source)
    except FileNotFoundError:
        return None, []
    if not isinstance(state, dict) or state.get("version") != 1 or state.get("account") != account_name:
        raise ValueError("Header repair state does not match this account scope")
    pending = state.get("pending", [])
    if not isinstance(pending, list) or not all(isinstance(k, str) and k.isdigit() for k in pending):
        raise ValueError("Invalid pending header IDs")
    before_id = state.get("before_id")
    if before_id is None:
        return None, pending
    try:
        value = int(before_id)
    except (TypeError, ValueError):
        raise ValueError("Header repair state has an invalid before_id")
    return (value if value > 0 else None), pending


def _save_header_repair_state(state_file, account_name, before_id, pending):
    os.makedirs(os.path.dirname(os.path.abspath(state_file)), exist_ok=True)
    temp_path = f"{state_file}.tmp"
    with open(temp_path, "w", encoding="utf-8") as target:
        json.dump({
            "version": 1,
            "account": account_name,
            "before_id": before_id,
            "pending": list(dict.fromkeys(pending)),
            "updated_at": utc_now(),
        }, target)
        target.flush()
        os.fsync(target.fileno())
    os.replace(temp_path, state_file)


def backfill_thread_headers(*, apply_changes=False, limit=200, account_name=None,
                            memory_id=None, page_size=BACKFILL_PAGE_SIZE,
                            fetch_chunk_size=BACKFILL_FETCH_CHUNK_SIZE,
                            resume=False, state_file=None):
    """Header-only backfill for legacy email memories.

    Dry-run by default: headers are fetched (read-only IMAP) and compared,
    but the backend is never written unless ``apply_changes`` is true.
    Every write is preceded by IMAP identity checks and a fresh backend check.
    Messages with Message-ID require an exact ID match. Rows without one
    require exact subject, sender, and internal date matches; a changed epoch
    additionally requires one unique IMAP search result. The backend row must
    still be active and retain its original identity and legacy status.
    Returns a statistics dict; backend/account-config failures raise.
    """
    stats = {"scanned": 0, "eligible": 0, "would_update": 0, "updated": 0, "skipped": 0, "errors": 0}
    if limit is not None and int(limit) < 0:
        raise ValueError("limit must not be negative")
    if limit == 0:
        return stats
    page_size = max(1, min(int(page_size), 250))
    fetch_chunk_size = max(1, int(fetch_chunk_size))

    if resume and not apply_changes:
        raise ValueError("--resume requires --apply")
    if resume and memory_id is not None:
        raise ValueError("--resume cannot be combined with --memory-id")
    if state_file is None:
        state_file = HEADER_REPAIR_STATE_PATH
    start_before_id, pending = _load_header_repair_state(state_file, account_name) if resume else (None, [])

    def defer(records):
        stats["errors"] += len(records)
        pending.extend(record["id"] for record in records)

    last_scanned_id = None
    if memory_id is None:
        candidates = []
        before_id = start_before_id
        while limit is None or len(candidates) < limit:
            page = fetch_backend_memories_page(before_id=before_id, limit=page_size)
            if not page:
                break
            last_id = None
            for record in page:
                stats["scanned"] += 1
                if isinstance(record, dict):
                    try:
                        last_id = int(sanitize_str(record.get("id")).strip())
                    except (TypeError, ValueError):
                        pass
                candidate = _backfill_candidate(record, account_name, stats)
                if candidate:
                    candidates.append(candidate)
                if limit is not None and len(candidates) >= limit:
                    break
            if last_id is None or (before_id is not None and last_id >= before_id):
                break
            last_scanned_id = last_id
            before_id = last_id
            if len(page) < page_size or (limit is not None and len(candidates) >= limit):
                break
    else:
        candidates = _collect_backfill_candidates(
            limit=limit,
            account_name=account_name,
            memory_id=memory_id,
            page_size=page_size,
            stats=stats,
        )
    if resume and not candidates and pending:
        # Retry deferred IDs in rotation after the main scan. Never let one
        # unavailable mailbox block unrelated accounts or mark a failed run done.
        retry, pending = pending[:limit], pending[limit:]
        for mid in retry:
            try:
                record = fetch_backend_memory(mid)
            except Exception:
                pending.append(mid)
                stats["errors"] += 1
                continue
            stats["scanned"] += 1
            candidate = _backfill_candidate(record, account_name, stats)
            if candidate:
                candidates.append(candidate)
    if not candidates:
        if resume:
            _save_header_repair_state(state_file, account_name, last_scanned_id or start_before_id, pending)
            stats["pending"] = len(pending)
        return stats

    accounts_by_name = {}
    for account in load_accounts():
        name = account.get("name")
        if name and name not in accounts_by_name:
            accounts_by_name[name] = account

    # Group by account, then folder, preserving backend order.
    by_account = {}
    for candidate in candidates:
        by_account.setdefault(candidate["identity"]["account"], []).append(candidate)

    for account_name_group, account_candidates in by_account.items():
        account = accounts_by_name.get(account_name_group)
        if account is None:
            logger.warning("Backfill: no configured account %s; skipping %s record(s)",
                           account_name_group, len(account_candidates))
            stats["skipped"] += len(account_candidates)
            defer(account_candidates)
            continue
        client_ctx = None
        try:
            host = account["host"]
            port = int(account.get("port") or 993)
            use_ssl = parse_bool(account.get("ssl"), True)
            user = account["user"]
            password = account["password"]
            client_ctx = open_imap_client(host, port, ssl=use_ssl, timeout=IMAP_TIMEOUT_SECONDS)
            client = client_ctx.__enter__()
            client.login(user, password)
        except Exception as error:
            if client_ctx is not None:
                try:
                    client_ctx.__exit__(None, None, None)
                except Exception:
                    pass
            logger.warning("Backfill: could not connect account %s (%s)",
                           account_name_group, type(error).__name__)
            stats["skipped"] += len(account_candidates)
            defer(account_candidates)
            continue

        try:
            by_folder = {}
            for candidate in account_candidates:
                by_folder.setdefault(candidate["identity"]["folder"], []).append(candidate)

            for folder_name, folder_candidates in by_folder.items():
                chunks = [
                    folder_candidates[i:i + fetch_chunk_size]
                    for i in range(0, len(folder_candidates), fetch_chunk_size)
                ]
                for chunk in chunks:
                    try:
                        selected = client.select_folder(folder_name, readonly=True)
                        uidvalidity = sanitize_str(selected.get(b"UIDVALIDITY") or selected.get("UIDVALIDITY")).strip()
                    except Exception as error:
                        logger.warning("Backfill: could not select folder %s (%s)",
                                       folder_name, type(error).__name__)
                        stats["skipped"] += len(chunk)
                        defer(chunk)
                        continue

                    uids = list(dict.fromkeys(
                        c["identity"]["uid"] for c in chunk
                        if c["identity"]["uidvalidity"]
                        and _same_uidvalidity(c["identity"]["uidvalidity"], uidvalidity)
                    ))
                    try:
                        header_map = fetch_message_headers(client, uids) if uids else {}
                    except Exception as error:
                        logger.warning("Backfill: header fetch failed in %s (%s)",
                                       folder_name, type(error).__name__)
                        stats["skipped"] += len(chunk)
                        defer(chunk)
                        continue

                    try:
                        selected = client.select_folder(folder_name, readonly=True)
                        uidvalidity_after = sanitize_str(
                            selected.get(b"UIDVALIDITY") or selected.get("UIDVALIDITY")).strip()
                    except Exception as error:
                        logger.warning("Backfill: UIDVALIDITY re-check failed in %s (%s)",
                                       folder_name, type(error).__name__)
                        stats["skipped"] += len(chunk)
                        defer(chunk)
                        continue
                    if not (uidvalidity.isdigit() and int(uidvalidity) > 0 and _same_uidvalidity(uidvalidity, uidvalidity_after)):
                        logger.warning("Backfill: UIDVALIDITY changed in %s; skipping chunk", folder_name)
                        stats["skipped"] += len(chunk)
                        defer(chunk)
                        continue

                    for candidate in chunk:
                        identity = candidate["identity"]
                        summary = None
                        live_uid = identity["uid"]
                        epoch_matches = bool(identity["uidvalidity"]) and _same_uidvalidity(
                            uidvalidity_after, identity["uidvalidity"])
                        if epoch_matches:
                            summary = header_map.get(live_uid) or header_map.get(str(live_uid))
                            if summary:
                                if identity["message_id"]:
                                    if normalize_message_id(summary.get("message_id")) != identity["message_id"]:
                                        summary = None
                                elif not _matches_legacy_header_fingerprint(summary, candidate["metadata"]):
                                    summary = None
                        if summary is None:
                            # An old UID is unsafe after UIDVALIDITY changes (or if
                            # the legacy row has no epoch). Resolve by exact
                            # Message-ID, or by a three-field legacy fingerprint.
                            try:
                                if identity["message_id"]:
                                    criteria = [
                                        "HEADER", "Message-ID", f"<{identity['message_id']}>"
                                    ]
                                else:
                                    criteria = [
                                        "HEADER", "Subject", sanitize_str(candidate["metadata"].get("subject")),
                                        "HEADER", "From", sanitize_str(candidate["metadata"].get("sender")),
                                    ]
                                found_uids = client.search(criteria)
                                found_uids = list(dict.fromkeys(int(found) for found in found_uids))
                                if len(found_uids) > 250:
                                    stats["skipped"] += 1
                                    continue
                                found_headers = fetch_message_headers(client, found_uids) if found_uids else {}
                                if any(not found_headers.get(uid) for uid in found_uids):
                                    raise RuntimeError("Incomplete header search results")
                                matches = []
                                for found_uid in found_uids:
                                    found_summary = found_headers.get(found_uid)
                                    if not found_summary:
                                        continue
                                    if identity["message_id"]:
                                        verified = normalize_message_id(found_summary.get("message_id")) == identity["message_id"]
                                    else:
                                        verified = _matches_legacy_header_fingerprint(
                                            found_summary, candidate["metadata"])
                                    if verified:
                                        matches.append((found_uid, found_summary))
                                selected = client.select_folder(folder_name, readonly=True)
                                validity_check = sanitize_str(
                                    selected.get(b"UIDVALIDITY") or selected.get("UIDVALIDITY")).strip()
                                if not _same_uidvalidity(validity_check, uidvalidity_after):
                                    raise RuntimeError("UIDVALIDITY changed during reconciliation")
                                if len(matches) == 1:
                                    live_uid, summary = matches[0]
                            except Exception as error:
                                logger.warning("Backfill: Message-ID reconciliation failed for memory %s (%s)",
                                               candidate["id"], type(error).__name__)
                                stats["skipped"] += 1
                                defer([candidate])
                                continue
                        if summary is None or int(summary.get("uid", -1)) != live_uid:
                            stats["skipped"] += 1
                            continue
                        live_identity = {
                            "account": identity["account"],
                            "folder": folder_name,
                            "uid": str(live_uid),
                            "uidvalidity": uidvalidity_after,
                        }
                        identity_changed = (
                            identity["uid"] != live_uid
                            or not identity["uidvalidity"]
                            or not _same_uidvalidity(identity["uidvalidity"], uidvalidity_after)
                        )
                        identity_fields = live_identity if identity_changed else {}
                        live_message_id = normalize_message_id(summary.get("message_id"))
                        if not identity["message_id"] and live_message_id:
                            identity_fields = {**identity_fields, "message_id": live_message_id}
                        fields = {
                            **identity_fields,
                            **thread_metadata_fields(summary),
                        }

                        if not apply_changes:
                            stats["would_update"] += 1
                            logger.info("Backfill dry-run: would update memory %s (%s %s UID %s)",
                                        candidate["id"], account_name_group, folder_name, identity["uid"])
                            continue

                        # Apply path: re-verify the backend record immediately before writing.
                        try:
                            fresh = fetch_backend_memory(candidate["id"])
                        except Exception as error:
                            logger.warning("Backfill: backend re-check failed for memory %s (%s)",
                                           candidate["id"], type(error).__name__)
                            stats["skipped"] += 1
                            defer([candidate])
                            continue
                        fresh_metadata = fresh.get("metadata") if isinstance(fresh, dict) else None
                        if (
                            fresh is None
                            or not is_active_memory_metadata(fresh_metadata)
                            or not _backfill_identity_matches(identity, fresh_metadata)
                            or (not identity["message_id"] and
                                not _matches_legacy_header_fingerprint(summary, fresh_metadata))
                            or sanitize_str(fresh_metadata.get("thread_headers_version")).strip()
                            == str(THREAD_HEADERS_VERSION)
                        ):
                            stats["skipped"] += 1
                            continue
                        try:
                            ok = update_backend_thread_headers(candidate["id"], fields, fresh_metadata)
                        except Exception as error:
                            logger.warning("Backfill: backend update failed for memory %s (%s)",
                                           candidate["id"], type(error).__name__)
                            ok = False
                        if ok:
                            stats["would_update"] += 1
                            stats["updated"] += 1
                        else:
                            stats["skipped"] += 1
                            defer([candidate])
        finally:
            try:
                client_ctx.__exit__(None, None, None)
            except Exception:
                pass
    if resume:
        _save_header_repair_state(state_file, account_name, last_scanned_id or start_before_id, pending)
        stats["pending"] = len(pending)
    return stats


def build_backfill_parser():
    parser = argparse.ArgumentParser(
        prog="ingest_emails.py --backfill-thread-headers",
        description="Header-only backfill of threading metadata for legacy email memories. "
                    "Dry-run unless --apply is given.",
    )
    parser.add_argument("--backfill-thread-headers", "--backfill", action="store_true",
                        dest="backfill_thread_headers",
                        help="Run the thread-header backfill instead of the ingest loop")
    parser.add_argument("--apply", action="store_true",
                        help="Apply backend updates (default is a dry run)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Explicitly request a dry run (the default)")
    parser.add_argument("--limit", type=int, default=200,
                        help="Maximum number of legacy messages to process (default 200)")
    parser.add_argument("--account", dest="account_name", default=None,
                        help="Only process memories for this account name")
    parser.add_argument("--memory-id", dest="memory_id", default=None,
                        help="Only process this memory id")
    parser.add_argument("--resume", action="store_true",
                        help="Resume an applied repair from its saved backend memory-id cursor")
    parser.add_argument("--state-file", default=HEADER_REPAIR_STATE_PATH,
                        help="Checkpoint file used with --resume (default: worker config directory)")
    return parser


def run_backfill_cli(argv=None):
    parser = build_backfill_parser()
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run are mutually exclusive")
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must not be negative")
    try:
        stats = backfill_thread_headers(
            apply_changes=bool(args.apply),
            limit=args.limit,
            account_name=args.account_name,
            memory_id=args.memory_id,
            resume=bool(args.resume),
            state_file=args.state_file,
        )
    except Exception as error:
        logger.error("Backfill failed: %s", type(error).__name__)
        print(json.dumps({"dry_run": not args.apply, "error": type(error).__name__}, sort_keys=True))
        return 1
    print(json.dumps({"dry_run": not args.apply, **stats}, sort_keys=True))
    return 0


def main():
    _install_signal_handlers()
    while not _shutdown_requested:
        settings = load_settings()
        if not os.path.exists(ACCOUNTS_PATH):
            logger.error(f"Accounts file not found at {ACCOUNTS_PATH}")
            save_status({
                "service": "email-worker",
                "status": "waiting",
                "last_cycle_started_at": utc_now(),
                "last_cycle_finished_at": utc_now(),
                "last_error": f"Missing accounts file: {ACCOUNTS_PATH}",
                "updated_at": utc_now(),
            })
            _sleep_interruptible(settings["sleep_interval"])
            continue

        cycle_started_at = utc_now()
        failed_accounts = []

        with open(ACCOUNTS_PATH, 'r') as f:
            accounts = json.load(f)
            for account in accounts:
                if _shutdown_requested:
                    break
                if not process_account(account, settings):
                    failed_accounts.append(str(account.get("name", "unknown")))
                    continue

        if failed_accounts:
            save_status({
                "service": "email-worker",
                "status": "error",
                "current_account": failed_accounts[-1],
                "last_cycle_started_at": cycle_started_at,
                "last_cycle_finished_at": utc_now(),
                "last_error": f"{len(failed_accounts)} mailbox(es) failed: {', '.join(failed_accounts)}",
                "details": {
                    "failed_accounts": failed_accounts,
                },
                "updated_at": utc_now(),
            })

        if _shutdown_requested:
            break
        logger.info(f"Local ingest cycle finished. Sleeping for {settings['sleep_interval']} seconds...")
        _sleep_interruptible(settings["sleep_interval"])

if __name__ == "__main__":
    if any(arg in ("--backfill-thread-headers", "--backfill") for arg in sys.argv[1:]):
        raise SystemExit(run_backfill_cli(sys.argv[1:]))
    main()

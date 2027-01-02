import os
import re
import copy
import concurrent.futures
import contextlib
from collections import deque
import fcntl
import signal
import ssl
import sys
import tempfile
import threading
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
from typing import NamedTuple, Optional

import mime_structure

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
EMAIL_MEMORY_CONCURRENCY = _parse_positive_int_env("EMAIL_MEMORY_CONCURRENCY", 8)
_shutdown_requested = False


def _resolve_memory_concurrency(concurrency=None):
    raw = EMAIL_MEMORY_CONCURRENCY if concurrency is None else concurrency
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 8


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
DEAD_LETTER_PATH = os.getenv("DEAD_LETTER_PATH", "/app/config/dead-letter.json")
STATUS_PATH = os.getenv("STATUS_PATH", "/app/status/email-worker.json")
DEFAULT_CONTENT_LIMIT = _parse_positive_int_env("CONTENT_LIMIT", 100000)
DEFAULT_DEAD_LETTER_MAX_ENTRIES = _parse_positive_int_env("DEAD_LETTER_MAX_ENTRIES", 500)
PUSH_OK = "ok"
PERMANENT_FAILURE = "permanent"
TRANSIENT_FAILURE = "transient"
QUARANTINE_FLAGS = {'\\trash', '\\spam', '\\junk', '\\deleted'}
QUARANTINE_NAMES = {'spam', 'junk', 'junk e-mail', 'trash', 'deleted', 'deleted items', 'deleted messages', 'bulk mail'}
DRAFT_FLAGS = {'\\drafts'}
DRAFT_NAMES = {'draft', 'drafts'}
HEADER_FETCH_ITEMS = ['RFC822.HEADER', 'INTERNALDATE', 'RFC822.SIZE', 'BODYSTRUCTURE']
BODY_FETCH_ITEMS = ['RFC822', 'INTERNALDATE']
DEFAULT_BODY_FETCH_CHUNK_SIZE = 20
DEFAULT_BODY_FETCH_CHUNK_MAX_BYTES = _parse_positive_int_env(
    "BODY_FETCH_CHUNK_MAX_BYTES",
    10 * 1024 * 1024,
)
INDEXED_ATTACHMENT_EXTENSIONS = ('txt', 'pdf', 'docx')


THREAD_HEADERS_VERSION = 1
BACKFILL_PAGE_SIZE = 250
BACKFILL_FETCH_CHUNK_SIZE = 50
BACKFILL_RECONCILE_SEARCH_BATCH_SIZE = 25
_MAX_REFERENCES = 200

def _configure_session_pool(target_session, pool_size):
    try:
        from requests.adapters import HTTPAdapter
    except Exception:
        return
    if not hasattr(target_session, "mount"):
        return
    effective_pool_size = max(10, int(pool_size))
    adapter = HTTPAdapter(pool_connections=effective_pool_size, pool_maxsize=effective_pool_size)
    target_session.mount("http://", adapter)
    target_session.mount("https://", adapter)


session = requests.Session()
_configure_session_pool(session, EMAIL_MEMORY_CONCURRENCY)
session.headers.update({"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"})


class PushResult(NamedTuple):
    status: str
    memory_id: Optional[str] = None
    error: Optional[str] = None

    def __bool__(self):
        return self.status == PUSH_OK


def classify_http_status(status_code):
    # Auth and throttling failures are worker-wide, not per-message: defer the
    # account instead of isolating individual emails.
    if 400 <= status_code < 500 and status_code not in (401, 403, 404, 408, 429):
        return PERMANENT_FAILURE
    return TRANSIENT_FAILURE


def _response_error_detail(response, status_code):
    try:
        payload = response.json()
        if isinstance(payload, dict):
            detail = payload.get("detail") or payload.get("message")
            if detail:
                return f"HTTP {status_code}: {detail}"
    except Exception:
        pass
    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip():
        return f"HTTP {status_code}: {text.strip()[:200]}"
    return f"HTTP {status_code}"


def _normalize_push_result(result):
    if isinstance(result, PushResult):
        return result
    if result:
        return PushResult(PUSH_OK, None, None)
    return PushResult(TRANSIENT_FAILURE, None, None)


class DisallowedIMAPHostError(ValueError):
    """Raised when an IMAP host resolves to a non-global address without allowlisting."""


class DeadLetterLedgerError(RuntimeError):
    """Raised when the dead-letter ledger cannot be safely loaded or persisted."""


class CorruptDeadLetterLedgerError(DeadLetterLedgerError):
    """Raised when an existing dead-letter ledger file is corrupt or has an invalid schema."""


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
    if isinstance(error, CorruptDeadLetterLedgerError):
        return f"Dead-letter ledger is corrupt for account: {account_name}."
    if isinstance(error, DeadLetterLedgerError):
        return f"Dead-letter ledger error for account: {account_name}."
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
        "attachment_text_limit": 50000,
        "content_limit": DEFAULT_CONTENT_LIMIT,
        "dead_letter_max_entries": DEFAULT_DEAD_LETTER_MAX_ENTRIES,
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


def _validate_dead_letter_ledger(data, target_path):
    if not isinstance(data, dict):
        raise CorruptDeadLetterLedgerError(
            f"Dead-letter ledger {target_path} root must be a JSON object"
        )
    version = data.get("version")
    if version is not None and version != 1:
        raise CorruptDeadLetterLedgerError(
            f"Dead-letter ledger {target_path} has unsupported version: {version!r}"
        )
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        raise CorruptDeadLetterLedgerError(
            f"Dead-letter ledger {target_path} missing valid 'accounts' object"
        )
    for account_name, account_bucket in accounts.items():
        if not isinstance(account_bucket, dict):
            raise CorruptDeadLetterLedgerError(
                f"Dead-letter ledger {target_path} has invalid account bucket for {account_name!r}"
            )
        for folder_name, folder_bucket in account_bucket.items():
            if not isinstance(folder_bucket, dict):
                raise CorruptDeadLetterLedgerError(
                    f"Dead-letter ledger {target_path} has invalid folder bucket for {account_name!r}/{folder_name!r}"
                )
            for uidvalidity, epoch_bucket in folder_bucket.items():
                if not isinstance(epoch_bucket, dict):
                    raise CorruptDeadLetterLedgerError(
                        f"Dead-letter ledger {target_path} has invalid epoch bucket for {account_name!r}/{folder_name!r}/{uidvalidity!r}"
                    )
                for uid_key, entry in epoch_bucket.items():
                    if not isinstance(entry, dict):
                        raise CorruptDeadLetterLedgerError(
                            f"Dead-letter ledger {target_path} has invalid entry for {account_name!r}/{folder_name!r}/{uidvalidity!r}/{uid_key!r}"
                        )
    return data


_DEAD_LETTER_LOCK_STATE = threading.local()


@contextlib.contextmanager
def _dead_letter_lock(path=None, *, exclusive=True):
    """Acquire an advisory inter-process/inter-thread flock on ``<target_path>.lock``."""
    target_path = os.fspath(path or DEAD_LETTER_PATH)
    lock_path = f"{os.path.abspath(target_path)}.lock"
    held = getattr(_DEAD_LETTER_LOCK_STATE, "held", None)
    if held is None:
        held = {}
        _DEAD_LETTER_LOCK_STATE.held = held

    current = held.get(lock_path)
    if current is not None and (current["exclusive"] or not exclusive):
        current["depth"] += 1
        try:
            yield
        finally:
            current["depth"] -= 1
        return

    target_dir = os.path.dirname(lock_path)
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        held[lock_path] = {"exclusive": exclusive, "depth": 1}
        try:
            yield
        finally:
            held.pop(lock_path, None)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def load_dead_letters(path=None):
    target_path = path or DEAD_LETTER_PATH
    try:
        with _dead_letter_lock(target_path, exclusive=False):
            try:
                with open(target_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            except FileNotFoundError:
                return {"version": 1, "accounts": {}}
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.error("Corrupt dead-letter ledger %s: %s", target_path, exc)
        raise CorruptDeadLetterLedgerError(
            f"Corrupt dead-letter ledger {target_path}: {exc}"
        ) from exc
    except OSError as exc:
        logger.error("Could not read dead-letter ledger %s: %s", target_path, exc)
        raise DeadLetterLedgerError(
            f"Could not read dead-letter ledger {target_path}: {exc}"
        ) from exc
    return _validate_dead_letter_ledger(data, target_path)


def save_dead_letters(ledger, path=None):
    target_path = os.fspath(path or DEAD_LETTER_PATH)
    abs_target_path = os.path.abspath(target_path)
    target_dir = os.path.dirname(abs_target_path)
    target_name = os.path.basename(abs_target_path)
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
    payload = json.dumps(ledger)
    with _dead_letter_lock(target_path, exclusive=True):
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w',
                encoding='utf-8',
                dir=target_dir or None,
                prefix=f".{target_name}.",
                suffix=".tmp",
                delete=False,
            ) as f:
                temp_path = f.name
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, target_path)
            temp_path = None
        except BaseException:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            raise


def _dead_letter_stat_signature(path=None):
    """Return (inode, size, mtime_ns) for the dead-letter ledger, or None on OSError."""
    target_path = path or DEAD_LETTER_PATH
    try:
        st = os.stat(target_path)
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def mutate_dead_letters(mutator, path=None, *, save_if_unchanged=False):
    """Acquire the ledger lock, reload from disk, apply ``mutator``, and save atomically.

    ``mutator(ledger)`` mutates the freshly loaded ledger in place and returns a result.
    The ledger is persisted via ``save_dead_letters`` when ``mutator`` returns a truthy
    value or ``save_if_unchanged=True``. Returns ``(ledger, result)``.
    """
    target_path = path or DEAD_LETTER_PATH
    with _dead_letter_lock(target_path, exclusive=True):
        ledger = load_dead_letters(path)
        result = mutator(ledger)
        if save_if_unchanged or result:
            save_dead_letters(ledger, path)
        return ledger, result


def _update_dead_letter_entry(ledger, account_name, folder_name, uidvalidity, uid_key, fields):
    """Update fields on an existing dead-letter entry without resurrecting removed entries."""
    accounts = ledger.get("accounts")
    if not isinstance(accounts, dict):
        return False
    account_bucket = accounts.get(account_name)
    if not isinstance(account_bucket, dict):
        return False
    folder_bucket = account_bucket.get(folder_name)
    if not isinstance(folder_bucket, dict):
        return False
    epoch_bucket = folder_bucket.get(str(uidvalidity))
    if not isinstance(epoch_bucket, dict):
        return False
    entry = epoch_bucket.get(str(uid_key))
    if not isinstance(entry, dict):
        return False
    entry.update(fields)
    return True


def _iter_account_dead_letters(ledger, account_name):
    accounts = ledger.get("accounts")
    if not isinstance(accounts, dict):
        return
    account_bucket = accounts.get(account_name)
    if not isinstance(account_bucket, dict):
        return
    for folder_name, folder_bucket in account_bucket.items():
        if not isinstance(folder_bucket, dict):
            continue
        for uidvalidity, epoch_bucket in folder_bucket.items():
            if not isinstance(epoch_bucket, dict):
                continue
            for uid_key, entry in epoch_bucket.items():
                if isinstance(entry, dict):
                    yield folder_name, uidvalidity, uid_key, entry


def count_dead_letters(ledger, account_name=None):
    accounts = ledger.get("accounts")
    if not isinstance(accounts, dict):
        return 0
    if account_name is not None:
        return sum(1 for _ in _iter_account_dead_letters(ledger, account_name))
    return sum(
        sum(1 for _ in _iter_account_dead_letters(ledger, acct))
        for acct in accounts
    )


def _cleanup_dead_letter_hierarchy(ledger, account_name, folder_name=None, uidvalidity=None):
    accounts = ledger.get("accounts")
    if not isinstance(accounts, dict):
        return
    account_bucket = accounts.get(account_name)
    if not isinstance(account_bucket, dict):
        return
    if folder_name is not None:
        folder_bucket = account_bucket.get(folder_name)
        if isinstance(folder_bucket, dict):
            if uidvalidity is not None:
                epoch_bucket = folder_bucket.get(uidvalidity)
                if isinstance(epoch_bucket, dict) and not epoch_bucket:
                    del folder_bucket[uidvalidity]
            if not folder_bucket:
                del account_bucket[folder_name]
    if not account_bucket:
        del accounts[account_name]


def remove_dead_letter(ledger, account_name, folder_name, uidvalidity, uid):
    accounts = ledger.get("accounts")
    if not isinstance(accounts, dict):
        return False
    account_bucket = accounts.get(account_name)
    if not isinstance(account_bucket, dict):
        return False
    folder_bucket = account_bucket.get(folder_name)
    if not isinstance(folder_bucket, dict):
        return False
    epoch_key = str(uidvalidity)
    epoch_bucket = folder_bucket.get(epoch_key)
    if not isinstance(epoch_bucket, dict):
        return False
    uid_key = str(int(uid)) if str(uid).isdigit() else str(uid)
    if uid_key not in epoch_bucket:
        return False
    del epoch_bucket[uid_key]
    _cleanup_dead_letter_hierarchy(ledger, account_name, folder_name, epoch_key)
    return True


def prune_dead_letters_for_uidvalidity(ledger, account_name, folder_name, current_uidvalidity):
    if not _is_valid_uidvalidity(current_uidvalidity):
        return 0
    accounts = ledger.get("accounts")
    if not isinstance(accounts, dict):
        return 0
    account_bucket = accounts.get(account_name)
    if not isinstance(account_bucket, dict):
        return 0
    folder_bucket = account_bucket.get(folder_name)
    if not isinstance(folder_bucket, dict):
        return 0
    stale_epochs = [
        stored_validity
        for stored_validity in list(folder_bucket.keys())
        if not _same_uidvalidity(stored_validity, current_uidvalidity)
    ]
    pruned = 0
    for stale_validity in stale_epochs:
        epoch_bucket = folder_bucket.pop(stale_validity, None)
        if isinstance(epoch_bucket, dict):
            pruned += len(epoch_bucket)
    if stale_epochs:
        _cleanup_dead_letter_hierarchy(ledger, account_name, folder_name)
    return pruned


def _has_stale_dead_letter_epochs(ledger, account_name, observed_epochs):
    """Return True if any observed folder has dead-letter entries from a different UIDVALIDITY."""
    accounts = ledger.get("accounts")
    if not isinstance(accounts, dict):
        return False
    account_bucket = accounts.get(account_name)
    if not isinstance(account_bucket, dict):
        return False
    for folder_name, current_uidvalidity in observed_epochs.items():
        if not _is_valid_uidvalidity(current_uidvalidity):
            continue
        folder_bucket = account_bucket.get(folder_name)
        if not isinstance(folder_bucket, dict):
            continue
        for stored_validity in folder_bucket.keys():
            if not _same_uidvalidity(stored_validity, current_uidvalidity):
                return True
    return False


def record_dead_letter(
    ledger,
    *,
    account_name,
    folder_name,
    uidvalidity,
    uid,
    operation,
    error,
    subject="",
    message_id="",
    max_entries=None,
):
    accounts = ledger.setdefault("accounts", {})
    account_bucket = accounts.setdefault(account_name, {})
    folder_bucket = account_bucket.setdefault(folder_name, {})
    epoch_key = str(uidvalidity)
    epoch_bucket = folder_bucket.setdefault(epoch_key, {})
    uid_int = int(uid)
    uid_key = str(uid_int)

    epoch_bucket[uid_key] = {
        "account": sanitize_str(account_name),
        "folder": sanitize_str(folder_name),
        "uidvalidity": epoch_key,
        "uid": uid_int,
        "operation": sanitize_str(operation) or "ingest",
        "error": sanitize_str(error),
        "subject": sanitize_str(subject),
        "message_id": normalize_message_id(message_id),
        "recorded_at": utc_now(),
    }

    cap = max(1, int(max_entries if max_entries is not None else DEFAULT_DEAD_LETTER_MAX_ENTRIES))
    entries = list(_iter_account_dead_letters(ledger, account_name))
    excess = len(entries) - cap
    if excess > 0:
        newest_key = (folder_name, epoch_key, uid_key)
        evictable = [
            item for item in entries
            if (item[0], item[1], item[2]) != newest_key
        ]
        evictable.sort(
            key=lambda item: (
                str(item[3].get("recorded_at", "")),
                item[0],
                item[1],
                int(item[2]) if str(item[2]).isdigit() else 0,
            )
        )
        for evict_folder, evict_validity, evict_uid, _entry in evictable[:excess]:
            remove_dead_letter(ledger, account_name, evict_folder, evict_validity, evict_uid)
    return True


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


def _is_valid_uidvalidity(value):
    text = sanitize_str(value).strip()
    return text.isascii() and text.isdigit() and int(text) > 0


def _extract_uidvalidity(selected):
    if not isinstance(selected, dict):
        return ""
    raw = selected.get(b"UIDVALIDITY")
    if raw is None or raw == "":
        raw = selected.get("UIDVALIDITY")
    if isinstance(raw, bytes):
        raw = raw.decode("ascii", errors="replace")
    return sanitize_str(raw).strip()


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
            charset = encoding or "utf-8"
            try:
                decoded.append(fragment.decode(charset, errors="replace"))
            except (LookupError, UnicodeError, ValueError, TypeError):
                decoded.append(fragment.decode("utf-8", errors="replace"))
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


def _parse_rfc822_size(msg_data):
    if not isinstance(msg_data, dict):
        return None
    if b'RFC822.SIZE' in msg_data:
        raw_size = msg_data[b'RFC822.SIZE']
    elif 'RFC822.SIZE' in msg_data:
        raw_size = msg_data['RFC822.SIZE']
    else:
        return None
    if isinstance(raw_size, bool) or raw_size is None:
        return None
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        return None
    return size if size >= 0 else None


def parse_message_headers(uid, msg_data):
    """Extract the fields needed for deduplication from RFC822 headers only."""
    raw_headers = msg_data.get(b'RFC822.HEADER') or msg_data.get('RFC822.HEADER') or b''
    msg = email.message_from_bytes(raw_headers)
    raw_from = msg.get("From")
    raw_to = msg.get("To")
    summary = {
        "uid": uid,
        "subject": decode_header_value(msg.get("Subject", "No Subject")),
        "from": sanitize_str(raw_from),
        "to": sanitize_str(raw_to),
        "_raw_from": raw_from,
        "_raw_to": raw_to,
        "date": str(msg_data.get(b'INTERNALDATE') or msg_data.get('INTERNALDATE') or ""),
        "date_header": sanitize_str(msg.get("Date")),
        "message_id": normalize_message_id(msg.get("Message-ID")),
        "rfc822_size": _parse_rfc822_size(msg_data),
        "bodystructure": mime_structure.lookup_fetch_item(
            msg_data, b'BODYSTRUCTURE', 'BODYSTRUCTURE'
        ),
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


_DEFAULT_FETCH_MESSAGE_HEADERS = fetch_message_headers


def fetch_message_headers_with_errors(client, uids):
    """Fetch small headers and isolate per-UID parse errors from IMAP transport errors."""
    if not uids:
        return {}, {}
    fetched = client.fetch(uids, HEADER_FETCH_ITEMS)
    headers = {}
    parse_errors = {}
    for uid, msg_data in fetched.items():
        try:
            headers[uid] = parse_message_headers(uid, msg_data)
        except Exception as error:
            parse_errors[uid] = error
    return headers, parse_errors


def fetch_message_bodies(client, uids):
    """Fetch full RFC822 message bodies for a bounded group of UIDs."""
    if not uids:
        return {}
    return client.fetch(uids, BODY_FETCH_ITEMS)


def plan_message_selective_fetch(summary):
    """Build (or reuse cached) SelectiveFetchPlan from a Phase 1 header summary."""
    if not isinstance(summary, dict):
        return None
    if "_selective_plan" in summary:
        return summary["_selective_plan"]
    plan = mime_structure.plan_selective_fetch(
        summary.get("bodystructure"),
        indexed_extensions=INDEXED_ATTACHMENT_EXTENSIONS,
        decode_header_fn=decode_header_value,
    )
    summary["_selective_plan"] = plan
    return plan


def fetch_selective_message_bodies(client, plans_by_uid):
    """Fetch only indexed BODY.PEEK[section] parts, grouping UIDs by section set.

    UIDs whose plan is ``None`` fall back to ``fetch_message_bodies`` (full ``RFC822``).
    Returns a dict mapping ``uid`` to ``("selective", section_row, plan)`` or
    ``("rfc822", msg_data)``.
    """
    if not plans_by_uid:
        return {}
    result = {}
    section_groups = {}
    fallback_uids = []

    for uid, plan in plans_by_uid.items():
        if plan is None:
            fallback_uids.append(uid)
        elif not plan.sections:
            result[uid] = ("selective", {}, plan)
        else:
            section_groups.setdefault(plan.sections, []).append(uid)

    for sections, group_uids in section_groups.items():
        fetch_items = [f"BODY.PEEK[{sec}]" for sec in sections]
        fetched = client.fetch(group_uids, fetch_items)
        if not isinstance(fetched, dict):
            raise TypeError(
                f"Expected dict from selective client.fetch, got {type(fetched).__name__}"
            )
        for uid in group_uids:
            if uid in fetched:
                row = fetched[uid]
                if isinstance(row, dict):
                    result[uid] = ("selective", row, plans_by_uid[uid])

    if fallback_uids:
        fetched = fetch_message_bodies(client, fallback_uids)
        if not isinstance(fetched, dict):
            raise TypeError(
                f"Expected dict from fetch_message_bodies, got {type(fetched).__name__}"
            )
        for uid in fallback_uids:
            if uid in fetched:
                result[uid] = ("rfc822", fetched[uid])

    return result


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

def push_to_memory(email_data, content_limit=None):
    try:
        # Construct content
        content = f"Subject: {sanitize_str(email_data['subject'])}\n"
        content += f"From: {sanitize_str(email_data['from'])}\n"
        content += f"Date: {sanitize_str(email_data['date'])}\n\n"

        raw_limit = content_limit if content_limit is not None else email_data.get("content_limit", DEFAULT_CONTENT_LIMIT)
        try:
            effective_limit = int(raw_limit)
        except (TypeError, ValueError):
            effective_limit = DEFAULT_CONTENT_LIMIT
        if effective_limit < 0:
            effective_limit = DEFAULT_CONTENT_LIMIT

        full_body = sanitize_str(email_data['body'])
        body_clean = full_body[:effective_limit]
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
                "body_truncated": str(len(full_body) > effective_limit),
                "needs_enrichment": "True", # Store as string for metadata filter reliability
                "source": "email",
                "folder": sanitize_str(email_data.get('folder', 'unknown')),
                **thread_metadata_fields(email_data),
            }
        }

        if email_data.get("calendar_invite"):
            payload["metadata"]["calendar_invite"] = email_data["calendar_invite"]
        resp = session.post(f"{AGENTMEMORY_URL}/remember", json=payload, timeout=35)
        status_code = getattr(resp, "status_code", 200)
        if status_code not in (200, 201):
            detail = _response_error_detail(resp, status_code)
            classification = classify_http_status(status_code)
            logger.error("Agentmemory error (%s): %s", classification, detail)
            return PushResult(classification, None, detail)
        try:
            result = resp.json()
        except (AttributeError, ValueError):
            result = None
        memory = result.get("memory") if isinstance(result, dict) else None
        memory_id = str(memory.get("id")) if isinstance(memory, dict) and memory.get("id") is not None else None
        if isinstance(memory, dict) and memory.get("deduplicated"):
            raw_memory_id = memory.get("id")
            if raw_memory_id is not None and not reconcile_deduplicated_email(raw_memory_id, email_data):
                return PushResult(TRANSIENT_FAILURE, None, "Failed to reconcile deduplicated email metadata")
        return PushResult(PUSH_OK, memory_id, None)
    except Exception as e:
        resp = getattr(e, "response", None)
        resp_status = getattr(resp, "status_code", None)
        if isinstance(resp_status, int) and resp_status >= 400:
            classification = classify_http_status(resp_status)
            detail = _response_error_detail(resp, resp_status)
        else:
            classification = TRANSIENT_FAILURE
            detail = str(e)
        logger.error("Failed to push to memory (%s): %s", classification, detail)
        return PushResult(classification, None, detail)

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
        status_code = getattr(resp, "status_code", 200)
        if status_code not in (200, 201, 204):
            detail = _response_error_detail(resp, status_code)
            classification = classify_http_status(status_code)
            logger.error("Agentmemory delete error (%s): %s", classification, detail)
            return PushResult(classification, None, detail)
        return PushResult(PUSH_OK, None, None)
    except Exception as e:
        resp = getattr(e, "response", None)
        resp_status = getattr(resp, "status_code", None)
        if isinstance(resp_status, int) and resp_status >= 400:
            classification = classify_http_status(resp_status)
            detail = _response_error_detail(resp, resp_status)
        else:
            classification = TRANSIENT_FAILURE
            detail = str(e)
        logger.error("Failed to delete memory (%s): %s", classification, detail)
        return PushResult(classification, None, detail)

def save_account_cursor(state, account_name, account_state, folder_name, uid, uidvalidity, checkpointer=None):
    account_state[folder_name] = {"uid": int(uid), "uidvalidity": str(uidvalidity)}
    state[account_name] = account_state
    if checkpointer is not None:
        checkpointer.mark_dirty()
    else:
        save_state(state)


def _extract_pdf_text(stream, max_chars=None):
    if max_chars is not None and max_chars <= 0:
        return ""
    chunks = []
    total_chars = 0
    for page in PdfReader(stream).pages:
        page_text = page.extract_text() or ""
        if chunks:
            total_chars += 1
        chunks.append(page_text)
        total_chars += len(page_text)
        if max_chars is not None and total_chars >= max_chars:
            break
    text = "\n".join(chunks)
    if max_chars is not None:
        return text[:max_chars]
    return text


def _parse_calendar_invite_bytes(raw, method_param=""):
    """Parse one small decoded text/calendar payload into compact invite metadata."""
    import hashlib

    try:
        if not raw or len(raw) > mime_structure.DEFAULT_CALENDAR_MAX_BYTES:
            return None
        text = re.sub(r"\r?\n[ \t]", "", raw.decode("utf-8-sig"))
        if text.upper().count("BEGIN:VEVENT") != 1:
            return None
        method = str(method_param or "").upper()
        fields = {}
        inside = False
        for line in text.splitlines():
            key, _, value = line.partition(":")
            name = key.partition(";")[0].lower()
            if name == "method":
                method = value.upper()
            elif line.upper() == "BEGIN:VEVENT":
                inside = True
            elif line.upper() == "END:VEVENT":
                inside = False
                break
            elif inside:
                if name in ("recurrence-id", "exdate", "rdate", "exrule", "duration", "begin"):
                    return None
                if name not in {"uid", "summary", "dtstart", "dtend", "sequence",
                                "status", "transp", "rrule"}:
                    continue
                if name in fields or not value or len(value) > 512:
                    return None
                if name in ("dtstart", "dtend"):
                    if not re.fullmatch(r"\d{8}(?:T\d{6}Z?)?", value):
                        return None
                    for param in key.split(";")[1:]:
                        if param.lower().startswith("tzid="):
                            zone = param[5:].strip('"')
                            if fields.setdefault("tzid", zone) != zone:
                                return None
                if name == "uid":
                    value = hashlib.sha256(value.encode()).hexdigest()
                fields[name] = value[:160] if name == "summary" else value
        if inside or "uid" not in fields or method not in ("REQUEST", "CANCEL"):
            return None
        if method == "CANCEL":
            fields["status"] = "CANCELLED"
        elif "dtstart" not in fields:
            return None
        encoded = json.dumps(fields, sort_keys=True)
        return encoded if len(encoded) <= 2048 else None
    except (ValueError, TypeError, AttributeError):
        return None


def _calendar_invite(msg):
    """Index one small text/calendar request or cancellation, never a free-text guess."""
    for part in msg.walk():
        if part.get_content_type() != "text/calendar":
            continue
        try:
            raw = part.get_payload(decode=True)
        except (ValueError, TypeError, AttributeError):
            return None
        return _parse_calendar_invite_bytes(raw, method_param=part.get_param("method"))
    return None


def _extract_attachment_text(ext, payload_bytes, attachment_text_limit):
    extracted_text = ""
    try:
        if ext == 'txt':
            extracted_text = payload_bytes.decode(errors='ignore')
        elif ext == 'pdf':
            pdf_file = io.BytesIO(payload_bytes)
            extracted_text = _extract_pdf_text(pdf_file, attachment_text_limit)
        elif ext == 'docx':
            docx_file = io.BytesIO(payload_bytes)
            extracted_text = docx2txt.process(docx_file)
    except Exception:
        pass
    return extracted_text


def _lookup_section_payload(section_row, section, encoding):
    raw = mime_structure.lookup_fetch_item(
        section_row,
        f"BODY[{section}]".encode("ascii"),
        f"BODY[{section}]",
        f"BODY.PEEK[{section}]".encode("ascii"),
        f"BODY.PEEK[{section}]",
    )
    if raw is None:
        raise mime_structure.BodyStructureFallback(f"missing fetched section {section}")
    return mime_structure.decode_section_payload(raw, encoding)


def _assemble_selective_email(summary, plan, section_row, attachment_text_limit):
    """Assemble the parsed email dict from Phase 1 headers and selectively fetched sections."""
    subject = summary.get("subject", "No Subject")
    from_ = summary["_raw_from"] if "_raw_from" in summary else summary.get("from")
    to_ = summary["_raw_to"] if "_raw_to" in summary else summary.get("to")
    date_ = str(summary.get("date", ""))
    message_id = summary.get("message_id", "")
    thread_headers = {
        key: summary[key]
        for key in ("in_reply_to", "references_ids", "sent_at_epoch", "thread_headers_version")
        if key in summary
    }

    invite = None
    if plan.calendar_part is not None:
        cal = plan.calendar_part
        cal_bytes = _lookup_section_payload(section_row, cal["section"], cal["encoding"])
        invite = _parse_calendar_invite_bytes(
            cal_bytes,
            method_param=cal["body_params"].get("method", ""),
        )

    body = ""
    attachments = []
    if plan.is_multipart:
        for part in plan.parts:
            role = part["role"]
            if role in ("indexed_attachment", "unindexed_attachment", "unnamed_attachment"):
                filename_str = part["decoded_filename"]
                if filename_str:
                    attachments.append(filename_str)
                    if role != "indexed_attachment":
                        continue
                    payload_bytes = _lookup_section_payload(
                        section_row, part["section"], part["encoding"]
                    )
                    if payload_bytes:
                        extracted_text = _extract_attachment_text(
                            part["extension"], payload_bytes, attachment_text_limit
                        )
                        if extracted_text.strip():
                            body += f"\n\n--- Attachment Content: {filename_str} ---\n"
                            body += extracted_text[:attachment_text_limit]
                            body += "\n--- End Attachment ---"
                continue

            if role == "primary_body" and not body:
                decoded_bytes = _lookup_section_payload(
                    section_row, part["section"], part["encoding"]
                )
                try:
                    text = decoded_bytes.decode(errors='ignore')
                except Exception:
                    text = ""
                if not text and plan.has_alternate_body:
                    raise mime_structure.BodyStructureFallback(
                        "selected primary body decoded empty with alternate body present"
                    )
                if part["content_type"] == "text/html":
                    body = clean_text(text)
                else:
                    body = text
    else:
        if plan.parts:
            only_part = plan.parts[0]
            decoded_bytes = _lookup_section_payload(
                section_row, only_part["section"], only_part["encoding"]
            )
            try:
                body = decoded_bytes.decode(errors='ignore')
            except Exception:
                pass

    if attachments:
        body += "\n\nAttachments: " + ", ".join(attachments)

    return {
        "subject": subject,
        "from": from_,
        "to": to_,
        "date": date_,
        "body": body,
        "message_id": message_id,
        **({"calendar_invite": invite} if invite else {}),
        **thread_headers,
    }


def _resolve_uid_email(client, uid, summary, attachment_text_limit, cached_entry=None):
    """Fetch (if uncached) and parse one UID using selective BODY.PEEK with RFC822 fallback.

    Returns ``("ok", parsed_email)`` or ``("parse_error", error)``.
    Propagates IMAP transport errors from the fallback ``BODY_FETCH_ITEMS`` fetch.
    """
    if isinstance(cached_entry, tuple) and len(cached_entry) >= 2:
        entry_kind = cached_entry[0]
        if entry_kind == "selective":
            _, section_row, plan = cached_entry
            try:
                return "ok", _assemble_selective_email(
                    summary, plan, section_row, attachment_text_limit
                )
            except mime_structure.BodyStructureFallback:
                cached_entry = None
        elif entry_kind == "rfc822":
            msg_data = cached_entry[1]
            try:
                return "ok", _parse_rfc822_email(msg_data, attachment_text_limit)
            except Exception as parse_error:
                return "parse_error", parse_error
    elif isinstance(cached_entry, dict):
        try:
            return "ok", _parse_rfc822_email(cached_entry, attachment_text_limit)
        except Exception as parse_error:
            return "parse_error", parse_error

    plan = plan_message_selective_fetch(summary)
    if plan is not None:
        try:
            if plan.sections:
                fetch_items = [f"BODY.PEEK[{sec}]" for sec in plan.sections]
                fetched = client.fetch([uid], fetch_items)
                if not isinstance(fetched, dict) or uid not in fetched or not isinstance(fetched[uid], dict):
                    raise mime_structure.BodyStructureFallback("selective single-UID fetch missing data")
                section_row = fetched[uid]
            else:
                section_row = {}
            return "ok", _assemble_selective_email(
                summary, plan, section_row, attachment_text_limit
            )
        except Exception as sel_error:
            logger.debug(
                "Selective fetch fallback to RFC822 for UID %s (%s)",
                uid,
                type(sel_error).__name__,
            )

    msg_data = client.fetch([uid], BODY_FETCH_ITEMS)[uid]
    try:
        return "ok", _parse_rfc822_email(msg_data, attachment_text_limit)
    except Exception as parse_error:
        return "parse_error", parse_error
    finally:
        msg_data = None


def _parse_rfc822_email(msg_data, attachment_text_limit):
    raw_email = msg_data[b'RFC822']
    msg = email.message_from_bytes(raw_email)
    subject = decode_header_value(msg.get("Subject", "No Subject"))
    from_ = msg.get("From")
    to_ = msg.get("To")
    date_ = str(msg_data[b'INTERNALDATE'])
    message_id = normalize_message_id(msg.get("Message-ID"))
    thread_headers = extract_thread_headers(msg)
    invite = _calendar_invite(msg)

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

                    ext = filename_str.lower().split('.')[-1]
                    if ext not in INDEXED_ATTACHMENT_EXTENSIONS:
                        continue

                    payload_bytes = part.get_payload(decode=True)
                    if payload_bytes:
                        extracted_text = _extract_attachment_text(
                            ext, payload_bytes, attachment_text_limit
                        )

                        if extracted_text.strip():
                            body += f"\n\n--- Attachment Content: {filename_str} ---\n"
                            body += extracted_text[:attachment_text_limit]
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

    return {
        "subject": subject,
        "from": from_,
        "to": to_,
        "date": date_,
        "body": body,
        "message_id": message_id,
        **({"calendar_invite": invite} if invite else {}),
        **thread_headers,
    }


def deferred_status(
    account_name,
    started_at,
    folders_seen,
    items_processed,
    items_total,
    deduplicated,
    reason=None,
    failed_messages=None,
    dead_letter_count=0,
):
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
            "failed_messages": list(failed_messages or []),
            "dead_letter_count": int(dead_letter_count),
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
    failed_messages = []
    dead_letter_max = max(1, int(settings.get("dead_letter_max_entries", DEFAULT_DEAD_LETTER_MAX_ENTRIES)))
    content_limit = settings.get("content_limit", DEFAULT_CONTENT_LIMIT)

    try:
        initial_dead_letter_stat = _dead_letter_stat_signature()
        dead_letters = load_dead_letters()
    except DeadLetterLedgerError as error:
        human_error = sanitize_worker_error(name, error)
        logger.error("Refusing to process account %s: %s", name, error)
        save_status({
            "service": "email-worker",
            "status": "error",
            "current_account": name,
            "last_cycle_started_at": started_at,
            "last_cycle_finished_at": utc_now(),
            "last_error": human_error,
            "items_processed": 0,
            "details": {
                "folders_seen": 0,
                "headers_fetched": 0,
                "deduplicated": 0,
                "failed_messages": [],
                "dead_letter_count": 0,
            },
            "updated_at": utc_now(),
        })
        return False

    def current_dead_letter_count():
        nonlocal dead_letters
        try:
            dead_letters = load_dead_letters()
        except DeadLetterLedgerError as exc:
            logger.warning("Could not refresh dead-letter count for %s: %s", name, exc)
        return count_dead_letters(dead_letters, name)

    def persist_permanent_failure(
        *,
        folder_name,
        uidvalidity,
        uid,
        operation,
        error,
        subject,
        message_id,
    ):
        nonlocal dead_letters
        try:
            dead_letters, _ = mutate_dead_letters(
                lambda current_ledger: record_dead_letter(
                    current_ledger,
                    account_name=name,
                    folder_name=folder_name,
                    uidvalidity=uidvalidity,
                    uid=uid,
                    operation=operation,
                    error=error,
                    subject=subject,
                    message_id=message_id,
                    max_entries=dead_letter_max,
                )
            )
        except DeadLetterLedgerError:
            raise
        except Exception as exc:
            raise DeadLetterLedgerError(
                f"Failed to persist dead-letter entry for {name}/{folder_name} UID {uid}: {exc}"
            ) from exc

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
                        "Using %s as the canonical normal-mail folder; skipping other normal folders.",
                        all_mail_folder,
                    )

                candidates = []
                blocked_folders = {}
                blocked_from_uid = {}
                observed_epochs = {}

                def reconcile_observed_dead_letters():
                    nonlocal dead_letters, initial_dead_letter_stat
                    if not observed_epochs:
                        return
                    epochs_to_reconcile = dict(observed_epochs)
                    observed_epochs.clear()
                    current_stat = _dead_letter_stat_signature()
                    needs_prune = (
                        initial_dead_letter_stat is None
                        or current_stat is None
                        or current_stat != initial_dead_letter_stat
                        or _has_stale_dead_letter_epochs(dead_letters, name, epochs_to_reconcile)
                    )
                    if not needs_prune:
                        return

                    def _prune_observed(current_ledger):
                        total_pruned = 0
                        for obs_folder, obs_uidvalidity in epochs_to_reconcile.items():
                            total_pruned += prune_dead_letters_for_uidvalidity(
                                current_ledger, name, obs_folder, obs_uidvalidity
                            )
                        return total_pruned

                    dead_letters, total_pruned = mutate_dead_letters(_prune_observed)
                    initial_dead_letter_stat = _dead_letter_stat_signature()
                    if total_pruned > 0:
                        logger.info(
                            "Pruned %s stale dead-letter entries for %s across %s observed folders after UIDVALIDITY change",
                            total_pruned,
                            name,
                            len(epochs_to_reconcile),
                        )

                try:
                    for flags, delimiter, folder_name in folders:
                        if _shutdown_requested:
                            break
                        if b'\\Noselect' in flags:
                            continue

                        folder_kind = classify_folder(flags, folder_name, delimiter, special_use_flags)
                        folders_seen += 1
                        # Drafts are intentionally ignored. With a canonical All Mail folder,
                        # every other normal folder is redundant for ingestion and skipped
                        # before issuing IMAP SELECT/SEARCH commands.
                        if folder_kind == "draft" or (
                            folder_kind == "normal" and all_mail_folder and folder_name != all_mail_folder
                        ):
                            continue

                        try:
                            selected = client.select_folder(folder_name, readonly=True)
                            uidvalidity = str(selected[b'UIDVALIDITY'])
                            observed_epochs[folder_name] = uidvalidity
                            cursor = account_state.get(folder_name)
                            # Legacy bare UIDs have no trusted epoch: rescan once safely.
                            last_uid = int(cursor.get("uid", 0)) if isinstance(cursor, dict) and str(cursor.get("uidvalidity")) == uidvalidity else 0
                            if cursor is not None and last_uid == 0:
                                logger.info("Resetting cursor for %s: UIDVALIDITY changed or was not recorded", folder_name)
                            uids = new_uids_after(
                                last_uid,
                                client.search(['UID', f'{last_uid + 1}:*']),
                            )
                        except DeadLetterLedgerError:
                            raise
                        except Exception as error:
                            logger.warning("Could not scan folder %s: %s", folder_name, error)
                            continue

                        if not uids:
                            continue

                        uids_to_process = uids[:settings["batch_size"]]
                        logger.info(
                            "%s %s messages from %s using header-first deduplication",
                            "Purging" if folder_kind == "quarantine" else "Reviewing",
                            len(uids_to_process),
                            folder_name,
                        )
                        try:
                            if fetch_message_headers is _DEFAULT_FETCH_MESSAGE_HEADERS:
                                header_map, header_parse_errors = fetch_message_headers_with_errors(client, uids_to_process)
                            else:
                                header_map = fetch_message_headers(client, uids_to_process)
                                header_parse_errors = {}
                        except Exception as error:
                            logger.warning("Could not fetch headers from folder %s: %s", folder_name, error)
                            blocked_folders[folder_name] = f"header fetch failed: {sanitize_worker_error(name, error)}"
                            continue
                        headers_fetched += len(header_map) + len(header_parse_errors)

                        # Header fetches can overlap a mailbox reset. Recheck before using
                        # the UID/header pairs or advancing any cursor for this epoch.
                        selected = client.select_folder(folder_name, readonly=True)
                        rechecked_uidvalidity = str(selected[b'UIDVALIDITY'])
                        if rechecked_uidvalidity != uidvalidity:
                            observed_epochs[folder_name] = rechecked_uidvalidity
                            reconcile_observed_dead_letters()
                            logger.warning("UIDVALIDITY changed while scanning %s; deferring account", folder_name)
                            checkpointer.flush()
                            deferred_status(
                                name, started_at, folders_seen, messages_processed, headers_fetched, deduplicated,
                                "UIDVALIDITY changed during scan; remaining email messages were deferred.",
                                failed_messages=failed_messages,
                                dead_letter_count=current_dead_letter_count(),
                            )
                            return True

                        for uid in uids_to_process:
                            if uid in header_parse_errors:
                                candidates.append({
                                    "folder": folder_name,
                                    "kind": folder_kind,
                                    "uidvalidity": uidvalidity,
                                    "summary": {
                                        "uid": uid,
                                        "subject": "",
                                        "from": "",
                                        "to": "",
                                        "date": "",
                                        "message_id": "",
                                    },
                                    "header_parse_error": header_parse_errors[uid],
                                })
                                continue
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
                finally:
                    reconcile_observed_dead_letters()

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
                quarantine_candidates = [
                    candidate for candidate in ordered_candidates
                    if candidate["kind"] == "quarantine"
                ]
                normal_candidates = [
                    candidate for candidate in ordered_candidates
                    if candidate["kind"] != "quarantine"
                ]
                memory_concurrency = _resolve_memory_concurrency()

                def commit_header_parse_error(candidate):
                    folder_name = candidate["folder"]
                    folder_kind = candidate["kind"]
                    uid = candidate["summary"]["uid"]
                    uidvalidity = candidate["uidvalidity"]
                    header_parse_error = candidate["header_parse_error"]
                    operation = "delete" if folder_kind == "quarantine" else "ingest"
                    error_detail = sanitize_str(
                        f"Header parse error ({type(header_parse_error).__name__}): {header_parse_error}"
                    )
                    persist_permanent_failure(
                        folder_name=folder_name,
                        uidvalidity=uidvalidity,
                        uid=uid,
                        operation=operation,
                        error=error_detail,
                        subject="",
                        message_id="",
                    )
                    failed_messages.append({
                        "folder": folder_name,
                        "uid": uid,
                        "uidvalidity": uidvalidity,
                        "operation": operation,
                        "error": error_detail,
                    })
                    save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                    logger.error(
                        "Dead-lettered email UID %s in %s after header parse error: %s",
                        uid,
                        folder_name,
                        type(header_parse_error).__name__,
                    )

                def commit_body_parse_error(candidate, parse_error):
                    folder_name = candidate["folder"]
                    summary = candidate["summary"]
                    uid = summary["uid"]
                    uidvalidity = candidate["uidvalidity"]
                    error_detail = sanitize_str(
                        f"Parse error ({type(parse_error).__name__}): {parse_error}"
                    )
                    persist_permanent_failure(
                        folder_name=folder_name,
                        uidvalidity=uidvalidity,
                        uid=uid,
                        operation="ingest",
                        error=error_detail,
                        subject=summary["subject"],
                        message_id=summary["message_id"],
                    )
                    failed_messages.append({
                        "folder": folder_name,
                        "uid": uid,
                        "uidvalidity": uidvalidity,
                        "operation": "ingest",
                        "error": error_detail,
                    })
                    save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                    logger.error(
                        "Dead-lettered email UID %s in %s after parse error: %s",
                        uid,
                        folder_name,
                        type(parse_error).__name__,
                    )

                def commit_delete_outcome(candidate, key, delete_result):
                    nonlocal messages_processed
                    folder_name = candidate["folder"]
                    summary = candidate["summary"]
                    uid = summary["uid"]
                    uidvalidity = candidate["uidvalidity"]
                    if delete_result.status == PUSH_OK:
                        save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                        if key:
                            purged_message_ids.add(key)
                        messages_processed += 1
                        return None
                    if delete_result.status == PERMANENT_FAILURE:
                        persist_permanent_failure(
                            folder_name=folder_name,
                            uidvalidity=uidvalidity,
                            uid=uid,
                            operation="delete",
                            error=delete_result.error,
                            subject=summary["subject"],
                            message_id=summary["message_id"],
                        )
                        failed_messages.append({
                            "folder": folder_name,
                            "uid": uid,
                            "uidvalidity": uidvalidity,
                            "operation": "delete",
                            "error": delete_result.error,
                        })
                        save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                        logger.error(
                            "Dead-lettered quarantine email UID %s in %s after permanent backend error: %s",
                            uid,
                            folder_name,
                            delete_result.error,
                        )
                        return None
                    return delete_result

                def commit_push_outcome(candidate, key, parsed_email, push_result):
                    nonlocal messages_processed
                    folder_name = candidate["folder"]
                    uid = candidate["summary"]["uid"]
                    uidvalidity = candidate["uidvalidity"]
                    message_id = parsed_email["message_id"]
                    if push_result.status == PUSH_OK:
                        save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                        if key or message_id:
                            seen_message_ids.add(key or message_id)
                        messages_processed += 1
                        return None
                    if push_result.status == PERMANENT_FAILURE:
                        persist_permanent_failure(
                            folder_name=folder_name,
                            uidvalidity=uidvalidity,
                            uid=uid,
                            operation="ingest",
                            error=push_result.error,
                            subject=parsed_email["subject"],
                            message_id=message_id,
                        )
                        failed_messages.append({
                            "folder": folder_name,
                            "uid": uid,
                            "uidvalidity": uidvalidity,
                            "operation": "ingest",
                            "error": push_result.error,
                        })
                        save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                        logger.error(
                            "Dead-lettered email UID %s in %s after permanent backend error: %s",
                            uid,
                            folder_name,
                            push_result.error,
                        )
                        return None
                    return push_result

                def build_delete_payload(candidate):
                    summary = candidate["summary"]
                    return {
                        "account_name": name,
                        "uid": summary["uid"],
                        "uidvalidity": candidate["uidvalidity"],
                        "subject": summary["subject"],
                        "from": summary["from"],
                        "to": summary["to"],
                        "date": summary["date"],
                        "folder": candidate["folder"],
                        "message_id": summary["message_id"],
                        "reason": "quarantine folder",
                    }

                def build_push_payload(candidate, parsed_email):
                    return {
                        "account_name": name,
                        "uid": candidate["summary"]["uid"],
                        "uidvalidity": candidate["uidvalidity"],
                        "folder": candidate["folder"],
                        "content_limit": content_limit,
                        **parsed_email,
                    }

                def run_bounded_delete_phase(executor):
                    nonlocal deduplicated
                    if not quarantine_candidates:
                        return None
                    if executor is None:
                        for candidate in quarantine_candidates:
                            if _shutdown_requested:
                                break
                            folder_name = candidate["folder"]
                            uid = candidate["summary"]["uid"]
                            uidvalidity = candidate["uidvalidity"]
                            if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                                continue
                            if candidate.get("header_parse_error") is not None:
                                commit_header_parse_error(candidate)
                                continue
                            key = message_dedupe_key(candidate["summary"])
                            if key and key in purged_message_ids:
                                save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                                deduplicated += 1
                                continue
                            delete_result = _normalize_push_result(delete_from_memory(build_delete_payload(candidate)))
                            deferred_result = commit_delete_outcome(candidate, key, delete_result)
                            if deferred_result is not None:
                                return deferred_result
                        return None

                    planned_purge_keys = set(purged_message_ids)
                    stop_submitting = threading.Event()
                    stop_failure_lock = threading.Lock()
                    first_stop_failure = None
                    halted_on_unresolved_duplicate = False
                    pending_items = deque()
                    active_futures = set()
                    next_idx = 0
                    transient_failure = None

                    def _record_stop_failure(failure):
                        nonlocal first_stop_failure
                        with stop_failure_lock:
                            if first_stop_failure is None:
                                first_stop_failure = failure
                        stop_submitting.set()

                    def _delete_task(payload):
                        try:
                            result = _normalize_push_result(delete_from_memory(payload))
                        except Exception as error:
                            _record_stop_failure(
                                PushResult(TRANSIENT_FAILURE, error=sanitize_worker_error(name, error))
                            )
                            raise
                        if result.status not in (PUSH_OK, PERMANENT_FAILURE):
                            _record_stop_failure(result)
                        return result

                    def _commit_ready_head():
                        nonlocal deduplicated, transient_failure, halted_on_unresolved_duplicate
                        while pending_items:
                            item = pending_items[0]
                            item_kind = item[0]
                            if item_kind == "delete":
                                _, candidate, key, fut = item
                                if not fut.done():
                                    break
                                pending_items.popleft()
                                delete_result = fut.result()
                                deferred_result = commit_delete_outcome(candidate, key, delete_result)
                                if deferred_result is not None:
                                    transient_failure = deferred_result
                                    stop_submitting.set()
                                    return True
                            elif item_kind == "header_parse_error":
                                pending_items.popleft()
                                commit_header_parse_error(item[1])
                            elif item_kind == "duplicate":
                                _, candidate, key = item
                                folder_name = candidate["folder"]
                                uid = candidate["summary"]["uid"]
                                uidvalidity = candidate["uidvalidity"]
                                if key and key in purged_message_ids:
                                    pending_items.popleft()
                                    save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                                    deduplicated += 1
                                elif stop_submitting.is_set() or _shutdown_requested:
                                    halted_on_unresolved_duplicate = True
                                    return True
                                else:
                                    pending_items.popleft()
                                    delete_result = _normalize_push_result(delete_from_memory(build_delete_payload(candidate)))
                                    deferred_result = commit_delete_outcome(candidate, key, delete_result)
                                    if deferred_result is not None:
                                        transient_failure = deferred_result
                                        stop_submitting.set()
                                        return True
                        return False

                    while True:
                        if _shutdown_requested:
                            stop_submitting.set()

                        while (
                            next_idx < len(quarantine_candidates)
                            and not stop_submitting.is_set()
                            and not _shutdown_requested
                            and len(active_futures) < memory_concurrency
                        ):
                            candidate = quarantine_candidates[next_idx]
                            next_idx += 1
                            folder_name = candidate["folder"]
                            uid = candidate["summary"]["uid"]
                            if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                                continue
                            if candidate.get("header_parse_error") is not None:
                                pending_items.append(("header_parse_error", candidate))
                                continue
                            key = message_dedupe_key(candidate["summary"])
                            if key and key in planned_purge_keys:
                                pending_items.append(("duplicate", candidate, key))
                                continue
                            if key:
                                planned_purge_keys.add(key)
                            fut = executor.submit(_delete_task, build_delete_payload(candidate))
                            active_futures.add(fut)
                            pending_items.append(("delete", candidate, key, fut))

                        if _commit_ready_head():
                            break

                        if not active_futures:
                            if next_idx >= len(quarantine_candidates) or stop_submitting.is_set() or _shutdown_requested:
                                break
                            continue

                        done, _ = concurrent.futures.wait(
                            active_futures,
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )
                        for fut in done:
                            active_futures.discard(fut)
                            try:
                                res = fut.result()
                            except Exception as error:
                                _record_stop_failure(
                                    PushResult(TRANSIENT_FAILURE, error=sanitize_worker_error(name, error))
                                )
                            else:
                                if res.status not in (PUSH_OK, PERMANENT_FAILURE):
                                    _record_stop_failure(res)

                        if _commit_ready_head():
                            break

                    if active_futures:
                        concurrent.futures.wait(active_futures)
                    if transient_failure is None and halted_on_unresolved_duplicate:
                        with stop_failure_lock:
                            transient_failure = first_stop_failure
                    return transient_failure

                def run_bounded_normal_chunk(executor, prepared_items):
                    nonlocal deduplicated
                    if not prepared_items:
                        return None
                    if executor is None:
                        for item in prepared_items:
                            if _shutdown_requested:
                                break
                            item_kind = item[0]
                            if item_kind == "header_parse_error":
                                commit_header_parse_error(item[1])
                            elif item_kind == "parse_error":
                                commit_body_parse_error(item[1], item[2])
                            elif item_kind == "duplicate":
                                _, candidate, key = item
                                folder_name = candidate["folder"]
                                uid = candidate["summary"]["uid"]
                                uidvalidity = candidate["uidvalidity"]
                                if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                                    continue
                                if key and (key in seen_message_ids or key in quarantine_keys):
                                    save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                                    deduplicated += 1
                                else:
                                    # Earlier duplicate permanently failed; fetch and push this copy synchronously.
                                    try:
                                        cached_entry = body_cache.pop(uid, None)
                                        status, result_or_err = _resolve_uid_email(
                                            client,
                                            uid,
                                            candidate["summary"],
                                            settings["attachment_text_limit"],
                                            cached_entry=cached_entry,
                                        )
                                        cached_entry = None
                                        if status == "parse_error":
                                            raise result_or_err
                                        parsed_email = result_or_err
                                        push_result = _normalize_push_result(
                                            push_to_memory(build_push_payload(candidate, parsed_email))
                                        )
                                        deferred_result = commit_push_outcome(candidate, key, parsed_email, push_result)
                                        if deferred_result is not None:
                                            return deferred_result
                                    except DeadLetterLedgerError:
                                        raise
                                    except Exception as error:
                                        logger.error("Error processing email UID %s in %s: %s", uid, folder_name, type(error).__name__)
                                        blocked_folders[folder_name] = f"UID {uid}: {sanitize_worker_error(name, error)}"
                                        blocked_from_uid[folder_name] = uid
                                        break
                            elif item_kind == "push":
                                _, candidate, key, parsed_email = item
                                folder_name = candidate["folder"]
                                uid = candidate["summary"]["uid"]
                                if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                                    continue
                                try:
                                    push_result = _normalize_push_result(
                                        push_to_memory(build_push_payload(candidate, parsed_email))
                                    )
                                    deferred_result = commit_push_outcome(candidate, key, parsed_email, push_result)
                                    if deferred_result is not None:
                                        return deferred_result
                                except DeadLetterLedgerError:
                                    raise
                                except Exception as error:
                                    logger.error("Error processing email UID %s in %s: %s", uid, folder_name, type(error).__name__)
                                    blocked_folders[folder_name] = f"UID {uid}: {sanitize_worker_error(name, error)}"
                                    blocked_from_uid[folder_name] = uid
                                    break
                        return None

                    stop_submitting = threading.Event()
                    stop_failure_lock = threading.Lock()
                    first_stop_failure = None
                    halted_on_unresolved_duplicate = False
                    pending_items = deque()
                    active_futures = set()
                    next_idx = 0
                    transient_failure = None

                    def _record_stop_failure(failure):
                        nonlocal first_stop_failure
                        with stop_failure_lock:
                            if first_stop_failure is None:
                                first_stop_failure = failure
                        stop_submitting.set()

                    def _push_task(payload):
                        try:
                            result = _normalize_push_result(push_to_memory(payload))
                        except Exception as error:
                            _record_stop_failure(
                                PushResult(TRANSIENT_FAILURE, error=sanitize_worker_error(name, error))
                            )
                            raise
                        if result.status not in (PUSH_OK, PERMANENT_FAILURE):
                            _record_stop_failure(result)
                        return result

                    def _commit_ready_head():
                        nonlocal deduplicated, transient_failure, halted_on_unresolved_duplicate
                        while pending_items:
                            item = pending_items[0]
                            item_kind = item[0]
                            if item_kind == "push":
                                _, candidate, key, parsed_email, fut = item
                                if not fut.done():
                                    break
                                pending_items.popleft()
                                folder_name = candidate["folder"]
                                uid = candidate["summary"]["uid"]
                                if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                                    continue
                                try:
                                    push_result = fut.result()
                                except DeadLetterLedgerError:
                                    raise
                                except Exception as error:
                                    logger.error("Error processing email UID %s in %s: %s", uid, folder_name, type(error).__name__)
                                    blocked_folders[folder_name] = f"UID {uid}: {sanitize_worker_error(name, error)}"
                                    blocked_from_uid[folder_name] = uid
                                    stop_submitting.set()
                                    return True
                                deferred_result = commit_push_outcome(candidate, key, parsed_email, push_result)
                                if deferred_result is not None:
                                    transient_failure = deferred_result
                                    stop_submitting.set()
                                    return True
                            elif item_kind == "header_parse_error":
                                candidate = item[1]
                                pending_items.popleft()
                                folder_name = candidate["folder"]
                                uid = candidate["summary"]["uid"]
                                if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                                    continue
                                commit_header_parse_error(candidate)
                            elif item_kind == "parse_error":
                                _, candidate, parse_error = item
                                pending_items.popleft()
                                folder_name = candidate["folder"]
                                uid = candidate["summary"]["uid"]
                                if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                                    continue
                                commit_body_parse_error(candidate, parse_error)
                            elif item_kind == "duplicate":
                                _, candidate, key = item
                                folder_name = candidate["folder"]
                                uid = candidate["summary"]["uid"]
                                uidvalidity = candidate["uidvalidity"]
                                if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                                    pending_items.popleft()
                                    continue
                                if key and (key in seen_message_ids or key in quarantine_keys):
                                    pending_items.popleft()
                                    save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                                    deduplicated += 1
                                elif stop_submitting.is_set() or _shutdown_requested:
                                    halted_on_unresolved_duplicate = True
                                    return True
                                else:
                                    pending_items.popleft()
                                    # Earlier duplicate permanently failed; fetch and push this copy synchronously.
                                    try:
                                        cached_entry = body_cache.pop(uid, None)
                                        status, result_or_err = _resolve_uid_email(
                                            client,
                                            uid,
                                            candidate["summary"],
                                            settings["attachment_text_limit"],
                                            cached_entry=cached_entry,
                                        )
                                        cached_entry = None
                                        if status == "parse_error":
                                            raise result_or_err
                                        parsed_email = result_or_err
                                        push_result = _normalize_push_result(
                                            push_to_memory(build_push_payload(candidate, parsed_email))
                                        )
                                        deferred_result = commit_push_outcome(candidate, key, parsed_email, push_result)
                                        if deferred_result is not None:
                                            transient_failure = deferred_result
                                            stop_submitting.set()
                                            return True
                                    except DeadLetterLedgerError:
                                        raise
                                    except Exception as error:
                                        logger.error("Error processing email UID %s in %s: %s", uid, folder_name, type(error).__name__)
                                        blocked_folders[folder_name] = f"UID {uid}: {sanitize_worker_error(name, error)}"
                                        blocked_from_uid[folder_name] = uid
                                        stop_submitting.set()
                                        return True
                        return False

                    while True:
                        if _shutdown_requested:
                            stop_submitting.set()

                        while (
                            next_idx < len(prepared_items)
                            and not stop_submitting.is_set()
                            and not _shutdown_requested
                            and len(active_futures) < memory_concurrency
                        ):
                            item = prepared_items[next_idx]
                            next_idx += 1
                            if item[0] == "push":
                                _, candidate, key, parsed_email = item
                                fut = executor.submit(_push_task, build_push_payload(candidate, parsed_email))
                                active_futures.add(fut)
                                pending_items.append(("push", candidate, key, parsed_email, fut))
                            else:
                                pending_items.append(item)

                        if _commit_ready_head():
                            break

                        if not active_futures:
                            if next_idx >= len(prepared_items) or stop_submitting.is_set() or _shutdown_requested:
                                break
                            continue

                        done, _ = concurrent.futures.wait(
                            active_futures,
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )
                        for fut in done:
                            active_futures.discard(fut)
                            try:
                                res = fut.result()
                            except Exception as error:
                                _record_stop_failure(
                                    PushResult(TRANSIENT_FAILURE, error=sanitize_worker_error(name, error))
                                )
                            else:
                                if res.status not in (PUSH_OK, PERMANENT_FAILURE):
                                    _record_stop_failure(res)

                        if _commit_ready_head():
                            break

                    if active_futures:
                        concurrent.futures.wait(active_futures)
                    if transient_failure is None and halted_on_unresolved_duplicate:
                        with stop_failure_lock:
                            transient_failure = first_stop_failure
                    return transient_failure

                executor_cm = (
                    concurrent.futures.ThreadPoolExecutor(max_workers=memory_concurrency)
                    if memory_concurrency > 1
                    else contextlib.nullcontext(None)
                )
                with executor_cm as memory_executor:
                    # Phase 1: complete all quarantine deletes before any normal pushes begin.
                    quarantine_deferred = run_bounded_delete_phase(memory_executor)
                    if quarantine_deferred is not None:
                        checkpointer.flush()
                        deferred_status(
                            name, started_at, folders_seen, messages_processed, headers_fetched, deduplicated,
                            reason=quarantine_deferred.error,
                            failed_messages=failed_messages,
                            dead_letter_count=current_dead_letter_count(),
                        )
                        return True

                    # Phase 2: fetch normal bodies in IMAP chunks on the main thread,
                    # parse them on the main thread, and overlap memory pushes.
                    normal_idx = 0
                    while normal_idx < len(normal_candidates):
                        if _shutdown_requested:
                            break
                        candidate = normal_candidates[normal_idx]
                        folder_name = candidate["folder"]
                        summary = candidate["summary"]
                        uid = summary["uid"]
                        uidvalidity = candidate["uidvalidity"]
                        if folder_name in blocked_from_uid and uid >= blocked_from_uid[folder_name]:
                            normal_idx += 1
                            continue
                        if candidate.get("header_parse_error") is not None:
                            commit_header_parse_error(candidate)
                            normal_idx += 1
                            continue
                        key = message_dedupe_key(summary)
                        if key and (key in seen_message_ids or key in quarantine_keys):
                            save_account_cursor(state, name, account_state, folder_name, uid, uidvalidity, checkpointer=checkpointer)
                            deduplicated += 1
                            normal_idx += 1
                            continue

                        if selected_folder != folder_name:
                            selected = client.select_folder(folder_name, readonly=True)
                            if str(selected[b'UIDVALIDITY']) != uidvalidity:
                                logger.warning("UIDVALIDITY changed during scan of %s; deferring account", folder_name)
                                checkpointer.flush()
                                deferred_status(
                                    name, started_at, folders_seen, messages_processed, headers_fetched, deduplicated,
                                    "UIDVALIDITY changed during scan; remaining email messages were deferred.",
                                    failed_messages=failed_messages,
                                    dead_letter_count=current_dead_letter_count(),
                                )
                                return True
                            selected_folder = folder_name
                            body_cache.clear()

                        # Collect a contiguous chunk of candidates for this folder up to
                        # DEFAULT_BODY_FETCH_CHUNK_SIZE unique body fetches and the configured
                        # byte budget (using selected BODYSTRUCTURE part sizes when available,
                        # falling back to RFC822.SIZE, always allowing at least one message).
                        chunk_candidates = []
                        chunk_uids = []
                        chunk_plans = {}
                        chunk_bytes = 0
                        planned_keys = set()
                        scan_idx = normal_idx
                        while scan_idx < len(normal_candidates):
                            upcoming = normal_candidates[scan_idx]
                            if upcoming["folder"] != folder_name:
                                break
                            upcoming_uid = upcoming["summary"]["uid"]
                            if folder_name in blocked_from_uid and upcoming_uid >= blocked_from_uid[folder_name]:
                                break
                            if upcoming.get("header_parse_error") is not None:
                                chunk_candidates.append(upcoming)
                                scan_idx += 1
                                continue
                            upcoming_key = message_dedupe_key(upcoming["summary"])
                            if upcoming_key and (
                                upcoming_key in seen_message_ids
                                or upcoming_key in quarantine_keys
                                or upcoming_key in planned_keys
                            ):
                                chunk_candidates.append(upcoming)
                                scan_idx += 1
                                continue
                            if len(chunk_uids) >= DEFAULT_BODY_FETCH_CHUNK_SIZE:
                                break
                            if upcoming_uid not in body_cache:
                                upcoming_plan = plan_message_selective_fetch(upcoming["summary"])
                                if upcoming_plan is not None:
                                    upcoming_size = upcoming_plan.estimated_fetch_bytes
                                else:
                                    # An unknown size counts as 0, leaving only the count limit.
                                    upcoming_size = upcoming["summary"].get("rfc822_size") or 0
                                if chunk_uids and chunk_bytes + upcoming_size > DEFAULT_BODY_FETCH_CHUNK_MAX_BYTES:
                                    break
                                chunk_uids.append(upcoming_uid)
                                chunk_plans[upcoming_uid] = upcoming_plan
                                chunk_bytes += upcoming_size
                            if upcoming_key:
                                planned_keys.add(upcoming_key)
                            chunk_candidates.append(upcoming)
                            scan_idx += 1
                            if folder_name in batch_disabled:
                                break

                        if len(chunk_uids) > 1 and folder_name not in batch_disabled:
                            try:
                                fetched_bodies = fetch_selective_message_bodies(client, chunk_plans)
                                if isinstance(fetched_bodies, dict):
                                    body_cache.update(fetched_bodies)
                                fetched_bodies = None
                            except Exception as error:
                                batch_disabled.add(folder_name)
                                logger.warning(
                                    "Batched body fetch failed for %s UIDs in %s; falling back to per-UID fetch: %s",
                                    len(chunk_uids),
                                    folder_name,
                                    type(error).__name__,
                                )

                        # Prepare parsed payloads on the main thread (IMAPClient is not thread-safe).
                        prepared_items = []
                        chunk_planned_keys = set()
                        for chunk_candidate in chunk_candidates:
                            if _shutdown_requested:
                                break
                            c_uid = chunk_candidate["summary"]["uid"]
                            if folder_name in blocked_from_uid and c_uid >= blocked_from_uid[folder_name]:
                                break
                            if chunk_candidate.get("header_parse_error") is not None:
                                prepared_items.append(("header_parse_error", chunk_candidate))
                                continue
                            c_key = message_dedupe_key(chunk_candidate["summary"])
                            if c_key and (
                                c_key in seen_message_ids
                                or c_key in quarantine_keys
                                or c_key in chunk_planned_keys
                            ):
                                prepared_items.append(("duplicate", chunk_candidate, c_key))
                                continue
                            try:
                                cached_entry = body_cache.pop(c_uid, None)
                                status, result_or_err = _resolve_uid_email(
                                    client,
                                    c_uid,
                                    chunk_candidate["summary"],
                                    settings["attachment_text_limit"],
                                    cached_entry=cached_entry,
                                )
                                cached_entry = None
                                if status == "parse_error":
                                    prepared_items.append(("parse_error", chunk_candidate, result_or_err))
                                    continue
                                parsed_email = result_or_err
                                effective_key = c_key or parsed_email["message_id"]
                                if effective_key and (
                                    effective_key in seen_message_ids
                                    or effective_key in quarantine_keys
                                    or effective_key in chunk_planned_keys
                                ):
                                    prepared_items.append(("duplicate", chunk_candidate, effective_key))
                                    continue
                                if effective_key:
                                    chunk_planned_keys.add(effective_key)
                                prepared_items.append(("push", chunk_candidate, c_key, parsed_email))
                            except DeadLetterLedgerError:
                                raise
                            except Exception as error:
                                logger.error("Error processing email UID %s in %s: %s", c_uid, folder_name, type(error).__name__)
                                blocked_folders[folder_name] = f"UID {c_uid}: {sanitize_worker_error(name, error)}"
                                blocked_from_uid[folder_name] = c_uid
                                break

                        chunk_deferred = run_bounded_normal_chunk(memory_executor, prepared_items)
                        if chunk_deferred is not None:
                            checkpointer.flush()
                            deferred_status(
                                name, started_at, folders_seen, messages_processed, headers_fetched, deduplicated,
                                reason=chunk_deferred.error,
                                failed_messages=failed_messages,
                                dead_letter_count=current_dead_letter_count(),
                            )
                            return True

                        normal_idx = scan_idx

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
                    "failed_messages": failed_messages,
                    "dead_letter_count": current_dead_letter_count(),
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
                failed_messages=failed_messages,
                dead_letter_count=current_dead_letter_count(),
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
                "failed_messages": failed_messages,
                "dead_letter_count": current_dead_letter_count(),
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


def fetch_backend_memories_by_ids(memory_ids, include_document=False):
    """Fetch multiple email memories by numeric id, keyed by string id."""
    ordered_ids = list(dict.fromkeys(str(mid).strip() for mid in memory_ids if str(mid).strip()))
    if not ordered_ids:
        return {}
    params = {
        "ids": ",".join(ordered_ids),
        "limit": len(ordered_ids),
    }
    if not include_document:
        params["include_document"] = "false"
    resp = session.get(
        f"{AGENTMEMORY_URL}/memories/emails",
        params=params,
        headers=_backend_headers(),
        timeout=35,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Backend memory batch fetch failed with status {resp.status_code}")
    payload = resp.json()
    memories = payload.get("memories") if isinstance(payload, dict) else None
    if not isinstance(memories, list):
        raise RuntimeError("Backend memory batch fetch returned an unexpected payload")
    return {
        str(item["id"]): item
        for item in memories
        if isinstance(item, dict) and item.get("id") is not None
    }


def fetch_backend_memory(memory_id, include_document=False):
    """Fetch one email memory by numeric id, or None when it does not exist."""
    params = None if include_document else {"include_document": "false"}
    resp = session.get(
        f"{AGENTMEMORY_URL}/memories/emails/{memory_id}",
        params=params,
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


def _build_message_id_or_search_criteria(message_ids):
    """Build RFC 3501 prefix OR SEARCH criteria for one or more Message-IDs."""
    criteria = []
    count = len(message_ids)
    for index, message_id in enumerate(message_ids):
        if index < count - 1:
            criteria.append("OR")
        criteria.extend(["HEADER", "Message-ID", f"<{message_id}>"])
    return criteria


def _reconcile_search_criteria(candidate):
    """Build single-candidate IMAP SEARCH criteria for legacy reconciliation."""
    identity = candidate["identity"]
    if identity["message_id"]:
        return ["HEADER", "Message-ID", f"<{identity['message_id']}>"]
    return [
        "HEADER", "Subject", sanitize_str(candidate["metadata"].get("subject")),
        "HEADER", "From", sanitize_str(candidate["metadata"].get("sender")),
    ]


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
        page = fetch_backend_memories_page(
            before_id=before_id,
            limit=page_size,
            document_max_chars=1,
        )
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


HEADER_REPAIR_MAX_ATTEMPTS = 3


def _normalize_parked_accounts(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Invalid parked_accounts in header repair state")
    normalized = {}
    for acct, ids in raw.items():
        if not isinstance(acct, str) or not isinstance(ids, list):
            raise ValueError("Invalid parked_accounts entry in header repair state")
        cleaned = []
        seen = set()
        for value in ids:
            if isinstance(value, bool):
                raise ValueError("Invalid parked account memory ID")
            if isinstance(value, int) and value > 0:
                mid = value
            elif isinstance(value, str) and value.isdigit() and int(value) > 0:
                mid = int(value)
            else:
                raise ValueError("Invalid parked account memory ID")
            if mid not in seen:
                seen.add(mid)
                cleaned.append(mid)
        if cleaned:
            normalized[acct] = cleaned
    return normalized


def _normalize_repair_attempts(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Invalid attempts in header repair state")
    normalized = {}
    for mid, count in raw.items():
        if not isinstance(mid, str) or not mid.isdigit():
            raise ValueError("Invalid attempts key in header repair state")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("Invalid attempts count in header repair state")
        if count > 0:
            normalized[mid] = count
    return normalized


def _canonical_repair_state(account_name, before_id, pending, parked_accounts, attempts, exhausted):
    payload = {
        "version": 1,
        "account": account_name,
        "before_id": before_id,
        "pending": list(dict.fromkeys(pending)),
        "parked_accounts": {
            acct: list(dict.fromkeys(ids))
            for acct, ids in sorted(parked_accounts.items())
            if ids
        },
        "attempts": {k: attempts[k] for k in sorted(attempts) if attempts[k] > 0},
        "exhausted": list(dict.fromkeys(exhausted)),
    }
    return json.dumps(payload, sort_keys=True)


def _load_header_repair_state(state_file, account_name):
    try:
        with open(state_file, "r", encoding="utf-8") as source:
            state = json.load(source)
    except FileNotFoundError:
        return None, [], {}, {}, [], None
    if not isinstance(state, dict) or state.get("version") != 1 or state.get("account") != account_name:
        raise ValueError("Header repair state does not match this account scope")
    pending = state.get("pending", [])
    if not isinstance(pending, list) or not all(isinstance(k, str) and k.isdigit() for k in pending):
        raise ValueError("Invalid pending header IDs")
    parked_accounts = _normalize_parked_accounts(state.get("parked_accounts"))
    attempts = _normalize_repair_attempts(state.get("attempts"))
    exhausted = state.get("exhausted", [])
    if not isinstance(exhausted, list) or not all(isinstance(k, str) and k.isdigit() for k in exhausted):
        raise ValueError("Invalid exhausted header IDs")
    before_id = state.get("before_id")
    if before_id is None:
        normalized_before_id = None
    else:
        try:
            value = int(before_id)
        except (TypeError, ValueError):
            raise ValueError("Header repair state has an invalid before_id")
        normalized_before_id = value if value > 0 else None
    snapshot = _canonical_repair_state(
        account_name, normalized_before_id, pending, parked_accounts, attempts, exhausted
    )
    return normalized_before_id, list(pending), parked_accounts, attempts, list(exhausted), snapshot


def _save_header_repair_state(state_file, account_name, before_id, pending,
                              parked_accounts=None, attempts=None, exhausted=None,
                              previous_snapshot=None):
    parked_map = {
        acct: list(dict.fromkeys(ids))
        for acct, ids in sorted((parked_accounts or {}).items())
        if ids
    }
    attempts_map = {k: v for k, v in sorted((attempts or {}).items()) if v > 0}
    exhausted_list = list(dict.fromkeys(exhausted or []))
    dedup_pending = list(dict.fromkeys(pending))
    snapshot = _canonical_repair_state(
        account_name, before_id, dedup_pending, parked_map, attempts_map, exhausted_list
    )
    if previous_snapshot is not None and snapshot == previous_snapshot:
        return False
    os.makedirs(os.path.dirname(os.path.abspath(state_file)), exist_ok=True)
    temp_path = f"{state_file}.tmp"
    payload = {
        "version": 1,
        "account": account_name,
        "before_id": before_id,
        "pending": dedup_pending,
        "updated_at": utc_now(),
    }
    if parked_map:
        payload["parked_accounts"] = parked_map
    if attempts_map:
        payload["attempts"] = attempts_map
    if exhausted_list:
        payload["exhausted"] = exhausted_list
    with open(temp_path, "w", encoding="utf-8") as target:
        json.dump(payload, target)
        target.flush()
        os.fsync(target.fileno())
    os.replace(temp_path, state_file)
    return True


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
    if resume:
        (
            start_before_id,
            pending,
            parked_accounts,
            attempts,
            exhausted,
            loaded_snapshot,
        ) = _load_header_repair_state(state_file, account_name)
    else:
        start_before_id, pending, parked_accounts, attempts, exhausted, loaded_snapshot = (
            None, [], {}, {}, [], None
        )
    exhausted_set = set(exhausted)

    accounts_by_name = None

    def _get_accounts_by_name():
        nonlocal accounts_by_name
        if accounts_by_name is None:
            loaded = {}
            for account in load_accounts():
                name = account.get("name")
                if name and name not in loaded:
                    loaded[name] = account
            accounts_by_name = loaded
        return accounts_by_name

    if resume:
        configured = _get_accounts_by_name()
        for parked_acct in list(parked_accounts):
            if parked_acct in configured:
                promoted = [
                    str(mid) for mid in parked_accounts.pop(parked_acct)
                    if str(mid) not in exhausted_set
                ]
                pending.extend(promoted)
                logger.info(
                    "Backfill: re-promoted %s parked record(s) for configured account %s",
                    len(promoted), parked_acct,
                )

    def defer(records):
        stats["errors"] += len(records)
        pending.extend(record["id"] for record in records)

    def defer_deterministic(candidate, error):
        if not resume:
            defer([candidate])
            return
        mid = candidate["id"]
        count = int(attempts.get(mid, 0)) + 1
        if count >= HEADER_REPAIR_MAX_ATTEMPTS:
            attempts.pop(mid, None)
            if mid not in exhausted_set:
                exhausted_set.add(mid)
                exhausted.append(mid)
                logger.warning(
                    "Backfill: dropping memory %s after %s deterministic failures (%s)",
                    mid, count, type(error).__name__,
                )
            return
        attempts[mid] = count
        defer([candidate])

    def _persist_state():
        if not resume:
            return
        _save_header_repair_state(
            state_file,
            account_name,
            last_scanned_id or start_before_id,
            pending,
            parked_accounts=parked_accounts,
            attempts=attempts,
            exhausted=exhausted,
            previous_snapshot=loaded_snapshot,
        )
        stats["pending"] = len(pending)
        stats["parked"] = sum(len(ids) for ids in parked_accounts.values())
        stats["exhausted"] = len(exhausted)

    last_scanned_id = None
    if memory_id is None:
        candidates = []
        before_id = start_before_id
        while limit is None or len(candidates) < limit:
            page = fetch_backend_memories_page(
                before_id=before_id,
                limit=page_size,
                document_max_chars=1,
            )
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
        accounts_by_name = _get_accounts_by_name()
        max_park_batches = 8
        batches_run = 0
        while pending and (limit is None or len(candidates) < limit) and batches_run < max_park_batches:
            need = min((limit - len(candidates)) if limit is not None else page_size, 250)
            retry, pending = pending[:need], pending[need:]
            batches_run += 1
            try:
                records_by_id = fetch_backend_memories_by_ids(retry, include_document=False)
            except Exception as error:
                pending.extend(retry)
                stats["errors"] += len(retry)
                logger.warning(
                    "Backfill: batch retry fetch failed for %s record(s) (%s)",
                    len(retry), type(error).__name__,
                )
                break
            for mid in retry:
                record = records_by_id.get(str(mid).strip())
                stats["scanned"] += 1
                candidate = _backfill_candidate(record, account_name, stats)
                if not candidate:
                    attempts.pop(mid, None)
                    continue
                cand_account = candidate["identity"]["account"]
                if cand_account not in accounts_by_name:
                    already_parked = cand_account in parked_accounts
                    existing_ids = parked_accounts.setdefault(cand_account, [])
                    existing_set = set(existing_ids)
                    mid_str = candidate["id"]
                    mid_int = int(mid_str)
                    attempts.pop(mid_str, None)
                    if mid_int not in existing_set:
                        existing_set.add(mid_int)
                        existing_ids.append(mid_int)
                    if not already_parked:
                        logger.warning(
                            "Backfill: no configured account %s; parking %s record(s)",
                            cand_account, len(existing_ids),
                        )
                    stats["skipped"] += 1
                    continue
                candidate["_fresh_record"] = record
                candidates.append(candidate)
    if not candidates:
        _persist_state()
        return stats

    accounts_by_name = _get_accounts_by_name()

    # Group by account, then folder, preserving backend order.
    by_account = {}
    for candidate in candidates:
        by_account.setdefault(candidate["identity"]["account"], []).append(candidate)

    def _apply_thread_header_update(candidate_id, fields, fresh_metadata):
        try:
            return update_backend_thread_headers(candidate_id, fields, fresh_metadata)
        except Exception as error:
            logger.warning("Backfill: backend update failed for memory %s (%s)",
                           candidate_id, type(error).__name__)
            return False

    for account_name_group, account_candidates in by_account.items():
        account = accounts_by_name.get(account_name_group)
        if account is None:
            if resume:
                already_parked = account_name_group in parked_accounts
                existing_ids = parked_accounts.setdefault(account_name_group, [])
                existing_set = set(existing_ids)
                for candidate in account_candidates:
                    mid_str = candidate["id"]
                    mid_int = int(mid_str)
                    attempts.pop(mid_str, None)
                    if mid_int not in existing_set:
                        existing_set.add(mid_int)
                        existing_ids.append(mid_int)
                if not already_parked:
                    logger.warning(
                        "Backfill: no configured account %s; parking %s record(s)",
                        account_name_group, len(existing_ids),
                    )
                stats["skipped"] += len(account_candidates)
                continue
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
                    if uids:
                        try:
                            header_map = fetch_message_headers(client, uids)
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
                    else:
                        header_map = {}
                        uidvalidity_after = uidvalidity

                    if not (uidvalidity.isdigit() and int(uidvalidity) > 0 and _same_uidvalidity(uidvalidity, uidvalidity_after)):
                        logger.warning("Backfill: UIDVALIDITY changed in %s; skipping chunk", folder_name)
                        stats["skipped"] += len(chunk)
                        defer(chunk)
                        continue

                    resolved_by_id = {}
                    unresolved = []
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
                            unresolved.append(candidate)
                        else:
                            resolved_by_id[candidate["id"]] = (live_uid, summary)

                    handled_ids = set()
                    if unresolved:
                        # Batch reconciliation per chunk: compound OR SEARCH for
                        # Message-IDs in bounded sub-batches, deduplicated header
                        # FETCH via fetch_message_headers_with_errors, and one
                        # post-chunk read-only SELECT to verify UIDVALIDITY.
                        reconcile_search_batch_size = max(1, int(BACKFILL_RECONCILE_SEARCH_BATCH_SIZE))
                        with_mid = [c for c in unresolved if c["identity"]["message_id"]]
                        without_mid = [c for c in unresolved if not c["identity"]["message_id"]]

                        compound_batches = []
                        per_candidate_entries = []

                        def _record_reconcile_error(cand, err):
                            logger.warning("Backfill: Message-ID reconciliation failed for memory %s (%s)",
                                           cand["id"], type(err).__name__)
                            stats["skipped"] += 1
                            if isinstance(err, ValueError) or str(err) == "Incomplete header search results":
                                defer_deterministic(cand, err)
                            else:
                                defer([cand])
                            handled_ids.add(cand["id"])

                        def _search_single_candidate(cand):
                            try:
                                raw_uids = client.search(_reconcile_search_criteria(cand))
                                found = list(dict.fromkeys(int(uid) for uid in raw_uids))
                            except Exception as error:
                                _record_reconcile_error(cand, error)
                                return None
                            if len(found) > 250:
                                stats["skipped"] += 1
                                handled_ids.add(cand["id"])
                                return None
                            return found

                        for start in range(0, len(with_mid), reconcile_search_batch_size):
                            sub_batch = with_mid[start:start + reconcile_search_batch_size]
                            unique_mids = list(dict.fromkeys(c["identity"]["message_id"] for c in sub_batch))
                            criteria = _build_message_id_or_search_criteria(unique_mids)
                            if len(unique_mids) == 1:
                                try:
                                    raw_uids = client.search(criteria)
                                    found_uids = list(dict.fromkeys(int(uid) for uid in raw_uids))
                                except Exception as error:
                                    for cand in sub_batch:
                                        _record_reconcile_error(cand, error)
                                    continue
                                if len(found_uids) > 250:
                                    for cand in sub_batch:
                                        stats["skipped"] += 1
                                        handled_ids.add(cand["id"])
                                    continue
                                for cand in sub_batch:
                                    per_candidate_entries.append((cand, found_uids))
                            else:
                                fallback_to_single = False
                                try:
                                    raw_uids = client.search(criteria)
                                    found_uids = list(dict.fromkeys(int(uid) for uid in raw_uids))
                                except (IMAPClientError, ValueError):
                                    fallback_to_single = True
                                except Exception as error:
                                    for cand in sub_batch:
                                        _record_reconcile_error(cand, error)
                                    continue
                                if not fallback_to_single and len(found_uids) > 250:
                                    fallback_to_single = True
                                if fallback_to_single:
                                    for cand in sub_batch:
                                        cand_uids = _search_single_candidate(cand)
                                        if cand_uids is not None:
                                            per_candidate_entries.append((cand, cand_uids))
                                else:
                                    compound_batches.append((sub_batch, found_uids))

                        for cand in without_mid:
                            cand_uids = _search_single_candidate(cand)
                            if cand_uids is not None:
                                per_candidate_entries.append((cand, cand_uids))

                        reconcile_uids = list(dict.fromkeys(
                            uid
                            for uid_list in (
                                [uids_batch for _, uids_batch in compound_batches]
                                + [cand_uids for _, cand_uids in per_candidate_entries]
                            )
                            for uid in uid_list
                        ))
                        reconcile_headers = {}
                        reconcile_parse_errors = {}
                        failed_fetch_uids = set()
                        for start in range(0, len(reconcile_uids), fetch_chunk_size):
                            uid_slice = reconcile_uids[start:start + fetch_chunk_size]
                            try:
                                batch_headers, batch_errors = fetch_message_headers_with_errors(client, uid_slice)
                                reconcile_headers.update(batch_headers)
                                reconcile_parse_errors.update(batch_errors)
                            except Exception as error:
                                logger.warning("Backfill: reconciliation header fetch failed in %s (%s)",
                                               folder_name, type(error).__name__)
                                failed_fetch_uids.update(uid_slice)

                        reconciled_matches = {}

                        def _verify_per_candidate(cand, cand_uids, hdrs, errs):
                            try:
                                for found_uid in cand_uids:
                                    if found_uid in errs:
                                        raise errs[found_uid]
                                    if not hdrs.get(found_uid):
                                        raise RuntimeError("Incomplete header search results")
                                matches = []
                                for found_uid in cand_uids:
                                    found_summary = hdrs.get(found_uid)
                                    if not found_summary:
                                        continue
                                    if cand["identity"]["message_id"]:
                                        verified = (
                                            normalize_message_id(found_summary.get("message_id"))
                                            == cand["identity"]["message_id"]
                                        )
                                    else:
                                        verified = _matches_legacy_header_fingerprint(
                                            found_summary, cand["metadata"])
                                    if verified:
                                        matches.append((found_uid, found_summary))
                                if len(matches) == 1:
                                    reconciled_matches[cand["id"]] = matches[0]
                            except Exception as error:
                                _record_reconcile_error(cand, error)

                        for sub_batch, sub_batch_uids in compound_batches:
                            if any(uid in failed_fetch_uids for uid in sub_batch_uids):
                                for cand in sub_batch:
                                    if cand["id"] not in handled_ids:
                                        stats["skipped"] += 1
                                        defer([cand])
                                        handled_ids.add(cand["id"])
                                continue
                            has_incomplete_or_error = any(
                                uid in reconcile_parse_errors or not reconcile_headers.get(uid)
                                for uid in sub_batch_uids
                            )
                            if has_incomplete_or_error:
                                # Isolate partial fetches or parse errors to the specific
                                # failing candidate via per-candidate SEARCH + verification.
                                for cand in sub_batch:
                                    cand_uids = _search_single_candidate(cand)
                                    if cand_uids is None:
                                        continue
                                    needs_refetch = any(
                                        uid not in reconcile_headers and uid not in reconcile_parse_errors
                                        for uid in cand_uids
                                    )
                                    if needs_refetch:
                                        cand_headers = {}
                                        cand_errors = {}
                                        fetch_failed = False
                                        for f_start in range(0, len(cand_uids), fetch_chunk_size):
                                            f_slice = cand_uids[f_start:f_start + fetch_chunk_size]
                                            try:
                                                bh, be = fetch_message_headers_with_errors(client, f_slice)
                                                cand_headers.update(bh)
                                                cand_errors.update(be)
                                            except Exception as error:
                                                _record_reconcile_error(cand, error)
                                                fetch_failed = True
                                                break
                                        if fetch_failed:
                                            continue
                                        _verify_per_candidate(cand, cand_uids, cand_headers, cand_errors)
                                    else:
                                        _verify_per_candidate(
                                            cand, cand_uids, reconcile_headers, reconcile_parse_errors
                                        )
                                continue

                            matches_by_message_id = {}
                            for found_uid in sub_batch_uids:
                                found_summary = reconcile_headers.get(found_uid)
                                if not found_summary:
                                    continue
                                found_mid = normalize_message_id(found_summary.get("message_id"))
                                if found_mid:
                                    matches_by_message_id.setdefault(found_mid, []).append(
                                        (found_uid, found_summary)
                                    )
                            for cand in sub_batch:
                                matches = matches_by_message_id.get(cand["identity"]["message_id"], [])
                                if len(matches) == 1:
                                    reconciled_matches[cand["id"]] = matches[0]

                        for cand, cand_uids in per_candidate_entries:
                            if cand["id"] in handled_ids:
                                continue
                            if any(uid in failed_fetch_uids for uid in cand_uids):
                                stats["skipped"] += 1
                                defer([cand])
                                handled_ids.add(cand["id"])
                                continue
                            _verify_per_candidate(
                                cand, cand_uids, reconcile_headers, reconcile_parse_errors
                            )

                        remaining_reconciled = [c for c in unresolved if c["id"] not in handled_ids]
                        if remaining_reconciled:
                            try:
                                selected = client.select_folder(folder_name, readonly=True)
                                validity_check = sanitize_str(
                                    selected.get(b"UIDVALIDITY") or selected.get("UIDVALIDITY")).strip()
                                if not _same_uidvalidity(validity_check, uidvalidity_after):
                                    raise RuntimeError("UIDVALIDITY changed during reconciliation")
                            except Exception as error:
                                logger.warning(
                                    "Backfill: reconciliation UIDVALIDITY check failed in %s (%s)",
                                    folder_name, type(error).__name__,
                                )
                                stats["skipped"] += len(remaining_reconciled)
                                defer(remaining_reconciled)
                                handled_ids.update(c["id"] for c in remaining_reconciled)
                            else:
                                resolved_by_id.update(reconciled_matches)

                    chunk_ready = []
                    for candidate in chunk:
                        if candidate["id"] in handled_ids:
                            continue
                        identity = candidate["identity"]
                        resolved = resolved_by_id.get(candidate["id"])
                        if resolved is None:
                            live_uid, summary = identity["uid"], None
                        else:
                            live_uid, summary = resolved
                        if summary is None or int(summary.get("uid", -1)) != live_uid:
                            stats["skipped"] += 1
                            attempts.pop(candidate["id"], None)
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

                        chunk_ready.append({
                            "candidate": candidate,
                            "summary": summary,
                            "fields": fields,
                            "fresh": candidate.pop("_fresh_record", None),
                            "deferred": False,
                        })

                    if not chunk_ready:
                        continue

                    # Apply path: batch re-check candidates that do not already carry
                    # _fresh_record from the retry path, in slices of at most 250 IDs.
                    needs_recheck = [item for item in chunk_ready if item["fresh"] is None]
                    for start in range(0, len(needs_recheck), 250):
                        batch_slice = needs_recheck[start:start + 250]
                        batch_ids = [item["candidate"]["id"] for item in batch_slice]
                        try:
                            records_by_id = fetch_backend_memories_by_ids(
                                batch_ids, include_document=False
                            )
                        except Exception as error:
                            logger.warning(
                                "Backfill: backend batch re-check failed for %s record(s) (%s)",
                                len(batch_slice), type(error).__name__,
                            )
                            stats["skipped"] += len(batch_slice)
                            defer([item["candidate"] for item in batch_slice])
                            for item in batch_slice:
                                item["deferred"] = True
                            continue
                        for item in batch_slice:
                            item["fresh"] = records_by_id.get(item["candidate"]["id"])

                    to_update = []
                    for item in chunk_ready:
                        if item["deferred"]:
                            continue
                        candidate = item["candidate"]
                        identity = candidate["identity"]
                        summary = item["summary"]
                        fresh = item["fresh"]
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
                            attempts.pop(candidate["id"], None)
                            continue
                        to_update.append((candidate, item["fields"], fresh_metadata))

                    # The server rejects a write whose identity changed since the re-check.
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=_resolve_memory_concurrency()
                    ) as executor:
                        results = list(executor.map(
                            lambda update: _apply_thread_header_update(*update),
                            [(c["id"], fields, expected) for c, fields, expected in to_update],
                        ))
                    update_results = [(update[0], ok) for update, ok in zip(to_update, results)]

                    for candidate, ok in update_results:
                        if ok:
                            stats["would_update"] += 1
                            stats["updated"] += 1
                            attempts.pop(candidate["id"], None)
                        else:
                            stats["skipped"] += 1
                            defer([candidate])
        finally:
            try:
                client_ctx.__exit__(None, None, None)
            except Exception:
                pass
    _persist_state()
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


def replay_dead_letters(
    *,
    account_name=None,
    folder_name=None,
    limit=None,
    dead_letter_path=None,
    settings=None,
):
    """Fetch and retry recorded dead-letter UIDs for matching UIDVALIDITY epochs."""
    if limit is not None and int(limit) < 0:
        raise ValueError("limit must not be negative")
    active_settings = load_settings() if settings is None else settings
    content_limit = active_settings.get("content_limit", DEFAULT_CONTENT_LIMIT)
    attachment_text_limit = active_settings.get("attachment_text_limit", 50000)

    worklist_ledger = load_dead_letters(dead_letter_path)
    latest_ledger = worklist_ledger
    stats = {
        "attempted": 0,
        "replayed": 0,
        "removed": 0,
        "pruned": 0,
        "permanent_failures": 0,
        "transient_failures": 0,
        "skipped": 0,
        "remaining": count_dead_letters(worklist_ledger, account_name),
    }
    if limit == 0 or stats["remaining"] == 0:
        return stats

    accounts_by_name = {}
    for account in load_accounts():
        acct_name = account.get("name")
        if acct_name and acct_name not in accounts_by_name:
            accounts_by_name[acct_name] = account

    ledger_accounts = worklist_ledger.get("accounts", {})
    target_accounts = (
        [account_name] if account_name is not None else list(ledger_accounts.keys())
    )
    pending_mutations = []
    pending_exc = False

    def flush_pending_mutations(ignore_errors=False):
        nonlocal latest_ledger
        if not pending_mutations:
            return
        mutations_to_apply = list(pending_mutations)

        def _apply_mutations(current_ledger):
            changed = False
            delta_pruned = 0
            delta_removed = 0
            for mutation in mutations_to_apply:
                kind = mutation[0]
                if kind == "prune_uidvalidity":
                    _, m_acct, m_folder, m_validity = mutation
                    pruned_count = prune_dead_letters_for_uidvalidity(
                        current_ledger, m_acct, m_folder, m_validity
                    )
                    if pruned_count > 0:
                        delta_pruned += pruned_count
                        changed = True
                elif kind == "prune_entry":
                    _, m_acct, m_folder, m_validity, m_uid = mutation
                    if remove_dead_letter(current_ledger, m_acct, m_folder, m_validity, m_uid):
                        delta_pruned += 1
                        changed = True
                elif kind == "remove_entry":
                    _, m_acct, m_folder, m_validity, m_uid = mutation
                    if remove_dead_letter(current_ledger, m_acct, m_folder, m_validity, m_uid):
                        delta_removed += 1
                        changed = True
                elif kind == "update_entry":
                    _, m_acct, m_folder, m_validity, m_uid_key, m_fields = mutation
                    if _update_dead_letter_entry(
                        current_ledger, m_acct, m_folder, m_validity, m_uid_key, m_fields
                    ):
                        changed = True
            if not changed:
                return None
            return {"pruned": delta_pruned, "removed": delta_removed}

        try:
            latest_ledger, delta = mutate_dead_letters(_apply_mutations, dead_letter_path)
            pending_mutations.clear()
            if isinstance(delta, dict):
                stats["pruned"] += delta["pruned"]
                stats["removed"] += delta["removed"]
        except Exception as flush_error:
            if ignore_errors:
                logger.error(
                    "Replay: failed to flush dead-letter ledger after error (%s)",
                    type(flush_error).__name__,
                )
                return
            raise

    try:
        for acct_name in target_accounts:
            if limit is not None and stats["attempted"] >= limit:
                break
            if acct_name not in ledger_accounts:
                continue
            account = accounts_by_name.get(acct_name)
            if account is None:
                logger.warning("Replay: no configured account %s; skipping dead-letter entries", acct_name)
                stats["skipped"] += count_dead_letters(worklist_ledger, acct_name)
                continue

            host = account["host"]
            port = int(account.get("port") or 993)
            use_ssl = parse_bool(account.get("ssl"), True)
            user = account["user"]
            password = account["password"]

            try:
                client_cm = open_imap_client(host, port, ssl=use_ssl, timeout=IMAP_TIMEOUT_SECONDS)
            except Exception as error:
                logger.warning(
                    "Replay: could not connect account %s (%s)",
                    acct_name,
                    type(error).__name__,
                )
                stats["transient_failures"] += 1
                continue

            with client_cm as client:
                try:
                    client.login(user, password)
                except Exception as error:
                    logger.warning(
                        "Replay: could not login account %s (%s)",
                        acct_name,
                        type(error).__name__,
                    )
                    stats["transient_failures"] += 1
                    continue

                account_bucket = ledger_accounts.get(acct_name, {})
                target_folders = (
                    [folder_name] if folder_name is not None else list(account_bucket.keys())
                )
                transient_abort = False

                for current_folder in target_folders:
                    if transient_abort:
                        break
                    if current_folder not in account_bucket:
                        continue
                    if limit is not None and stats["attempted"] >= limit:
                        break

                    try:
                        selected = client.select_folder(current_folder, readonly=True)
                    except Exception as error:
                        logger.warning(
                            "Replay: could not select folder %s/%s (%s)",
                            acct_name,
                            current_folder,
                            type(error).__name__,
                        )
                        stats["transient_failures"] += 1
                        continue

                    live_uidvalidity = _extract_uidvalidity(selected)
                    if not _is_valid_uidvalidity(live_uidvalidity):
                        logger.warning(
                            "Replay: invalid or missing UIDVALIDITY for %s/%s; skipping folder",
                            acct_name,
                            current_folder,
                        )
                        continue

                    folder_bucket = account_bucket.get(current_folder)
                    if not isinstance(folder_bucket, dict):
                        continue

                    has_stale_epochs = any(
                        not _same_uidvalidity(stored_validity, live_uidvalidity)
                        for stored_validity in folder_bucket.keys()
                    )
                    if has_stale_epochs:
                        pending_mutations.append(
                            ("prune_uidvalidity", acct_name, current_folder, live_uidvalidity)
                        )

                    matching_epochs = [
                        stored_validity
                        for stored_validity in list(folder_bucket.keys())
                        if _same_uidvalidity(stored_validity, live_uidvalidity)
                    ]
                    folder_abort = False
                    batch_disabled = False
                    for stored_validity in matching_epochs:
                        if transient_abort or folder_abort:
                            break
                        epoch_bucket = folder_bucket.get(stored_validity)
                        if not isinstance(epoch_bucket, dict):
                            continue

                        def _entry_sort_key(val):
                            candidate = epoch_bucket.get(val)
                            if not isinstance(candidate, dict):
                                return ("", "", int(val) if str(val).isdigit() else 0)
                            try:
                                candidate_uid = int(candidate.get("uid", val))
                            except (TypeError, ValueError):
                                candidate_uid = int(val) if str(val).isdigit() else 0
                            return (
                                str(candidate.get("last_replayed_at") or ""),
                                str(candidate.get("recorded_at") or ""),
                                candidate_uid,
                            )

                        uid_keys = sorted(epoch_bucket.keys(), key=_entry_sort_key)
                        idx = 0
                        # Entries at idx that must be fetched one at a time.
                        confirm_alone = 0
                        while idx < len(uid_keys):
                            if transient_abort or folder_abort:
                                break
                            if limit is not None and stats["attempted"] >= limit:
                                break

                            first_key = uid_keys[idx]
                            first_entry = epoch_bucket.get(first_key)
                            if not isinstance(first_entry, dict):
                                idx += 1
                                continue
                            try:
                                first_uid = int(first_entry.get("uid", first_key))
                            except (TypeError, ValueError):
                                pending_mutations.append((
                                    "update_entry",
                                    acct_name,
                                    current_folder,
                                    stored_validity,
                                    first_key,
                                    {"last_replayed_at": utc_now()},
                                ))
                                stats["skipped"] += 1
                                idx += 1
                                continue

                            chunk_is_delete = (first_entry.get("operation") or "ingest") == "delete"
                            max_chunk_size = 1 if batch_disabled or confirm_alone else DEFAULT_BODY_FETCH_CHUNK_SIZE
                            confirm_alone = max(0, confirm_alone - 1)
                            if limit is not None:
                                remaining_budget = max(0, limit - stats["attempted"])
                                max_chunk_size = min(max_chunk_size, remaining_budget)
                            if max_chunk_size <= 0:
                                break

                            chunk_entries = [(first_key, first_entry, first_uid)]
                            chunk_uids = [first_uid]
                            chunk_uid_set = {first_uid}
                            scan_idx = idx + 1
                            while scan_idx < len(uid_keys) and len(chunk_entries) < max_chunk_size:
                                next_key = uid_keys[scan_idx]
                                next_entry = epoch_bucket.get(next_key)
                                if not isinstance(next_entry, dict):
                                    break
                                try:
                                    next_uid = int(next_entry.get("uid", next_key))
                                except (TypeError, ValueError):
                                    break
                                next_is_delete = (next_entry.get("operation") or "ingest") == "delete"
                                if next_is_delete != chunk_is_delete:
                                    break
                                if next_uid in chunk_uid_set:
                                    break
                                chunk_entries.append((next_key, next_entry, next_uid))
                                chunk_uids.append(next_uid)
                                chunk_uid_set.add(next_uid)
                                scan_idx += 1

                            header_map = {}
                            header_parse_errors = {}
                            fetched_bodies = {}
                            replay_headers = {}
                            try:
                                if chunk_is_delete:
                                    if fetch_message_headers is _DEFAULT_FETCH_MESSAGE_HEADERS:
                                        header_map, header_parse_errors = fetch_message_headers_with_errors(
                                            client, chunk_uids
                                        )
                                    else:
                                        header_map = fetch_message_headers(client, chunk_uids)
                                        header_parse_errors = {}
                                    if not isinstance(header_map, dict):
                                        raise TypeError(
                                            f"Expected dict from fetch_message_headers, got {type(header_map).__name__}"
                                        )
                                else:
                                    raw_headers_map = client.fetch(chunk_uids, HEADER_FETCH_ITEMS)
                                    if not isinstance(raw_headers_map, dict):
                                        raise TypeError(
                                            f"Expected dict from replay header fetch, got {type(raw_headers_map).__name__}"
                                        )
                                    replay_plans = {}
                                    for r_uid in chunk_uids:
                                        if r_uid not in raw_headers_map:
                                            continue
                                        hdr_row = raw_headers_map[r_uid]
                                        if isinstance(hdr_row, dict):
                                            try:
                                                r_summary = parse_message_headers(r_uid, hdr_row)
                                            except Exception:
                                                r_summary = None
                                                r_plan = None
                                            else:
                                                r_plan = plan_message_selective_fetch(r_summary)
                                        else:
                                            r_summary = None
                                            r_plan = None
                                        replay_headers[r_uid] = r_summary
                                        replay_plans[r_uid] = r_plan
                                    if replay_plans:
                                        try:
                                            fetched_bodies = fetch_selective_message_bodies(client, replay_plans)
                                        except Exception:
                                            if len(chunk_entries) == 1 and any(
                                                plan is not None for plan in replay_plans.values()
                                            ):
                                                fallback_raw = fetch_message_bodies(client, list(replay_plans.keys()))
                                                if not isinstance(fallback_raw, dict):
                                                    raise TypeError(
                                                        f"Expected dict from fetch_message_bodies, got {type(fallback_raw).__name__}"
                                                    )
                                                fetched_bodies = {
                                                    r_uid: ("rfc822", fallback_raw[r_uid])
                                                    for r_uid in replay_plans
                                                    if r_uid in fallback_raw
                                                }
                                            else:
                                                raise
                            except Exception as error:
                                if len(chunk_entries) > 1:
                                    batch_disabled = True
                                    logger.warning(
                                        "Replay: batched IMAP fetch failed for %s UIDs in %s/%s (%s); "
                                        "falling back to single-UID fetch",
                                        len(chunk_uids),
                                        acct_name,
                                        current_folder,
                                        type(error).__name__,
                                    )
                                    continue
                                uid_key, _entry, uid = chunk_entries[0]
                                stats["attempted"] += 1
                                logger.warning(
                                    "Replay: IMAP fetch failed for %s/%s UID %s (%s)",
                                    acct_name,
                                    current_folder,
                                    uid,
                                    type(error).__name__,
                                )
                                pending_mutations.append((
                                    "update_entry",
                                    acct_name,
                                    current_folder,
                                    stored_validity,
                                    uid_key,
                                    {"last_replayed_at": utc_now()},
                                ))
                                stats["transient_failures"] += 1
                                folder_abort = True
                                break

                            try:
                                selected_after = client.select_folder(current_folder, readonly=True)
                                after_uidvalidity = _extract_uidvalidity(selected_after)
                                if not _is_valid_uidvalidity(after_uidvalidity):
                                    raise ValueError("invalid or missing UIDVALIDITY")
                            except Exception as error:
                                uid_key, _entry, uid = chunk_entries[0]
                                stats["attempted"] += 1
                                logger.warning(
                                    "Replay: post-fetch UIDVALIDITY check failed for %s/%s UID %s (%s)",
                                    acct_name,
                                    current_folder,
                                    uid,
                                    type(error).__name__,
                                )
                                pending_mutations.append((
                                    "update_entry",
                                    acct_name,
                                    current_folder,
                                    stored_validity,
                                    uid_key,
                                    {"last_replayed_at": utc_now()},
                                ))
                                stats["transient_failures"] += 1
                                folder_abort = True
                                break

                            if not _same_uidvalidity(after_uidvalidity, live_uidvalidity):
                                pending_mutations.append(
                                    ("prune_uidvalidity", acct_name, current_folder, after_uidvalidity)
                                )
                                fetched_bodies.clear()
                                header_map.clear()
                                folder_abort = True
                                break

                            idx = scan_idx
                            omitted_keys = []
                            for uid_key, entry, uid in chunk_entries:
                                if (
                                    not chunk_is_delete
                                    and len(chunk_entries) > 1
                                    and fetched_bodies.get(uid) is None
                                ):
                                    # A batched response can omit a live message; only a
                                    # single-UID fetch is trusted to prune it.
                                    omitted_keys.append(uid_key)
                                    continue
                                stats["attempted"] += 1

                                if chunk_is_delete:
                                    if uid in header_parse_errors:
                                        logger.warning(
                                            "Replay: header parse failed for %s/%s UID %s (%s); "
                                            "falling back to stored entry metadata for delete",
                                            acct_name,
                                            current_folder,
                                            uid,
                                            type(header_parse_errors[uid]).__name__,
                                        )
                                        summary = {}
                                    else:
                                        summary = header_map.pop(uid, None) or {}
                                    result = _normalize_push_result(delete_from_memory({
                                        "account_name": acct_name,
                                        "uid": uid,
                                        "uidvalidity": live_uidvalidity,
                                        "subject": summary.get("subject", entry.get("subject", "")),
                                        "from": summary.get("from", ""),
                                        "to": summary.get("to", ""),
                                        "date": summary.get("date", ""),
                                        "folder": current_folder,
                                        "message_id": summary.get("message_id", entry.get("message_id", "")),
                                        "reason": "quarantine folder",
                                    }))
                                else:
                                    cached_entry = fetched_bodies.pop(uid, None)
                                    r_summary = replay_headers.pop(uid, None)
                                    if cached_entry is None:
                                        logger.warning(
                                            "Replay: UID %s not found in %s/%s under UIDVALIDITY %s; pruning expunged entry",
                                            uid,
                                            acct_name,
                                            current_folder,
                                            live_uidvalidity,
                                        )
                                        pending_mutations.append(
                                            ("prune_entry", acct_name, current_folder, stored_validity, uid)
                                        )
                                        continue
                                    try:
                                        if isinstance(cached_entry, tuple) and cached_entry[0] == "selective":
                                            _, section_row, plan = cached_entry
                                            try:
                                                parsed_email = _assemble_selective_email(
                                                    r_summary, plan, section_row, attachment_text_limit
                                                )
                                            except mime_structure.BodyStructureFallback:
                                                fallback_row = client.fetch([uid], BODY_FETCH_ITEMS).get(uid)
                                                if fallback_row is None:
                                                    raise KeyError("RFC822")
                                                parsed_email = _parse_rfc822_email(
                                                    fallback_row, attachment_text_limit
                                                )
                                        elif isinstance(cached_entry, tuple) and cached_entry[0] == "rfc822":
                                            parsed_email = _parse_rfc822_email(
                                                cached_entry[1], attachment_text_limit
                                            )
                                        else:
                                            parsed_email = _parse_rfc822_email(
                                                cached_entry, attachment_text_limit
                                            )
                                    except Exception as error:
                                        logger.warning(
                                            "Replay: failed to parse email UID %s in %s/%s (%s)",
                                            uid,
                                            acct_name,
                                            current_folder,
                                            type(error).__name__,
                                        )
                                        now = utc_now()
                                        pending_mutations.append((
                                            "update_entry",
                                            acct_name,
                                            current_folder,
                                            stored_validity,
                                            uid_key,
                                            {
                                                "error": sanitize_str(f"Parse error ({type(error).__name__}): {error}"),
                                                "recorded_at": now,
                                                "last_replayed_at": now,
                                            },
                                        ))
                                        stats["permanent_failures"] += 1
                                        continue
                                    finally:
                                        cached_entry = None
                                    result = _normalize_push_result(push_to_memory({
                                        "account_name": acct_name,
                                        "uid": uid,
                                        "uidvalidity": live_uidvalidity,
                                        "folder": current_folder,
                                        "content_limit": content_limit,
                                        **parsed_email,
                                    }))

                                if result.status == PUSH_OK:
                                    pending_mutations.append(
                                        ("remove_entry", acct_name, current_folder, stored_validity, uid)
                                    )
                                    stats["replayed"] += 1
                                elif result.status == PERMANENT_FAILURE:
                                    now = utc_now()
                                    pending_mutations.append((
                                        "update_entry",
                                        acct_name,
                                        current_folder,
                                        stored_validity,
                                        uid_key,
                                        {
                                            "error": sanitize_str(result.error),
                                            "recorded_at": now,
                                            "last_replayed_at": now,
                                        },
                                    ))
                                    stats["permanent_failures"] += 1
                                else:
                                    pending_mutations.append((
                                        "update_entry",
                                        acct_name,
                                        current_folder,
                                        stored_validity,
                                        uid_key,
                                        {"last_replayed_at": utc_now()},
                                    ))
                                    stats["transient_failures"] += 1
                                    fetched_bodies.clear()
                                    header_map.clear()
                                    transient_abort = True
                                    break

                            uid_keys[idx:idx] = omitted_keys
                            confirm_alone += len(omitted_keys)

            flush_pending_mutations(ignore_errors=False)
    except BaseException:
        pending_exc = True
        raise
    finally:
        flush_pending_mutations(ignore_errors=pending_exc)

    latest_ledger = load_dead_letters(dead_letter_path)
    stats["remaining"] = count_dead_letters(latest_ledger, account_name)
    return stats


def build_replay_parser():
    parser = argparse.ArgumentParser(
        prog="ingest_emails.py --replay-dead-letters",
        description="Fetch and retry permanently failed email UIDs stored in the dead-letter ledger.",
    )
    parser.add_argument(
        "--replay-dead-letters",
        action="store_true",
        dest="replay_dead_letters",
        help="Replay stored dead-letter UIDs instead of running the ingest loop",
    )
    parser.add_argument(
        "--account",
        dest="account_name",
        default=None,
        help="Only replay dead-letter entries for this account name",
    )
    parser.add_argument(
        "--folder",
        dest="folder_name",
        default=None,
        help="Only replay dead-letter entries for this folder",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of dead-letter entries to attempt",
    )
    parser.add_argument(
        "--dead-letter-file",
        dest="dead_letter_path",
        default=DEAD_LETTER_PATH,
        help="Dead-letter ledger file path (default: worker config directory)",
    )
    return parser


def run_replay_cli(argv=None):
    parser = build_replay_parser()
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must not be negative")
    try:
        stats = replay_dead_letters(
            account_name=args.account_name,
            folder_name=args.folder_name,
            limit=args.limit,
            dead_letter_path=args.dead_letter_path,
        )
    except Exception as error:
        logger.error("Dead-letter replay failed: %s", type(error).__name__)
        print(json.dumps({"error": type(error).__name__}, sort_keys=True))
        return 1
    print(json.dumps(stats, sort_keys=True))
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
    if "--replay-dead-letters" in sys.argv[1:]:
        raise SystemExit(run_replay_cli(sys.argv[1:]))
    main()

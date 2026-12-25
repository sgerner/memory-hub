#!/usr/bin/env python3
"""Live IMAP provider for mailbox actions (list / flag / move / archive).

This module is the email-worker side of the gateway ``/v1/mail/{action}``
contract. It deliberately knows nothing about HTTP, drafts, sending, or
idempotency records: the gateway/dashboard owns those. ``Provider`` only
translates a validated email identity into IMAP operations on one account.

Account dict (same shape as ``ingest_emails.load_accounts()`` entries)::

    {
        "name": "acct",             # required; identities must match it
        "host": "imap.example.test",
        "user": "u", "password": "p",
        "port": 993,                # optional
        "ssl": True,                # optional, default True
        "archive_folder": "Archive",  # optional; enables archive()
        "gmail": True,              # optional explicit Gmail hint
        "provider": "gmail",        # optional alternative Gmail hint
    }

Identity dict (exactly ``ingest_emails._email_identity_from_metadata``
output)::

    {"account": str, "folder": str, "uid": int,
     "uidvalidity": str, "message_id": str}   # message_id without <>.

Write results are ``{"identity": <new identity>, "undo": <kwargs|None>}``
where ``undo`` is kwargs for the reverse call with the *returned*
identity, e.g. ``provider.move(result["identity"], **result["undo"])``
or ``provider.flag(result["identity"], **result["undo"])``. ``undo`` is
``None`` only when no reverse call is meaningful: a flag whose prior state
could not be read, or an archive that was already archived (no-op).

Safety rules enforced before every mutation:

* the identity account must be this provider's account;
* the source folder must exist and be selectable;
* the selected folder's UIDVALIDITY must match the identity;
* a header fetch for the UID must yield the identity's Message-ID.

MOVE allocates a fresh UID in the destination, so the new identity is
never guessed: the COPYUID response is verified directly by Message-ID
when present; otherwise a bounded UIDNEXT range or Message-ID header
search locates the destination UID and verifies it by Message-ID.
Exactly one mapping must verify or ``MoveMappingError`` is raised.

Archive priority: configured ``archive_folder`` first; otherwise, for
Gmail accounts, moving to the All Mail folder (the standard IMAP way to
remove the INBOX label -- Gmail has no separate Archive folder by
default); otherwise ``ArchiveNotConfiguredError`` and nothing changes.
"""
import contextlib
import hashlib
import heapq
import re
import threading
import time

try:
    import ingest_emails as worker
except Exception:  # Loaded by file path (e.g. spec loading) without sys.path help.
    import importlib.util
    from pathlib import Path

    _spec = importlib.util.spec_from_file_location(
        "ingest_emails", Path(__file__).with_name("ingest_emails.py"))
    worker = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(worker)

try:
    from imapclient import IMAPClient as _REAL_IMAPCLIENT
except Exception:  # pragma: no cover - imapclient is a worker requirement.
    _REAL_IMAPCLIENT = None

# Patch point mirroring ingest_emails.IMAPClient. Tests in this codebase
# patch either module's IMAPClient; _imap_client_factory() honours both.
IMAPClient = _REAL_IMAPCLIENT
_REAL_OPEN_IMAP_CLIENT = getattr(worker, "open_imap_client", None)

_POOL_MAX_IDLE_PER_KEY = 2
_POOL_IDLE_TTL_SECONDS = 45.0
_IMAP_POOL = {}
_IMAP_POOL_LOCK = threading.Lock()

_FOLDER_CACHE_TTL_SECONDS = 60.0
_FOLDER_CACHE = {}
_FOLDER_CACHE_LOCK = threading.Lock()


def clear_folder_cache():
    with _FOLDER_CACHE_LOCK:
        _FOLDER_CACHE.clear()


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
    clear_folder_cache()
    for _last_used, client, ctx, entered in to_close:
        _close_imap_connection(ctx, client, entered)

__all__ = [
    "Provider",
    "ProviderError",
    "InvalidAccountError",
    "InvalidIdentityError",
    "IdentityMismatchError",
    "MessageNotFoundError",
    "FolderNotFoundError",
    "ArchiveNotConfiguredError",
    "MoveMappingError",
]

_MAX_LIST_LIMIT = 50
_FETCH_ITEMS = ["RFC822.HEADER", "FLAGS", "INTERNALDATE"]
_FLAG_MAP = {"seen": "\\Seen", "flagged": "\\Flagged"}
_COPYUID_RE = re.compile(r"COPYUID\s+(\d+)\s+([\d:]+)\s+([\d:]+)")


class ProviderError(Exception):
    """Base class for all provider failures (messages carry no secrets)."""


class InvalidAccountError(ProviderError, ValueError):
    """The account dict is structurally unusable."""


class InvalidIdentityError(ProviderError, ValueError):
    """An identity/argument failed structural validation."""


class IdentityMismatchError(ProviderError, ValueError):
    """The live mailbox message no longer matches the identity."""


class MessageNotFoundError(IdentityMismatchError):
    """The UID does not exist in the (validated) source folder."""


class FolderNotFoundError(ProviderError, ValueError):
    """A folder is missing, not selectable, or not a normal destination."""


class ArchiveNotConfiguredError(ProviderError):
    """No archive_folder is configured and this is not a Gmail account."""


class MoveMappingError(ProviderError):
    """A completed move could not be mapped to exactly one destination UID."""


def _imap_client_factory():
    factory = globals().get("IMAPClient")
    if factory is not None and factory is not _REAL_IMAPCLIENT:
        return factory
    worker_factory = getattr(worker, "IMAPClient", None)
    if worker_factory is not None:
        return worker_factory
    return factory


def _clean_str(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    sanitize = getattr(worker, "sanitize_str", None)
    if callable(sanitize):
        return sanitize(str(value))
    return str(value).replace("\x00", "")


def _same_uidvalidity(left, right):
    fn = getattr(worker, "_same_uidvalidity", None)
    if callable(fn):
        return fn(left, right)
    left_text = _clean_str(left).strip()
    right_text = _clean_str(right).strip()
    if left_text.isdigit() and right_text.isdigit():
        return int(left_text) == int(right_text)
    return left_text == right_text


def _canonical_uidvalidity(value):
    text = _clean_str(value).strip()
    return str(int(text)) if text.isdigit() else text


def _normalize_message_id(value):
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    fn = getattr(worker, "normalize_message_id", None)
    if callable(fn):
        return fn(value)
    text = _clean_str(value).strip()
    match = re.search(r"<([^<>\s]+)>", text)
    return match.group(1).strip() if match else text.strip("<>,;\"'")


def _parse_bool(value, default=True):
    fn = getattr(worker, "parse_bool", None)
    if callable(fn):
        return fn(value, default)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "ssl", "ssl/tls"}


def _coerce_int(value, field):
    """Accept ints and digit strings (gateway JSON gives ints; be forgiving)."""
    if isinstance(value, bool):
        raise InvalidIdentityError(f"{field} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise InvalidIdentityError(f"{field} must be an integer")


def _validate_folder_value(value, field="folder"):
    if not isinstance(value, str):
        raise InvalidIdentityError(f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise InvalidIdentityError(f"{field} must not be empty")
    return cleaned


def _is_all_mail(entry):
    fn = getattr(worker, "is_all_mail_folder", None)
    if callable(fn):
        try:
            return bool(fn(entry["flags_raw"], entry["name"]))
        except Exception:
            pass
    lowered = entry["name"].strip().lower()
    return (
        "\\all" in entry["flags_norm"]
        or lowered in {"all mail", "[gmail]/all mail", "[google mail]/all mail"}
    )


class Provider:
    """Live IMAP operations for one configured account.

    Construction validates the account dict only; it performs no DNS or
    network I/O. Each method opens, uses, and closes its own IMAP
    connection, so one Provider may be shared across threads.
    """

    def __init__(self, account):
        if not isinstance(account, dict):
            raise InvalidAccountError("account must be a dict")
        self._account = dict(account)

        name = account.get("name") or account.get("account") or account.get("account_name")
        if not isinstance(name, str) or not name.strip() or any(
                ch in "\r\n\x00" for ch in name):
            raise InvalidAccountError("account name is required")
        self._name = name.strip()

        host = account.get("host")
        if not isinstance(host, str) or not host.strip() or any(
                ch.isspace() for ch in host) or "://" in host:
            raise InvalidAccountError("account host is required")
        self._host = host.strip()

        user = account.get("user")
        if not isinstance(user, str) or not user.strip():
            raise InvalidAccountError("account user is required")
        self._user = user

        password = account.get("password")
        if not isinstance(password, str) or not password:
            raise InvalidAccountError("account password is required")
        self._password = password

        port_value = account.get("port")
        try:
            port = 993 if port_value in (None, "") else _coerce_int(port_value, "port")
        except InvalidIdentityError as error:
            raise InvalidAccountError(str(error)) from error
        if not 1 <= port <= 65535:
            raise InvalidAccountError("account port is out of range")
        self._port = port

        archive_folder = account.get("archive_folder")
        if archive_folder is not None:
            if not isinstance(archive_folder, str) or not archive_folder.strip() \
                    or any(ch in archive_folder for ch in ("\r", "\n", "\x00")):
                raise InvalidAccountError("archive_folder must not be empty")
            archive_folder = archive_folder.strip()
        self._archive_folder = archive_folder

        self._gmail_hint = (
            _parse_bool(account.get("gmail"), False) if "gmail" in account else False)
        provider_name = _clean_str(
            account.get("provider") or account.get("type")).strip().lower()
        self._gmail_hint = self._gmail_hint or provider_name in {
            "gmail", "google", "googlemail"}
        self._gmail_hint = self._gmail_hint or self._host.lower() in {
            "imap.gmail.com", "imap.googlemail.com"}

    def __repr__(self):
        return f"Provider(account={self._name!r})"

    @property
    def name(self):
        return self._name

    @property
    def account_name(self):
        return self._name

    @property
    def archive_folder(self):
        return self._archive_folder

    # -- connection ------------------------------------------------------

    def _use_pool(self):
        if "_connect" in self.__dict__ or type(self)._connect is not _REAL_PROVIDER_CONNECT:
            return False
        factory = _imap_client_factory()
        open_client = getattr(worker, "open_imap_client", None)
        return (
            _REAL_IMAPCLIENT is not None
            and factory is _REAL_IMAPCLIENT
            and _REAL_OPEN_IMAP_CLIENT is not None
            and open_client is _REAL_OPEN_IMAP_CLIENT
        )

    def _pool_key(self):
        use_ssl = _parse_bool(self._account.get("ssl"), True)
        pw_digest = hashlib.sha256(self._password.encode("utf-8")).hexdigest()
        return (self._name, self._host, self._port, self._user, use_ssl, pw_digest)

    @contextlib.contextmanager
    def _connect(self):
        factory = _imap_client_factory()
        if factory is None:
            raise ProviderError("IMAP client is unavailable")
        open_client = getattr(worker, "open_imap_client", None)
        validate = getattr(worker, "validate_imap_host", None)
        timeout = float(getattr(worker, "IMAP_TIMEOUT_SECONDS", 30))
        use_ssl = _parse_bool(self._account.get("ssl"), True)
        use_pool = self._use_pool()
        pool_key = self._pool_key() if use_pool else None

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
                            if now - item[0] > _POOL_IDLE_TTL_SECONDS:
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
                if callable(open_client):
                    ctx = open_client(
                        self._host, self._port,
                        ssl=use_ssl, timeout=timeout, client_factory=factory)
                else:
                    host = validate(self._host, self._port) if callable(validate) else self._host
                    ctx = factory(
                        host, port=self._port,
                        ssl=use_ssl, timeout=timeout)
            except ProviderError:
                raise
            except Exception as error:
                raise ProviderError(self._sanitize(error)) from error
            client = ctx
            try:
                if hasattr(ctx, "__enter__"):
                    client = ctx.__enter__()
                    entered = True
                try:
                    client.login(self._user, self._password)
                except Exception as error:
                    raise ProviderError(self._sanitize(error)) from error
            except BaseException:
                _close_imap_connection(ctx, client, entered)
                raise

        failed = False
        try:
            yield client
        except BaseException:
            failed = True
            raise
        finally:
            if use_pool and not failed:
                now = time.monotonic()
                to_close = []
                with _IMAP_POOL_LOCK:
                    bucket = _IMAP_POOL.setdefault(pool_key, [])
                    fresh = []
                    for item in bucket:
                        if now - item[0] > _POOL_IDLE_TTL_SECONDS:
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

    def _sanitize(self, error):
        fn = getattr(worker, "sanitize_worker_error", None)
        if callable(fn):
            try:
                return fn(self._name, error)
            except Exception:
                pass
        return f"IMAP operation failed for account: {self._name}."

    # -- validation helpers ------------------------------------------------

    def _normalize_identity(self, identity):
        if not isinstance(identity, dict):
            raise InvalidIdentityError("identity must be a dict")
        account = _clean_str(identity.get("account")).strip()
        if not account:
            raise InvalidIdentityError("identity account is required")
        if account != self._name:
            raise IdentityMismatchError("identity account does not match this provider")
        folder = _validate_folder_value(identity.get("folder"), "identity folder")
        uid = _coerce_int(identity.get("uid"), "identity uid")
        if uid <= 0:
            raise InvalidIdentityError("identity uid must be positive")
        uidvalidity = _clean_str(identity.get("uidvalidity")).strip()
        if not uidvalidity:
            raise InvalidIdentityError("identity uidvalidity is required")
        message_id = _normalize_message_id(identity.get("message_id"))
        if not message_id:
            raise InvalidIdentityError("identity message_id is required")
        return {
            "account": account,
            "folder": folder,
            "uid": uid,
            "uidvalidity": _canonical_uidvalidity(uidvalidity),
            "message_id": message_id,
        }

    @staticmethod
    def _clone_folder_entries(entries):
        return [
            {
                "name": entry["name"],
                "flags_raw": list(entry["flags_raw"]),
                "flags_norm": set(entry["flags_norm"]),
                "delimiter": entry["delimiter"],
            }
            for entry in entries
        ]

    def _folder_entries_with_source(self, client, force_refresh=False):
        use_cache = self._use_pool()
        pool_key = self._pool_key() if use_cache else None
        if use_cache and not force_refresh:
            now = time.monotonic()
            with _FOLDER_CACHE_LOCK:
                cached = _FOLDER_CACHE.get(pool_key)
                if cached is not None:
                    ts, cached_entries = cached
                    if now - ts <= _FOLDER_CACHE_TTL_SECONDS:
                        return self._clone_folder_entries(cached_entries), True
                    _FOLDER_CACHE.pop(pool_key, None)
        try:
            listed = client.list_folders()
            entries = []
            for flags, delimiter, name in listed or []:
                name_text = _clean_str(name).strip()
                if not name_text:
                    continue
                flags_raw = list(flags or [])
                entries.append({
                    "name": name_text,
                    "flags_raw": flags_raw,
                    "flags_norm": {_clean_str(f).strip().lower() for f in flags_raw},
                    "delimiter": _clean_str(delimiter) if delimiter else None,
                })
        except ProviderError:
            raise
        except Exception as error:
            raise ProviderError(self._sanitize(error)) from error
        if use_cache:
            snapshot = self._clone_folder_entries(entries)
            with _FOLDER_CACHE_LOCK:
                _FOLDER_CACHE[pool_key] = (time.monotonic(), snapshot)
        return entries, False

    def _folder_entries(self, client, force_refresh=False):
        entries, _from_cache = self._folder_entries_with_source(
            client, force_refresh=force_refresh)
        return entries

    @staticmethod
    def _resolve_folder(entries, wanted):
        wanted = _validate_folder_value(wanted)
        for entry in entries:
            if entry["name"] == wanted:
                break
        else:
            # RFC 3501: INBOX is case-insensitive; other folder names are not.
            entry = None
            if wanted.lower() == "inbox":
                for candidate in entries:
                    if candidate["name"].lower() == "inbox":
                        entry = candidate
                        break
            if entry is None:
                raise FolderNotFoundError(f"folder not found: {wanted}")
        if "\\noselect" in entry["flags_norm"]:
            raise FolderNotFoundError(f"folder is not selectable: {entry['name']}")
        return entry

    def _validate_destination(self, entry, entries):
        special_use = set()
        for item in entries:
            special_use.update(item["flags_norm"])
        classify = getattr(worker, "classify_folder", None)
        kind = None
        if callable(classify):
            kind = classify(entry["flags_raw"], entry["name"],
                             entry["delimiter"], special_use)
        else:  # pragma: no cover - worker always provides classify_folder.
            leaf = entry["name"].lower()
            if "\\drafts" in entry["flags_norm"] or leaf in {"draft", "drafts"}:
                kind = "draft"
            elif entry["flags_norm"] & {"\\trash", "\\junk", "\\spam", "\\deleted"}:
                kind = "quarantine"
            else:
                kind = "normal"
        if kind != "normal":
            raise FolderNotFoundError(
                f"destination folder is not a normal folder: {entry['name']}")

    @staticmethod
    def _selected_optional_uidvalidity(selected):
        value = None
        if hasattr(selected, "get"):
            value = selected.get(b"UIDVALIDITY")
            if value is None:
                value = selected.get("UIDVALIDITY")
        text = _clean_str(value).strip() if value is not None else ""
        return _canonical_uidvalidity(text) if text else None

    @staticmethod
    def _selected_optional_int(selected, key, minimum=0):
        value = None
        if hasattr(selected, "get"):
            value = selected.get(key.encode("ascii"))
            if value is None:
                value = selected.get(key)
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            parsed = value
        else:
            try:
                parsed = int(_clean_str(value).strip())
            except ValueError:
                return None
        return parsed if parsed >= minimum else None

    def _selected_uidvalidity(self, selected):
        validity = self._selected_optional_uidvalidity(selected)
        if not validity:
            raise ProviderError("IMAP folder selection did not report UIDVALIDITY")
        return validity

    def _select_metadata(self, client, folder, readonly):
        selected = client.select_folder(folder, readonly=readonly)
        validity = self._selected_uidvalidity(selected)
        uidnext = self._selected_optional_int(selected, "UIDNEXT", minimum=1)
        exists = self._selected_optional_int(selected, "EXISTS", minimum=0)
        return validity, uidnext, exists

    def _select(self, client, folder, readonly):
        validity, _uidnext, _exists = self._select_metadata(
            client, folder, readonly=readonly)
        return validity

    @staticmethod
    def _parse_uids(found):
        uids = set()
        for value in found or []:
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                uid = value
            else:
                try:
                    uid = int(_clean_str(value).strip())
                except ValueError:
                    continue
            if uid > 0:
                uids.add(uid)
        return uids

    def _search_uids(self, client, criteria):
        return sorted(self._parse_uids(client.search(criteria)))

    def _list_page_uids(self, client, limit, before_uid, uidnext):
        if before_uid is None and uidnext is None:
            uids = self._parse_uids(client.search(["ALL"]))
            return heapq.nlargest(limit, uids)

        window = max(limit * 4, 200)
        collected = set()

        if before_uid is None:
            low = max(1, uidnext - window)
            found = self._parse_uids(client.search(["UID", f"{low}:*"]))
            collected.update(found)
            high = low - 1
            window *= 2
        else:
            high = before_uid - 1

        while len(collected) < limit and high >= 1:
            low = max(1, high - window + 1)
            found = self._parse_uids(client.search(["UID", f"{low}:{high}"]))
            if before_uid is not None:
                collected.update(uid for uid in found if uid < before_uid)
            else:
                collected.update(found)
            if low == 1:
                break
            high = low - 1
            window *= 2

        return heapq.nlargest(limit, collected)

    def _fetch_one(self, client, uid, extra_items=None, include_raw=False):
        """Return (summary, flags|None) or (summary, flags|None, raw) for uid, or None."""
        items = _FETCH_ITEMS
        if extra_items:
            items = list(_FETCH_ITEMS) + [
                item for item in extra_items if item not in _FETCH_ITEMS
            ]
        fetched = client.fetch([uid], items)
        if not isinstance(fetched, dict):
            return None
        data = fetched.get(uid)
        if data is None:
            data = fetched.get(str(uid))
        if not isinstance(data, dict):
            return None
        parse = getattr(worker, "parse_message_headers", None)
        if callable(parse):
            summary = parse(uid, data)
        else:  # pragma: no cover - worker always provides the parser.
            import email as _email
            raw = data.get(b"RFC822.HEADER") or data.get("RFC822.HEADER") or b""
            if isinstance(raw, str):
                raw = raw.encode("utf-8", "ignore")
            msg = _email.message_from_bytes(raw)
            summary = {
                "uid": uid,
                "subject": _clean_str(msg.get("Subject", "")),
                "from": _clean_str(msg.get("From")),
                "message_id": _normalize_message_id(msg.get("Message-ID")),
            }
        flags_present = b"FLAGS" in data or "FLAGS" in data
        flags = None
        if flags_present:
            raw_flags = data.get(b"FLAGS") if b"FLAGS" in data else data.get("FLAGS")
            flags = [_clean_str(f).strip() for f in (raw_flags or [])]
        if include_raw:
            return summary, flags, data
        return summary, flags

    def _verify_message(self, client, identity, folder, readonly,
                        extra_items=None, include_raw=False):
        """Select folder, check UIDVALIDITY + Message-ID. No mutation."""
        validity = self._select(client, folder, readonly=readonly)
        if not _same_uidvalidity(validity, identity["uidvalidity"]):
            raise IdentityMismatchError("UIDVALIDITY mismatch")
        fetched = self._fetch_one(
            client, identity["uid"],
            extra_items=extra_items, include_raw=include_raw,
        )
        if fetched is None:
            raise MessageNotFoundError("message not found in mailbox")
        if include_raw:
            summary, flags, raw_data = fetched
        else:
            summary, flags = fetched
        if _normalize_message_id(summary.get("message_id")) != identity["message_id"]:
            raise IdentityMismatchError("Message-ID mismatch")
        if include_raw:
            return summary, flags, raw_data
        return summary, flags

    @staticmethod
    def _flag_enabled(flags, imap_flag):
        return any(_clean_str(f).strip().lower() == imap_flag.lower()
                   for f in (flags or []))

    # -- list --------------------------------------------------------------

    def list(self, folder, limit=20, before_uid=None):
        """Return one page of messages, newest (highest UID) first.

        Each message carries the gateway fields plus ``folder``,
        ``uidvalidity`` and normalized ``message_id`` for mapping back to
        a stored identity. ``limit`` is clamped to 50; ``before_uid``
        pages to UIDs strictly below it.
        """
        wanted = _validate_folder_value(folder)
        limit = _coerce_int(limit, "limit")
        if limit < 1:
            raise InvalidIdentityError("limit must be positive")
        limit = min(limit, _MAX_LIST_LIMIT)
        if before_uid is not None:
            before_uid = _coerce_int(before_uid, "before_uid")
            if before_uid < 1:
                raise InvalidIdentityError("before_uid must be positive")

        with self._connect() as client:
            try:
                entries, from_cache = self._folder_entries_with_source(client)
                try:
                    entry = self._resolve_folder(entries, wanted)
                except FolderNotFoundError:
                    if not from_cache:
                        raise
                    entries = self._folder_entries(client, force_refresh=True)
                    entry = self._resolve_folder(entries, wanted)
                folder_name = entry["name"]
                validity, uidnext, exists = self._select_metadata(
                    client, folder_name, readonly=True)
                if before_uid == 1 or exists == 0:
                    return []
                page_uids = self._list_page_uids(client, limit, before_uid, uidnext)

                fetched = {}
                if page_uids:
                    raw = client.fetch(page_uids, _FETCH_ITEMS)
                    if isinstance(raw, dict):
                        fetched = raw

                # Re-check the epoch after fetching, as the ingest scan does.
                validity_after = self._select(client, folder_name, readonly=True)
                if not _same_uidvalidity(validity, validity_after):
                    raise ProviderError("UIDVALIDITY changed while listing folder")

                messages = []
                for uid in page_uids:
                    data = fetched.get(uid)
                    if data is None:
                        data = fetched.get(str(uid))
                    if not isinstance(data, dict):
                        continue
                    fetched_one = self._fetch_one_from_data(uid, data)
                    summary, flags = fetched_one
                    date = _clean_str(summary.get("date_header")).strip() \
                        or _clean_str(summary.get("date")).strip()
                    messages.append({
                        "folder": folder_name,
                        "uid": uid,
                        "uidvalidity": validity,
                        "message_id": _normalize_message_id(summary.get("message_id")),
                        "subject": _clean_str(summary.get("subject")),
                        "sender": _clean_str(summary.get("from")),
                        "date": date,
                        "flags": flags or [],
                    })
                return messages
            except ProviderError:
                raise
            except Exception as error:
                raise ProviderError(self._sanitize(error)) from error

    def _fetch_one_from_data(self, uid, data):
        parse = getattr(worker, "parse_message_headers", None)
        if callable(parse):
            summary = parse(uid, data)
        else:  # pragma: no cover
            summary = {"uid": uid, "subject": "", "from": "", "message_id": ""}
        flags_present = b"FLAGS" in data or "FLAGS" in data
        flags = None
        if flags_present:
            raw_flags = data.get(b"FLAGS") if b"FLAGS" in data else data.get("FLAGS")
            flags = [_clean_str(f).strip() for f in (raw_flags or [])]
        return summary, flags

    # -- flag --------------------------------------------------------------

    def flag(self, identity, flag, enabled):
        """Set or clear \\Seen/\\Flagged; undo restores the prior state."""
        normalized = self._normalize_identity(identity)
        if not isinstance(flag, str):
            raise InvalidIdentityError("flag must be seen or flagged")
        word = flag.strip().lower()
        if word.startswith("\\"):
            word = word[1:]
        if word not in _FLAG_MAP:
            raise InvalidIdentityError("flag must be seen or flagged")
        if not isinstance(enabled, bool):
            raise InvalidIdentityError("enabled must be a boolean")
        imap_flag = _FLAG_MAP[word]

        with self._connect() as client:
            try:
                entries, from_cache = self._folder_entries_with_source(client)
                try:
                    entry = self._resolve_folder(entries, normalized["folder"])
                except FolderNotFoundError:
                    if not from_cache:
                        raise
                    entries = self._folder_entries(client, force_refresh=True)
                    entry = self._resolve_folder(entries, normalized["folder"])
                folder_name = entry["name"]
                _summary, flags = self._verify_message(
                    client, normalized, folder_name, readonly=False)
                prior = None if flags is None else self._flag_enabled(flags, imap_flag)

                if enabled:
                    result = client.add_flags([normalized["uid"]], [imap_flag])
                else:
                    result = client.remove_flags([normalized["uid"]], [imap_flag])
                self._check_flag_result(result, normalized["uid"], imap_flag, enabled)

                new_identity = dict(normalized, folder=folder_name)
                undo = None if prior is None else {"flag": word, "enabled": prior}
                return {"identity": new_identity, "undo": undo}
            except ProviderError:
                raise
            except Exception as error:
                raise ProviderError(self._sanitize(error)) from error

    def _check_flag_result(self, result, uid, imap_flag, enabled):
        """Confirm via STORE's returned flags when the server reports them."""
        if not isinstance(result, dict):
            return
        returned = result.get(uid)
        if returned is None:
            returned = result.get(str(uid))
        if returned is None or isinstance(returned, (str, bytes)):
            return
        try:
            returned_list = [_clean_str(f).strip() for f in returned]
        except TypeError:
            return
        if not returned_list and not enabled:
            return  # An empty reported set confirms a removal.
        if self._flag_enabled(returned_list, imap_flag) != enabled:
            raise ProviderError("IMAP server did not apply the requested flag")

    # -- move / archive ------------------------------------------------------

    def move(self, identity, folder):
        """Move one message; undo moves it back to the source folder."""
        normalized = self._normalize_identity(identity)
        destination = _validate_folder_value(folder, "destination folder")
        with self._connect() as client:
            try:
                entries, from_cache = self._folder_entries_with_source(client)
                try:
                    source_entry = self._resolve_folder(entries, normalized["folder"])
                    dest_entry = self._resolve_folder(entries, destination)
                except FolderNotFoundError:
                    if not from_cache:
                        raise
                    entries = self._folder_entries(client, force_refresh=True)
                    source_entry = self._resolve_folder(entries, normalized["folder"])
                    dest_entry = self._resolve_folder(entries, destination)
                return self._move_on_client(
                    client, normalized, source_entry, dest_entry, entries)
            except ProviderError:
                raise
            except Exception as error:
                raise ProviderError(self._sanitize(error)) from error

    def archive(self, identity):
        """Archive one message (see module docstring for folder priority)."""
        normalized = self._normalize_identity(identity)
        with self._connect() as client:
            try:
                entries, from_cache = self._folder_entries_with_source(client)
                try:
                    source_entry = self._resolve_folder(entries, normalized["folder"])
                    if self._archive_folder is not None:
                        dest_entry = self._resolve_folder(entries, self._archive_folder)
                    elif self._is_gmail(entries):
                        dest_entry = self._find_all_mail(entries)
                        if dest_entry is None and from_cache:
                            entries = self._folder_entries(client, force_refresh=True)
                            from_cache = False
                            source_entry = self._resolve_folder(entries, normalized["folder"])
                            dest_entry = self._find_all_mail(entries)
                        if dest_entry is None:
                            raise ArchiveNotConfiguredError(
                                "Gmail All Mail folder not found for account")
                    else:
                        raise ArchiveNotConfiguredError(
                            "archive_folder is not configured for account")
                except FolderNotFoundError:
                    if not from_cache:
                        raise
                    entries = self._folder_entries(client, force_refresh=True)
                    source_entry = self._resolve_folder(entries, normalized["folder"])
                    if self._archive_folder is not None:
                        dest_entry = self._resolve_folder(entries, self._archive_folder)
                    elif self._is_gmail(entries):
                        dest_entry = self._find_all_mail(entries)
                        if dest_entry is None:
                            raise ArchiveNotConfiguredError(
                                "Gmail All Mail folder not found for account")
                    else:
                        raise ArchiveNotConfiguredError(
                            "archive_folder is not configured for account")

                if source_entry["name"] == dest_entry["name"]:
                    if self._is_gmail(entries) and _is_all_mail(source_entry):
                        return self._set_inbox(client, normalized, False)
                    self._verify_message(client, normalized, source_entry["name"], readonly=True)
                    return {"identity": normalized, "undo": None}
                return self._move_on_client(
                    client, normalized, source_entry, dest_entry, entries)
            except ProviderError:
                raise
            except Exception as error:
                raise ProviderError(self._sanitize(error)) from error

    def restore_inbox(self, identity):
        with self._connect() as client:
            return self._set_inbox(client, self._normalize_identity(identity), True)

    def _set_inbox(self, client, identity, enabled):
        self._verify_message(client, identity, identity["folder"], readonly=False)
        uid = identity["uid"]
        def in_inbox():
            labels = client.get_gmail_labels([uid])[uid]
            return any(label.lower() == "\\inbox" for label in labels)
        if in_inbox() == enabled:
            return {"identity": identity, "undo": None}
        change = client.add_gmail_labels if enabled else client.remove_gmail_labels
        change([uid], ["\\Inbox"])
        if in_inbox() != enabled:
            raise ProviderError("Could not verify Gmail Inbox label")
        return {"identity": identity, "undo": {"restore_inbox": True} if not enabled else None}

    def _is_gmail(self, entries):
        if self._gmail_hint:
            return True
        for entry in entries:
            lowered = entry["name"].strip().lower()
            if lowered.startswith(("[gmail]/", "[google mail]/")):
                return True
        return False

    def _find_all_mail(self, entries):
        for entry in entries:
            lowered = entry["name"].strip().lower()
            if lowered in {"[gmail]/all mail", "[google mail]/all mail"} \
                    and _is_all_mail(entry):
                return entry
        if self._gmail_hint or self._is_gmail(entries):
            for entry in entries:
                if _is_all_mail(entry):
                    return entry
        return None

    def _move_on_client(self, client, identity, source_entry, dest_entry, entries):
        source = source_entry["name"]
        dest = dest_entry["name"]
        if source == dest:
            raise InvalidIdentityError("destination folder is the source folder")
        self._validate_destination(dest_entry, entries)

        # Verify source against the identity, then capture an optional
        # destination UIDNEXT watermark without running SEARCH so a post-move
        # UID can be mapped even when the server omits COPYUID.
        self._verify_message(client, identity, source, readonly=True)
        dest_watermark = self._destination_watermark(client, dest)
        # Re-verify in the writable source selection immediately before moving.
        self._verify_message(client, identity, source, readonly=False)

        copyuid = None
        if self._has_move_capability(client):
            try:
                raw_result = client.move([identity["uid"]], dest)
                copyuid = self._parse_copyuid(raw_result)
            except Exception as error:
                if not self._is_capability_error(error):
                    raise
                copyuid = None
            else:
                dest_uid, dest_validity = self._locate_moved_message(
                    client, identity, dest, dest_watermark, copyuid)
                return self._move_result(identity, source, dest, dest_uid, dest_validity)

        # COPY fallback (single message only): copy, verify the destination
        # copy by Message-ID, and only then remove the source copy.
        if not client.has_capability("UIDPLUS"):
            raise ProviderError("MOVE or UIDPLUS is required for targeted expunge")
        raw_copy = client.copy([identity["uid"]], dest)
        copyuid = self._parse_copyuid(raw_copy) or copyuid
        dest_uid, dest_validity = self._locate_moved_message(
            client, identity, dest, dest_watermark, copyuid)
        self._verify_message(client, identity, source, readonly=False)
        self._expunge_source_copy(client, identity["uid"])
        return self._move_result(identity, source, dest, dest_uid, dest_validity)

    @staticmethod
    def _move_result(identity, source, dest, dest_uid, dest_validity):
        return {
            "identity": {
                "account": identity["account"],
                "folder": dest,
                "uid": int(dest_uid),
                "uidvalidity": _canonical_uidvalidity(dest_validity),
                "message_id": identity["message_id"],
            },
            "undo": {"folder": source},
        }

    def _destination_watermark(self, client, folder):
        folder_status = getattr(client, "folder_status", None)
        if callable(folder_status):
            try:
                status = folder_status(folder, ["UIDNEXT", "UIDVALIDITY"])
                if hasattr(status, "get"):
                    validity = self._selected_optional_uidvalidity(status)
                    uidnext = self._selected_optional_int(
                        status, "UIDNEXT", minimum=1)
                    if validity is not None and uidnext is not None:
                        return validity, uidnext
            except Exception:
                pass
        validity, uidnext, _exists = self._select_metadata(
            client, folder, readonly=True)
        return validity, uidnext

    def _locate_moved_message(self, client, identity, dest, dest_watermark, copyuid):
        validity = self._select(client, dest, readonly=True)
        seen = set()

        if copyuid is not None:
            if not _same_uidvalidity(_canonical_uidvalidity(copyuid[0]), validity):
                raise MoveMappingError(
                    "destination UIDVALIDITY does not match COPYUID response")
            copy_dest_uid = copyuid[1]
            if copy_dest_uid > 0:
                seen.add(copy_dest_uid)
                fetched = self._fetch_one(client, copy_dest_uid)
                if fetched is not None:
                    summary, _flags = fetched
                    if _normalize_message_id(summary.get("message_id")) == identity["message_id"]:
                        return copy_dest_uid, validity

        dest_before_validity, dest_before_uidnext = dest_watermark or (None, None)
        if (
            dest_before_uidnext is not None
            and dest_before_validity is not None
            and _same_uidvalidity(dest_before_validity, validity)
        ):
            range_uids = sorted(
                uid for uid in self._parse_uids(
                    client.search(["UID", f"{dest_before_uidnext}:*"]))
                if uid >= dest_before_uidnext
            )
            matches = []
            for candidate in range_uids:
                if candidate in seen:
                    continue
                seen.add(candidate)
                fetched = self._fetch_one(client, candidate)
                if fetched is None:
                    continue
                summary, _flags = fetched
                if _normalize_message_id(summary.get("message_id")) == identity["message_id"]:
                    matches.append(candidate)
            if len(matches) == 1:
                return matches[0], validity
            if len(matches) > 1:
                raise MoveMappingError(
                    "could not map moved message to exactly one destination UID "
                    f"in folder {dest}")

        # Fallback when COPYUID and bounded UIDNEXT range did not yield a
        # unique match: HEADER-search the destination and verify by Message-ID.
        header_matches = []
        for candidate in self._search_by_message_id(client, identity):
            if candidate in seen:
                continue
            seen.add(candidate)
            fetched = self._fetch_one(client, candidate)
            if fetched is None:
                continue
            summary, _flags = fetched
            if _normalize_message_id(summary.get("message_id")) == identity["message_id"]:
                header_matches.append(candidate)
        if len(header_matches) == 1:
            return header_matches[0], validity
        raise MoveMappingError(
            "could not map moved message to exactly one destination UID "
            f"in folder {dest}")

    def _search_by_message_id(self, client, identity):
        found = set()
        for value in (identity["message_id"], f"<{identity['message_id']}>"):
            try:
                found.update(self._search_uids(
                    client, ["HEADER", "Message-ID", value]))
            except Exception:
                continue
        return sorted(found)

    @staticmethod
    def _has_move_capability(client):
        fn = getattr(client, "has_capability", None)
        if not callable(fn):
            return True
        try:
            result = fn("MOVE")
        except Exception:
            return True
        return result if isinstance(result, bool) else True

    @staticmethod
    def _is_capability_error(error):
        if type(error).__name__ == "CapabilityError":
            return True
        text = str(error).lower()
        return "move" in text and ("capab" in text or "does not support" in text)

    @staticmethod
    def _parse_copyuid(value):
        texts = []

        def collect(item, depth=0):
            if depth > 3 or item is None:
                return
            if isinstance(item, bytes):
                texts.append(item.decode("utf-8", "ignore"))
            elif isinstance(item, str):
                texts.append(item)
            elif isinstance(item, dict):
                for sub in item.values():
                    collect(sub, depth + 1)
            elif isinstance(item, (list, tuple, set)):
                for sub in item:
                    collect(sub, depth + 1)

        collect(value)
        for text in texts:
            match = _COPYUID_RE.search(text)
            if not match:
                continue
            try:
                dest_first = int(match.group(3).split(":", 1)[0])
            except ValueError:
                continue
            return match.group(1), dest_first
        return None

    @staticmethod
    def _expunge_source_copy(client, uid):
        client.delete_messages([uid])
        client.uid_expunge([uid])


_REAL_PROVIDER_CONNECT = Provider._connect

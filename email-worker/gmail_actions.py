#!/usr/bin/env python3
"""Gmail REST provider for mailbox actions.

This module is the Gmail counterpart of ``imap_actions.Provider`` (list /
flag / move / archive) and ``mail_drafts.Drafts`` (draft / preview / send).
``mail_actions.py`` constructs it as ``Gmail(settings)`` where ``settings``
is the merged account dict (accounts.json entry overlaid with the policy
config for the account). Gmail accounts carry separate OAuth config::

    {
        "name": "acct",                  # identity account name
        "user": "you@gmail.com",         # must match the Gmail profile
        "provider": "gmail",
        "client_id": "...",
        "client_secret": "...",
        "refresh_token": "...",
    }

The same keys are also accepted nested under ``gmail`` / ``google`` /
``oauth`` sub-dicts. Secrets are never logged and never included in error
messages.

Identity rules (mirroring the IMAP provider's structural validation):
identities are ``{account, folder, uid, uidvalidity, message_id}`` with a
normalized (bracket-free) RFC Message-ID. Gmail REST has no IMAP
folder/UID/UIDVALIDITY, so an identity is only accepted when it comes from
canonical All Mail ingestion (folder is an All Mail name such as
``[Gmail]/All Mail``); the message is then located uniquely by exact RFC
Message-ID and acted on by label. ``uid``/``uidvalidity`` are validated
structurally but otherwise ignored for REST location. Trash/Spam are never
read (beyond exclusion) and never written: there is no trash, spam or
delete operation for messages anywhere in this module.

Drafts are built as a single ``text/plain`` MIME message with exactly one
``To`` recipient (no Cc/Bcc, no attachments, no caller-supplied MIME).
``version`` is the SHA-256 of the exact raw MIME bytes stored in Gmail.
``send`` re-fetches the draft, verifies the version against that immutable
snapshot, and sends the snapshot raw bytes (never the mutable draft id).
The Gmail draft remains for manual cleanup.

No HTTP server, journaling or idempotency lives here: ``mail_actions.py``
owns those. Method results mirror the IMAP providers:

* ``list(folder, limit=20, before_uid=None)`` ->
  ``{"messages": [...], "next_before_uid": <page token str|None>}`` where
  each message is ``{folder, uid: 1, uidvalidity: "1", message_id,
  subject, sender, date, flags}`` (``uid``/``uidvalidity`` are synthetic;
  the backend resolves the memory by RFC Message-ID).
* ``flag`` / ``move`` / ``archive`` ->
  ``{"identity": <unchanged identity>, "undo": <dict|None>}``.
* ``undo(identity, undo)`` -> ``{"identity": ..., "undo": None}``.
* ``draft(...)`` -> ``{"draft_id": str, "version": str}``;
  ``preview(draft_id)`` -> ``{to, subject, body, version, draft_id}``;
  ``send(draft_id, version)`` -> ``{draft_id, version, status: "sent"}``.
"""
import base64
import concurrent.futures
import email
import email.policy
import email.utils
import hashlib
import hmac
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.header import decode_header
from email.headerregistry import Address
from email.message import EmailMessage

import requests

__all__ = [
    "Gmail",
    "GmailError",
    "GmailValidationError",
    "GmailConfigError",
    "GmailIdentityMismatchError",
    "GmailConflictError",
    "GmailNotFoundError",
    "GmailUpstreamError",
    "GmailSubmissionNotStarted",
    "normalize_message_id",
    "normalize_message_ids",
    "is_canonical_all_mail_folder",
    "TOKEN_URL",
    "API_BASE",
]

TOKEN_URL = "https://oauth2.googleapis.com/token"
API_BASE = "https://gmail.googleapis.com/gmail/v1"
DEFAULT_TIMEOUT_SECONDS = 30.0

_MAX_LIST_LIMIT = 50
_LIST_FETCH_WORKERS = 10
_TOKEN_EXPIRY_MARGIN_SECONDS = 60
_MESSAGE_ID_ANGLE_RE = re.compile(r"<([^<>\s]+)>")
_BARE_ADDRESS_RE = re.compile(r"[^\s@<>,;]+@[^\s@<>,;]+")
_LABEL_ID_RE = re.compile(r"Label_[A-Za-z0-9_-]+")
_ALL_MAIL_NAMES = {"all mail", "[gmail]/all mail", "[google mail]/all mail"}
# System label ids that may never be added by a provider operation.
_FORBIDDEN_ADD_LABELS = {"TRASH", "SPAM", "SENT", "DRAFT"}
_FORBIDDEN_ANY_LABELS = {"TRASH", "SPAM"}
_QUARANTINE_FOLDER_WORDS = {
    "trash", "spam", "junk", "deleted", "deleted items", "deleted messages",
    "bulk mail", "junk e-mail",
}
_SYSTEM_FOLDER_LABELS = {
    "inbox": "INBOX",
    "sent": "SENT",
    "sent mail": "SENT",
    "[gmail]/sent mail": "SENT",
    "[google mail]/sent mail": "SENT",
    "draft": "DRAFT",
    "drafts": "DRAFT",
    "[gmail]/drafts": "DRAFT",
    "[google mail]/drafts": "DRAFT",
    "starred": "STARRED",
    "[gmail]/starred": "STARRED",
    "[google mail]/starred": "STARRED",
    "important": "IMPORTANT",
    "unread": "UNREAD",
}
_ALL_MAIL = None  # sentinel label id meaning "All Mail" (no label filter)


class GmailError(Exception):
    """Base class for all Gmail provider failures.

    Messages are deliberately generic: they never contain tokens, secrets,
    request bodies or upstream response bodies.
    """

    status = 502

    def __init__(self, detail, status=None):
        super().__init__(detail)
        self.detail = detail
        if status is not None:
            self.status = status

    @property
    def status_code(self):
        return self.status


class GmailValidationError(GmailError, ValueError):
    """An argument or identity failed structural validation."""

    status = 422


class GmailConfigError(GmailError, ValueError):
    """The account dict lacks usable Gmail OAuth configuration."""

    status = 502


class GmailIdentityMismatchError(GmailError, ValueError):
    """The identity does not match this account or canonical ingestion."""

    status = 409


class GmailConflictError(GmailError):
    """The live mailbox state conflicts with the requested operation."""

    status = 409


class GmailNotFoundError(GmailError):
    """The requested Gmail message or draft does not exist."""

    status = 404


class GmailUpstreamError(GmailError):
    """Gmail (or the token endpoint) returned an unusable response."""

    status = 502


class GmailSubmissionNotStarted(GmailUpstreamError):
    """Gmail failed before message submission was attempted."""


# -- small standalone helpers (no ingest_emails import: keep this module
#    loadable with only the standard library plus an injected session) -----


def _clean_str(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return str(value).replace("\x00", "")


def _decode_header_value(value):
    if value is None:
        return ""
    decoded = []
    for fragment, encoding in decode_header(str(value)):
        if isinstance(fragment, bytes):
            decoded.append(fragment.decode(encoding or "utf-8", errors="replace"))
        else:
            decoded.append(str(fragment))
    return "".join(decoded)


def _collapse(value):
    return re.sub(r"[\r\n]+", " ", _clean_str(value)).strip()


def normalize_message_id(value):
    """Return a single Message-ID without angle brackets/comments, or ''."""
    text = _clean_str(value).strip()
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


def normalize_message_ids(value):
    """Return de-duplicated Message-IDs from a References-style value."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        ids = []
        for item in value:
            ids.extend(normalize_message_ids(item))
    else:
        text = _clean_str(value).strip()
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
        mid = _clean_str(mid).strip()
        if mid and mid not in seen:
            seen.add(mid)
            result.append(mid)
    return result


def is_canonical_all_mail_folder(folder):
    """True when *folder* names the canonical All Mail view."""
    if not isinstance(folder, str):
        return False
    return " ".join(folder.strip().lower().split()) in _ALL_MAIL_NAMES


def _validate_folder_value(value, field="folder"):
    if not isinstance(value, str):
        raise GmailValidationError(f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise GmailValidationError(f"{field} must not be empty")
    return cleaned


def _coerce_int(value, field):
    """Accept ints, integral floats and digit strings (mirrors IMAP helper)."""
    if isinstance(value, bool):
        raise GmailValidationError(f"{field} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise GmailValidationError(f"{field} must be an integer")


def _is_quarantine_folder(folder):
    text = " ".join(str(folder).strip().lower().split())
    leaf = text.rsplit("/", 1)[-1].strip("[] ")
    return leaf in _QUARANTINE_FOLDER_WORDS or text in _QUARANTINE_FOLDER_WORDS


def _b64url_encode(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text):
    padded = str(text) + "=" * (-len(str(text)) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _sha256_hex(raw):
    return hashlib.sha256(raw).hexdigest()


# -- default urllib transport (used only when requests is unavailable and
#    no session was injected); mirrors the subset of requests.Session ----


class Gmail:
    """Gmail REST provider for one configured account.

    Construction performs no network I/O. The OAuth access token is fetched
    lazily with the refresh token, and the Gmail profile is verified against
    the configured account user before the first API call.
    """

    def __init__(self, account, session=None, transport=None, http_client=None,
                 timeout=DEFAULT_TIMEOUT_SECONDS, access_token=None, **kwargs):
        if not isinstance(account, dict):
            raise GmailConfigError("account must be a dict")
        self._account = dict(account)
        self._timeout = float(timeout) if timeout else DEFAULT_TIMEOUT_SECONDS
        self._token_url = str(
            kwargs.pop("token_url", None) or account.get("token_url") or TOKEN_URL)
        self._api_base = str(
            kwargs.pop("api_base", None) or kwargs.pop("base_url", None)
            or account.get("api_base") or account.get("gmail_api_base")
            or API_BASE).rstrip("/")

        config_dicts = [self._account]
        for key in ("gmail", "google", "oauth", "provider_config", "config"):
            sub = self._account.get(key)
            if isinstance(sub, dict):
                config_dicts.append(sub)

        def pick(*names):
            for source in config_dicts:
                for name in names:
                    value = source.get(name)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
            return ""

        self._name = pick("name", "account", "account_name")
        self._user = pick("user", "email", "email_address", "gmail_user", "username")
        self._client_id = pick("client_id", "google_client_id", "oauth_client_id")
        self._client_secret = pick(
            "client_secret", "google_client_secret", "oauth_client_secret")
        self._refresh_token = pick(
            "refresh_token", "google_refresh_token", "oauth_refresh_token")

        self._session = session or transport or http_client \
            or kwargs.pop("http", None) or kwargs.pop("client", None)
        self._lock = threading.RLock()
        self._access_token = ""
        self._token_expires_at = 0.0
        self._profile_verified = False
        self._label_ids_by_name = None

        injected = access_token or pick("access_token")
        if injected:
            self._access_token = injected
            self._token_expires_at = float("inf")

    def __repr__(self):
        return f"Gmail(account={self._name or self._user!r})"

    @property
    def name(self):
        return self._name

    @property
    def account_name(self):
        return self._name

    @property
    def user(self):
        return self._user

    @property
    def session(self):
        return self._get_session()

    @session.setter
    def session(self, value):
        with self._lock:
            self._session = value

    def _account_names(self):
        return {value for value in (self._name, self._user) if value}

    # -- transport -----------------------------------------------------------

    def _get_session(self):
        with self._lock:
            if self._session is None:
                session = requests.Session()
                adapters = getattr(requests, "adapters", None)
                adapter_cls = getattr(adapters, "HTTPAdapter", None) if adapters is not None else None
                mount = getattr(session, "mount", None)
                if adapter_cls is not None and callable(mount):
                    adapter = adapter_cls(
                        pool_connections=_LIST_FETCH_WORKERS,
                        pool_maxsize=_LIST_FETCH_WORKERS,
                    )
                    mount("https://", adapter)
                    mount("http://", adapter)
                self._session = session
            return self._session

    def _transport_call(self, method, url, headers=None, params=None,
                        json_body=None, data=None):
        # In particular, never retry a send on an ambiguous transport failure.
        try:
            fn = getattr(self._get_session(), method.lower())
            response = fn(url, headers=headers or {}, params=params, json=json_body, data=data,
                          timeout=self._timeout, allow_redirects=False)
            status = response.status_code
            if 300 <= status < 400:
                raise GmailUpstreamError("Unexpected redirect")
            payload = response.json()
            if not isinstance(payload, dict):
                raise GmailUpstreamError("Unexpected Gmail response")
            return status, payload
        except Exception as error:
            raise GmailUpstreamError("Gmail request failed") from error

    def _api_request(self, method, path, params=None, json_body=None):
        self._ensure_ready()
        url = path if path.startswith(("http://", "https://")) \
            else f"{self._api_base}{path}"
        status, payload = self._transport_call(
            method, url, headers=self._auth_headers(), params=params,
            json_body=json_body)
        if status == 404:
            raise GmailNotFoundError("Gmail resource not found")
        if status >= 400:
            raise GmailUpstreamError(f"Gmail API request failed ({status})")
        return payload

    # -- OAuth + profile -----------------------------------------------------

    def _auth_headers(self):
        with self._lock:
            token = self._access_token
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }

    def _ensure_ready(self):
        with self._lock:
            self._ensure_token()
            if not self._profile_verified:
                self._verify_profile()

    def _ensure_token(self):
        if self._access_token and time.monotonic() < self._token_expires_at:
            return
        if not (self._client_id and self._client_secret and self._refresh_token):
            raise GmailConfigError(
                "Gmail account configuration is missing OAuth credentials")
        status, payload = self._transport_call(
            "POST", self._token_url,
            headers={"Accept": "application/json"},
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": self._refresh_token,
                "grant_type": "refresh_token",
            })
        if status >= 400:
            raise GmailUpstreamError(
                f"Gmail authentication failed ({status})")
        token = payload.get("access_token")
        if not isinstance(token, str) or not token.strip():
            raise GmailUpstreamError("Gmail authentication failed")
        try:
            expires_in = int(payload.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600
        self._access_token = token.strip()
        margin = _TOKEN_EXPIRY_MARGIN_SECONDS if expires_in > _TOKEN_EXPIRY_MARGIN_SECONDS else 0
        self._token_expires_at = time.monotonic() + max(0, expires_in - margin)

    def _verify_profile(self):
        status, payload = self._transport_call(
            "GET", f"{self._api_base}/users/me/profile",
            headers=self._auth_headers())
        if status == 404:
            raise GmailNotFoundError("Gmail profile not found")
        if status >= 400:
            raise GmailUpstreamError(f"Gmail API request failed ({status})")
        email_address = payload.get("emailAddress") or payload.get("email")
        if not isinstance(email_address, str) or not email_address.strip():
            raise GmailUpstreamError("Gmail profile did not return an email address")
        email_address = email_address.strip()
        if self._user and email_address.lower() != self._user.lower():
            raise GmailIdentityMismatchError(
                "Gmail profile does not match the configured account user")
        if not self._user:
            self._user = email_address
        self._profile_verified = True

    # -- identity handling ---------------------------------------------------

    def _validate_identity(self, identity):
        """Structural validation mirroring imap_actions.Provider.

        On top of the IMAP checks, Gmail requires canonical All Mail
        ingestion: REST location is by exact RFC Message-ID, so only
        identities stored from the All Mail view are actionable here.
        """
        if not isinstance(identity, dict):
            raise GmailValidationError("identity must be a dict")
        account = _clean_str(identity.get("account")).strip()
        if not account:
            raise GmailValidationError("identity account is required")
        known = self._account_names()
        if known and account not in known:
            raise GmailIdentityMismatchError(
                "identity account does not match this provider")
        folder = _validate_folder_value(identity.get("folder"), "identity folder")
        if not is_canonical_all_mail_folder(folder):
            raise GmailIdentityMismatchError(
                "Gmail identity must come from canonical All Mail ingestion")
        uid = _coerce_int(identity.get("uid"), "identity uid")
        if uid <= 0:
            raise GmailValidationError("identity uid must be positive")
        uidvalidity = _clean_str(identity.get("uidvalidity")).strip()
        if not uidvalidity:
            raise GmailValidationError("identity uidvalidity is required")
        message_id = normalize_message_id(identity.get("message_id"))
        if not message_id or any(ch.isspace() for ch in message_id) \
                or any(ord(ch) < 32 for ch in message_id):
            raise GmailValidationError("identity message_id is required")
        return {
            "account": account,
            "folder": folder,
            "uid": uid,
            "uidvalidity": uidvalidity,
            "message_id": message_id,
        }

    @staticmethod
    def _passthrough_identity(identity, normalized):
        """Return the identity unchanged (Message-ID normalized only)."""
        result = dict(identity)
        result["message_id"] = normalized["message_id"]
        return result

    # -- Gmail resource helpers ------------------------------------------------

    @staticmethod
    def _headers_of(resource):
        headers = {}
        payload = resource.get("payload") if isinstance(resource, dict) else None
        raw_headers = []
        if isinstance(payload, dict):
            raw_headers = payload.get("headers") or []
        if not raw_headers and isinstance(resource, dict):
            raw_headers = resource.get("headers") or []
        for entry in raw_headers:
            if not isinstance(entry, dict):
                continue
            name = _clean_str(entry.get("name")).strip().lower()
            if name and name not in headers:
                headers[name] = _clean_str(entry.get("value"))
        return headers

    @staticmethod
    def _label_ids_of(resource):
        labels = resource.get("labelIds") if isinstance(resource, dict) else None
        if isinstance(labels, list):
            return [str(label) for label in labels if isinstance(label, str)]
        return []

    def _get_message(self, gmail_id, fmt="metadata", reply_headers=None):
        params = {"format": fmt}
        if fmt == "metadata":
            params["metadataHeaders"] = list(reply_headers) if reply_headers else [
                "Message-ID", "Subject", "From", "Date",
                "References", "In-Reply-To",
            ]
        return self._api_request(
            "GET", f"/users/me/messages/{urllib.parse.quote(str(gmail_id), safe='')}",
            params=params)

    def _locate(self, normalized, *, reply_headers=None):
        """Find the unique Gmail message for an identity by exact RFC id."""
        message_id = normalized["message_id"]
        payload = self._api_request(
            "GET", "/users/me/messages",
            params={
                "q": f"rfc822msgid:{message_id}",
                "maxResults": 100,
                "includeSpamTrash": False,
            })
        if reply_headers and payload.get("nextPageToken"):
            raise GmailConflictError("Incomplete identity lookup")
        candidates = []
        for entry in payload.get("messages") or []:
            if isinstance(entry, dict) and entry.get("id"):
                gid = str(entry["id"])
                if gid not in candidates:
                    candidates.append(gid)
        if not candidates:
            raise GmailNotFoundError("message not found in mailbox")

        exact = []
        for gid in candidates:
            # Prefer an inline full resource; otherwise fetch metadata.
            stub = next(
                (e for e in payload.get("messages") or []
                 if isinstance(e, dict) and str(e.get("id")) == gid), {})
            try:
                if reply_headers:
                    resource = self._get_message(gid, reply_headers=reply_headers)
                elif isinstance(stub, dict) and ("payload" in stub or "labelIds" in stub):
                    resource = stub
                else:
                    resource = self._get_message(gid, fmt="metadata")
            except GmailNotFoundError:
                if len(candidates) == 1:
                    raise
                continue
            labels = self._label_ids_of(resource)
            if _FORBIDDEN_ANY_LABELS & set(labels):
                continue  # Not in canonical All Mail scope.
            header_mid = normalize_message_id(
                self._headers_of(resource).get("message-id"))
            if header_mid and header_mid != message_id:
                continue
            exact.append({
                "gmail_id": gid,
                "thread_id": str(resource.get("threadId"))
                if resource.get("threadId") else None,
                "label_ids": labels,
                "headers": self._headers_of(resource),
                "resource": resource,
            })
        if not exact:
            raise GmailIdentityMismatchError("Message-ID mismatch")
        if len(exact) > 1:
            raise GmailConflictError(
                "multiple messages match the identity Message-ID")
        return exact[0]

    def _modify_labels(self, gmail_id, add, remove):
        add = [str(label) for label in add]
        remove = [str(label) for label in remove]
        for label in add:
            if label in _FORBIDDEN_ADD_LABELS:
                raise GmailValidationError("label cannot be added by mail actions")
        for label in remove:
            if label in _FORBIDDEN_ANY_LABELS:
                raise GmailValidationError("label cannot be removed by mail actions")
        body = {}
        if add:
            body["addLabelIds"] = add
        if remove:
            body["removeLabelIds"] = remove
        if not body:
            return {}
        return self._api_request(
            "POST",
            f"/users/me/messages/{urllib.parse.quote(str(gmail_id), safe='')}/modify",
            json_body=body)

    # -- folder / label resolution ---------------------------------------------

    def _list_labels(self, refresh=False):
        if not refresh:
            with self._lock:
                cached = self._label_ids_by_name
            if cached is not None:
                return cached
        payload = self._api_request("GET", "/users/me/labels")
        mapping = {}
        for entry in payload.get("labels") or []:
            if not isinstance(entry, dict):
                continue
            label_id = entry.get("id")
            name = entry.get("name")
            if isinstance(label_id, str) and label_id and isinstance(name, str):
                mapping[name.strip().lower()] = label_id
                mapping.setdefault(label_id.lower(), label_id)
        with self._lock:
            self._label_ids_by_name = mapping
            return self._label_ids_by_name

    def _resolve_user_label(self, folder):
        wanted = folder.strip().lower()
        bare = wanted
        for prefix in ("[gmail]/", "[google mail]/"):
            if bare.startswith(prefix):
                bare = bare[len(prefix):]
                break
        with self._lock:
            had_cache = self._label_ids_by_name is not None
        for attempt in range(2):
            try:
                mapping = self._list_labels(refresh=attempt > 0)
            except GmailError:
                # Best effort for minimally-implemented transports: fall back to
                # the folder name as the label id; a real Gmail then rejects it
                # at modify/list time with an upstream error.
                return folder.strip()
            for key in (wanted, bare):
                if key in mapping:
                    label_id = mapping[key]
                    if label_id in _FORBIDDEN_ANY_LABELS:
                        raise GmailValidationError(
                            "destination folder is not a normal folder")
                    return label_id
            if not had_cache:
                break
        raise GmailValidationError(f"folder not found: {folder.strip()}")

    def _resolve_folder_label(self, folder):
        """Map a folder name to a Gmail label id, or None for All Mail."""
        text = _validate_folder_value(folder, "folder")
        if is_canonical_all_mail_folder(text):
            return _ALL_MAIL
        if _is_quarantine_folder(text):
            raise GmailValidationError("folder is not available for mail actions")
        system = _SYSTEM_FOLDER_LABELS.get(" ".join(text.lower().split()))
        if system is not None:
            return system
        if _LABEL_ID_RE.fullmatch(text):
            return text
        if text.upper() in _FORBIDDEN_ANY_LABELS:
            raise GmailValidationError("folder is not available for mail actions")
        return self._resolve_user_label(text)

    def _resolve_destination_label(self, folder):
        """Like _resolve_folder_label, restricted to normal destinations."""
        label_id = self._resolve_folder_label(folder)
        if label_id in _FORBIDDEN_ADD_LABELS:
            raise GmailValidationError(
                "destination folder is not a normal folder")
        return label_id

    # -- list --------------------------------------------------------------------

    def list(self, folder="INBOX", limit=20, before_uid=None):
        """Return one page mirroring imap_actions.Provider.list.

        ``before_uid`` is Gmail's opaque page token (the gateway cursor is
        an int for IMAP, a string here). Messages carry synthetic
        ``uid: 1`` / ``uidvalidity: "1"`` plus the normalized RFC
        ``message_id`` so the backend can resolve the stored memory.
        """
        wanted = _validate_folder_value(folder)
        if limit is None:
            limit = 20
        limit = _coerce_int(limit, "limit")
        if limit < 1:
            raise GmailValidationError("limit must be positive")
        limit = min(limit, _MAX_LIST_LIMIT)
        if before_uid is not None:
            if isinstance(before_uid, bool):
                raise GmailValidationError("before_uid must be a page token")
            before_uid = str(before_uid).strip() or None
            if before_uid is not None and len(before_uid) > 2048:
                raise GmailValidationError("before_uid must be a page token")

        label_id = self._resolve_folder_label(wanted)
        params = {"maxResults": limit, "includeSpamTrash": False}
        if label_id is not None:
            params["labelIds"] = [label_id]
        if before_uid is not None:
            params["pageToken"] = before_uid
        payload = self._api_request("GET", "/users/me/messages", params=params)
        next_token = payload.get("nextPageToken")
        next_token = str(next_token) if next_token else None

        entries = [
            entry for entry in (payload.get("messages") or [])
            if isinstance(entry, dict) and entry.get("id")
        ]
        resources = [None] * len(entries)
        stubs = []
        for idx, entry in enumerate(entries):
            if "payload" in entry or "labelIds" in entry:
                resources[idx] = entry
            else:
                stubs.append((idx, str(entry["id"])))

        if len(stubs) == 1:
            idx, gid = stubs[0]
            try:
                resources[idx] = self._get_message(gid, fmt="metadata")
            except GmailNotFoundError:
                pass
        elif len(stubs) > 1:
            workers = min(len(stubs), _LIST_FETCH_WORKERS)
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    (idx, pool.submit(self._get_message, gid, fmt="metadata"))
                    for idx, gid in stubs
                ]
                first_error = None
                for idx, future in futures:
                    try:
                        resources[idx] = future.result()
                    except GmailNotFoundError:
                        continue
                    except Exception as exc:
                        if first_error is None:
                            first_error = exc
                if first_error is not None:
                    raise first_error

        messages = []
        for resource in resources:
            if resource is None:
                continue
            headers = self._headers_of(resource)
            date = _collapse(_decode_header_value(headers.get("date")))
            if not date:
                date = self._internal_date(resource)
            flags = []
            labels = resource.get("labelIds") if isinstance(resource, dict) else None
            if isinstance(labels, list):
                if "UNREAD" not in labels:
                    flags.append("\\Seen")
                if "STARRED" in labels:
                    flags.append("\\Flagged")
            messages.append({
                "folder": wanted,
                "uid": 1,
                "uidvalidity": "1",
                "message_id": normalize_message_id(headers.get("message-id")),
                "subject": _collapse(_decode_header_value(headers.get("subject"))),
                "sender": _collapse(_decode_header_value(headers.get("from"))),
                "date": date,
                "flags": flags,
            })
        return {"messages": messages, "next_before_uid": next_token}

    @staticmethod
    def _internal_date(resource):
        raw = resource.get("internalDate") if isinstance(resource, dict) else None
        try:
            millis = int(raw)
        except (TypeError, ValueError):
            return ""
        try:
            return datetime.fromtimestamp(
                millis / 1000, tz=timezone.utc).isoformat()
        except (OSError, OverflowError, ValueError):
            return ""

    # -- flag / move / archive / undo -------------------------------------------

    @staticmethod
    def _undo_dict(action, add, remove, **extra):
        undo = {
            "kind": "label_modify",
            "action": action,
            "add_label_ids": list(add),
            "remove_label_ids": list(remove),
        }
        undo.update(extra)
        return undo

    def _apply_label_change(self, identity, normalized, located, add, remove,
                            undo):
        if add or remove:
            self._modify_labels(located["gmail_id"], add, remove)
        else:
            undo = None
        return {"identity": self._passthrough_identity(identity, normalized),
                "undo": undo}

    def flag(self, identity, flag, enabled):
        """Set/clear seen (UNREAD inverse) or flagged (STARRED); undo restores."""
        normalized = self._validate_identity(identity)
        if not isinstance(flag, str):
            raise GmailValidationError("flag must be seen or flagged")
        word = flag.strip().lower()
        if word.startswith("\\"):
            word = word[1:]
        if word not in ("seen", "flagged"):
            raise GmailValidationError("flag must be seen or flagged")
        if not isinstance(enabled, bool):
            raise GmailValidationError("enabled must be a boolean")

        located = self._locate(normalized)
        labels = set(located["label_ids"])
        label = "UNREAD" if word == "seen" else "STARRED"
        present = label in labels
        desired = (not enabled) if word == "seen" else enabled
        if word == "seen":
            prior_enabled = not present
        else:
            prior_enabled = present
        if present == desired:
            add, remove = [], []
        elif desired:
            add, remove = [label], []
        else:
            add, remove = [], [label]
        undo = self._undo_dict("flag", remove, add, flag=word, enabled=prior_enabled)
        return self._apply_label_change(identity, normalized, located,
                                        add, remove, undo)

    def archive(self, identity):
        """Archive by removing INBOX (the message stays in All Mail)."""
        normalized = self._validate_identity(identity)
        located = self._locate(normalized)
        if "INBOX" in located["label_ids"]:
            add, remove = [], ["INBOX"]
            undo = self._undo_dict("archive", ["INBOX"], [], folder=normalized["folder"])
        else:
            add, remove = [], []
            undo = None
        return self._apply_label_change(identity, normalized, located,
                                        add, remove, undo)

    def move(self, identity, folder):
        """Move by labels; undo applies the exact reverse label change."""
        normalized = self._validate_identity(identity)
        destination = _validate_folder_value(folder, "destination folder")
        dest_label = self._resolve_destination_label(destination)
        located = self._locate(normalized)
        labels = set(located["label_ids"])

        add = []
        remove = []
        if dest_label is None:
            # Moving to All Mail is archiving: leave INBOX, keep everything else.
            if "INBOX" in labels:
                remove = ["INBOX"]
        else:
            if dest_label not in labels:
                add = [dest_label]
            candidates = []
            if dest_label != "INBOX" and "INBOX" in labels:
                candidates.append("INBOX")
            remove = [label for label in candidates if label != dest_label]
        undo = self._undo_dict("move", remove, add, folder=normalized["folder"])
        return self._apply_label_change(identity, normalized, located,
                                        add, remove, undo)

    def undo(self, identity, undo):
        """Reverse a previous flag/move/archive label change."""
        normalized = self._validate_identity(identity)
        if not isinstance(undo, dict) or not undo:
            raise GmailValidationError("undo data is required")

        def label_list(*keys):
            for key in keys:
                value = undo.get(key)
                if value is not None:
                    if isinstance(value, str):
                        return [value]
                    if isinstance(value, (list, tuple)) and all(
                            isinstance(item, str) for item in value):
                        return list(value)
                    raise GmailValidationError("undo label data is invalid")
            return None

        add = label_list("add_label_ids", "addLabelIds", "add")
        remove = label_list("remove_label_ids", "removeLabelIds", "remove")
        if add is None and remove is None:
            # IMAP-style reversal kwargs (flag/move) held by other consumers.
            if "flag" in undo:
                return self.flag(identity, undo.get("flag"), undo.get("enabled"))
            if "folder" in undo:
                return self.move(identity, undo.get("folder"))
            raise GmailValidationError("undo data is required")
        add = add or []
        remove = remove or []
        for label in add:
            if label in _FORBIDDEN_ADD_LABELS:
                raise GmailValidationError("undo label data is invalid")
        for label in remove:
            if label in _FORBIDDEN_ANY_LABELS:
                raise GmailValidationError("undo label data is invalid")
        if not add and not remove:
            raise GmailValidationError("undo data is required")

        located = self._locate(normalized)
        self._modify_labels(located["gmail_id"], add, remove)
        return {"identity": self._passthrough_identity(identity, normalized),
                "undo": None}

    # -- draft / preview / send --------------------------------------------------

    @staticmethod
    def _validate_draft_id(draft_id):
        if not isinstance(draft_id, str) or not draft_id.strip() \
                or any(ch in draft_id for ch in ("\r", "\n", "\x00", "/")):
            raise GmailValidationError("draft_id is required")
        return draft_id.strip()

    @staticmethod
    def _validate_to(to):
        # Mirror mail_drafts._validate_single_address: exactly one mailbox
        # (an optional display name is dropped; the addr-spec is used).
        if not isinstance(to, str):
            raise GmailValidationError("to must be exactly one email address")
        text = to.strip()
        if not text or any(ch in text for ch in ("\r", "\n", "\x00")) \
                or "," in text or ";" in text or len(text) > 320:
            raise GmailValidationError("to must be exactly one email address")
        addresses = email.utils.getaddresses([text])
        if len(addresses) != 1:
            raise GmailValidationError("to must be exactly one email address")
        addr = str(addresses[0][1] or "").strip()
        if not addr or any(ch.isspace() or ord(ch) < 32 for ch in addr):
            raise GmailValidationError("to must be exactly one email address")
        try:
            return Address(addr_spec=addr).addr_spec
        except Exception:
            raise GmailValidationError(
                "to must be exactly one email address") from None

    @staticmethod
    def _validate_subject(subject):
        if not isinstance(subject, str):
            raise GmailValidationError("subject must be a string")
        if any(ch in subject for ch in ("\r", "\n", "\x00")):
            raise GmailValidationError("subject must not contain line breaks")
        return subject.strip()

    @staticmethod
    def _validate_body(body):
        if not isinstance(body, str):
            raise GmailValidationError("body must be a string")
        if "\x00" in body:
            raise GmailValidationError("body must not contain NUL characters")
        return body

    def _reply_headers(self, located):
        headers = located["headers"]
        message_id = normalize_message_id(headers.get("message-id"))
        references = normalize_message_ids(headers.get("references"))
        in_reply_to = normalize_message_id(headers.get("in-reply-to"))
        chain = list(references)
        if in_reply_to and in_reply_to != message_id and in_reply_to not in chain:
            chain.append(in_reply_to)
        if message_id and message_id not in chain:
            chain.append(message_id)
        return message_id, chain

    @staticmethod
    def _build_raw(to, subject, body, in_reply_to=None, references=()):
        # Base64 payload so the reviewed body round-trips byte-exactly
        # (no line-ending conversion or added trailing newline).
        msg = EmailMessage(policy=email.policy.SMTP)
        msg["To"] = to
        msg["Subject"] = subject
        if in_reply_to:
            msg["In-Reply-To"] = f"<{in_reply_to}>"
        if references:
            msg["References"] = " ".join(f"<{ref}>" for ref in references)
        msg["MIME-Version"] = "1.0"
        msg["Content-Type"] = 'text/plain; charset="utf-8"'
        msg["Content-Transfer-Encoding"] = "base64"
        encoded = base64.b64encode(body.encode("utf-8")).decode("ascii")
        msg.set_payload(
            "\r\n".join(encoded[i:i + 76] for i in range(0, len(encoded), 76)))
        return msg.as_bytes()

    def _fetch_draft_raw(self, draft_id):
        payload = self._api_request(
            "GET", f"/users/me/drafts/{urllib.parse.quote(draft_id, safe='')}",
            params={"format": "raw"})
        message = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(message, dict):
            message = payload if isinstance(payload, dict) else {}
        raw_b64 = message.get("raw")
        if not isinstance(raw_b64, str) or not raw_b64.strip():
            raise GmailUpstreamError("Gmail draft raw content is unavailable")
        try:
            raw = _b64url_decode(raw_b64.strip())
        except Exception as error:
            raise GmailUpstreamError(
                "Gmail draft raw content is unavailable") from error
        thread_id = message.get("threadId")
        return raw, (str(thread_id) if thread_id else None), message.get("id")

    def _draft_version(self, draft_id):
        """Version of the stored draft snapshot, or None when unavailable."""
        try:
            raw, _thread_id, _mid = self._fetch_draft_raw(draft_id)
        except Exception:
            return None
        return _sha256_hex(raw)

    def draft(self, to, subject, body, reply_identity=None, draft_id=None):
        """Create a draft, or replace an existing one when draft_id is given."""
        to = self._validate_to(to)
        subject = self._validate_subject(subject)
        body = self._validate_body(body)
        existing_id = None
        if draft_id is not None:
            existing_id = self._validate_draft_id(draft_id)

        self._ensure_ready()
        thread_id = None
        in_reply_to = None
        references = ()
        if reply_identity is not None:
            normalized = self._validate_identity(reply_identity)
            located = self._locate(normalized)
            thread_id = located["thread_id"]
            in_reply_to, chain = self._reply_headers(located)
            if not in_reply_to:
                in_reply_to = normalized["message_id"]
                chain = [normalized["message_id"]]
            references = tuple(chain)

        raw = self._build_raw(to, subject, body, in_reply_to, references)
        message = {"raw": _b64url_encode(raw)}
        if thread_id:
            message["threadId"] = thread_id
        if existing_id is None:
            payload = self._api_request(
                "POST", "/users/me/drafts", json_body={"message": message})
            result_id = payload.get("id")
            if not isinstance(result_id, str) or not result_id.strip():
                raise GmailUpstreamError("Gmail draft creation returned no id")
            result_id = result_id.strip()
        else:
            payload = self._api_request(
                "PUT",
                f"/users/me/drafts/{urllib.parse.quote(existing_id, safe='')}",
                json_body={"message": message})
            result_id = payload.get("id") if isinstance(
                payload.get("id"), str) and payload.get("id").strip() else existing_id

        version = self._draft_version(result_id) or _sha256_hex(raw)
        return {"draft_id": result_id, "version": version}

    @staticmethod
    def _parse_reviewed_raw(raw):
        """Parse a stored draft strictly: one To, no Cc/Bcc, plain text only."""
        msg = email.parser.BytesParser(
            policy=email.policy.default).parsebytes(raw)
        if msg.is_multipart():
            raise GmailValidationError(
                "draft must be a single text/plain message without attachments")
        disposition = str(msg.get("Content-Disposition", "") or "")
        if "attachment" in disposition.lower():
            raise GmailValidationError(
                "draft must be a single text/plain message without attachments")
        if msg.get_content_type() != "text/plain":
            raise GmailValidationError(
                "draft must be a single text/plain message without attachments")
        if (msg.get_all("Cc") or msg.get_all("Bcc") or msg.get_all("Reply-To")
                or any(k.lower().startswith("resent-") for k in msg.keys())):
            raise GmailValidationError("draft must have only a To recipient")
        to_headers = msg.get_all("To") or []
        if len(to_headers) != 1:
            raise GmailValidationError("draft must have only a To recipient")
        addresses = [
            addr.strip() for _name, addr in
            email.utils.getaddresses([str(to_headers[0])]) if addr.strip()
        ]
        if len(addresses) != 1 or not _BARE_ADDRESS_RE.fullmatch(addresses[0]):
            raise GmailValidationError("draft must have only a To recipient")
        subject_headers = msg.get_all("Subject") or []
        if len(subject_headers) > 1:
            raise GmailValidationError("draft must have a single Subject")
        subject = str(subject_headers[0]) if subject_headers else ""
        payload_bytes = msg.get_payload(decode=True)
        if payload_bytes is None:
            payload = msg.get_payload()
            payload_bytes = payload.encode("utf-8", "replace") \
                if isinstance(payload, str) else b""
        charset = msg.get_content_charset() or "utf-8"
        try:
            body = payload_bytes.decode(charset)
        except (UnicodeDecodeError, LookupError):
            body = payload_bytes.decode("utf-8", "replace")
        result = {"to": addresses[0], "subject": subject, "body": body}
        if "In-Reply-To" in msg or "References" in msg:
            parents = normalize_message_ids(msg.get_all("In-Reply-To"))
            result["reply_message_id"] = parents[0] if len(parents) == 1 else ""
        return result

    def preview(self, draft_id):
        """Return the reviewed fields and version of a stored draft."""
        draft_id = self._validate_draft_id(draft_id)
        raw, _thread_id, _mid = self._fetch_draft_raw(draft_id)
        parsed = self._parse_reviewed_raw(raw)
        return {
            **parsed,
            "version": _sha256_hex(raw),
            "draft_id": draft_id,
        }

    def send(self, draft_id, version):
        """Send the exact reviewed raw snapshot after a version check.

        The mutable Gmail draft id is never sent directly: the raw bytes
        fetched and verified here are posted to messages/send. The draft remains in Gmail.
        """
        draft_id = self._validate_draft_id(draft_id)
        if not isinstance(version, str) or not version.strip():
            raise GmailValidationError("version is required")
        version = version.strip()

        try:
            raw, thread_id, _mid = self._fetch_draft_raw(draft_id)
        except GmailSubmissionNotStarted:
            raise
        except GmailUpstreamError as exc:
            raise GmailSubmissionNotStarted(exc.detail, status=exc.status) from None
        self._parse_reviewed_raw(raw)
        digest = _sha256_hex(raw)
        if not hmac.compare_digest(digest, version):
            raise GmailConflictError("draft changed since it was reviewed")

        message = {"raw": _b64url_encode(raw)}
        if thread_id:
            message["threadId"] = thread_id
        payload = self._api_request(
            "POST", "/users/me/messages/send", json_body=message)

        # Gmail has no atomic compare-and-delete of the reviewed revision.
        result = {"status": "sent", "draft_id": draft_id, "version": digest,
                  "draft_deleted": False}
        sent_id = payload.get("id") if isinstance(payload, dict) else None
        if isinstance(sent_id, str) and sent_id:
            result["gmail_message_id"] = sent_id
        return result

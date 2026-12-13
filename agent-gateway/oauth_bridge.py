"""Optional OAuth protected-resource bridge for the personal hub.

Verifies Authentik-issued RS256 access tokens and maps the token subject
to an *existing* personal-bridge actor name. This module grants nothing
itself: the caller still resolves the returned name through the existing
policy, so allow lists, categories and mail tokens are unchanged.

API:
    actor(token)   -> actor name (str) or None
    metadata()     -> RFC 9728 protected resource metadata dict or None

Both functions fail closed: when the bridge is disabled, partly
configured, or a token does not verify, they return None and never raise.

Environment (read on every call):
    HUB_OAUTH_ENABLED          "1"/"true"/"yes"/"on" enables the bridge
    HUB_OAUTH_ISSUER           pinned issuer, exact match (required)
    HUB_OAUTH_AUDIENCE         pinned audience, exact match (required)
    HUB_OAUTH_SUBJECT_MAP      JSON object {"<sub>": "<actor>", ...} (required)
    HUB_OAUTH_JWKS_URL         JWKS endpoint; default derived from issuer
    HUB_OAUTH_JWKS_JSON        inline JWKS JSON (public keys); beats the URL
    HUB_OAUTH_RESOURCE         metadata "resource"; default is the audience
    HUB_OAUTH_SCOPES           comma list for metadata "scopes_supported"
    HUB_OAUTH_JWKS_TTL_SECONDS JWKS cache TTL, 0..3600 (default 300)
    HUB_OAUTH_LEEWAY_SECONDS   clock leeway, 0..300 (default 0)

Issuer and JWKS URLs must use https, except http on a loopback host for
local development. Keep the bridge itself private; this module does not
publish anything.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

try:
    import jwt
except ImportError:  # pragma: no cover - handled by failing closed below
    jwt = None  # type: ignore[assignment]

__all__ = ["actor", "metadata"]

logger = logging.getLogger(__name__)

_ACTOR_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TRUE_VALUES = {"1", "true", "yes", "on"}
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_MAX_TOKEN_CHARS = 16384
_MAX_JWKS_BYTES = 256 * 1024
_FETCH_TIMEOUT_SECONDS = 5
_DEFAULT_TTL_SECONDS = 300
_MAX_TTL_SECONDS = 3600
_MAX_LEEWAY_SECONDS = 300

_cache_lock = threading.Lock()
_cache: dict = {"url": None, "expires": 0.0, "keys": None}


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def _url_allowed(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if not parsed.hostname:
        return False
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and parsed.hostname.lower() in _LOOPBACK_HOSTS


def _parse_subject_map(raw: str) -> dict[str, str] | None:
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict) or not parsed:
        return None
    subjects: dict[str, str] = {}
    for subject, actor_name in parsed.items():
        if not isinstance(subject, str) or not subject:
            return None
        if not isinstance(actor_name, str) or not _ACTOR_RE.fullmatch(actor_name):
            return None
        subjects[subject] = actor_name
    return subjects


def _parse_bounded_int(raw: str, default: int, maximum: int) -> int | None:
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value < 0 or value > maximum:
        return None
    return value


def _config() -> dict | None:
    if jwt is None:
        return None
    if _env("HUB_OAUTH_ENABLED").lower() not in _TRUE_VALUES:
        return None
    issuer = _env("HUB_OAUTH_ISSUER")
    audience = _env("HUB_OAUTH_AUDIENCE")
    raw_subjects = _env("HUB_OAUTH_SUBJECT_MAP")
    if not issuer or not audience or not raw_subjects:
        return None
    if not _url_allowed(issuer):
        return None
    subjects = _parse_subject_map(raw_subjects)
    if subjects is None:
        return None
    ttl = _parse_bounded_int(
        _env("HUB_OAUTH_JWKS_TTL_SECONDS"), _DEFAULT_TTL_SECONDS, _MAX_TTL_SECONDS
    )
    leeway = _parse_bounded_int(_env("HUB_OAUTH_LEEWAY_SECONDS"), 0, _MAX_LEEWAY_SECONDS)
    if ttl is None or leeway is None:
        return None
    jwks_json = _env("HUB_OAUTH_JWKS_JSON")
    jwks_url = _env("HUB_OAUTH_JWKS_URL")
    explicit_url = bool(jwks_url)
    if not jwks_url:
        jwks_url = issuer.rstrip("/") + "/.well-known/jwks.json"
    if not jwks_json and not _url_allowed(jwks_url):
        return None
    if explicit_url and not _url_allowed(jwks_url):
        return None
    scopes = [
        part.strip()
        for part in _env("HUB_OAUTH_SCOPES").split(",")
        if part.strip()
    ]
    return {
        "issuer": issuer,
        "audience": audience,
        "subjects": subjects,
        "jwks_json": jwks_json,
        "jwks_url": jwks_url,
        "explicit_jwks_url": explicit_url,
        "resource": _env("HUB_OAUTH_RESOURCE") or audience,
        "scopes": scopes,
        "ttl": ttl,
        "leeway": leeway,
    }


def _validated_keys(document: object) -> list[dict] | None:
    if not isinstance(document, dict):
        return None
    keys = document.get("keys")
    if not isinstance(keys, list) or not keys:
        return None
    if not all(isinstance(key, dict) for key in keys):
        return None
    return keys


def _jwks_keys(config: dict) -> list[dict] | None:
    if config["jwks_json"]:
        try:
            document = json.loads(config["jwks_json"])
        except (ValueError, TypeError):
            return None
        return _validated_keys(document)
    url = config["jwks_url"]
    ttl = config["ttl"]
    now = time.monotonic()
    with _cache_lock:
        if _cache["url"] == url and _cache["keys"] is not None and now < _cache["expires"]:
            return _cache["keys"]
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=_FETCH_TIMEOUT_SECONDS) as response:
            body = response.read(_MAX_JWKS_BYTES + 1)
    except (urllib.error.URLError, OSError, ValueError):
        logger.warning("oauth_bridge: JWKS fetch failed")
        return None
    if len(body) > _MAX_JWKS_BYTES:
        return None
    try:
        document = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    keys = _validated_keys(document)
    if keys is None:
        return None
    with _cache_lock:
        _cache.update(url=url, expires=time.monotonic() + ttl, keys=keys)
    return keys


def _signing_key(keys: list[dict], kid: str):  # noqa: ANN202 - PyJWT key type
    matches = [
        key
        for key in keys
        if key.get("kid") == kid
        and key.get("kty") == "RSA"
        and key.get("use") in (None, "sig")
        and key.get("alg") in (None, "RS256")
    ]
    if len(matches) != 1:
        return None
    try:
        return jwt.PyJWK.from_dict(matches[0]).key
    except Exception:
        return None


def actor(token: object) -> str | None:
    """Return the existing actor name for a verified token, else None."""
    try:
        config = _config()
        if config is None:
            return None
        if isinstance(token, bytes):
            try:
                token = token.decode("ascii")
            except UnicodeDecodeError:
                return None
        if not isinstance(token, str):
            return None
        text = token.strip()
        if text[:7].lower() == "bearer ":
            text = text[7:].strip()
        if not text or len(text) > _MAX_TOKEN_CHARS:
            return None
        header = jwt.get_unverified_header(text)
        if header.get("alg") != "RS256":
            return None
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            return None
        keys = _jwks_keys(config)
        if keys is None:
            return None
        key = _signing_key(keys, kid)
        if key is None:
            return None
        claims = jwt.decode(
            text,
            key,
            algorithms=["RS256"],
            audience=config["audience"],
            issuer=config["issuer"],
            leeway=config["leeway"],
            options={
                "require": ["exp", "sub", "iss", "aud"],
                "verify_signature": True,
            },
        )
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            return None
        mapped = config["subjects"].get(subject)
        if mapped is None or not _ACTOR_RE.fullmatch(mapped):
            return None
        return mapped
    except Exception:
        logger.debug("oauth_bridge: token rejected")
        return None


def metadata() -> dict | None:
    """Return RFC 9728 protected resource metadata, or None if disabled."""
    try:
        config = _config()
        if config is None:
            return None
        document: dict = {
            "resource": config["resource"],
            "authorization_servers": [config["issuer"]],
            "bearer_methods_supported": ["header"],
            "resource_signing_alg_values_supported": ["RS256"],
        }
        if config["explicit_jwks_url"]:
            document["jwks_uri"] = config["jwks_url"]
        if config["scopes"]:
            document["scopes_supported"] = config["scopes"]
        return document
    except Exception:
        return None

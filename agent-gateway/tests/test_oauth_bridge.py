import base64
import io
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import oauth_bridge

ISSUER = "https://auth.example.test/application/o/personal-hub/"
AUDIENCE = "personal-hub"
SUBJECT = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
SECOND_SUBJECT = "9b2f8c1d-0000-4abc-8def-0123456789ab"
KID = "test-key-1"

OAUTH_VARS = [
    "HUB_OAUTH_ENABLED",
    "HUB_OAUTH_ISSUER",
    "HUB_OAUTH_AUDIENCE",
    "HUB_OAUTH_SUBJECT_MAP",
    "HUB_OAUTH_JWKS_URL",
    "HUB_OAUTH_JWKS_JSON",
    "HUB_OAUTH_RESOURCE",
    "HUB_OAUTH_SCOPES",
    "HUB_OAUTH_JWKS_TTL_SECONDS",
    "HUB_OAUTH_LEEWAY_SECONDS",
]


def _b64u(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _jwk(private_key, kid=KID):
    numbers = private_key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64u(numbers.n),
        "e": _b64u(numbers.e),
    }


def _pem(private_key) -> bytes:
    return private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def private_pem(signing_key):
    return _pem(signing_key)


@pytest.fixture(scope="module")
def jwks_document(signing_key):
    return {"keys": [_jwk(signing_key)]}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in OAUTH_VARS:
        monkeypatch.delenv(name, raising=False)
    oauth_bridge._cache.update(url=None, expires=0.0, keys=None)
    yield
    oauth_bridge._cache.update(url=None, expires=0.0, keys=None)


@pytest.fixture
def configured(monkeypatch, jwks_document):
    monkeypatch.setenv("HUB_OAUTH_ENABLED", "1")
    monkeypatch.setenv("HUB_OAUTH_ISSUER", ISSUER)
    monkeypatch.setenv("HUB_OAUTH_AUDIENCE", AUDIENCE)
    monkeypatch.setenv(
        "HUB_OAUTH_SUBJECT_MAP",
        json.dumps({SUBJECT: "one", SECOND_SUBJECT: "two"}),
    )
    monkeypatch.setenv("HUB_OAUTH_JWKS_JSON", json.dumps(jwks_document))
    return monkeypatch


def _token(private_pem, *, kid=KID, algorithm="RS256", remove=(), **overrides):
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": SUBJECT,
        "iat": now - 10,
        "nbf": now - 10,
        "exp": now + 600,
    }
    for name in remove:
        claims.pop(name, None)
    claims.update(overrides)
    headers = {"kid": kid} if kid is not None else {}
    return jwt.encode(claims, private_pem, algorithm=algorithm, headers=headers)


def test_valid_token_maps_to_existing_actor(configured, private_pem):
    assert oauth_bridge.actor(_token(private_pem)) == "one"
    assert oauth_bridge.actor(_token(private_pem, sub=SECOND_SUBJECT)) == "two"


def test_bearer_prefix_and_bytes_token_accepted(configured, private_pem):
    token = _token(private_pem)
    assert oauth_bridge.actor("Bearer " + token) == "one"
    assert oauth_bridge.actor(token.encode("ascii")) == "one"


def test_disabled_by_default(private_pem, jwks_document, monkeypatch):
    # Nothing set at all: valid token is still rejected, no metadata.
    assert oauth_bridge.actor(_token(private_pem)) is None
    assert oauth_bridge.metadata() is None
    # Full configuration without the enable flag stays disabled.
    monkeypatch.setenv("HUB_OAUTH_ISSUER", ISSUER)
    monkeypatch.setenv("HUB_OAUTH_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("HUB_OAUTH_SUBJECT_MAP", json.dumps({SUBJECT: "one"}))
    monkeypatch.setenv("HUB_OAUTH_JWKS_JSON", json.dumps(jwks_document))
    assert oauth_bridge.actor(_token(private_pem)) is None
    assert oauth_bridge.metadata() is None
    monkeypatch.setenv("HUB_OAUTH_ENABLED", "0")
    assert oauth_bridge.actor(_token(private_pem)) is None
    monkeypatch.setenv("HUB_OAUTH_ENABLED", "true")
    assert oauth_bridge.actor(_token(private_pem)) == "one"


@pytest.mark.parametrize(
    "drop",
    ["HUB_OAUTH_ISSUER", "HUB_OAUTH_AUDIENCE", "HUB_OAUTH_SUBJECT_MAP"],
)
def test_partial_config_fails_closed(configured, private_pem, drop):
    configured.delenv(drop)
    assert oauth_bridge.actor(_token(private_pem)) is None
    assert oauth_bridge.metadata() is None


@pytest.mark.parametrize(
    "raw_map",
    [
        "not-json",
        "[]",
        "{}",
        json.dumps({SUBJECT: "bad actor!"}),
        json.dumps({SUBJECT: ""}),
        json.dumps({SUBJECT: 7}),
        json.dumps({"": "one"}),
    ],
)
def test_bad_subject_map_fails_closed(configured, private_pem, raw_map):
    configured.setenv("HUB_OAUTH_SUBJECT_MAP", raw_map)
    assert oauth_bridge.actor(_token(private_pem)) is None
    assert oauth_bridge.metadata() is None


def test_subject_map_reread_from_env(configured, private_pem):
    assert oauth_bridge.actor(_token(private_pem)) == "one"
    configured.setenv("HUB_OAUTH_SUBJECT_MAP", json.dumps({SUBJECT: "two"}))
    assert oauth_bridge.actor(_token(private_pem)) == "two"
    configured.setenv("HUB_OAUTH_SUBJECT_MAP", json.dumps({SECOND_SUBJECT: "two"}))
    assert oauth_bridge.actor(_token(private_pem)) is None


def test_unmapped_subject_rejected(configured, private_pem):
    assert oauth_bridge.actor(_token(private_pem, sub="unknown-subject")) is None
    assert oauth_bridge.actor(_token(private_pem, sub=SUBJECT.upper())) is None


def test_extra_claims_grant_nothing(configured, private_pem):
    # Permission-like claims in the token must not widen the mapped actor.
    token = _token(
        private_pem,
        allow=["mail.send", "work.create"],
        categories=["emails"],
        groups=["admins"],
        preferred_username="someone-else",
        email="someone-else@example.test",
    )
    result = oauth_bridge.actor(token)
    assert result == "one"
    assert isinstance(result, str)


def test_expired_and_not_yet_valid_rejected(configured, private_pem):
    now = int(time.time())
    assert oauth_bridge.actor(_token(private_pem, exp=now - 3600)) is None
    assert oauth_bridge.actor(_token(private_pem, nbf=now + 3600)) is None


def test_leeway_env(configured, private_pem):
    now = int(time.time())
    token = _token(private_pem, exp=now - 10, iat=now - 100, nbf=now - 100)
    assert oauth_bridge.actor(token) is None
    configured.setenv("HUB_OAUTH_LEEWAY_SECONDS", "60")
    assert oauth_bridge.actor(token) == "one"
    configured.setenv("HUB_OAUTH_LEEWAY_SECONDS", "9999")
    assert oauth_bridge.actor(token) is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"iss": "https://auth.example.test/application/o/other/"},
        {"iss": ISSUER.rstrip("/")},
        {"aud": "some-other-resource"},
        {"aud": ["some-other-resource", "another"]},
    ],
)
def test_wrong_issuer_or_audience_rejected(configured, private_pem, kwargs):
    assert oauth_bridge.actor(_token(private_pem, **kwargs)) is None


def test_audience_list_containing_pinned_accepted(configured, private_pem):
    token = _token(private_pem, aud=["other", AUDIENCE])
    assert oauth_bridge.actor(token) == "one"


@pytest.mark.parametrize("claim", ["exp", "sub", "iss", "aud"])
def test_missing_required_claim_rejected(configured, private_pem, claim):
    assert oauth_bridge.actor(_token(private_pem, remove=(claim,))) is None


def test_wrong_signing_key_rejected(configured, other_key):
    token = _token(_pem(other_key))
    assert oauth_bridge.actor(token) is None


def test_unknown_or_missing_kid_rejected(configured, private_pem):
    assert oauth_bridge.actor(_token(private_pem, kid="no-such-key")) is None
    assert oauth_bridge.actor(_token(private_pem, kid=None)) is None


def test_non_rs256_rejected(configured, private_pem):
    hs_token = jwt.encode(
        {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": SUBJECT,
            "exp": int(time.time()) + 600,
        },
        "shared-secret-for-hs256-rejection-test",
        algorithm="HS256",
        headers={"kid": KID},
    )
    assert oauth_bridge.actor(hs_token) is None
    none_token = jwt.encode(
        {"iss": ISSUER, "aud": AUDIENCE, "sub": SUBJECT, "exp": int(time.time()) + 600},
        key="",
        algorithm="none",
        headers={"kid": KID},
    )
    assert oauth_bridge.actor(none_token) is None
    rs384_token = _token(private_pem, algorithm="RS384")
    assert oauth_bridge.actor(rs384_token) is None


def test_tampered_signature_rejected(configured, private_pem):
    token = _token(private_pem)
    head, payload, signature = token.split(".")
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    assert oauth_bridge.actor(".".join([head, payload, flipped])) is None


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "abc", "a.b", "a.b.c.d", None, 123, ["token"], "x" * 20000],
)
def test_malformed_tokens_rejected(configured, bad):
    assert oauth_bridge.actor(bad) is None


def test_malformed_inline_jwks_fails_closed(configured, private_pem):
    configured.setenv("HUB_OAUTH_JWKS_JSON", "{not json")
    assert oauth_bridge.actor(_token(private_pem)) is None
    configured.setenv("HUB_OAUTH_JWKS_JSON", json.dumps({"keys": []}))
    assert oauth_bridge.actor(_token(private_pem)) is None


def test_pkce_style_garbage_key_entry_ignored(configured, private_pem, signing_key):
    document = {"keys": [{"kty": "oct", "kid": KID, "k": "AAAA"}, _jwk(signing_key)]}
    configured.setenv("HUB_OAUTH_JWKS_JSON", json.dumps(document))
    assert oauth_bridge.actor(_token(private_pem)) == "one"


def test_http_issuer_only_allowed_on_loopback(configured, private_pem):
    configured.setenv("HUB_OAUTH_ISSUER", "http://auth.example.test/application/o/app/")
    assert oauth_bridge.actor(_token(private_pem)) is None
    assert oauth_bridge.metadata() is None


def test_loopback_http_issuer_accepted(configured, private_pem, monkeypatch):
    loopback_issuer = "http://127.0.0.1:8000/application/o/personal-hub/"
    monkeypatch.setenv("HUB_OAUTH_ISSUER", loopback_issuer)
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": loopback_issuer,
            "aud": AUDIENCE,
            "sub": SUBJECT,
            "nbf": now - 10,
            "exp": now + 600,
        },
        private_pem,
        algorithm="RS256",
        headers={"kid": KID},
    )
    assert oauth_bridge.actor(token) == "one"
    assert oauth_bridge.metadata()["authorization_servers"] == [loopback_issuer]


def test_metadata_defaults(configured):
    assert oauth_bridge.metadata() == {
        "resource": AUDIENCE,
        "authorization_servers": [ISSUER],
        "bearer_methods_supported": ["header"],
        "resource_signing_alg_values_supported": ["RS256"],
    }


def test_metadata_overrides(configured, monkeypatch):
    monkeypatch.setenv("HUB_OAUTH_RESOURCE", "https://hub.example.test/mcp")
    monkeypatch.setenv("HUB_OAUTH_SCOPES", "personal.read, openid ,,personal.write")
    monkeypatch.setenv("HUB_OAUTH_JWKS_URL", "https://auth.example.test/jwks.json")
    document = oauth_bridge.metadata()
    assert document["resource"] == "https://hub.example.test/mcp"
    assert document["scopes_supported"] == ["personal.read", "openid", "personal.write"]
    assert document["jwks_uri"] == "https://auth.example.test/jwks.json"
    assert document["authorization_servers"] == [ISSUER]


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = io.BytesIO(body)

    def read(self, size=-1):
        return self._body.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def jwks_url_configured(monkeypatch, jwks_document):
    monkeypatch.setenv("HUB_OAUTH_ENABLED", "1")
    monkeypatch.setenv("HUB_OAUTH_ISSUER", ISSUER)
    monkeypatch.setenv("HUB_OAUTH_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("HUB_OAUTH_SUBJECT_MAP", json.dumps({SUBJECT: "one"}))
    monkeypatch.setenv("HUB_OAUTH_JWKS_URL", "https://auth.example.test/jwks.json")
    return monkeypatch


def test_jwks_url_fetch_and_cache(jwks_url_configured, private_pem, jwks_document):
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        return _FakeResponse(json.dumps(jwks_document).encode("utf-8"))

    jwks_url_configured.setattr(
        oauth_bridge.urllib.request, "urlopen", fake_urlopen
    )
    token = _token(private_pem)
    assert oauth_bridge.actor(token) == "one"
    assert oauth_bridge.actor(token) == "one"
    assert calls == ["https://auth.example.test/jwks.json"]


def test_jwks_url_refetched_after_ttl_expiry(
    jwks_url_configured, private_pem, jwks_document
):
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        return _FakeResponse(json.dumps(jwks_document).encode("utf-8"))

    jwks_url_configured.setattr(
        oauth_bridge.urllib.request, "urlopen", fake_urlopen
    )
    jwks_url_configured.setenv("HUB_OAUTH_JWKS_TTL_SECONDS", "0")
    token = _token(private_pem)
    assert oauth_bridge.actor(token) == "one"
    assert oauth_bridge.actor(token) == "one"
    assert len(calls) == 2


def test_jwks_fetch_failure_fails_closed(jwks_url_configured, private_pem):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("no network in tests")

    jwks_url_configured.setattr(
        oauth_bridge.urllib.request, "urlopen", fake_urlopen
    )
    assert oauth_bridge.actor(_token(private_pem)) is None


def test_inline_jwks_takes_precedence_over_url(
    configured, private_pem, monkeypatch
):
    configured.setenv("HUB_OAUTH_JWKS_URL", "https://auth.example.test/jwks.json")

    def fail_urlopen(request, timeout=None):
        raise AssertionError("URL JWKS must not be fetched when inline JWKS is set")

    monkeypatch.setattr(oauth_bridge.urllib.request, "urlopen", fail_urlopen)
    assert oauth_bridge.actor(_token(private_pem)) == "one"


def test_default_jwks_url_derived_from_issuer(
    monkeypatch, jwks_document, private_pem
):
    monkeypatch.setenv("HUB_OAUTH_ENABLED", "1")
    monkeypatch.setenv("HUB_OAUTH_ISSUER", ISSUER)
    monkeypatch.setenv("HUB_OAUTH_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("HUB_OAUTH_SUBJECT_MAP", json.dumps({SUBJECT: "one"}))
    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append(request.full_url)
        return _FakeResponse(json.dumps(jwks_document).encode("utf-8"))

    monkeypatch.setattr(oauth_bridge.urllib.request, "urlopen", fake_urlopen)
    assert oauth_bridge.actor(_token(private_pem)) == "one"
    assert seen == [ISSUER.rstrip("/") + "/.well-known/jwks.json"]
    # The derived URL is internal; metadata omits jwks_uri unless
    # HUB_OAUTH_JWKS_URL is set explicitly.
    assert "jwks_uri" not in oauth_bridge.metadata()


OPTIONAL_OAUTH_VARS = [
    "HUB_OAUTH_JWKS_URL",
    "HUB_OAUTH_JWKS_JSON",
    "HUB_OAUTH_RESOURCE",
    "HUB_OAUTH_SCOPES",
    "HUB_OAUTH_JWKS_TTL_SECONDS",
    "HUB_OAUTH_LEEWAY_SECONDS",
]

REQUIRED_OAUTH_VARS = [
    "HUB_OAUTH_ISSUER",
    "HUB_OAUTH_AUDIENCE",
    "HUB_OAUTH_SUBJECT_MAP",
]


def test_empty_optional_env_vars_match_unset_defaults(
    monkeypatch, jwks_document, private_pem
):
    monkeypatch.setenv("HUB_OAUTH_ENABLED", "true")
    monkeypatch.setenv("HUB_OAUTH_ISSUER", ISSUER)
    monkeypatch.setenv("HUB_OAUTH_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("HUB_OAUTH_SUBJECT_MAP", json.dumps({SUBJECT: "one"}))

    unset_metadata = oauth_bridge.metadata()
    assert unset_metadata == {
        "resource": AUDIENCE,
        "authorization_servers": [ISSUER],
        "bearer_methods_supported": ["header"],
        "resource_signing_alg_values_supported": ["RS256"],
    }

    for name in OPTIONAL_OAUTH_VARS:
        monkeypatch.setenv(name, "")

    empty_metadata = oauth_bridge.metadata()
    assert empty_metadata == unset_metadata
    assert "jwks_uri" not in empty_metadata
    assert "scopes_supported" not in empty_metadata

    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append(request.full_url)
        return _FakeResponse(json.dumps(jwks_document).encode("utf-8"))

    monkeypatch.setattr(oauth_bridge.urllib.request, "urlopen", fake_urlopen)
    token = _token(private_pem)
    assert oauth_bridge.actor(token) == "one"
    assert oauth_bridge.actor(token) == "one"
    assert seen == [ISSUER.rstrip("/") + "/.well-known/jwks.json"]

    now = int(time.time())
    expired = _token(private_pem, exp=now - 10, iat=now - 100, nbf=now - 100)
    assert oauth_bridge.actor(expired) is None


def _parse_compose_oauth_env(compose_path: Path) -> dict[str, str]:
    env_vars: dict[str, str] = {}
    in_environment = False
    for raw_line in compose_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "environment:":
            in_environment = True
            continue
        if in_environment:
            if not raw_line.startswith("      "):
                in_environment = False
                continue
            key, _, value = stripped.partition(":")
            env_vars[key.strip()] = value.strip()
    return env_vars


def test_compose_oauth_overlay_contract():
    repo_root = Path(__file__).resolve().parents[2]
    compose_oauth = repo_root / "compose.oauth.yml"
    compose_personal = repo_root / "compose.personal.yml"
    assert compose_oauth.is_file()

    env_vars = _parse_compose_oauth_env(compose_oauth)
    assert set(env_vars) == set(OAUTH_VARS)
    assert env_vars["HUB_OAUTH_ENABLED"] == '"true"'

    required_in_compose = {
        key
        for key, value in env_vars.items()
        if re.fullmatch(rf"\$\{{{re.escape(key)}:\?[^}}]+\}}", value)
    }
    assert required_in_compose == set(REQUIRED_OAUTH_VARS)

    for key in OPTIONAL_OAUTH_VARS:
        assert env_vars[key] == f"${{{key}:-}}"

    docker = shutil.which("docker")
    if docker is None:
        return
    version_check = subprocess.run(
        [docker, "compose", "version"],
        capture_output=True,
        text=True,
        check=False,
    )
    if version_check.returncode != 0:
        return

    base_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("HUB_OAUTH_")
    }
    base_env.update(
        {
            "MEMORY_GATEWAY_TOKEN": "test-gateway-token",
            "HUB_HOME": "/tmp/test-hub-home",
            "HUB_OAUTH_ISSUER": ISSUER,
            "HUB_OAUTH_AUDIENCE": AUDIENCE,
            "HUB_OAUTH_SUBJECT_MAP": json.dumps({SUBJECT: "one"}),
        }
    )
    rendered = subprocess.run(
        [
            docker,
            "compose",
            "--env-file",
            os.devnull,
            "-f",
            str(compose_personal),
            "-f",
            str(compose_oauth),
            "config",
            "--format",
            "json",
        ],
        cwd=repo_root,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    config = json.loads(rendered.stdout)
    service_env = config["services"]["personal-hub"]["environment"]
    for key in OAUTH_VARS:
        assert key in service_env
    assert service_env["HUB_OAUTH_ENABLED"] == "true"
    for key in OPTIONAL_OAUTH_VARS:
        assert service_env[key] == ""

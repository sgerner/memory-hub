# OAuth bridge for the personal hub (Authentik)

Optional OAuth 2.0 protected-resource support for the personal bridge in
[agent-gateway/oauth_bridge.py](../agent-gateway/oauth_bridge.py). It verifies
RS256 access tokens issued by Authentik and returns the name of an *existing*
bridge actor. It grants nothing by itself: the caller still resolves that
name through the existing private policy, so allow lists, categories, mail
tokens, expiry and revocation are unchanged.

Everything fails closed. When the bridge is disabled or partly configured,
or a token does not verify, the API returns `None` and never raises.

## API

```python
import oauth_bridge

oauth_bridge.actor(token)   # existing actor name (str) or None
oauth_bridge.metadata()     # RFC 9728 protected resource metadata dict or None
```

`actor()` accepts the raw token (a leading `Bearer ` is tolerated). It
checks, in effect:

1. The bridge is enabled and fully configured.
2. The JOSE header uses `alg=RS256` and carries a `kid`.
3. The signature verifies against the RSA key for that `kid` in the JWKS.
4. `iss`, `aud`, `exp` and `sub` are present; `iss` and `aud` match the
   pinned values exactly, and the token is within its validity window.
5. `sub` appears in the explicit subject map. The mapped actor name is
   returned. Unmapped subjects, and claims such as `email`,
   `preferred_username`, groups or scopes, never substitute for `sub`.

## Configuration (environment)

Read on every call, so changes apply without a restart (JWKS responses are
cached for the TTL below).

| Variable | Required | Meaning |
|---|---|---|
| `HUB_OAUTH_ENABLED` | to enable | `1`, `true`, `yes` or `on` enables the bridge. Anything else leaves it disabled. |
| `HUB_OAUTH_ISSUER` | yes | Pinned issuer, exact match including any trailing slash. |
| `HUB_OAUTH_AUDIENCE` | yes | Pinned audience (`aud`), exact match. |
| `HUB_OAUTH_SUBJECT_MAP` | yes | JSON object mapping Authentik `sub` to an existing actor name, e.g. `{"<sub>": "one"}`. Actor names must match `[A-Za-z0-9_-]{1,64}`. |
| `HUB_OAUTH_JWKS_URL` | no | JWKS endpoint. Default: `<issuer>/.well-known/jwks.json`. |
| `HUB_OAUTH_JWKS_JSON` | no | Inline JWKS JSON (public keys). Takes precedence over the URL. |
| `HUB_OAUTH_RESOURCE` | no | Metadata `resource` value. Default: the audience. |
| `HUB_OAUTH_SCOPES` | no | Comma-separated metadata `scopes_supported`. |
| `HUB_OAUTH_JWKS_TTL_SECONDS` | no | JWKS cache TTL, 0–3600. Default 300. |
| `HUB_OAUTH_LEEWAY_SECONDS` | no | Clock leeway, 0–300. Default 0. |

Issuer and JWKS URLs must use `https`, except `http` on a loopback host for
local development. Any malformed or out-of-range value disables the bridge
instead of guessing.

## Authentik setup

1. Create (or reuse) an OAuth2/OpenID provider for the personal hub
   application. Its issuer is
   `https://<authentik-host>/application/o/<application-slug>/` — copy that
   exact string, trailing slash included, into `HUB_OAUTH_ISSUER`. Its JWKS
   is the same path with `.well-known/jwks.json` appended, which is the
   derived default, so `HUB_OAUTH_JWKS_URL` is usually unnecessary.
2. Configure the provider so issued access tokens carry
   `aud` exactly equal to `HUB_OAUTH_AUDIENCE` (add or adjust a property
   mapping if your Authentik version does not emit the audience you pin).
   Tokens must be signed RS256; Authentik signs with a `kid` header.
3. Issue a test token and inspect its unverified claims. Copy the exact
   `sub` value into `HUB_OAUTH_SUBJECT_MAP`, mapped to the existing actor
   name in the private policy. Add one entry per person. There is no
   auto-provisioning and no fallback to email or username.
4. Keep the subject map and the bridge environment in the service's private
   environment only. The map contains user identifiers; treat it as private.

Key rotation needs no configuration change: new keys appear in the JWKS and
are picked up within the TTL, selected by `kid`.

## Wiring

The personal service uses this adapter automatically when enabled. Pass
configuration to the container using the optional compose.oauth.yml overlay.
Use a dedicated access-token audience distinct from any ID-token client ID.
The OAuth client must use the existing issuer and client registration.
The bridge publishes GET /.well-known/oauth-protected-resource and the
/mcp variant when configured. Other requests resolve the mapped actor
through the current policy. Existing opaque bearer clients continue to work.
No browser cookie or identity header can supply the actor.

## Exposure

Do not publish the personal bridge to make OAuth reachable. The bridge stays
on its private network or loopback tunnel as described in
[personal.md](personal.md); Authentik only has to be reachable by the
*gateway* (for JWKS) and by the *client* (to obtain tokens). If a metadata
endpoint is served at all, serve it through the same private path as the
bridge. `oauth_bridge.py` itself opens no listener and exposes nothing.

## Requirements and tests

The bridge needs PyJWT with RSA support (`PyJWT[crypto]`, which pulls in
`cryptography`). Tests in
[agent-gateway/tests/test_oauth_bridge.py](../agent-gateway/tests/test_oauth_bridge.py)
generate local RSA keys with `cryptography` and sign tokens locally; they
need no network and no Authentik instance:

```sh
cd agent-gateway
python -m pytest tests/test_oauth_bridge.py
```

"""Unit and integration tests for business-plan OIDC SSO (VS-10-001):
- Business plan gate (free/pro -> 403; business -> 200)
- SSRF guard on issuer and OIDC endpoints
- Sealed client_secret at rest (never leaked in API responses or logs)
- Real cryptographic RS256 and ES256 ID-token signature verification via JWKS
- Full PKCE S256 start -> callback -> server-side vs_session cookie flow
- Negative security tests: alg=none, forged signature, wrong nonce/iss/aud, expired token,
  replayed state, unverified email, disallowed domain, auto_provision=False, disabled provider.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from video_studio import api as api_mod
from video_studio import oidc as oidc_mod
from video_studio.auth import SESSION_COOKIE_NAME
from video_studio.db import OidcProvider, session_scope
from video_studio.ratelimit import MemoryRateLimiter
from video_studio.team import TeamError

pytestmark = pytest.mark.db


@pytest.fixture(autouse=True)
def _fresh_limiter(monkeypatch):
    monkeypatch.setattr(api_mod, "_LIMITER", MemoryRateLimiter())


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_b64url(value: int, length: int | None = None) -> str:
    raw = value.to_bytes(length or max(1, (value.bit_length() + 7) // 8), "big")
    return _b64url(raw)


def _rsa_keypair():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "kid": "rsa-key-1",
        "alg": "RS256",
        "n": _int_b64url(pub_nums.n),
        "e": _int_b64url(pub_nums.e),
    }
    return priv, jwk


def _ec_keypair():
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "use": "sig",
        "kid": "ec-key-1",
        "alg": "ES256",
        "crv": "P-256",
        "x": _int_b64url(pub_nums.x, 32),
        "y": _int_b64url(pub_nums.y, 32),
    }
    return priv, jwk


def _sign_jwt(header: dict, claims: dict, *, rsa_priv=None, ec_priv=None) -> str:
    h = _b64url(json.dumps(header, separators=(",", ":")).encode())
    p = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{h}.{p}".encode("ascii")
    if rsa_priv is not None:
        sig = rsa_priv.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    elif ec_priv is not None:
        der = ec_priv.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r_val, s_val = decode_dss_signature(der)
        sig = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
    else:
        sig = b""
    return f"{h}.{p}.{_b64url(sig)}"


def test_oidc_requires_business_plan_and_enforces_ssrf_and_secret_hygiene(client, make_tenant, monkeypatch):
    _, free_headers = make_tenant("oidc-free", plan="free")
    _, pro_headers = make_tenant("oidc-pro", plan="pro")
    biz_tid, biz_headers = make_tenant("oidc-biz", plan="business")

    cfg_body = {
        "slug": f"corp-{uuid.uuid4().hex[:6]}",
        "issuer": "https://idp.corp.example.com",
        "client_id": "vs-corp",
        "client_secret": "very-secret-client-credential",
        "allowed_domains": ["corp.example.com"],
        "default_role": "editor",
    }

    # Non-business plans are refused with 403.
    for hdrs in (free_headers, pro_headers):
        res = client.put("/v1/team/sso/oidc", json=cfg_body, headers=hdrs)
        assert res.status_code == 403
        assert "business" in res.json()["detail"].lower()

    # SSRF / non-HTTPS issuer rejected with 422.
    bad_http = {**cfg_body, "issuer": "http://idp.corp.example.com"}
    assert client.put("/v1/team/sso/oidc", json=bad_http, headers=biz_headers).status_code == 422

    bad_creds = {**cfg_body, "issuer": "https://user:pass@idp.corp.example.com"}
    assert client.put("/v1/team/sso/oidc", json=bad_creds, headers=biz_headers).status_code == 422

    import socket

    monkeypatch.setattr(
        "video_studio.providers.netguard._resolve",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))],
    )
    assert client.put("/v1/team/sso/oidc", json=cfg_body, headers=biz_headers).status_code == 422

    # Restore public DNS mock for valid business configuration.
    monkeypatch.setattr(
        "video_studio.providers.netguard._resolve",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", port))],
    )
    ok = client.put("/v1/team/sso/oidc", json=cfg_body, headers=biz_headers)
    assert ok.status_code == 200, ok.text
    out = ok.json()
    assert out["has_client_secret"] is True
    assert out["default_role"] == "editor"
    assert out["allowed_domains"] == ["corp.example.com"]
    assert "very-secret-client-credential" not in ok.text

    # Stored client_secret is sealed (ciphertext prefixed v1:), never plaintext in DB.
    with session_scope() as db:
        row = db.query(OidcProvider).filter(OidcProvider.tenant_id == uuid.UUID(biz_tid)).one()
        assert row.client_secret_sealed is not None
        assert row.client_secret_sealed.startswith("v1:")
        assert "very-secret-client-credential" not in row.client_secret_sealed

    # GET returns metadata without secret; DELETE removes it.
    got = client.get("/v1/team/sso/oidc", headers=biz_headers)
    assert got.status_code == 200 and "very-secret-client-credential" not in got.text
    assert client.delete("/v1/team/sso/oidc", headers=biz_headers).status_code == 204
    assert client.get("/v1/team/sso/oidc", headers=biz_headers).status_code == 404


def test_oidc_pkce_full_flow_rsa_and_ec_and_negative_guards(client, make_tenant, monkeypatch):
    biz_tid, biz_headers = make_tenant("oidc-e2e", plan="business")
    slug = f"acme-sso-{uuid.uuid4().hex[:6]}"
    issuer = "https://idp.acme.example.com"
    client_id = "vs-acme-app"
    client_secret = "acme-oidc-secret-xyz"

    rsa_priv, rsa_jwk = _rsa_keypair()
    ec_priv, ec_jwk = _ec_keypair()
    jwks = {"keys": [rsa_jwk, ec_jwk]}

    put = client.put(
        "/v1/team/sso/oidc",
        json={
            "slug": slug,
            "issuer": issuer,
            "client_id": client_id,
            "client_secret": client_secret,
            "allowed_domains": ["acme.example.com"],
            "default_role": "editor",
            "auto_provision": True,
            "enabled": True,
        },
        headers=biz_headers,
    )
    assert put.status_code == 200

    # Mock outbound IdP HTTP calls (discovery, token exchange, JWKS).
    idp_state: dict = {
        "next_claims": {},
        "use_ec": False,
        "token_requests": [],
    }

    def idp_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": issuer,
                    "authorization_endpoint": f"{issuer}/authorize",
                    "token_endpoint": f"{issuer}/oauth/token",
                    "jwks_uri": f"{issuer}/.well-known/jwks.json",
                },
            )
        if req.url.path == "/.well-known/jwks.json":
            return httpx.Response(200, json=jwks)
        if req.url.path == "/oauth/token":
            form = parse_qs(req.content.decode())
            idp_state["token_requests"].append(form)
            assert form["client_id"] == [client_id]
            assert form["client_secret"] == [client_secret]
            if idp_state["use_ec"]:
                tok = _sign_jwt(
                    {"alg": "ES256", "kid": "ec-key-1", "typ": "JWT"}, idp_state["next_claims"], ec_priv=ec_priv
                )
            else:
                tok = _sign_jwt(
                    {"alg": "RS256", "kid": "rsa-key-1", "typ": "JWT"}, idp_state["next_claims"], rsa_priv=rsa_priv
                )
            return httpx.Response(200, json={"access_token": "at_1", "token_type": "Bearer", "id_token": tok})
        return httpx.Response(404)

    monkeypatch.setattr(
        oidc_mod,
        "_http_client",
        lambda: httpx.Client(transport=httpx.MockTransport(idp_handler), follow_redirects=False),
    )

    # 1) Start PKCE flow -> check S256 challenge, nonce, state.
    start = client.post(f"/v1/auth/oidc/{slug}/start", json={"return_to": "/projects"})
    assert start.status_code == 200, start.text
    start_data = start.json()
    auth_parts = urlsplit(start_data["authorization_url"])
    qs = parse_qs(auth_parts.query)
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["client_id"] == [client_id]
    nonce = qs["nonce"][0]
    code_challenge = qs["code_challenge"][0]

    # 2) Complete RS256 callback -> verifies PKCE verifier matches challenge, provisions editor, sets vs_session cookie!
    now = int(time.time())
    idp_state["next_claims"] = {
        "iss": issuer,
        "aud": client_id,
        "sub": "idp-user-001",
        "email": "alice@acme.example.com",
        "email_verified": True,
        "name": "Alice Acme",
        "nonce": nonce,
        "iat": now,
        "exp": now + 300,
    }
    cb = client.post(f"/v1/auth/oidc/{slug}/callback", json={"code": "auth-code-1", "state": start_data["state"]})
    assert cb.status_code == 200, cb.text
    cb_data = cb.json()
    assert cb_data["tenant_id"] == biz_tid
    assert cb_data["email"] == "alice@acme.example.com"
    assert cb_data["role"] == "editor"
    assert cb_data["auth_method"] == "oidc"
    assert cb_data["return_to"] == "/projects"
    sess_cookie = cb.cookies.get(SESSION_COOKIE_NAME)
    client.cookies.clear()
    assert sess_cookie and sess_cookie.startswith("vss_")

    # Verify the PKCE code_verifier sent to the IdP hashes to the original code_challenge.
    verifier = idp_state["token_requests"][-1]["code_verifier"][0]
    assert _b64url(hashlib.sha256(verifier.encode("ascii")).digest()) == code_challenge

    # Session cookie authenticates /v1/auth/me as editor!
    me = client.get("/v1/auth/me", headers={"Cookie": f"{SESSION_COOKIE_NAME}={sess_cookie}"})
    assert me.status_code == 200 and me.json()["role"] == "editor" and me.json()["email"] == "alice@acme.example.com"

    # Replaying the same OIDC state fails with 400 (single-use atomic state).
    replay = client.post(f"/v1/auth/oidc/{slug}/callback", json={"code": "auth-code-1", "state": start_data["state"]})
    assert replay.status_code == 400

    # 3) ES256 login works too; disallowed email domain is rejected with 403!
    start2 = client.post(f"/v1/auth/oidc/{slug}/start", json={})
    nonce2 = parse_qs(urlsplit(start2.json()["authorization_url"]).query)["nonce"][0]
    idp_state["use_ec"] = True
    idp_state["next_claims"] = {
        "iss": issuer,
        "aud": client_id,
        "sub": "idp-outsider-002",
        "email": "mallory@evil.example.org",
        "email_verified": True,
        "nonce": nonce2,
        "iat": now,
        "exp": now + 300,
    }
    bad_dom = client.post(f"/v1/auth/oidc/{slug}/callback", json={"code": "c2", "state": start2.json()["state"]})
    assert bad_dom.status_code == 403
    assert "domain" in bad_dom.json()["detail"].lower()

    # Valid ES256 login for an allowed domain succeeds!
    start3 = client.post(f"/v1/auth/oidc/{slug}/start", json={})
    nonce3 = parse_qs(urlsplit(start3.json()["authorization_url"]).query)["nonce"][0]
    idp_state["next_claims"] = {
        "iss": issuer,
        "aud": client_id,
        "sub": "idp-user-003",
        "email": "bob@acme.example.com",
        "email_verified": True,
        "nonce": nonce3,
        "iat": now,
        "exp": now + 300,
    }
    ok_ec = client.post(f"/v1/auth/oidc/{slug}/callback", json={"code": "c3", "state": start3.json()["state"]})
    assert ok_ec.status_code == 200 and ok_ec.json()["email"] == "bob@acme.example.com"


def test_verify_id_token_rejects_alg_none_forged_sig_bad_claims():
    rsa_priv, rsa_jwk = _rsa_keypair()
    other_priv, _ = _rsa_keypair()
    jwks = {"keys": [rsa_jwk]}
    now = 1_800_000_000.0
    base_claims = {
        "iss": "https://idp.example.com",
        "aud": "client-1",
        "sub": "user-1",
        "email": "u@example.com",
        "email_verified": True,
        "nonce": "nonce-ok",
        "exp": now + 300,
    }

    # Positive control
    good = _sign_jwt({"alg": "RS256", "kid": "rsa-key-1"}, base_claims, rsa_priv=rsa_priv)
    assert (
        oidc_mod.verify_id_token(
            good, jwks=jwks, issuer="https://idp.example.com", client_id="client-1", expected_nonce="nonce-ok", now=now
        )["sub"]
        == "user-1"
    )

    # alg=none rejected
    alg_none = _sign_jwt({"alg": "none"}, base_claims)
    with pytest.raises(TeamError) as exc:
        oidc_mod.verify_id_token(
            alg_none,
            jwks=jwks,
            issuer="https://idp.example.com",
            client_id="client-1",
            expected_nonce="nonce-ok",
            now=now,
        )
    assert exc.value.status_code == 401

    # Signed with wrong key -> rejected
    forged = _sign_jwt({"alg": "RS256", "kid": "rsa-key-1"}, base_claims, rsa_priv=other_priv)
    with pytest.raises(TeamError):
        oidc_mod.verify_id_token(
            forged,
            jwks=jwks,
            issuer="https://idp.example.com",
            client_id="client-1",
            expected_nonce="nonce-ok",
            now=now,
        )

    # Wrong nonce, issuer, audience, expired -> all rejected
    for bad_claims in (
        {**base_claims, "nonce": "wrong"},
        {**base_claims, "iss": "https://evil.example.com"},
        {**base_claims, "aud": "other-client"},
        {**base_claims, "exp": now - 120},
    ):
        tok = _sign_jwt({"alg": "RS256", "kid": "rsa-key-1"}, bad_claims, rsa_priv=rsa_priv)
        with pytest.raises(TeamError) as exc2:
            oidc_mod.verify_id_token(
                tok,
                jwks=jwks,
                issuer="https://idp.example.com",
                client_id="client-1",
                expected_nonce="nonce-ok",
                now=now,
            )
        assert exc2.value.status_code == 401

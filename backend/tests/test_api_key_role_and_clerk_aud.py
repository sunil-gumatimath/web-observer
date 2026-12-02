"""Unit tests for API-key role scoping and Clerk audience verification."""

import time
from unittest.mock import MagicMock
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.auth import _api_key_role, verify_clerk_token
from app.config import Settings
from app.models import ApiKey


def _make_key(role: str | None) -> ApiKey:
    key = ApiKey(
        workspace_id=uuid4(),
        name="k",
        key_prefix="mtw_x",
        key_hash="h",
    )
    if role is not None:
        key.role = role
    return key


def test_api_key_role_honors_stored_role() -> None:
    assert _api_key_role(_make_key("viewer")) == "viewer"
    assert _api_key_role(_make_key("member")) == "member"
    assert _api_key_role(_make_key("admin")) == "admin"


def test_api_key_role_never_grants_owner() -> None:
    # Ownership is not attainable via an API key.
    assert _api_key_role(_make_key("owner")) == "viewer"


def test_api_key_role_fails_closed_on_missing_or_unknown() -> None:
    assert _api_key_role(_make_key(None)) == "viewer"
    assert _api_key_role(_make_key("superuser")) == "viewer"
    assert _api_key_role(_make_key("")) == "viewer"


def _rsa_and_token(claims: dict, *, audience: str | None = None):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    issuer = "https://example.clerk.accounts.dev"
    now = int(time.time())
    base = {
        "sub": "user_1",
        "iat": now,
        "exp": now + 3600,
        "iss": issuer,
        "aud": claims.pop("aud", None),
    }
    base = {k: v for k, v in base.items() if v is not None}
    base.update(claims)
    token = jwt.encode(base, private_key, algorithm="RS256")
    mock_client = MagicMock()
    mock_signing_key = MagicMock()
    mock_signing_key.key = public_key
    mock_client.get_signing_key_from_jwt.return_value = mock_signing_key
    settings = Settings(
        clerk_jwks_url="https://example.clerk.accounts.dev/.well-known/jwks.json",
        clerk_issuer=issuer,
        clerk_audience=audience,
    )
    return token, mock_client, settings


def test_token_without_aud_still_accepted(monkeypatch) -> None:
    token, client, settings = _rsa_and_token({})
    monkeypatch.setattr("app.auth._get_jwks_client", lambda s: client)
    assert verify_clerk_token(token, settings)["sub"] == "user_1"


def test_token_aud_rejected_when_no_audience_configured(monkeypatch) -> None:
    # A token carrying an `aud` we cannot validate is rejected unless
    # CLERK_AUDIENCE is set (defense against cross-app token confusion).
    token, client, settings = _rsa_and_token({"aud": "app-a"})
    monkeypatch.setattr("app.auth._get_jwks_client", lambda s: client)
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        verify_clerk_token(token, settings)


def test_wrong_aud_rejected(monkeypatch) -> None:
    token, client, settings = _rsa_and_token({"aud": "app-b"})
    monkeypatch.setattr("app.auth._get_jwks_client", lambda s: client)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        verify_clerk_token(token, settings)
    assert exc.value.status_code == 401


def test_configured_audience_enforced(monkeypatch) -> None:
    # Token has no aud but CLERK_AUDIENCE is set -> must fail (cannot satisfy).
    token, client, settings = _rsa_and_token({}, audience="app-a")
    monkeypatch.setattr("app.auth._get_jwks_client", lambda s: client)
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        verify_clerk_token(token, settings)


def test_configured_audience_matches(monkeypatch) -> None:
    token, client, settings = _rsa_and_token({"aud": "app-a"}, audience="app-a")
    monkeypatch.setattr("app.auth._get_jwks_client", lambda s: client)
    assert verify_clerk_token(token, settings)["aud"] == "app-a"


def test_empty_env_audience_does_not_break_login(monkeypatch) -> None:
    # CLERK_AUDIENCE= in a .env loads as "" (not None). It must be treated as
    # unset so an aud-less Clerk session token still logs in. This is the
    # regression guard for the pydantic-settings empty-string bug.
    token, client, settings = _rsa_and_token({})
    settings.clerk_audience = ""  # as if loaded from CLERK_AUDIENCE=
    monkeypatch.setattr("app.auth._get_jwks_client", lambda s: client)
    assert verify_clerk_token(token, settings)["sub"] == "user_1"


def test_real_audience_list_rejected_when_unset(monkeypatch) -> None:
    # aud=["", "app-a"] carries a real audience we cannot validate -> rejected.
    # (Guards the list-form `aud` slipping past a first-element-only check.)
    token, client, settings = _rsa_and_token({"aud": ["", "app-a"]})
    monkeypatch.setattr("app.auth._get_jwks_client", lambda s: client)
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        verify_clerk_token(token, settings)


def test_whitespace_env_audience_does_not_break_login(monkeypatch) -> None:
    token, client, settings = _rsa_and_token({})
    settings.clerk_audience = "   "
    monkeypatch.setattr("app.auth._get_jwks_client", lambda s: client)
    assert verify_clerk_token(token, settings)["sub"] == "user_1"


def test_non_list_aud_rejected_when_unset(monkeypatch) -> None:
    token, client, settings = _rsa_and_token({"aud": 123})
    monkeypatch.setattr("app.auth._get_jwks_client", lambda s: client)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        verify_clerk_token(token, settings)
    assert exc.value.status_code == 401

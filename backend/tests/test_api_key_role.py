"""Unit tests for API-key role scoping."""

from uuid import uuid4

from app.auth import _api_key_role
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

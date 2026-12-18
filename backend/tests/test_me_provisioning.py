"""`/me` returns the authenticated GitHub user's identity and workspaces."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from app.auth import AuthPrincipal
from app.routers import workspaces


def test_me_returns_github_user_profile(monkeypatch):
    user = SimpleNamespace(
        id=uuid4(),
        email="octocat@example.com",
        github_user_id="42",
        github_login="octocat",
        avatar_url="https://avatars.githubusercontent.com/u/42",
    )

    monkeypatch.setattr(workspaces, "list_user_workspaces", lambda db, principal: [])

    principal = AuthPrincipal(
        user=user,
        is_internal=False,
        github_user_id="42",
        email="octocat@example.com",
        auth_method="session",
    )
    out = workspaces.me(principal, db=object())

    assert out.id == user.id
    assert out.github_user_id == "42"
    assert out.github_login == "octocat"
    assert out.avatar_url == "https://avatars.githubusercontent.com/u/42"
    assert out.email == "octocat@example.com"

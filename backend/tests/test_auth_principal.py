from app.auth import AuthPrincipal, github_oauth_configured
from app.config import Settings


def test_github_oauth_configured_false_by_default() -> None:
    s = Settings(github_client_id=None, github_client_secret=None)
    assert github_oauth_configured(s) is False


def test_github_oauth_configured_requires_both_credentials() -> None:
    assert (
        github_oauth_configured(Settings(github_client_id="id", github_client_secret=None)) is False
    )
    assert (
        github_oauth_configured(Settings(github_client_id=None, github_client_secret="secret"))
        is False
    )
    assert (
        github_oauth_configured(Settings(github_client_id="id", github_client_secret="secret"))
        is True
    )


def test_internal_principal() -> None:
    p = AuthPrincipal(user=None, is_internal=True, email="internal@local", auth_method="internal")
    assert p.user_id is None
    assert p.is_internal is True

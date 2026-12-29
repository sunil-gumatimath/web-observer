"""GitHub OAuth 2.0 (Authorization Code + PKCE + state) and session endpoints."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from typing import Annotated
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import sync_github_principal, verify_csrf_origin
from app.config import Settings, get_settings
from app.db import get_db
from app.rate_limit import limiter
from app.security.ssl_context import get_ssl_context
from app.services.crypto import derive_purpose_key
from app.services.sessions import create_session, revoke_session_by_token

logger = logging.getLogger(__name__)

Db = Annotated[Session, Depends(get_db)]

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

_OAUTH_STATE_COOKIE = "wo_oauth_state"
_OAUTH_STATE_TTL_SECONDS = 600
_OAUTH_STATE_PURPOSE = b"web-observer:oauth-state:v1"
_GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
_GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
_GITHUB_USER_URL = "https://api.github.com/user"
_GITHUB_EMAILS_URL = "https://api.github.com/user/emails"


def _safe_next_path(raw: str | None) -> str:
    """Allow only same-origin relative redirect paths (block open redirects)."""
    if not raw:
        return "/dashboard"
    candidate = raw.strip()
    if (
        not candidate.startswith("/")
        or candidate.startswith("//")
        or "\\" in candidate
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate)
    ):
        return "/dashboard"
    return candidate


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _sign_oauth_state(*, state: str, verifier: str, next_path: str) -> str:
    key = derive_purpose_key(_OAUTH_STATE_PURPOSE)
    now = int(time.time())
    payload = {
        "state": state,
        "verifier": verifier,
        "next": next_path,
        "iat": now,
        "exp": now + _OAUTH_STATE_TTL_SECONDS,
    }
    return jwt.encode(payload, key, algorithm="HS256")


def _verify_oauth_state(token: str) -> dict[str, str] | None:
    key = derive_purpose_key(_OAUTH_STATE_PURPOSE)
    try:
        payload = jwt.decode(token, key, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    state = payload.get("state")
    verifier = payload.get("verifier")
    next_path = payload.get("next")
    if not isinstance(state, str) or not isinstance(verifier, str):
        return None
    return {
        "state": state,
        "verifier": verifier,
        "next": _safe_next_path(next_path if isinstance(next_path, str) else None),
    }


def _sign_in_error_redirect(settings: Settings, error_code: str) -> RedirectResponse:
    url = f"{settings.resolved_frontend_url}/sign-in?{urlencode({'error': error_code})}"
    resp = RedirectResponse(
        url=url,
        status_code=302,
        headers={"Cache-Control": "private, no-store"},
    )
    resp.delete_cookie(
        key=_OAUTH_STATE_COOKIE,
        path="/api/v1/auth/github",
        domain=settings.session_cookie_domain,
    )
    return resp


def _select_github_email(
    *,
    github_user_id: str,
    github_login: str | None,
    emails_payload: object,
) -> tuple[str, bool]:
    """Pick the best verified GitHub email; otherwise fall back to noreply."""
    if isinstance(emails_payload, list):
        verified_primary: str | None = None
        verified_any: str | None = None
        for entry in emails_payload:
            if not isinstance(entry, dict):
                continue
            email = entry.get("email")
            if not isinstance(email, str) or not email.strip():
                continue
            if entry.get("verified") is True:
                cleaned = email.strip().lower()
                if entry.get("primary") is True:
                    verified_primary = cleaned
                    break
                if verified_any is None:
                    verified_any = cleaned
        if verified_primary:
            return verified_primary, True
        if verified_any:
            return verified_any, True

    safe_login = (github_login or "user").strip().lower().replace(" ", "") or "user"
    return f"{github_user_id}+{safe_login}@users.noreply.github.com", False


def _exchange_github_code(
    *,
    settings: Settings,
    code: str,
    code_verifier: str,
) -> str:
    # trust_env=False: this request carries the OAuth client secret, so proxy
    # settings from the environment must not intercept it.
    with httpx.Client(timeout=10.0, verify=get_ssl_context(), trust_env=False) as client:
        resp = client.post(
            _GITHUB_TOKEN_URL,
            headers={"Accept": "application/json"},
            data={
                "client_id": (settings.github_client_id or "").strip(),
                "client_secret": (settings.github_client_secret or "").strip(),
                "code": code,
                "redirect_uri": settings.resolved_github_redirect_uri,
                "code_verifier": code_verifier,
            },
        )
        resp.raise_for_status()
        data = resp.json()
    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise ValueError(f"GitHub token exchange missing access_token: {data.get('error')}")
    return access_token


def _fetch_github_identity(access_token: str) -> tuple[str, str | None, str | None, str, bool]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=10.0, verify=get_ssl_context(), trust_env=False) as client:
        profile_resp = client.get(_GITHUB_USER_URL, headers=headers)
        profile_resp.raise_for_status()
        profile = profile_resp.json()
        raw_id = profile.get("id")
        if raw_id is None:
            raise ValueError("GitHub profile missing id")
        github_user_id = str(raw_id)
        github_login = profile.get("login") if isinstance(profile.get("login"), str) else None
        avatar_url = (
            profile.get("avatar_url") if isinstance(profile.get("avatar_url"), str) else None
        )

        emails_payload: object = []
        emails_resp = client.get(_GITHUB_EMAILS_URL, headers=headers)
        if emails_resp.status_code == 200:
            emails_payload = emails_resp.json()

    email, email_verified = _select_github_email(
        github_user_id=github_user_id,
        github_login=github_login,
        emails_payload=emails_payload,
    )
    return github_user_id, github_login, avatar_url, email, email_verified


@router.get("/status")
@limiter.limit("60/minute")
def auth_status(request: Request, settings: Settings = Depends(get_settings)) -> dict[str, bool]:
    """Public capability check so the UI knows whether GitHub OAuth is configured."""
    return {"github_oauth_enabled": settings.github_oauth_configured}


@router.get("/github/login")
@limiter.limit("20/minute")
def github_login(
    request: Request,
    next: str | None = Query(default=None),
    settings: Settings = Depends(get_settings),
):
    if not settings.github_oauth_configured:
        return JSONResponse(
            status_code=503,
            content={"detail": "GitHub OAuth is not configured on this server"},
            headers={"Cache-Control": "private, no-store"},
        )

    next_path = _safe_next_path(next)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = _pkce_challenge(verifier)
    state_cookie = _sign_oauth_state(state=state, verifier=verifier, next_path=next_path)

    query = urlencode(
        {
            "client_id": (settings.github_client_id or "").strip(),
            "redirect_uri": settings.resolved_github_redirect_uri,
            "scope": "read:user user:email",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    resp = RedirectResponse(
        url=f"{_GITHUB_AUTHORIZE_URL}?{query}",
        status_code=302,
        headers={"Cache-Control": "private, no-store"},
    )
    resp.set_cookie(
        key=_OAUTH_STATE_COOKIE,
        value=state_cookie,
        max_age=_OAUTH_STATE_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.resolved_session_cookie_secure,
        path="/api/v1/auth/github",
        domain=settings.session_cookie_domain,
    )
    return resp


@router.get("/github/callback")
@limiter.limit("20/minute")
def github_callback(
    request: Request,
    db: Db,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    settings: Settings = Depends(get_settings),
):
    if not settings.github_oauth_configured:
        return _sign_in_error_redirect(settings, "oauth_not_configured")
    if error:
        safe_error = "".join(ch for ch in error if 32 <= ord(ch) < 127)[:64]
        logger.info("github_oauth_denied error=%s", safe_error)
        return _sign_in_error_redirect(settings, "oauth_denied")
    if not code or not state:
        return _sign_in_error_redirect(settings, "invalid_state")

    raw_state_cookie = request.cookies.get(_OAUTH_STATE_COOKIE)
    stored = _verify_oauth_state(raw_state_cookie) if raw_state_cookie else None
    if stored is None or not hmac.compare_digest(
        stored["state"].encode("utf-8"), state.encode("utf-8")
    ):
        return _sign_in_error_redirect(settings, "invalid_state")

    try:
        access_token = _exchange_github_code(
            settings=settings,
            code=code,
            code_verifier=stored["verifier"],
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("github_token_exchange_failed error=%s", exc)
        return _sign_in_error_redirect(settings, "token_exchange_failed")

    try:
        github_user_id, github_login, avatar_url, email, email_verified = _fetch_github_identity(
            access_token
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("github_profile_fetch_failed error=%s", exc)
        return _sign_in_error_redirect(settings, "profile_fetch_failed")

    try:
        user = sync_github_principal(
            db,
            github_user_id=github_user_id,
            email=email,
            email_verified=email_verified,
            github_login=github_login,
            avatar_url=avatar_url,
        )
    except HTTPException as exc:
        logger.warning("github_account_link_conflict detail=%s", exc.detail)
        return _sign_in_error_redirect(settings, "account_conflict")

    _sess, raw_session_token = create_session(
        db,
        user.id,
        ttl_days=settings.session_ttl_days,
    )
    db.commit()

    max_age = max(1, int(settings.session_ttl_days)) * 86400
    resp = RedirectResponse(
        url=f"{settings.resolved_frontend_url}{stored['next']}",
        status_code=302,
        headers={"Cache-Control": "private, no-store"},
    )
    resp.delete_cookie(
        key=_OAUTH_STATE_COOKIE,
        path="/api/v1/auth/github",
        domain=settings.session_cookie_domain,
    )
    resp.set_cookie(
        key=settings.session_cookie_name,
        value=raw_session_token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=settings.resolved_session_cookie_secure,
        path="/",
        domain=settings.session_cookie_domain,
    )
    return resp


@router.post("/logout")
@limiter.limit("30/minute")
def logout(
    request: Request,
    db: Db,
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    raw_token = request.cookies.get(settings.session_cookie_name)
    if raw_token:
        verify_csrf_origin(request, settings)
        revoke_session_by_token(db, raw_token)
        db.commit()

    resp = JSONResponse(
        content={"status": "ok"},
        headers={"Cache-Control": "private, no-store"},
    )
    resp.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        domain=settings.session_cookie_domain,
    )
    return resp

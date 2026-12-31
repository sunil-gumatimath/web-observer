import hmac
import logging
import math
import os
import secrets
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse, urlsplit

from dotenv import dotenv_values
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

# Values of APP_ENV that opt into relaxed development behaviour.
# Development mode is strictly opt-in: see ``Settings.is_development``.
_DEV_ENV_NAMES = frozenset({"development", "dev", "local", "test", "testing"})

#: Fields whose value in the OS environment silently wins over ``.env``.
#: Keys are fingerprinted in the warning; everything else is safe to print.
_SECRET_FIELDS = frozenset({"LLM_API_KEY", "TYPESAFE_API_KEY", "CONTEXT_DEV_API_KEY"})
_OVERRIDE_CHECKED_FIELDS = (
    "LLM_API_KEY",
    "LLM_MODEL",
    "LLM_API_BASE",
    "TYPESAFE_API_KEY",
    "TYPESAFE_MODEL",
    "TYPESAFE_API_BASE",
    "CONTEXT_DEV_API_KEY",
)


def _fingerprint(value: str) -> str:
    """Last four characters plus length — enough to tell two keys apart."""
    value = value.strip()
    return f"...{value[-4:]} (len {len(value)})"


def _warn_env_overrides(env_file: Path | None = None) -> list[str]:
    """Warn when an OS environment variable shadows a ``.env`` entry.

    pydantic-settings resolves constructor kwargs > OS environment > ``.env``,
    so a leftover ``LLM_API_KEY`` set with ``setx`` makes the ``.env`` value
    dead config. Without this warning the only symptom is "I rotated the key
    and nothing changed" — or worse, requests billed to an account you thought
    you had stopped using.

    Returns the names that were overridden, for tests.
    """
    path = Path(".env") if env_file is None else env_file
    if not path.is_file():
        return []
    try:
        file_values = dotenv_values(path)
    except OSError:  # unreadable file: not worth failing startup over
        return []

    overridden: list[str] = []
    for name in _OVERRIDE_CHECKED_FIELDS:
        env_value = (os.environ.get(name) or "").strip()
        file_value = (file_values.get(name) or "").strip()
        if not env_value or not file_value or env_value == file_value:
            continue
        overridden.append(name)
        shown_env = _fingerprint(env_value) if name in _SECRET_FIELDS else env_value
        shown_file = _fingerprint(file_value) if name in _SECRET_FIELDS else file_value
        logger.warning(
            "%s is set in the OS environment and overrides %s "
            "(using %s, ignoring %s). Unset the OS variable, or the .env "
            "value will never be used.",
            name,
            path.resolve(),
            shown_env,
            shown_file,
        )
    return overridden


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    log_level: str = "INFO"
    # Ephemeral per-process defaults are fine for local dev; production
    # MUST pin SECRET_KEY / INTERNAL_API_TOKEN via environment.
    secret_key: str = Field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    previous_secret_key: str | None = Field(default=None, repr=False)
    internal_api_token: str = Field(default_factory=lambda: secrets.token_urlsafe(24), repr=False)

    database_url: str = Field(
        default="postgresql+psycopg://monitor:monitor@localhost:5432/web_observer", repr=False
    )
    redis_url: str = Field(default="redis://localhost:6379/0", repr=False)

    default_timeout_seconds: int = 30
    default_max_response_bytes: int = 2_000_000
    http_user_agent: str = "WebObserver/0.1 (+https://example.com/bot; contact=ops@example.com)"

    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    # Canonical frontend origin (e.g. https://app.example.com or a fixed
    # https://*.vercel.app deployment). Merged into the CORS allow-list in
    # main._cors_origins(). Explicit values only — no regex wildcards.
    frontend_url: str | None = None

    # Scheduling fallback only, for monitors with no stored interval.
    # Per-workspace quotas (monitors, checks, browser checks, notifications,
    # AI tokens) come exclusively from the plan catalog in
    # ``app.services.plans``: they used to be configurable here as well, but
    # every real workspace resolves to a plan, so these settings silently had
    # no effect (#210).
    min_check_interval_minutes: int = 15

    # Domain reliability
    per_domain_rate_per_minute: int = 10
    per_domain_concurrency: int = 2
    circuit_failure_threshold: int = 5
    circuit_window_seconds: int = 300
    circuit_open_seconds: int = 600
    consecutive_failure_notify_threshold: int = 3
    # Do not enqueue another monitor_failure notification within this many
    # minutes of the previous one for the same monitor. 0 disables cooldown.
    failure_notify_cooldown_minutes: int = 60
    visual_ahash_threshold: int = 5  # hamming distance for visual "same" (legacy aHash path)
    # Hamming distance (out of 256 bits) for the DCT pHash path — the digest
    # used by new visual captures. 8/256 (~3%) flags a single rewritten
    # headline on a real page while staying bit-identical for an unchanged
    # page (measured distance 0 across separate browser launches).
    visual_phash_threshold: int = 8

    # Retention
    snapshot_retention_days: int = 30
    snapshot_object_retention_days: int = 90
    run_retention_days: int = 90
    # Change events are the alerts inbox. They are kept far longer than the
    # snapshots they point at, but not forever: an event pins its
    # ``new_snapshot`` row, so a monitor that changes often grew without bound.
    # 0 disables the purge (keep every event).
    change_event_retention_days: int = 365
    retention_poll_seconds: float = 21600.0

    # Storage: "local" (default, no MinIO) | "s3" | "auto"
    storage_backend: str = "local"
    local_storage_path: str = "./data/snapshots"
    s3_endpoint_url: str | None = None
    s3_access_key: str | None = Field(default=None, repr=False)
    s3_secret_key: str | None = Field(default=None, repr=False)
    s3_bucket: str = "monitor-snapshots"
    # Optional dedicated bucket for screenshot objects (public CDN via an R2
    # custom domain — see docs/guides/cloudflare-free-features.md §2). None =
    # screenshots live in the snapshot bucket and are served through the
    # public assets proxy endpoint.
    s3_screenshot_bucket: str | None = None
    s3_region: str = "auto"

    resend_api_key: str | None = Field(default=None, repr=False)
    # Use onboarding@resend.dev for testing; switch to your domain after Resend verifies it
    email_from: str = "onboarding@resend.dev"

    github_client_id: str | None = None
    github_client_secret: str | None = Field(default=None, repr=False)
    # Explicit callback URL registered in the GitHub OAuth App. When unset,
    # defaults to ``{FRONTEND_URL or first CORS origin}/api/v1/auth/github/callback``.
    github_redirect_uri: str | None = None
    session_cookie_name: str = "wo_session"
    session_ttl_days: int = 14
    session_cookie_domain: str | None = None
    # None = auto: Secure outside development, non-Secure in local HTTP dev.
    session_cookie_secure: bool | None = None
    sentry_dsn: str | None = Field(default=None, repr=False)

    # AI summaries (optional OpenAI-compatible API)
    ai_summaries_enabled: bool = True
    llm_api_key: str | None = Field(default=None, repr=False)
    llm_api_base: str = "https://api.sandbase.ai/v1"
    # Best live app-probed free SandBase model (2026-12-31); see model_catalog.py.
    llm_model: str = "deepseek/deepseek-v4.1-flash:free"
    # Comma-separated server-level fallback models tried in order after the
    # primary. Empty string asks the catalog for same-provider verified
    # models; "none" disables failover (primary only).
    llm_fallback_models: str = ""
    ai_max_diff_chars: int = 6000
    ai_max_output_tokens: int = 200
    ai_async_enrichment: bool = False  # if true, LLM runs in background worker
    ai_dedup_ttl_seconds: int = 600

    # TypeSafe AI Decisions API (System One / Jev decision model)
    typesafe_enabled: bool = False
    typesafe_api_key: str | None = Field(default=None, repr=False)
    typesafe_api_base: str = "https://api.typesafe.ai/v1"
    typesafe_model: str = "jev-latest"
    typesafe_noise_threshold: float = 0.70

    # Optional Context.dev provider: fetch failover + structured enrichment.
    # Empty string keeps every existing mode on its current fetch path.
    context_dev_api_key: str = Field(default="", repr=False)

    scheduler_poll_seconds: float = 5.0
    scheduler_batch_size: int = 50
    scheduler_jitter_seconds: int = 30
    digest_poll_seconds: float = 300.0
    # Per-user cap on user-created workspaces, so per-workspace quotas are not
    # multiplied by unlimited workspace creation. 0 disables the cap.
    max_workspaces_per_user: int = 5

    # Cloudflare URL Scanner / Radar (optional, Phase 9 "security_scan" mode).
    # A free API token with URL Scanner permissions
    # (My Profile -> API Tokens) unlocks the mode; empty = mode errors
    # cleanly at check time instead of failing at import.
    cloudflare_account_id: str | None = None
    cloudflare_urlscanner_token: str | None = Field(default=None, repr=False)

    @property
    def cors_origin_list(self) -> list[str]:
        """Explicit allowed origins parsed from ``CORS_ORIGINS`` + ``FRONTEND_URL``."""
        import re

        raw = (self.cors_origins or "").strip()
        frontend = (self.frontend_url or "").strip().rstrip("/")
        if "cors_origins" not in self.model_fields_set and not self.is_development and frontend:
            return [frontend]
        origins = (
            [norm for o in re.split(r"[,\s]+", raw) if (norm := o.strip().rstrip("/"))]
            if raw
            else []
        )
        if frontend and frontend not in origins:
            origins.append(frontend)
        return origins or ["http://localhost:3000", "http://127.0.0.1:3000"]

    @property
    def resolved_env(self) -> str:
        """Effective runtime environment name, failing closed to ``production``."""
        if self.is_development:
            return "development"
        if "app_env" in self.model_fields_set and self.app_env.strip():
            return self.app_env.strip().lower()
        return "production"

    @property
    def is_development(self) -> bool:
        """True only when APP_ENV was *explicitly* set to a development value.

        ``model_fields_set`` contains fields supplied by a real source (process
        env, ``.env``, or constructor kwargs) and excludes ones filled by
        ``default_factory``. Requiring an explicit ``APP_ENV`` means an unset
        variable is treated as production rather than development.

        This matters because every production guard below is skipped in
        development. Previously ``app_env`` defaulted to ``"development"``, so a
        production deploy that forgot to set ``APP_ENV`` silently disabled all
        of them and additionally ran ``Base.metadata.create_all()`` at startup.
        Failing closed means the mistake surfaces as a startup error naming the
        variable to set, instead of as silent schema drift months later.
        """
        if "app_env" not in self.model_fields_set:
            return False
        return self.app_env.strip().lower() in _DEV_ENV_NAMES

    @property
    def github_oauth_configured(self) -> bool:
        """True when both GitHub OAuth credentials are configured."""
        return bool(
            (self.github_client_id or "").strip() and (self.github_client_secret or "").strip()
        )

    @property
    def resolved_session_cookie_secure(self) -> bool:
        """Mark session cookies Secure outside development unless explicitly overridden."""
        if self.session_cookie_secure is not None:
            return bool(self.session_cookie_secure)
        return not self.is_development

    @property
    def resolved_frontend_url(self) -> str:
        """Canonical frontend base URL (no trailing slash) for OAuth redirects."""
        frontend = (self.frontend_url or "").strip().rstrip("/")
        if frontend:
            return frontend
        return self.cors_origin_list[0].rstrip("/")

    @property
    def resolved_github_redirect_uri(self) -> str:
        """GitHub OAuth callback URL sent during authorize & token exchange."""
        configured = (self.github_redirect_uri or "").strip()
        if configured:
            return configured
        return f"{self.resolved_frontend_url}/api/v1/auth/github/callback"

    @property
    def secret_is_ephemeral(self) -> bool:
        """True when SECRET_KEY fell back to the random per-process default."""
        return "secret_key" not in self.model_fields_set

    @property
    def internal_token_is_ephemeral(self) -> bool:
        """True when INTERNAL_API_TOKEN fell back to the random per-process default."""
        return "internal_api_token" not in self.model_fields_set


_DEV_INTERNAL_TOKEN = "dev-internal-token"


def _assert_browser_token_is_not_internal(settings: Settings) -> None:
    """Fail closed if an owner-equivalent token is bundled into the browser.

    ``NEXT_PUBLIC_*`` variables are inlined into the Next.js client bundle. If
    one of them equals the API's ``INTERNAL_API_TOKEN``, anyone who loads the
    page can read a credential that grants owner access to every workspace.
    The documented dev placeholder is exempt so local development still works.
    """
    token = (settings.internal_api_token or "").strip()
    if not token or token == _DEV_INTERNAL_TOKEN:
        return
    for name, value in os.environ.items():
        if not name.startswith("NEXT_PUBLIC_") or not value:
            continue
        # Compare bytes: compare_digest raises on non-ASCII str values, and a
        # unicode NEXT_PUBLIC_* value must not crash startup.
        if hmac.compare_digest(value.strip().encode(), token.encode()):
            raise RuntimeError(
                f"{name} is identical to INTERNAL_API_TOKEN. NEXT_PUBLIC_* values are "
                "bundled into the browser, so this would publish an owner-equivalent "
                "credential. Remove the variable from the frontend build environment."
            )


@lru_cache
def get_settings() -> Settings:
    _warn_env_overrides()
    settings = Settings()
    _assert_browser_token_is_not_internal(settings)
    if settings.scheduler_jitter_seconds < 0:
        raise RuntimeError("SCHEDULER_JITTER_SECONDS must be >= 0")
    if settings.scheduler_batch_size < 1:
        raise RuntimeError("SCHEDULER_BATCH_SIZE must be >= 1")
    if not (math.isfinite(settings.scheduler_poll_seconds) and settings.scheduler_poll_seconds > 0):
        raise RuntimeError("SCHEDULER_POLL_SECONDS must be a finite number > 0")
    if not (math.isfinite(settings.digest_poll_seconds) and settings.digest_poll_seconds > 0):
        raise RuntimeError("DIGEST_POLL_SECONDS must be a finite number > 0")
    if not (math.isfinite(settings.retention_poll_seconds) and settings.retention_poll_seconds > 0):
        raise RuntimeError("RETENTION_POLL_SECONDS must be a finite number > 0")

    if "app_env" not in settings.model_fields_set:
        # Not fatal on its own - every guard below still applies - but this is
        # the single most likely cause of a confusing production failure, so
        # make it loud.
        logger.warning(
            "APP_ENV is not set; assuming a non-development environment. "
            "Set APP_ENV=development for local/CI runs, or APP_ENV=production "
            "for deployed environments."
        )

    if settings.is_development:
        return settings

    if settings.secret_is_ephemeral:
        raise RuntimeError(
            "SECRET_KEY is not set. It must be pinned to a stable value outside "
            "development: it derives both the encryption key for workspace BYO "
            "secrets and the API-key HMAC, so a random per-process value makes "
            "every stored workspace key unreadable and invalidates every mtw_ "
            "API key on restart. Set SECRET_KEY in the environment."
        )
    if settings.secret_key == "change-me-in-production":
        raise RuntimeError("SECRET_KEY must be set to a non-default value outside development")
    if len(settings.secret_key.strip()) < 32:
        raise RuntimeError(
            "SECRET_KEY must be at least 32 characters outside development "
            "(if rotating an existing shorter key, set the old value in PREVIOUS_SECRET_KEY)"
        )
    if settings.internal_token_is_ephemeral:
        raise RuntimeError(
            "INTERNAL_API_TOKEN is not set. It grants owner-equivalent access to "
            "every workspace (including /internal/seed), so a random per-process "
            "value is not acceptable outside development. "
            "Set INTERNAL_API_TOKEN in the environment."
        )
    # An empty/whitespace-only token is a full auth bypass: the auth dependency
    # compares the (absent) header against the configured token with
    # hmac.compare_digest, so "" == "" would authenticate every unauthenticated
    # request as an internal owner. Reject it at startup, before any request.
    if not settings.internal_api_token.strip():
        raise RuntimeError(
            "INTERNAL_API_TOKEN is empty. It grants owner-equivalent access to "
            "every workspace, so an empty value disables authentication entirely. "
            "Set it to a real secret."
        )
    if settings.internal_api_token.strip() == _DEV_INTERNAL_TOKEN:
        raise RuntimeError(
            "INTERNAL_API_TOKEN must be set to a non-default value outside development"
        )
    if len(settings.internal_api_token.strip()) < 32:
        raise RuntimeError("INTERNAL_API_TOKEN must be at least 32 characters outside development")
    if "*" in settings.cors_origin_list:
        raise RuntimeError(
            "CORS_ORIGINS must not contain '*' when credentials are allowed outside development"
        )
    backend = (settings.storage_backend or "local").strip().lower()
    # Match storage._use_local(): any non-"local" backend routes to S3 when an
    # endpoint is configured (or unconditionally when backend == "s3").
    uses_s3 = backend != "local" and (backend == "s3" or bool(settings.s3_endpoint_url))
    if uses_s3:
        if settings.s3_access_key == "minioadmin" or settings.s3_secret_key == "minioadmin":
            raise RuntimeError(
                "S3 credentials must not use the minioadmin dev default outside development"
            )
        if settings.s3_endpoint_url and (
            not (settings.s3_access_key or "").strip() or not (settings.s3_secret_key or "").strip()
        ):
            raise RuntimeError(
                "S3_ACCESS_KEY and S3_SECRET_KEY must be set when S3_ENDPOINT_URL is configured outside development"
            )
    if not settings.github_oauth_configured:
        raise RuntimeError(
            "GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET are required outside development: "
            "the browser UI has no other sign-in path."
        )
    frontend = settings.resolved_frontend_url
    try:
        parsed_frontend = urlparse(frontend)
        frontend_parts = urlsplit(frontend)
        explicit_redirect = (settings.github_redirect_uri or "").strip()
        redirect_parts = urlsplit(explicit_redirect) if explicit_redirect else None
    except ValueError as exc:
        raise RuntimeError(
            f"FRONTEND_URL or GITHUB_REDIRECT_URI is not a valid URL ({exc}). "
            "Check for an unclosed IPv6 bracket or a missing host."
        ) from exc
    if parsed_frontend.scheme.lower() != "https" or not parsed_frontend.netloc:
        raise RuntimeError(
            f"FRONTEND_URL must be an https:// URL outside development (got {frontend!r})"
        )
    if settings.session_cookie_secure is False:
        raise RuntimeError("SESSION_COOKIE_SECURE=false is not allowed outside development")
    if not 1 <= settings.session_ttl_days <= 90:
        raise RuntimeError("SESSION_TTL_DAYS must be between 1 and 90 outside development")
    if redirect_parts is not None and (
        redirect_parts.scheme.lower(),
        redirect_parts.netloc.lower(),
    ) != (
        frontend_parts.scheme.lower(),
        frontend_parts.netloc.lower(),
    ):
        raise RuntimeError(
            "GITHUB_REDIRECT_URI must be same-origin with FRONTEND_URL: the OAuth "
            "state cookie is SameSite=Lax and is not sent on cross-site callbacks, "
            "so split-origin deployments cannot complete login. Serve the API and "
            "UI from one origin, or remove GITHUB_REDIRECT_URI."
        )
    return settings

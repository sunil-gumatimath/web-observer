from __future__ import annotations

import enum
import json
import uuid
from datetime import datetime
from typing import Any

# pi-lens-ignore: python-hallucinated-import - valid SQLAlchemy imports; rule NAME regex misfires
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.db import Base

_uuid = uuid.uuid4


class MonitorMode(enum.StrEnum):
    """What a monitor extracts from its URL on every check.

    ``PAGE_CONTENT``  whole page rendered to markdown; line-level unified diff.
    ``SITE_LINKS``    sitemap URL inventory (+/- URLs); fetched over plain HTTP.
    ``PRODUCT_PRICE`` first price-like token normalized to e.g. ``USD 19.99``.
    ``LIST_ITEMS``    CSS-selector list items as ``[text](href)``; set diff.
    ``JSON_FIELD``    single value addressed by a JSONPath-style query
                      (e.g. ``$.data.price``); the URL must return JSON.
    ``RSS_FEED``      RSS/Atom feed item list; diff on GUID/link.
    ``README``        GitHub repo README.md markdown; tracks doc changes.
    ``VISUAL``        full-page screenshot compared by perceptual aHash distance.
    ``SECURITY_SCAN`` Cloudflare URL Scanner verdict/technology inventory;
                      diffed like a set of items (malicious flag, categories,
                      tech stack, certificate facts).
    ``HTML_META``     Stable code-level facts: title, allow-listed meta tags,
                      canonical/alternate links, JSON-LD types and external
                      script URLs; diffed like a set of items.
    """

    PAGE_CONTENT = "page_content"
    SITE_LINKS = "site_links"
    PRODUCT_PRICE = "product_price"
    LIST_ITEMS = "list_items"
    JSON_FIELD = "json_field"
    RSS_FEED = "rss_feed"
    README = "readme"
    VISUAL = "visual"
    SECURITY_SCAN = "security_scan"
    HTML_META = "html_meta"


# Single source of truth for valid mode strings. API schemas, bulk import,
# and the pipeline all validate against this — never inline a local tuple.
MONITOR_MODES: tuple[str, ...] = tuple(m.value for m in MonitorMode)

# Modes whose normalized content is a list of items ("- [text](href)" lines).
# They are diffed item-by-item (added / removed) instead of line-by-line.
LIST_DIFF_MODES: frozenset[str] = frozenset(
    (
        MonitorMode.SITE_LINKS.value,
        MonitorMode.LIST_ITEMS.value,
        MonitorMode.RSS_FEED.value,
        MonitorMode.SECURITY_SCAN.value,
        MonitorMode.HTML_META.value,
    )
)

# Modes that are always fetched over plain HTTP (site over sitemap/feed/API)
# or that do their rendering on Cloudflare's edge (URL Scanner). Playwright
# would snapshot the wrong content for them, so js_required is rejected at the
# API layer and the workers bounce them back onto the HTTP queue as defense
# in depth.
PLAIN_HTTP_MODES: frozenset[str] = frozenset(
    (
        MonitorMode.SITE_LINKS.value,
        MonitorMode.RSS_FEED.value,
        MonitorMode.README.value,
        MonitorMode.SECURITY_SCAN.value,
        MonitorMode.HTML_META.value,
    )
)


def needs_browser(monitor: Any) -> bool:
    """True when this monitor's checks must run on the browser (Playwright) queue.

    The mode decides first, the flag second. ``js_required`` only means
    something for a mode whose fetch actually renders the page: a monitor whose
    mode is in :data:`PLAIN_HTTP_MODES` is fetched over plain HTTP by its
    worker whatever the stored flag says, so routing it to ``browser_checks``
    would only bounce it back to ``http_checks`` — one wasted round trip per
    run, and (on a row written before the API rejected the combination) an
    idle Playwright launch charged against the browser quota.

    Every routing decision derives from this helper instead of testing
    ``js_required`` inline, so the queue, the worker bounce and the reaper's
    browser grace window cannot disagree.
    """
    mode = getattr(monitor, "mode", None)
    if mode in PLAIN_HTTP_MODES:
        return False
    if mode == MonitorMode.VISUAL.value:
        return True
    return bool(getattr(monitor, "js_required", False))


# List modes where an empty item list is a legitimate, readable result
# ("everything was removed") rather than a broken extraction: a list_items
# selector that matches nothing, a site_links sitemap that parses with no
# <loc> left, an rss_feed that parses but publishes zero entries. Once a
# baseline exists these are reported as changes; with no baseline they stay
# failures, because there is nothing established to differ from.
EMPTY_LIST_IS_CHANGE_MODES: frozenset[str] = frozenset(
    (
        MonitorMode.LIST_ITEMS.value,
        MonitorMode.SITE_LINKS.value,
        MonitorMode.RSS_FEED.value,
    )
)

# Modes that extract a single numeric value — they get a value-history chart
# and numeric thresholds.
VALUE_MODES: frozenset[str] = frozenset(
    (
        MonitorMode.PRODUCT_PRICE.value,
        MonitorMode.JSON_FIELD.value,
    )
)


class RunStatus(enum.StrEnum):
    SCHEDULED = "scheduled"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


class OutboxStatus(enum.StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    SENT = "sent"
    FAILED = "failed"


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    github_user_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    github_login: Mapped[str | None] = mapped_column(String(100), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    memberships: Mapped[list[WorkspaceMember]] = relationship(back_populates="user")
    sessions: Mapped[list[UserSession]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="sessions")


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    digest_cadence: Mapped[str] = mapped_column(String(16), nullable=False, default="none")
    # none | daily | weekly
    digest_hour_utc: Mapped[int] = mapped_column(Integer, nullable=False, default=14)
    ai_summaries_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # free | pro | business | enterprise
    plan: Mapped[str] = mapped_column(String(32), nullable=False, default="free")
    plan_status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    stripe_customer_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Per-account (bring-your-own) integration keys. When set they override the
    # server-managed defaults below (webdog.ai-style "managed or self-serve").
    llm_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    llm_api_base: Mapped[str | None] = mapped_column(Text, nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    resend_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_from: Mapped[str | None] = mapped_column(String(320), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    members: Mapped[list[WorkspaceMember]] = relationship(back_populates="workspace")
    monitors: Mapped[list[Monitor]] = relationship(back_populates="workspace")


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", name="uq_workspace_user"),
        Index("ix_workspace_members_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="viewer")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    workspace: Mapped[Workspace] = relationship(back_populates="members")
    user: Mapped[User] = relationship(back_populates="memberships")


class Monitor(Base):
    __tablename__ = "monitors"
    __table_args__ = (
        Index("ix_monitors_enabled_next_run", "enabled", "next_run_at"),
        Index("ix_monitors_lease_expires_at", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=MonitorMode.PAGE_CONTENT.value,
    )
    css_selector: Mapped[str | None] = mapped_column(Text, nullable=True)
    wait_selector: Mapped[str | None] = mapped_column(Text, nullable=True)
    http_method: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="GET", default="GET"
    )
    request_headers_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    schedule_interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    max_response_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=2_000_000)
    js_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    watch_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    semantic_trigger: Mapped[str | None] = mapped_column(Text, nullable=True)
    ignore_selectors: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    ignore_regexes: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    # Conditional alert config (JSONB): thresholds, regex, selective alerting.
    # Examples: {"price_below": 99.99, "percent_change": 5, "regex_must_match": "in stock",
    #            "min_diff_chars": 100, "list_min_added": 1}
    alert_config: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Free-form fleet organization labels (e.g. ["pricing", "competitors"]).
    # Null = untagged. Normalized (lowercase, unique) at the API layer.
    tags: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # webdog.ai-style brand-aware dashboard info (auto-filled on add):
    # {title, description, logo_url, hero_url} with URLs pointing at our storage.
    brand: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Capture a page screenshot on every check and attach it to change alerts.
    screenshots_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consecutive_unchanged: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    base_interval_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    workspace: Mapped[Workspace] = relationship(back_populates="monitors")
    runs: Mapped[list[MonitorRun]] = relationship(back_populates="monitor")

    def set_request_headers(self, headers: dict[str, str] | None) -> None:
        """Encrypt and persist custom request headers, or clear when None/empty."""
        if not headers:
            self.request_headers_ciphertext = None
            return
        from app.services.crypto import encrypt_secret

        self.request_headers_ciphertext = encrypt_secret(json.dumps(headers, sort_keys=True))

    def get_request_headers(self) -> dict[str, str] | None:
        """Decrypt custom request headers for outbound HTTP execution (internal only)."""
        cipher = getattr(self, "request_headers_ciphertext", None)
        if not cipher:
            return None
        from app.services.crypto import decrypt_secret

        raw = decrypt_secret(cipher)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(parsed, dict):
            return None
        return {str(k): str(v) for k, v in parsed.items() if isinstance(k, str)}

    @property
    def configured_header_names(self) -> list[str] | None:
        """Public metadata: sorted header names without secret values."""
        headers = self.get_request_headers()
        if not headers:
            return None
        return sorted(headers.keys())


class MonitorConfigVersion(Base):
    __tablename__ = "monitor_config_versions"
    __table_args__ = (UniqueConstraint("monitor_id", "version", name="uq_monitor_version"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    css_selector: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MonitorRun(Base):
    __tablename__ = "monitor_runs"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_monitor_run_idempotency"),
        Index("ix_monitor_runs_monitor_created", "monitor_id", "created_at"),
        Index("ix_monitor_runs_workspace_created", "workspace_id", "created_at"),
        Index("ix_monitor_runs_created_at", "created_at"),
        Index("ix_monitor_runs_monitor_status", "monitor_id", "status"),
        Index("ix_monitor_runs_snapshot_id", "snapshot_id"),
        Index(
            "ix_monitor_runs_config_status_finished",
            "monitor_id",
            "config_version",
            "status",
            "finished_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("monitors.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=RunStatus.SCHEDULED.value,
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="SET NULL"), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    quota_reserved: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    monitor: Mapped[Monitor] = relationship(back_populates="runs")


class Snapshot(Base):
    __tablename__ = "snapshots"
    __table_args__ = (
        Index("ix_snapshots_monitor_created", "monitor_id", "created_at"),
        Index("ix_snapshots_created_at", "created_at"),
        Index("ix_snapshots_run_id", "run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        # use_alter: monitor_runs.snapshot_id already points back at
        # snapshots.id, so the two tables are mutually dependent and the
        # constraint has to be added with ALTER TABLE after both exist.
        #
        # The constraint MUST carry the same name the Alembic migration uses
        # (010_add_missing_foreign_keys). An unnamed use_alter FK cannot be
        # dropped, so `Base.metadata.drop_all()` raises "Can't emit DROP
        # CONSTRAINT ... it has no name" and the test fixtures break.
        ForeignKey(
            "monitor_runs.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_snapshots_run_id_monitor_runs",
        ),
        nullable=True,
    )
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    normalized_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    parsed_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    parsed_value_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    raw_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    text_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    byte_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChangeEvent(Base):
    __tablename__ = "change_events"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_change_event_run"),
        Index("ix_change_events_monitor_created", "monitor_id", "created_at"),
        Index("ix_change_events_workspace_created", "workspace_id", "created_at"),
        Index(
            "ix_change_events_workspace_noise_read_created",
            "workspace_id",
            "is_noise",
            "is_read",
            "created_at",
        ),
        Index("ix_change_events_created_at", "created_at"),
        Index("ix_change_events_previous_snapshot_id", "previous_snapshot_id"),
        Index("ix_change_events_new_snapshot_id", "new_snapshot_id"),
        Index(
            "ix_change_events_ai_pending_created",
            "created_at",
            postgresql_where=text("ai_enrichment_pending IS TRUE AND is_noise IS FALSE"),
            sqlite_where=text("ai_enrichment_pending = 1 AND is_noise = 0"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("monitors.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        # SET NULL (not CASCADE): the run purge in retention deletes runs
        # older than 90 days, and the change event IS the inbox history —
        # deleting the run must detach the event from its run, never delete
        # it. The unique constraint uq_change_event_run allows multiple
        # NULLs, and current events keep their run_id for traceability.
        UUID(as_uuid=True),
        ForeignKey("monitor_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    previous_snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="SET NULL"), nullable=True
    )
    new_snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False
    )
    previous_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    new_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    diff_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_enrichment_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    ai_enrichment_claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    change_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    impact: Mapped[str | None] = mapped_column(String(32), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_noise: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class NotificationChannel(Base):
    __tablename__ = "notification_channels"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "type",
            "address",
            name="uq_notification_channel_ws_type_addr",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    type: Mapped[str] = mapped_column(String(32), nullable=False, default="email")
    address: Mapped[str] = mapped_column(String(320), nullable=False)  # email or webhook URL
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class NotificationOutbox(Base):
    __tablename__ = "notification_outbox"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_outbox_idempotency"),
        Index("ix_outbox_status_available", "status", "available_at"),
        # Deleting a change event (retention, or a monitor/workspace cascade)
        # applies ON DELETE SET NULL to every outbox row pointing at it;
        # without this index that is a sequential scan of the outbox per event.
        Index("ix_notification_outbox_change_event_id", "change_event_id"),
        Index("ix_notification_outbox_workspace_id", "workspace_id"),
        Index("ix_notification_outbox_channel_id", "channel_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    change_event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("change_events.id", ondelete="SET NULL"), nullable=True
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notification_channels.id", ondelete="CASCADE"),
        nullable=False,
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=OutboxStatus.PENDING.value,
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class NotificationDelivery(Base):
    __tablename__ = "notification_deliveries"
    __table_args__ = (
        Index("ix_notification_deliveries_outbox_id", "outbox_id"),
        Index("ix_notification_deliveries_channel_id", "channel_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    outbox_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("notification_outbox.id", ondelete="CASCADE"), nullable=False
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notification_channels.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UsageCounter(Base):
    __tablename__ = "usage_counters"
    __table_args__ = (
        UniqueConstraint("workspace_id", "period_start", name="uq_usage_workspace_period"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    checks_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notifications_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    storage_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    ai_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (Index("ix_api_keys_created_by_user_id", "created_by_user_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    key_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    # Workspace RBAC role this key acts as. Defaults to least-privilege
    # "viewer"; existing rows retain their stored role (new keys may opt into
    # "member" or "admin").
    role: Mapped[str] = mapped_column(
        String(32), nullable=False, default="viewer", server_default="viewer"
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_workspace_created", "workspace_id", "created_at"),
        Index("ix_audit_logs_actor_user_id", "actor_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    actor_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ShareLink(Base):
    """Public read-only share link for a single monitor (webdog.ai-style).

    Only the hashed token is stored; the opaque token is shown in the share URL.
    """

    __tablename__ = "share_links"
    __table_args__ = (Index("ix_share_links_created_by_user_id", "created_by_user_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    token_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkspaceInvite(Base):
    """Expiring, multi-use team invite link (webdog.ai-style).

    Only the hashed token is stored; the opaque token is shown in the invite URL.
    """

    __tablename__ = "workspace_invites"
    __table_args__ = (Index("ix_workspace_invites_created_by_user_id", "created_by_user_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    token_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="member")
    max_uses: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WebhookEndpoint(Base):
    __tablename__ = "webhook_endpoints"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    url: Mapped[str] = mapped_column(Text, nullable=False)
    # Fernet ciphertext (~120+ chars with scheme prefix) exceeds the old
    # VARCHAR(128); Text fits it. Values are encrypted at rest via the
    # validator below; legacy plaintext rows remain readable (dual-read).
    secret: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @validates("secret")
    def _encrypt_secret_at_rest(self, _key: str, value: str) -> str:
        # Encrypt plaintext webhook secrets on every Python-side write
        # (covers the create path without touching its router). Already
        # encrypted values pass through; legacy rows re-encrypt on next
        # write. Validators do not fire on DB load, so reads are unaffected.
        # Lazy import avoids a module-level cycle with services.
        if value:
            from app.services.crypto import encrypt_secret, is_encrypted

            if not is_encrypted(value):
                return encrypt_secret(value)
        return value


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        Index("ix_webhook_deliveries_status", "status"),
        Index("ix_webhook_deliveries_endpoint_id", "endpoint_id"),
        Index("ix_webhook_deliveries_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("webhook_endpoints.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

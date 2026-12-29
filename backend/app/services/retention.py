"""Snapshot and run retention cleanup."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, or_, select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import ChangeEvent, Monitor, MonitorRun, Snapshot, UserSession
from app.services import storage as _storage
from app.services.storage import delete_object, object_exists

logger = logging.getLogger(__name__)

_RETENTION_BATCH_SIZE = 1000
_IN_CHUNK_SIZE = 500


@dataclass
class RetentionResult:
    snapshots_deleted: int
    runs_deleted: int
    objects_deleted: int
    events_deleted: int = 0


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _delete_objects_batch(keys: list[str]) -> set[str]:
    """Delete storage objects for *keys*, batching S3 ``delete_objects`` calls where supported.

    Returns the set of keys that were deleted (did not fail). Falls back to
    sequential ``delete_object`` when local storage is active, when
    ``retention.delete_object`` is monkeypatched in tests, or when the S3
    client does not support ``delete_objects`` or raises an error.
    """
    unique_keys = list(dict.fromkeys(k for k in keys if k))
    if not unique_keys:
        return set()

    if delete_object is not _storage.delete_object or _storage._use_local():
        return {k for k in unique_keys if delete_object(k) is not False}

    from botocore.exceptions import BotoCoreError, ClientError

    client = _storage._client()
    delete_objects_fn = getattr(client, "delete_objects", None)
    if not callable(delete_objects_fn):
        return {k for k in unique_keys if delete_object(k) is not False}

    by_bucket: dict[str, list[str]] = {}
    for key in unique_keys:
        by_bucket.setdefault(_storage._bucket_for(key), []).append(key)

    deleted: set[str] = set()
    for bucket, bucket_keys in by_bucket.items():
        for i in range(0, len(bucket_keys), _RETENTION_BATCH_SIZE):
            chunk = bucket_keys[i : i + _RETENTION_BATCH_SIZE]
            try:
                resp = delete_objects_fn(
                    Bucket=bucket,
                    Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": False},
                )
            except (BotoCoreError, ClientError, NotImplementedError, AttributeError) as exc:
                logger.warning(
                    "storage_batch_delete_failed bucket=%s count=%s error=%s",
                    bucket,
                    len(chunk),
                    exc,
                )
                for key in chunk:
                    if delete_object(key) is not False:
                        deleted.add(key)
                continue

            failed: set[str] = set()
            if isinstance(resp, dict):
                for err in resp.get("Errors") or []:
                    if isinstance(err, dict) and isinstance(err.get("Key"), str):
                        failed.add(err["Key"])
                        logger.warning(
                            "storage_delete_failed key=%s code=%s message=%s",
                            err["Key"],
                            err.get("Code"),
                            err.get("Message"),
                        )
            for key in chunk:
                if key not in failed:
                    deleted.add(key)
    return deleted


def _delete_snapshots_orm(db: Any, batch_snaps: list[Snapshot]) -> None:
    """ORM fallback for non-Session test doubles."""
    for snap in batch_snaps:
        for run in db.scalars(select(MonitorRun).where(MonitorRun.snapshot_id == snap.id)).all():
            run.snapshot_id = None
        for ce in db.scalars(
            select(ChangeEvent).where(ChangeEvent.previous_snapshot_id == snap.id)
        ).all():
            ce.previous_snapshot_id = None
        db.delete(snap)


def _safe_object_exists(key: str) -> bool | None:
    """Return True/False when known, or None when object_exists raises."""
    try:
        return bool(object_exists(key))
    except Exception as exc:  # noqa: BLE001 - treat unknown state conservatively
        logger.warning("retention_object_exists_failed key=%s error=%s", key, exc)
        return None


def _latest_succeeded_runs_subquery(workspace_id: uuid.UUID | None):
    ranked = (
        select(
            MonitorRun.id.label("run_id"),
            MonitorRun.snapshot_id.label("snapshot_id"),
            func.row_number()
            .over(
                partition_by=(MonitorRun.monitor_id, MonitorRun.config_version),
                order_by=(
                    func.coalesce(MonitorRun.finished_at, MonitorRun.created_at).desc(),
                    MonitorRun.id.desc(),
                ),
            )
            .label("rn"),
        )
        .join(
            Monitor,
            (Monitor.id == MonitorRun.monitor_id)
            & (Monitor.config_version == MonitorRun.config_version),
        )
        .where(MonitorRun.status == "succeeded")
    )
    if workspace_id is not None:
        ranked = ranked.where(MonitorRun.workspace_id == workspace_id)
    return ranked.subquery()


def _delete_runs_orm(
    db: Any,
    *,
    run_cutoff: datetime,
    workspace_id: uuid.UUID | None,
) -> tuple[int, int]:
    """ORM fallback for MonitorRun retention on non-Session test doubles."""
    run_q = (
        select(MonitorRun)
        .where(
            MonitorRun.created_at < run_cutoff,
            MonitorRun.status.in_(["succeeded", "failed", "cancelled", "skipped"]),
        )
        .limit(_RETENTION_BATCH_SIZE)
    )
    if workspace_id is not None:
        run_q = run_q.where(MonitorRun.workspace_id == workspace_id)
    old_runs_orm = list(db.scalars(run_q).all())
    screenshot_keys: list[str] = []
    deletable_runs: list[Any] = []
    for run in old_runs_orm:
        run_id = getattr(run, "id", None)
        monitor_id = getattr(run, "monitor_id", None)
        unknown_obj = False
        run_keys: list[str] = []
        if run_id is not None and monitor_id is not None:
            for suffix in (".png", ".diff.png"):
                screenshot_key = f"screenshots/{monitor_id}/{run_id}{suffix}"
                exists = _safe_object_exists(screenshot_key)
                if exists is None:
                    unknown_obj = True
                elif exists:
                    run_keys.append(screenshot_key)
        if unknown_obj:
            continue
        screenshot_keys.extend(run_keys)
        deletable_runs.append(run)
    deleted_ok = _delete_objects_batch(screenshot_keys)
    for run in deletable_runs:
        db.delete(run)
    return len(deletable_runs), sum(1 for k in screenshot_keys if k in deleted_ok)


def purge_expired_snapshots(
    db: Session,
    *,
    now: datetime | None = None,
    workspace_id: uuid.UUID | None = None,
) -> RetentionResult:
    """Delete snapshots older than retention window (and raw objects).

    Change events are inbox history: ``ChangeEvent.new_snapshot_id`` is
    NOT NULL with ON DELETE CASCADE, so deleting a snapshot it points at
    would destroy the event. Snapshots still referenced as ``new_snapshot``
    are therefore *kept* (event and DB preview survive intact); once past
    ``snapshot_object_retention_days`` their large storage objects are still
    reclaimed so storage does not grow unboundedly.

    Events themselves are bounded by ``change_event_retention_days`` (default
    365, 0 = keep forever) and are purged *before* the snapshot query, so the
    snapshots they pinned become reclaimable in the same pass. Without it the
    one row that grows forever was the one the product exists to produce.
    """
    settings = get_settings()
    now = now or datetime.now(UTC)
    snapshot_cutoff = now - timedelta(days=settings.snapshot_retention_days)
    object_retention_days = int(
        getattr(
            settings,
            "snapshot_object_retention_days",
            max(settings.snapshot_retention_days, 90),
        )
    )
    object_cutoff = now - timedelta(days=object_retention_days)
    run_cutoff = now - timedelta(days=settings.run_retention_days)

    # Change events first. An event pins its ``new_snapshot`` row (NOT NULL,
    # ON DELETE CASCADE), so while the event exists the snapshot can only be
    # kept — which is why a busy monitor used to hold one snapshot row per
    # change forever while every unchanged run's snapshot was deleted. Purging
    # events past ``change_event_retention_days`` (0 = keep forever) here lets
    # the snapshot query below reclaim the rows they were pinning in the same
    # pass, with no second policy to keep in sync.
    events_deleted = 0
    use_bulk = isinstance(db, Session)
    event_retention_days = int(getattr(settings, "change_event_retention_days", 0) or 0)
    if event_retention_days > 0:
        event_cutoff = now - timedelta(days=event_retention_days)
        if use_bulk:
            while True:
                ev_ids_q = (
                    select(ChangeEvent.id)
                    .where(ChangeEvent.created_at < event_cutoff)
                    .limit(_RETENTION_BATCH_SIZE)
                )
                if workspace_id is not None:
                    ev_ids_q = ev_ids_q.where(ChangeEvent.workspace_id == workspace_id)
                ev_ids = list(db.scalars(ev_ids_q).all())
                if not ev_ids:
                    break
                deleted = db.execute(
                    sa_delete(ChangeEvent)
                    .where(ChangeEvent.id.in_(ev_ids))
                    .execution_options(synchronize_session=False)
                )
                events_deleted += int(getattr(deleted, "rowcount", 0) or 0)
                db.commit()
                if len(ev_ids) < _RETENTION_BATCH_SIZE:
                    break
        else:
            event_q = sa_delete(ChangeEvent).where(ChangeEvent.created_at < event_cutoff)
            if workspace_id is not None:
                event_q = event_q.where(ChangeEvent.workspace_id == workspace_id)
            deleted = db.execute(event_q.execution_options(synchronize_session=False))
            events_deleted = int(getattr(deleted, "rowcount", 0) or 0)
        if events_deleted:
            logger.info("retention_change_events_deleted count=%s", events_deleted)

    skipped_referenced = 0
    objects_deleted = 0
    snapshots_deleted = 0

    # Paginate snapshots in bounded batches via keyset (created_at, id) so
    # referenced snapshots that remain in the table never stall progress.
    last_created_at: datetime | None = None
    last_id: uuid.UUID | None = None
    latest_snap_subq = _latest_succeeded_runs_subquery(workspace_id) if use_bulk else None
    while True:
        snap_q = (
            select(Snapshot)
            .where(Snapshot.created_at < snapshot_cutoff)
            .order_by(Snapshot.created_at.asc(), Snapshot.id.asc())
            .limit(_RETENTION_BATCH_SIZE)
        )
        if latest_snap_subq is not None:
            snap_q = snap_q.where(
                Snapshot.id.not_in(
                    select(latest_snap_subq.c.snapshot_id).where(
                        latest_snap_subq.c.rn == 1,
                        latest_snap_subq.c.snapshot_id.is_not(None),
                    )
                )
            )
        if workspace_id is not None:
            snap_q = snap_q.where(Snapshot.workspace_id == workspace_id)
        if last_created_at is not None and last_id is not None:
            snap_q = snap_q.where(
                (Snapshot.created_at > last_created_at)
                | ((Snapshot.created_at == last_created_at) & (Snapshot.id > last_id))
            )

        batch_snaps = list(db.scalars(snap_q).all())
        if not batch_snaps:
            break

        last_snap = batch_snaps[-1]
        last_created_at = getattr(last_snap, "created_at", None)
        last_id = getattr(last_snap, "id", None)

        # Snapshots referenced by a change event must survive: the event's
        # new_snapshot_id cannot be nulled (NOT NULL) and the FK cascades, so
        # purging them would silently delete inbox history.
        referenced: set[Any] = set()
        for i in range(0, len(batch_snaps), _IN_CHUNK_SIZE):
            batch_ids = [snap.id for snap in batch_snaps[i : i + _IN_CHUNK_SIZE]]
            referenced.update(
                db.scalars(
                    select(ChangeEvent.new_snapshot_id).where(
                        ChangeEvent.new_snapshot_id.in_(batch_ids)
                    )
                ).all()
            )

        purged: list[Snapshot] = []
        referenced_cleared = False
        candidate_keys: list[str] = []
        snap_keys: list[tuple[Snapshot, str | None, str | None, list[str], bool]] = []
        failed_snap_ids: set[Any] = set()
        for snap in batch_snaps:
            is_ref = snap.id in referenced
            if is_ref:
                skipped_referenced += 1
                created_at = _as_utc(getattr(snap, "created_at", None))
                if created_at is None or created_at >= object_cutoff:
                    logger.info("retention_keep_referenced_snapshot snapshot_id=%s", snap.id)
                    continue
            else:
                purged.append(snap)

            # Raw HTML snapshot, normalized-text object, and (when present) the
            # screenshot + diff overlay for this run all live in object storage
            # under different keys — purge all of them so retention actually frees space.
            raw_key = snap.raw_object_key or None
            text_key = snap.text_object_key or None
            shot_keys: list[str] = []
            head_failed = False
            if snap.run_id:
                for suffix in (".png", ".diff.png"):
                    cand_shot = f"screenshots/{snap.monitor_id}/{snap.run_id}{suffix}"
                    exists = _safe_object_exists(cand_shot)
                    if exists is None:
                        head_failed = True
                    elif exists:
                        shot_keys.append(cand_shot)
            if head_failed:
                failed_snap_ids.add(snap.id)
                continue
            for k in (raw_key, text_key, *shot_keys):
                if k:
                    candidate_keys.append(k)
            snap_keys.append((snap, raw_key, text_key, shot_keys, is_ref))

        deleted_ok = _delete_objects_batch(candidate_keys)
        for snap, raw_key, text_key, shot_keys, clear_keys in snap_keys:
            if raw_key and raw_key in deleted_ok:
                objects_deleted += 1
                if clear_keys:
                    snap.raw_object_key = None
                    referenced_cleared = True
            if text_key and text_key in deleted_ok:
                objects_deleted += 1
                if clear_keys:
                    snap.text_object_key = None
                    referenced_cleared = True
            for shot_key in shot_keys:
                if shot_key in deleted_ok:
                    objects_deleted += 1
            if not clear_keys:
                snap_all_keys = [k for k in (raw_key, text_key, *shot_keys) if k]
                if any(k not in deleted_ok for k in snap_all_keys):
                    failed_snap_ids.add(snap.id)

        if failed_snap_ids:
            logger.warning(
                "retention_keeping_snapshots_with_failed_object_delete count=%d",
                len(failed_snap_ids),
            )
            purged = [s for s in purged if s.id not in failed_snap_ids]

        if purged:
            for i in range(0, len(purged), _IN_CHUNK_SIZE):
                batch_purged = purged[i : i + _IN_CHUNK_SIZE]
                purged_ids = [snap.id for snap in batch_purged]
                if use_bulk:
                    # Clear run FK and previous-snapshot refs in bulk before deleting snapshots.
                    db.execute(
                        sa_update(MonitorRun)
                        .where(MonitorRun.snapshot_id.in_(purged_ids))
                        .values(snapshot_id=None)
                        .execution_options(synchronize_session=False)
                    )
                    db.execute(
                        sa_update(ChangeEvent)
                        .where(ChangeEvent.previous_snapshot_id.in_(purged_ids))
                        .values(previous_snapshot_id=None)
                        .execution_options(synchronize_session=False)
                    )
                    db.execute(
                        sa_delete(Snapshot)
                        .where(Snapshot.id.in_(purged_ids))
                        .execution_options(synchronize_session=False)
                    )
                else:
                    _delete_snapshots_orm(db, batch_purged)
            snapshots_deleted += len(purged)

        if use_bulk and (purged or referenced_cleared):
            db.commit()

        if len(batch_snaps) < _RETENTION_BATCH_SIZE:
            break

    # Old runs (keep recent history) in bounded batches
    runs_deleted = 0
    if use_bulk:
        last_run_created_at: datetime | None = None
        last_run_id: uuid.UUID | None = None
        latest_run_subq = _latest_succeeded_runs_subquery(workspace_id)
        while True:
            run_q = (
                select(MonitorRun.id, MonitorRun.monitor_id, MonitorRun.created_at)
                .where(
                    MonitorRun.created_at < run_cutoff,
                    MonitorRun.status.in_(["succeeded", "failed", "cancelled", "skipped"]),
                    MonitorRun.id.not_in(
                        select(latest_run_subq.c.run_id).where(latest_run_subq.c.rn == 1)
                    ),
                )
                .order_by(MonitorRun.created_at.asc(), MonitorRun.id.asc())
                .limit(_RETENTION_BATCH_SIZE)
            )
            if workspace_id is not None:
                run_q = run_q.where(MonitorRun.workspace_id == workspace_id)
            if last_run_created_at is not None and last_run_id is not None:
                run_q = run_q.where(
                    (MonitorRun.created_at > last_run_created_at)
                    | (
                        (MonitorRun.created_at == last_run_created_at)
                        & (MonitorRun.id > last_run_id)
                    )
                )
            old_runs = list(db.execute(run_q).all())
            if not old_runs:
                break

            last_run_id, _last_mon_id, last_run_created_at = old_runs[-1]

            old_run_ids: list[uuid.UUID] = []
            run_screenshot_keys: list[str] = []
            run_key_map: dict[uuid.UUID, list[str]] = {}
            for run_id, monitor_id, _created_at in old_runs:
                if run_id is None:
                    continue
                keys_for_run: list[str] = []
                head_failed = False
                if monitor_id is not None:
                    for suffix in (".png", ".diff.png"):
                        screenshot_key = f"screenshots/{monitor_id}/{run_id}{suffix}"
                        exists = _safe_object_exists(screenshot_key)
                        if exists is None:
                            head_failed = True
                        elif exists:
                            keys_for_run.append(screenshot_key)
                if head_failed:
                    continue
                run_screenshot_keys.extend(keys_for_run)
                run_key_map[run_id] = keys_for_run
                old_run_ids.append(run_id)

            deleted_run_ok: set[str] = set()
            if run_screenshot_keys:
                deleted_run_ok = _delete_objects_batch(run_screenshot_keys)
                objects_deleted += sum(1 for k in run_screenshot_keys if k in deleted_run_ok)
                kept_runs = [
                    rid
                    for rid in old_run_ids
                    if any(k not in deleted_run_ok for k in run_key_map.get(rid, ()))
                ]
                if kept_runs:
                    logger.warning(
                        "retention_keeping_runs_with_failed_object_delete count=%d",
                        len(kept_runs),
                    )
                    kept_set = set(kept_runs)
                    old_run_ids = [rid for rid in old_run_ids if rid not in kept_set]

            for i in range(0, len(old_run_ids), _IN_CHUNK_SIZE):
                batch_run_ids = old_run_ids[i : i + _IN_CHUNK_SIZE]
                db.execute(
                    sa_delete(MonitorRun)
                    .where(MonitorRun.id.in_(batch_run_ids))
                    .execution_options(synchronize_session=False)
                )
            runs_deleted += len(old_run_ids)
            db.commit()

            if len(old_runs) < _RETENTION_BATCH_SIZE:
                break
    else:
        runs_deleted, run_objs_deleted = _delete_runs_orm(
            db, run_cutoff=run_cutoff, workspace_id=workspace_id
        )
        objects_deleted += run_objs_deleted

    db.commit()
    result = RetentionResult(
        snapshots_deleted=snapshots_deleted,
        runs_deleted=runs_deleted,
        objects_deleted=objects_deleted,
        events_deleted=events_deleted,
    )
    logger.info(
        "retention_purge snapshots=%s runs=%s objects=%s events=%s kept_referenced=%s",
        result.snapshots_deleted,
        result.runs_deleted,
        result.objects_deleted,
        result.events_deleted,
        skipped_referenced,
    )
    return result


def purge_expired_sessions(
    db: Session,
    *,
    now: datetime | None = None,
    revoked_retention_days: int = 30,
) -> int:
    """Delete expired user sessions and long-revoked session rows in bounded batches."""
    now = now or datetime.now(UTC)
    revoked_cutoff = now - timedelta(days=max(0, int(revoked_retention_days)))
    expired_filter = or_(
        UserSession.expires_at < now,
        UserSession.revoked_at < revoked_cutoff,
    )
    sessions_deleted = 0
    if isinstance(db, Session):
        while True:
            ids = list(
                db.scalars(
                    select(UserSession.id).where(expired_filter).limit(_RETENTION_BATCH_SIZE)
                ).all()
            )
            if not ids:
                break
            deleted = db.execute(
                sa_delete(UserSession)
                .where(UserSession.id.in_(ids))
                .execution_options(synchronize_session=False)
            )
            sessions_deleted += int(getattr(deleted, "rowcount", 0) or 0)
            db.commit()
            if len(ids) < _RETENTION_BATCH_SIZE:
                break
    else:
        deleted = db.execute(
            sa_delete(UserSession)
            .where(expired_filter)
            .execution_options(synchronize_session=False)
        )
        sessions_deleted = int(getattr(deleted, "rowcount", 0) or 0)
        db.commit()
    if sessions_deleted:
        logger.info("retention_sessions_deleted count=%s", sessions_deleted)
    return sessions_deleted


def purge_expired_delivery_logs(
    db: Session,
    *,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> int:
    """Purge terminal notification_outbox, notification_deliveries and webhook_deliveries rows."""
    from app.models import NotificationDelivery, NotificationOutbox, WebhookDelivery

    settings = get_settings()
    days = (
        int(retention_days)
        if retention_days is not None
        else max(int(getattr(settings, "run_retention_days", 90)), 1)
    )
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    deleted = 0
    if not isinstance(db, Session):
        return 0

    for model, status_col, allowed_statuses in (
        (NotificationDelivery, None, None),
        (NotificationOutbox, NotificationOutbox.status, ("sent", "failed")),
        (WebhookDelivery, WebhookDelivery.status, ("sent", "failed", "delivered")),
    ):
        while True:
            id_q = select(model.id).where(model.created_at < cutoff)
            if status_col is not None and allowed_statuses is not None:
                id_q = id_q.where(status_col.in_(allowed_statuses))
            batch_ids = list(db.scalars(id_q.limit(_RETENTION_BATCH_SIZE)).all())
            if not batch_ids:
                break
            res = db.execute(
                sa_delete(model)
                .where(model.id.in_(batch_ids))
                .execution_options(synchronize_session=False)
            )
            deleted += int(res.rowcount or len(batch_ids))  # type: ignore[attr-defined]
            db.commit()
            if len(batch_ids) < _RETENTION_BATCH_SIZE:
                break
    return deleted

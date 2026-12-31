"""Object storage for raw snapshots (local filesystem or S3 / R2 / MinIO)."""

from __future__ import annotations

import logging
import os
import uuid
from functools import lru_cache
from pathlib import Path, PureWindowsPath

from app.config import get_settings

logger = logging.getLogger(__name__)


class StorageError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _use_local() -> bool:
    settings = get_settings()
    backend = (getattr(settings, "storage_backend", None) or "local").strip().lower()
    if backend == "local":
        return True
    if backend == "s3":
        return False
    # auto: local if no endpoint
    return not settings.s3_endpoint_url


def _local_root() -> Path:
    settings = get_settings()
    raw = getattr(settings, "local_storage_path", None) or "./data/snapshots"
    root = Path(raw)
    if not root.is_absolute():
        backend_dir = Path(__file__).resolve().parent.parent.parent
        root = (backend_dir / root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _is_safe_key(key: str) -> bool:
    if not key or "\x00" in key or "\\" in key or key.startswith("/"):
        return False
    candidate = Path(key)
    win_candidate = PureWindowsPath(key)
    if (
        candidate.is_absolute()
        or candidate.drive
        or win_candidate.drive
        or ".." in candidate.parts
        or ".." in win_candidate.parts
        or key in (".", "")
    ):
        return False
    return True


def _resolve_local_path(key: str) -> Path | None:
    """Resolve ``key`` under the storage root, blocking path traversal.

    Returns *None* when the key escapes the storage root (or is otherwise
    unsafe), so callers can bail out instead of reading/writing an arbitrary
    file.  Object keys are always relative paths (``workspaces/...``,
    ``brand-assets/...``), so absolute paths or ``..`` segments are invalid.
    """
    if not _is_safe_key(key):
        logger.warning("storage_path_rejected key=%r", key[:200])
        return None
    root = _local_root().resolve()
    resolved = (root / Path(key)).resolve()
    if resolved == root:
        logger.warning("storage_path_rejected key=%r", key[:200])
        return None
    try:
        resolved.relative_to(root)
    except ValueError:
        logger.warning("storage_path_escape_rejected key=%r", key[:200])
        return None
    return resolved


@lru_cache
def _client():
    import boto3

    settings = get_settings()
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url or None,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region or "auto",
    )


def snapshot_object_key(
    *, workspace_id: uuid.UUID, monitor_id: uuid.UUID, run_id: uuid.UUID
) -> str:
    return f"workspaces/{workspace_id}/monitors/{monitor_id}/runs/{run_id}/{uuid.uuid4().hex}.html"


def _bucket_for(key: str) -> str:
    """Object key -> bucket.

    Screenshot objects (``screenshots/...``) go to the dedicated public
    bucket when ``S3_SCREENSHOT_BUCKET`` is set (R2 custom domain CDN);
    snapshots, brand assets and everything else stay in the primary bucket.
    Callers never pass the bucket around — routing is by key prefix, so
    every read/write of the same key agrees on where it lives.
    """
    settings = get_settings()
    if key.startswith("screenshots/") and settings.s3_screenshot_bucket:
        return settings.s3_screenshot_bucket
    return settings.s3_bucket


def put_bytes(
    *,
    key: str,
    data: bytes,
    content_type: str = "text/html; charset=utf-8",
) -> str:
    if _use_local():
        path = _resolve_local_path(key)
        if path is None:
            raise StorageError("invalid_key", f"Unsafe storage key: {key}")
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write via temp-file + os.replace: readers (routers streaming raw
        # snapshots back) never see a partially-written file, and two workers
        # can never interleave writes for the same key.
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:  # pragma: no cover - best-effort cleanup
                    logger.debug("storage_tmp_cleanup_failed path=%s", tmp)
        return key

    if not _is_safe_key(key):
        raise StorageError("invalid_key", f"Unsafe storage key: {key[:200]}")

    from botocore.exceptions import BotoCoreError, ClientError

    try:
        _client().put_object(
            Bucket=_bucket_for(key),
            Key=key,
            Body=data,
            ContentType=content_type,
            ContentDisposition="attachment",
            CacheControl="private, max-age=300"
            if key.startswith("screenshots/")
            else "private, no-store",
        )
    except (BotoCoreError, ClientError) as exc:
        logger.exception("storage_put_failed key=%s", key)
        raise StorageError("storage_failed", f"Failed to store object: {exc}") from exc
    return key


def get_bytes(key: str) -> bytes | None:
    max_bytes = 50 * 1024 * 1024
    if _use_local():
        path = _resolve_local_path(key)
        if path is None:
            return None
        try:
            if path.is_file():
                with path.open("rb") as fh:
                    body = fh.read(max_bytes + 1)
                if len(body) > max_bytes:
                    logger.warning("storage_get_too_large key=%r", key[:200])
                    return None
                return body
        except OSError as exc:
            logger.warning("storage_get_failed key=%s error=%s", key, exc)
        return None

    if not _is_safe_key(key):
        return None

    from botocore.exceptions import BotoCoreError, ClientError

    try:
        response = _client().get_object(Bucket=_bucket_for(key), Key=key)
        stream = response["Body"]
        try:
            body = stream.read(max_bytes + 1)
        finally:
            stream.close()
        if len(body) > max_bytes:
            logger.warning("storage_get_too_large key=%r", key[:200])
            return None
        return body
    except (BotoCoreError, ClientError) as exc:
        logger.warning("storage_get_failed key=%s error=%s", key, exc)
        return None


def object_exists(key: str) -> bool:
    """True when ``key`` already holds an object; False when definitely missing.

    Local storage and invalid keys return False. S3 404/NoSuchKey/NotFound
    return False; other S3 errors re-raise so callers (e.g. retention) do not
    treat a transient outage as absence and orphan live objects.
    """
    if _use_local():
        path = _resolve_local_path(key)
        if path is None:
            return False
        return path.is_file()

    if not _is_safe_key(key):
        return False

    from botocore.exceptions import BotoCoreError, ClientError

    try:
        _client().head_object(Bucket=_bucket_for(key), Key=key)
        return True
    except ClientError as exc:
        resp = exc.response if isinstance(exc.response, dict) else {}
        err = resp.get("Error")
        code = str(err.get("Code", "")) if isinstance(err, dict) else ""
        meta = resp.get("ResponseMetadata")
        http_status = meta.get("HTTPStatusCode") if isinstance(meta, dict) else None
        if code in ("404", "NoSuchKey", "NotFound"):
            return False
        if http_status == 404:
            return False
        logger.warning("storage_head_failed key=%s error=%s", key, exc)
        raise
    except BotoCoreError as exc:
        logger.warning("storage_head_failed key=%s error=%s", key, exc)
        raise


def delete_object(key: str) -> bool:
    if _use_local():
        path = _resolve_local_path(key)
        if path is None:
            return False
        try:
            if path.exists():
                path.unlink()
            return True
        except OSError as exc:
            logger.warning("storage_delete_failed key=%s error=%s", key, exc)
            return False

    if not _is_safe_key(key):
        return False

    from botocore.exceptions import BotoCoreError, ClientError

    # Route by key prefix like every other storage call, so a
    # ``screenshots/...`` key is deleted from the bucket it was written to
    # (put_bytes/get_bytes/object_exists all use _bucket_for).
    try:
        _client().delete_object(Bucket=_bucket_for(key), Key=key)
        return True
    except (BotoCoreError, ClientError) as exc:
        logger.warning("storage_delete_failed key=%s error=%s", key, exc)
        return False


def delete_objects(
    keys: list[str],
    *,
    batch_size: int = 1000,
    fallback_fn=None,
) -> set[str]:
    """Delete *keys* using batched S3 ``delete_objects`` calls where supported.

    Returns the set of keys that did not fail. Falls back to sequential
    ``fallback_fn`` (defaulting to :func:`delete_object`) when local storage is
    active, when a caller supplies a monkeypatched ``fallback_fn``, when the S3
    client lacks ``delete_objects``, or when a batch call raises an error.
    """
    unique_keys = list(dict.fromkeys(k for k in keys if k))
    if not unique_keys:
        return set()

    single_delete = fallback_fn if fallback_fn is not None else delete_object

    def _delete_sequential(batch: list[str]) -> set[str]:
        ok: set[str] = set()
        for key in batch:
            try:
                if single_delete(key) is not False:
                    ok.add(key)
            except StorageError as exc:
                logger.debug("snapshot_object_delete_failed key=%s error=%s", key, exc)
        return ok

    if single_delete is not delete_object or _use_local():
        return _delete_sequential(unique_keys)

    from botocore.exceptions import BotoCoreError, ClientError

    client = _client()
    delete_objects_fn = getattr(client, "delete_objects", None)
    if not callable(delete_objects_fn):
        return _delete_sequential(unique_keys)

    by_bucket: dict[str, list[str]] = {}
    for key in unique_keys:
        if not _is_safe_key(key):
            continue
        by_bucket.setdefault(_bucket_for(key), []).append(key)

    deleted: set[str] = set()
    for bucket, bucket_keys in by_bucket.items():
        for i in range(0, len(bucket_keys), batch_size):
            chunk = bucket_keys[i : i + batch_size]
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
                deleted.update(_delete_sequential(chunk))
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


def presigned_get_url(key: str, *, expires_in: int = 3600) -> str:
    if _use_local():
        # Local-storage mode serves raw objects via the API snapshot endpoint
        # (normalized text), not via browser-usable URLs. Raising here lets
        # callers fall back to that endpoint instead of emitting a broken
        # file:// URI.
        raise StorageError(
            "local_not_supported",
            "Local storage serves objects via the API snapshot endpoint, not presigned URLs",
        )

    if not _is_safe_key(key):
        raise StorageError("invalid_key", f"Unsafe storage key: {key[:200]}")

    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return _client().generate_presigned_url(
            "get_object",
            Params={"Bucket": _bucket_for(key), "Key": key},
            ExpiresIn=max(60, min(int(expires_in), 86400)),
        )
    except (BotoCoreError, ClientError) as exc:
        raise StorageError("storage_failed", f"Failed to sign URL: {exc}") from exc

"""Per-domain rate limiting and simple circuit breaker (Redis)."""

from __future__ import annotations

import logging
import threading
import time
from urllib.parse import urlparse

import redis

from app.config import get_settings

logger = logging.getLogger(__name__)

_client: redis.Redis | None = None
_client_lock = threading.Lock()


def _redis() -> redis.Redis:
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is None:
            settings = get_settings()
            _client = redis.Redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
                health_check_interval=30,
            )
    return _client


def domain_from_url(url: str) -> str:
    host = urlparse(url).hostname
    if not host:
        host = "unknown"
    return host.lower().rstrip(".")


class DomainBlocked(Exception):
    def __init__(self, domain: str, reason: str) -> None:
        self.domain = domain
        self.reason = reason
        super().__init__(f"{domain}: {reason}")


def _to_int(value: object, default: int = 0) -> int:
    """Best-effort int coercion for redis replies (bytes/str/int/None)."""
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _needs_ttl(r: redis.Redis, key: str) -> bool:
    ttl_fn = getattr(r, "ttl", None)
    if not callable(ttl_fn):
        return False
    return _to_int(ttl_fn(key), -1) < 0


def assert_domain_allowed(url: str) -> str:
    """Raise DomainBlocked if rate-limited or circuit is open. Returns domain."""
    settings = get_settings()
    domain = domain_from_url(url)
    now = round(time.time())
    try:
        r = _redis()
        # Circuit open?
        open_until = r.get(f"circuit:open:{domain}")
        if open_until and _to_int(open_until) > now:
            raise DomainBlocked(domain, f"circuit open until {open_until}")

        # Fixed-window rate limit per minute (reset each minute bucket; a burst
        # of up to 2x the limit is possible across a bucket boundary)
        minute_key = f"rate:{domain}:{now // 60}"
        incr_expire_lua = """
        local cur = redis.call('INCR', KEYS[1])
        if cur == 1 or redis.call('TTL', KEYS[1]) < 0 then
            redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
        end
        return cur
        """
        try:
            count = _to_int(r.eval(incr_expire_lua, 1, minute_key, "120"))
        except (redis.ResponseError, AttributeError):
            count = _to_int(r.incr(minute_key))
            if count == 1 or _needs_ttl(r, minute_key):
                r.expire(minute_key, 120)
        if count > settings.per_domain_rate_per_minute:
            raise DomainBlocked(domain, "rate limit exceeded")
    except redis.RedisError as exc:
        logger.warning("domain_guard_check_failed domain=%s error=%s", domain, exc)

    return domain


def acquire_domain_slot(domain: str, *, ttl_seconds: int = 240) -> None:
    """Increment concurrency counter and check limit.

    Uses a Lua script for atomic incr+expire+check to avoid race over-allocation.
    Raises DomainBlocked if the domain is at capacity; fails open on Redis outages.
    """
    settings = get_settings()
    key = f"conc:{domain}"
    limit = _to_int(settings.per_domain_concurrency)
    # Atomic Lua: incr, set expire if first or missing TTL, check limit, rollback if over
    lua = """
    local cur = redis.call('INCR', KEYS[1])
    if cur == 1 or redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
    if cur > tonumber(ARGV[2]) then
        redis.call('DECR', KEYS[1])
        return cur
    end
    return cur
    """
    try:
        r = _redis()
        try:
            current = _to_int(r.eval(lua, 1, key, str(ttl_seconds), str(limit)))
        except (redis.ResponseError, AttributeError):
            # Fallback for fakeredis / non-Lua envs (tests)
            current = _to_int(r.incr(key))
            if current == 1 or _needs_ttl(r, key):
                r.expire(key, ttl_seconds)
            if current > limit:
                r.decr(key)
                raise DomainBlocked(domain, "domain concurrency limit") from None
            return
    except redis.RedisError as exc:
        logger.warning("domain_slot_acquire_failed domain=%s error=%s", domain, exc)
        return
    if _to_int(current) > limit:
        raise DomainBlocked(domain, "domain concurrency limit") from None


def release_domain_slot(domain: str) -> None:
    key = f"conc:{domain}"
    release_lua = """
    local cur = redis.call('DECR', KEYS[1])
    if cur <= 0 then
        redis.call('DEL', KEYS[1])
        return 0
    end
    return cur
    """
    try:
        r = _redis()
        try:
            r.eval(release_lua, 1, key)
        except (redis.ResponseError, AttributeError):
            val = r.decr(key)
            if val is None or _to_int(val) <= 0:
                r.delete(key)
    except redis.RedisError as exc:
        logger.debug("domain_slot_release_failed error=%s", exc)


def record_domain_failure(domain: str) -> None:
    settings = get_settings()
    try:
        r = _redis()
        key = f"circuit:fail:{domain}"
        incr_expire_lua = """
        local cur = redis.call('INCR', KEYS[1])
        if cur == 1 or redis.call('TTL', KEYS[1]) < 0 then
            redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
        end
        return cur
        """
        try:
            fails = r.eval(incr_expire_lua, 1, key, str(settings.circuit_window_seconds))
        except (redis.ResponseError, AttributeError):
            fails = r.incr(key)
            if _to_int(fails) == 1 or _needs_ttl(r, key):
                r.expire(key, settings.circuit_window_seconds)
        if _to_int(fails) >= settings.circuit_failure_threshold:
            open_until = round(time.time()) + settings.circuit_open_seconds
            r.setex(f"circuit:open:{domain}", settings.circuit_open_seconds, str(open_until))
            r.delete(key)
            logger.warning("circuit_opened domain=%s until=%s", domain, open_until)
    except redis.RedisError as exc:
        logger.warning("domain_failure_record_failed domain=%s error=%s", domain, exc)


def record_domain_success(domain: str) -> None:
    try:
        r = _redis()
        r.delete(f"circuit:fail:{domain}")
    except redis.RedisError as exc:
        logger.warning("domain_success_record_failed domain=%s error=%s", domain, exc)

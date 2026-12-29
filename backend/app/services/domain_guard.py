"""Per-domain rate limiting and simple circuit breaker (Redis)."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from urllib.parse import urlparse

import redis

from app.config import get_settings

logger = logging.getLogger(__name__)

_client: redis.Redis | None = None
_client_url: str | None = None
_client_lock = threading.Lock()
_slot_tokens = threading.local()


def _redis() -> redis.Redis:
    global _client, _client_url
    url = get_settings().redis_url
    if _client is not None and _client_url == url:
        return _client
    with _client_lock:
        url = get_settings().redis_url
        if _client is None or _client_url != url:
            _client = redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
                health_check_interval=30,
            )
            _client_url = url
    return _client


def domain_from_url(url: str) -> str:
    try:
        host = urlparse(url).hostname
    except ValueError:
        host = None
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


def _push_slot_token(domain: str, token: str) -> None:
    stacks: dict[str, list[str]] = getattr(_slot_tokens, "by_domain", {})
    stacks.setdefault(domain, []).append(token)
    _slot_tokens.by_domain = stacks


def _pop_slot_token(domain: str, explicit: str | None = None) -> str | None:
    stacks: dict[str, list[str]] | None = getattr(_slot_tokens, "by_domain", None)
    if explicit is not None:
        if stacks and domain in stacks and explicit in stacks[domain]:
            stacks[domain].remove(explicit)
            if not stacks[domain]:
                del stacks[domain]
        return explicit
    if not stacks:
        return None
    stack = stacks.get(domain)
    if not stack:
        stacks.pop(domain, None)
        return None
    token = stack.pop()
    if not stack:
        del stacks[domain]
    return token


def acquire_domain_slot(domain: str, *, ttl_seconds: int = 240) -> str | None:
    """Acquire a leased concurrency slot for *domain* and return its token.

    Uses a Redis sorted set + Lua script so expired leases are pruned and a
    delayed release after TTL cannot decrement another worker's active slot.
    Falls back to incr/decr when Redis lacks Lua (e.g. minimal unit test fakes).
    Raises DomainBlocked if the domain is at capacity; fails open on Redis outages.
    """
    settings = get_settings()
    key = f"conc:{domain}"
    limit = _to_int(settings.per_domain_concurrency)
    token = uuid.uuid4().hex
    now = time.time()
    expires_at = now + ttl_seconds
    lua = """
    redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', tonumber(ARGV[1]))
    local cur = redis.call('ZCARD', KEYS[1])
    if cur >= tonumber(ARGV[2]) then
        return 0
    end
    redis.call('ZADD', KEYS[1], tonumber(ARGV[3]), ARGV[4])
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[5]))
    return 1
    """
    try:
        r = _redis()
        try:
            acquired = _to_int(
                r.eval(
                    lua,
                    1,
                    key,
                    str(now),
                    str(limit),
                    str(expires_at),
                    token,
                    str(ttl_seconds),
                )
            )
        except (redis.ResponseError, AttributeError):
            # Fallback for fakeredis / non-Lua envs (tests)
            current = _to_int(r.incr(key))
            if current == 1 or _needs_ttl(r, key):
                r.expire(key, ttl_seconds)
            if current > limit:
                r.decr(key)
                raise DomainBlocked(domain, "domain concurrency limit") from None
            _push_slot_token(domain, "__counter__")
            return "__counter__"
    except redis.RedisError as exc:
        logger.warning("domain_slot_acquire_failed domain=%s error=%s", domain, exc)
        return None
    if not acquired:
        raise DomainBlocked(domain, "domain concurrency limit") from None
    _push_slot_token(domain, token)
    return token


def release_domain_slot(domain: str, *, token: str | None = None) -> None:
    key = f"conc:{domain}"
    lease = _pop_slot_token(domain, token)
    release_lua = """
    local removed = redis.call('ZREM', KEYS[1], ARGV[1])
    if redis.call('ZCARD', KEYS[1]) == 0 then
        redis.call('DEL', KEYS[1])
    end
    return removed
    """
    try:
        r = _redis()
        if lease == "__counter__" or (lease is None and not callable(getattr(r, "eval", None))):
            val = r.decr(key)
            if val is None or _to_int(val) <= 0:
                r.delete(key)
            return
        if lease is None:
            return
        try:
            r.eval(release_lua, 1, key, lease)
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

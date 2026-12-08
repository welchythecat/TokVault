"""Rate limiting, backed by Redis with an in-process fallback."""

from __future__ import annotations

import logging
import time
from collections import defaultdict, deque

from .config import get_settings

log = logging.getLogger(__name__)

_redis = None
_redis_failed = False
_memory: dict[str, deque] = defaultdict(deque)


def _get_redis():
    global _redis, _redis_failed
    if _redis is None and not _redis_failed:
        try:
            import redis

            client = redis.Redis.from_url(get_settings().redis_url, socket_timeout=1)
            client.ping()
            _redis = client
        except Exception as exc:  # pragma: no cover
            log.warning("Redis unavailable for rate limiting, using in-process counters: %s", exc)
            _redis_failed = True
    return _redis


def reset() -> None:
    """Clear the in-process counters. Used by tests; Redis counters are untouched."""
    _memory.clear()


def check(key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
    """Return (allowed, remaining)."""
    client = _get_redis()
    if client is not None:
        try:
            redis_key = f"rl:{key}:{int(time.time() // window_seconds)}"
            count = client.incr(redis_key)
            if count == 1:
                client.expire(redis_key, window_seconds)
            return count <= limit, max(0, limit - count)
        except Exception:
            pass

    now = time.monotonic()
    bucket = _memory[key]
    while bucket and now - bucket[0] > window_seconds:
        bucket.popleft()
    if len(bucket) >= limit:
        return False, 0
    bucket.append(now)
    return True, limit - len(bucket)

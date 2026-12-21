"""Reserve attempts before password hashing, so concurrent requests count too."""

from __future__ import annotations

import hashlib
import logging
import secrets
import time
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Any, cast

from fastapi import HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import get_settings

_WINDOW = 60
_MAX_KEYS = 10_000
_local: dict[str, dict[str, float]] = {}
_client: Redis | None = None
logger = logging.getLogger(__name__)

# Redis TIME makes the sliding window common to all replicas. All buckets
# use one hash slot and a single script so partial reservations are impossible.
_RESERVE = """
local now = redis.call('TIME')
local t = tonumber(now[1]) + tonumber(now[2]) / 1000000
local ttl = tonumber(ARGV[1])
for i, key in ipairs(KEYS) do
    redis.call('ZREMRANGEBYSCORE', key, '-inf', t - ttl)
    if redis.call('ZCARD', key) >= tonumber(ARGV[i + 2]) then return 0 end
end
for _, key in ipairs(KEYS) do
    redis.call('ZADD', key, t, ARGV[2])
    redis.call('EXPIRE', key, ttl)
end
return 1
"""


def redis_client() -> Redis:
    global _client
    if _client is None:
        _client = Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=1, socket_timeout=1
        )
    return _client


async def close_redis() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _reserve_local(limits: dict[str, int], attempt: str) -> bool:
    now = time.monotonic()
    cutoff = now - _WINDOW
    for key, limit in limits.items():
        stamps = _local.get(key, {})
        for old in [token for token, t in stamps.items() if t <= cutoff]:
            del stamps[old]
        if len(stamps) >= limit:
            return False
    if len(_local) + len(limits) > _MAX_KEYS:
        for key, stamps in list(_local.items()):
            if not stamps or max(stamps.values()) <= cutoff:
                del _local[key]
        if len(_local) + len(limits) > _MAX_KEYS:
            return False
    for key in limits:
        _local.setdefault(key, {})[attempt] = now
    return True


@asynccontextmanager
async def limit_attempts(ip: str, username: str | None = None) -> AsyncIterator[None]:
    """Only successful requests remove their reservation. None denotes bootstrap."""
    if username is None:
        buckets = {f"bootstrap:{ip}": 5}
    else:
        normalized = username.casefold()
        buckets = {f"pair:{ip}:{normalized}": 5, f"user:{normalized}": 15, f"ip:{ip}": 60}
    limits = {"rcs:{auth}:" + hashlib.sha256(k.encode()).hexdigest(): v for k, v in buckets.items()}
    attempt = secrets.token_hex(16)
    shared = get_settings().login_rate_limit_redis
    if shared:
        try:
            args: list[Any] = [*limits, _WINDOW, attempt, *limits.values()]
            result = redis_client().eval(_RESERVE, len(limits), *args)
            allowed = await cast(Awaitable[int], result)
        except (RedisError, ValueError, OSError) as e:
            raise HTTPException(status_code=503, detail="认证限速服务不可用") from e
    else:
        allowed = _reserve_local(limits, attempt)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="请求过于频繁，请稍后再试",
            headers={"Retry-After": str(_WINDOW)},
        )
    yield
    if shared:
        try:
            async with redis_client().pipeline(transaction=False) as pipeline:
                for key in limits:
                    pipeline.zrem(key, attempt)
                await pipeline.execute()
        except (RedisError, ValueError, OSError):
            logger.warning("Login reservation cleanup failed, will expire automatically")
    else:
        for key in limits:
            stamps = _local.get(key)
            if stamps:
                stamps.pop(attempt, None)
                if not stamps:
                    del _local[key]

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Protocol

from app.config import Settings


class Gate(Protocol):
    kind: str

    async def acquire_lock(self, key: str, ttl_seconds: int) -> str | None: ...
    async def release_lock(self, key: str, token: str) -> None: ...
    async def extend_lock(self, key: str, token: str, ttl_seconds: int) -> bool: ...
    async def allow_request(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]: ...
    async def close(self) -> None: ...


class MemoryGate:
    """Single-process fallback for local demos and tests."""

    kind = "memory"

    def __init__(self) -> None:
        self._locks: dict[str, tuple[str, float]] = {}
        self._windows: dict[str, tuple[float, int]] = {}

    async def acquire_lock(self, key: str, ttl_seconds: int) -> str | None:
        now = time.monotonic()
        current = self._locks.get(key)
        if current and current[1] > now:
            return None
        token = uuid.uuid4().hex
        self._locks[key] = (token, now + ttl_seconds)
        return token

    async def release_lock(self, key: str, token: str) -> None:
        current = self._locks.get(key)
        if current and current[0] == token:
            self._locks.pop(key, None)

    async def extend_lock(self, key: str, token: str, ttl_seconds: int) -> bool:
        now = time.monotonic()
        current = self._locks.get(key)
        if not current or current[0] != token or current[1] <= now:
            return False
        self._locks[key] = (token, now + ttl_seconds)
        return True

    async def allow_request(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = time.monotonic()
        reset_at, count = self._windows.get(key, (0.0, 0))
        if reset_at <= now:
            reset_at, count = now + window_seconds, 0
        count += 1
        self._windows[key] = (reset_at, count)
        return count <= limit, count

    async def close(self) -> None:
        return None


_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""

_RATE_LUA = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


_EXTEND_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""


class RedisGate:
    """Redis lock + fixed-window rate limiter shared by multiple workers."""

    kind = "redis"

    def __init__(self, redis) -> None:
        self.redis = redis

    async def acquire_lock(self, key: str, ttl_seconds: int) -> str | None:
        token = uuid.uuid4().hex
        acquired = await self.redis.set(key, token, nx=True, ex=ttl_seconds)
        return token if acquired else None

    async def release_lock(self, key: str, token: str) -> None:
        try:
            await self.redis.eval(_RELEASE_LUA, 1, key, token)
        except Exception:
            # A lost connection must not hide the original request error; TTL
            # will eventually expire the lease.
            return None

    async def extend_lock(self, key: str, token: str, ttl_seconds: int) -> bool:
        extended = await self.redis.eval(_EXTEND_LUA, 1, key, token, ttl_seconds)
        return bool(extended)

    async def allow_request(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        count = int(await self.redis.eval(_RATE_LUA, 1, key, window_seconds))
        return count <= limit, count

    async def close(self) -> None:
        close = getattr(self.redis, "aclose", None)
        if close is not None:
            await close()


async def build_gate(settings: Settings) -> Gate:
    if settings.redis_url in {"", "memory://"}:
        return MemoryGate()

    from redis.asyncio import Redis

    client = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        raise
    return RedisGate(client)

from __future__ import annotations

import asyncio
import logging
import uuid

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.errors import AppError

logger = logging.getLogger(__name__)

_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
  return redis.call("del", KEYS[1])
else
  return 0
end
"""

_RENEW_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
  return redis.call("pexpire", KEYS[1], ARGV[2])
else
  return 0
end
"""


def _lock_unavailable() -> AppError:
    return AppError(
        503,
        "application_lock_unavailable",
        "申请锁服务暂时不可用，请稍后重试",
    )


class LockLease:
    """An owned Redis lock with token-checked renewal and release."""

    def __init__(
        self,
        manager: ApplicationLockManager,
        *,
        key: str,
        token: str,
        ttl_ms: int,
        auto_renew: bool,
    ) -> None:
        self._manager = manager
        self._key = key
        self._token = token
        self._ttl_ms = ttl_ms
        self._lost = asyncio.Event()
        self._released = False
        self._renew_task: asyncio.Task[None] | None = None
        if auto_renew:
            self._renew_task = asyncio.create_task(
                self._renew_loop(),
                name=f"renew-{key}",
            )

    @property
    def key(self) -> str:
        return self._key

    @property
    def token(self) -> str:
        return self._token

    @property
    def lost(self) -> asyncio.Event:
        return self._lost

    @property
    def is_lost(self) -> bool:
        return self._lost.is_set()

    async def _renew_loop(self) -> None:
        interval = max(0.05, self._ttl_ms / 3000)
        while True:
            await asyncio.sleep(interval)
            if self._released or self._lost.is_set():
                return
            try:
                renewed = await self._manager.renew(
                    self._key,
                    self._token,
                    ttl_ms=self._ttl_ms,
                )
            except RedisError:
                logger.warning("application lock renewal failed", exc_info=True)
                self._lost.set()
                return
            if not renewed:
                self._lost.set()
                return

    async def ensure_owned(self) -> bool:
        """Confirm ownership and extend the TTL before a critical write."""

        if self._released or self._lost.is_set():
            return False
        try:
            renewed = await self._manager.renew(
                self._key,
                self._token,
                ttl_ms=self._ttl_ms,
            )
        except RedisError:
            logger.warning("application lock ownership check failed", exc_info=True)
            self._lost.set()
            return False
        if not renewed:
            self._lost.set()
            return False
        return True

    async def release(self) -> bool:
        if self._released:
            return False
        self._released = True
        await self._stop_renewal()
        try:
            released = await self._manager.release(self._key, self._token)
        except RedisError:
            logger.warning("application lock release failed", exc_info=True)
            return False
        return bool(released)

    async def _stop_renewal(self) -> None:
        task = self._renew_task
        self._renew_task = None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class ApplicationLockManager:
    """Redis application lock shared by all workers.

    The lock reduces concurrent work and carries a random ``owner_token``.
    MySQL revision/status CAS remains the final correctness guard if a lock
    expires or Redis is temporarily unavailable.
    """

    def __init__(
        self,
        client: Redis,
        *,
        ttl_ms: int = 30_000,
        key_prefix: str = "lock:application:",
    ) -> None:
        if ttl_ms <= 0:
            raise ValueError("ttl_ms must be positive")
        self.client = client
        self.ttl_ms = ttl_ms
        self.key_prefix = key_prefix
        self._release_script = client.register_script(_RELEASE_LUA)
        self._renew_script = client.register_script(_RENEW_LUA)

    def key_for(self, application_id: str) -> str:
        return f"{self.key_prefix}{application_id}"

    async def acquire(
        self,
        application_id: str,
        *,
        auto_renew: bool = True,
        ttl_ms: int | None = None,
    ) -> LockLease | None:
        ttl = self.ttl_ms if ttl_ms is None else ttl_ms
        if ttl <= 0:
            raise ValueError("ttl_ms must be positive")
        token = uuid.uuid4().hex
        key = self.key_for(application_id)
        try:
            acquired = await self.client.set(key, token, nx=True, px=ttl)
        except RedisError as exc:
            logger.warning("application lock acquisition failed", exc_info=True)
            raise _lock_unavailable() from exc
        if not acquired:
            return None
        return LockLease(
            self,
            key=key,
            token=token,
            ttl_ms=ttl,
            auto_renew=auto_renew,
        )

    async def renew(
        self,
        key: str,
        token: str,
        *,
        ttl_ms: int | None = None,
    ) -> bool:
        ttl = self.ttl_ms if ttl_ms is None else ttl_ms
        result = await self._renew_script(keys=[key], args=[token, str(ttl)])
        return bool(result)

    async def release(self, key: str, token: str) -> bool:
        result = await self._release_script(keys=[key], args=[token])
        return bool(result)

    async def is_locked(self, application_id: str) -> bool:
        try:
            return bool(await self.client.exists(self.key_for(application_id)))
        except RedisError as exc:
            logger.warning("application lock lookup failed", exc_info=True)
            raise _lock_unavailable() from exc

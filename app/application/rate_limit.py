from __future__ import annotations

import logging
import math
import time

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.errors import AppError

logger = logging.getLogger(__name__)

_FIXED_WINDOW_LUA = """
local current = redis.call("INCR", KEYS[1])
if current == 1 then
  redis.call("PEXPIRE", KEYS[1], ARGV[1])
end
local ttl = redis.call("PTTL", KEYS[1])
return {current, ttl}
"""


class UserRateLimiter:
    """Per-user fixed-window rate limiting backed by Redis.

    The window key includes the operation scope and buyer user_id, so one
    buyer cannot affect another buyer's quota. Creating applications and
    starting model turns have separate budgets.
    """

    def __init__(
        self,
        client: Redis,
        *,
        window_seconds: int = 60,
        create_limit: int = 20,
        model_limit: int = 20,
        key_prefix: str = "rate:user:",
    ) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if create_limit <= 0 or model_limit <= 0:
            raise ValueError("rate limits must be positive")
        self.client = client
        self.window_seconds = window_seconds
        self.create_limit = create_limit
        self.model_limit = model_limit
        self.key_prefix = key_prefix
        self._script = client.register_script(_FIXED_WINDOW_LUA)

    async def _consume(self, scope: str, user_id: str, limit: int) -> None:
        bucket = int(time.time()) // self.window_seconds
        key = f"{self.key_prefix}{scope}:{user_id}:{bucket}"
        try:
            result = await self._script(
                keys=[key],
                args=[str(self.window_seconds * 1000)],
            )
        except RedisError as exc:
            logger.warning("user rate limit check failed", exc_info=True)
            raise AppError(
                503,
                "rate_limit_unavailable",
                "限流服务暂时不可用，请稍后重试",
                retryable=True,
            ) from exc
        count = int(result[0])
        ttl_ms = max(0, int(result[1]))
        if count > limit:
            retry_after = max(1, math.ceil(ttl_ms / 1000))
            raise AppError(
                429,
                "user_rate_limited",
                "操作过于频繁，请稍后重试",
                scope=scope,
                limit=limit,
                retry_after_seconds=retry_after,
            )

    async def check_create(self, user_id: str) -> None:
        await self._consume("create", user_id, self.create_limit)

    async def check_model_turn(self, user_id: str) -> None:
        await self._consume("model_turn", user_id, self.model_limit)

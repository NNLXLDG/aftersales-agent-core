from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.errors import AppError

logger = logging.getLogger(__name__)

# The whole refill, comparison and debit runs inside Redis. Redis TIME is used
# instead of a worker clock so every worker observes the same bucket state.
_TOKEN_BUCKET_LUA = """
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local max_soft_wait_ms = tonumber(ARGV[3])

local time = redis.call("TIME")
local now_ms = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local state = redis.call("HMGET", KEYS[1], "tokens", "last_refill_ms")
local tokens = tonumber(state[1])
local last_refill_ms = tonumber(state[2])

if tokens == nil or last_refill_ms == nil then
  tokens = burst
  last_refill_ms = now_ms
else
  local elapsed_ms = now_ms - last_refill_ms
  if elapsed_ms > 0 then
    tokens = math.min(burst, tokens + (elapsed_ms / 1000.0) * rate)
  end
  last_refill_ms = now_ms
end

local allowed = 0
local wait_ms = 0
local retry_after_ms = 0

if tokens >= 1.0 then
  tokens = tokens - 1.0
  allowed = 1
else
  local needed_ms = math.ceil(((1.0 - tokens) / rate) * 1000.0)
  if needed_ms <= max_soft_wait_ms then
    -- Reserve the slot now, even if the bucket has to go negative. This
    -- prevents a burst of callers seeing the same near-empty bucket and all
    -- deciding that they can wait for the same future token.
    tokens = tokens - 1.0
    allowed = 1
    wait_ms = needed_ms
  else
    retry_after_ms = needed_ms
  end
end

redis.call(
  "HSET", KEYS[1],
  "tokens", tostring(tokens),
  "last_refill_ms", tostring(last_refill_ms)
)
-- Keep the bucket until it can refill completely, plus room for a reserved
-- soft wait. The extra minute avoids expiring an idle key immediately before
-- its next request.
local refill_ms = math.ceil(math.max(0, burst - tokens) / rate * 1000.0)
local ttl_ms = math.max(60000, refill_ms + max_soft_wait_ms + 60000)
redis.call("PEXPIRE", KEYS[1], ttl_ms)
return {allowed, wait_ms, retry_after_ms, tostring(tokens)}
"""


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """The result of one token-bucket reservation.

    ``allowed`` is True for both immediate and soft-wait reservations. A
    soft-wait reservation has already debited a token and must wait
    ``wait_ms`` before using the reserved slot.
    """

    allowed: bool
    wait_ms: int = 0
    retry_after_ms: int = 0


class UserRateLimiter:
    """Per-user token-bucket rate limiting backed by Redis.

    Each scope has its own bucket: ``create`` and ``model_turn`` do not share
    capacity. A bucket starts full (``burst`` tokens) and refills at ``rate``
    tokens per second. A request normally consumes one token. When fewer than
    one token is available but the wait for the next token is within
    ``max_soft_wait_ms``, the slot is reserved by debiting a token anyway,
    leaving the bucket at a negative value until the caller's wait refills it.

    This limits per-user bursts without rejecting a briefly over-rate request
    immediately. Requests that would need a wait beyond the soft-wait limit are
    rejected without debiting a token and receive ``retry_after_ms``.
    """

    def __init__(
        self,
        client: Redis,
        *,
        rate: float = 20 / 60,
        burst: int = 20,
        max_soft_wait_ms: int = 3000,
        key_prefix: str = "rate:user:",
    ) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        if burst <= 0:
            raise ValueError("burst must be positive")
        if max_soft_wait_ms < 0:
            raise ValueError("max_soft_wait_ms must not be negative")
        self.client = client
        self.rate = rate
        self.burst = burst
        self.max_soft_wait_ms = max_soft_wait_ms
        self.key_prefix = key_prefix
        self._script = client.register_script(_TOKEN_BUCKET_LUA)

    def key_for(self, scope: str, user_id: str) -> str:
        return f"{self.key_prefix}{scope}:{user_id}"

    async def _consume(
        self,
        scope: str,
        user_id: str,
        *,
        max_soft_wait_ms: int,
    ) -> RateLimitDecision:
        key = self.key_for(scope, user_id)
        try:
            result = await self._script(
                keys=[key],
                args=[str(self.rate), str(self.burst), str(max_soft_wait_ms)],
            )
        except RedisError as exc:
            logger.warning("user rate limit check failed", exc_info=True)
            raise AppError(
                503,
                "rate_limit_unavailable",
                "限流服务暂时不可用，请稍后重试",
                retryable=True,
            ) from exc

        decision = RateLimitDecision(
            allowed=bool(int(result[0])),
            wait_ms=max(0, int(result[1])),
            retry_after_ms=max(0, int(result[2])),
        )
        if not decision.allowed:
            retry_after_ms = max(1, decision.retry_after_ms)
            raise AppError(
                429,
                "user_rate_limited",
                "操作过于频繁，请稍后重试",
                scope=scope,
                retry_after_ms=retry_after_ms,
                retry_after_seconds=max(1, math.ceil(retry_after_ms / 1000)),
            )
        return decision

    async def check_create(self, user_id: str) -> None:
        """Apply the create budget with no waiting (fast-fail for a 429)."""

        await self._consume("create", user_id, max_soft_wait_ms=0)

    async def reserve_model_turn(self, user_id: str) -> RateLimitDecision:
        """Reserve a model-turn slot, allowing only the configured soft wait."""

        return await self._consume(
            "model_turn",
            user_id,
            max_soft_wait_ms=self.max_soft_wait_ms,
        )

from __future__ import annotations

import asyncio

from redis.asyncio import Redis

from app.application.turn_lock import ApplicationLockManager
from tests.conftest import TEST_REDIS_URL


def test_redis_lock_owner_token_and_lua_release():
    async def scenario() -> None:
        client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
        try:
            manager = ApplicationLockManager(client, ttl_ms=2_000)
            lease = await manager.acquire("app_owner_token")
            assert lease is not None
            assert await manager.acquire("app_owner_token") is None

            assert await manager.release(lease.key, "wrong-token") is False
            assert await manager.is_locked("app_owner_token")

            assert await lease.release() is True
            assert await lease.release() is False
            assert not await manager.is_locked("app_owner_token")
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_redis_lock_ttl_expiry_prevents_stale_owner_from_deleting_new_lock():
    async def scenario() -> None:
        client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
        try:
            manager = ApplicationLockManager(client, ttl_ms=200)
            first = await manager.acquire("app_expired", auto_renew=False, ttl_ms=200)
            assert first is not None
            await asyncio.sleep(0.35)
            assert not await manager.is_locked("app_expired")

            second = await manager.acquire("app_expired", auto_renew=False, ttl_ms=2_000)
            assert second is not None
            assert second.token != first.token

            # The stale owner must not delete the new owner's lock.
            assert await first.release() is False
            assert await manager.is_locked("app_expired")
            assert await second.release() is True
            assert not await manager.is_locked("app_expired")
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_redis_lock_renews_before_ttl_and_detects_ownership_loss():
    async def scenario() -> None:
        client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
        try:
            manager = ApplicationLockManager(client, ttl_ms=300)
            lease = await manager.acquire("app_renewal", ttl_ms=300)
            assert lease is not None
            await asyncio.sleep(0.8)
            assert not lease.is_lost
            assert await manager.is_locked("app_renewal")
            assert await lease.ensure_owned()
            assert await lease.release() is True

            lost = await manager.acquire("app_lost", ttl_ms=2_000)
            assert lost is not None
            assert await manager.release(lost.key, lost.token) is True
            assert await lost.ensure_owned() is False
            assert lost.is_lost
        finally:
            await client.aclose()

    asyncio.run(scenario())

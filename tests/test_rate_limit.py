from __future__ import annotations

import asyncio
import json
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from redis import Redis as SyncRedis
from redis.asyncio import Redis

from app.application.rate_limit import UserRateLimiter
from app.auth import Principal
from app.config import Settings
from app.errors import AppError
from app.factory import create_app
from tests.conftest import DEMO, OTHER, TEST_REDIS_URL, create_application


def _parse_sse(body: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in body.strip().split("\n\n"):
        event = None
        data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
        if event is not None and data is not None:
            events.append((event, data))
    return events


def _queue_settings(tmp_path, **overrides) -> Settings:
    values = {
        "database_url": f"sqlite:///{tmp_path / 'test.db'}",
        "evidence_dir": tmp_path / "evidence",
        "seed_demo": True,
        "business_date": date(2026, 12, 30),
        "codex_bin": "/definitely/not/a/codex",
        "codex_home": tmp_path / "codex_home",
        "codex_workspace_root": tmp_path / "agents",
        "deepseek_api_key": SecretStr("unit-test-key"),
        "redis_url": TEST_REDIS_URL,
    }
    values.update(overrides)
    return Settings(**values)


def test_token_bucket_bursts_are_scoped_and_refill():
    async def scenario() -> None:
        client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
        try:
            limiter = UserRateLimiter(
                client,
                rate=1.0,
                burst=2,
                max_soft_wait_ms=3000,
            )

            # Two immediate calls use the burst. The third would need a ~1s
            # refill (inside the soft-wait limit), but create must still
            # fast-fail instead of waiting.
            await limiter.check_create("demo")
            await limiter.check_create("demo")
            with pytest.raises(AppError) as exc:
                await limiter.check_create("demo")
            assert exc.value.status_code == 429
            assert exc.value.code == "user_rate_limited"
            assert exc.value.extra["scope"] == "create"
            assert exc.value.extra["retry_after_seconds"] >= 1
            assert exc.value.extra["retry_after_ms"] >= 1

            # Other users and the model_turn scope have independent buckets.
            await limiter.check_create("other")
            await limiter.reserve_model_turn("demo")
            await limiter.reserve_model_turn("demo")

            await asyncio.sleep(1.05)
            await limiter.check_create("demo")
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_token_bucket_soft_wait_prepays_slot_without_unbounded_debt():
    async def scenario() -> None:
        client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
        try:
            limiter = UserRateLimiter(
                client,
                rate=0.5,
                burst=1,
                max_soft_wait_ms=3000,
            )
            first = await limiter.reserve_model_turn("demo")
            assert first.allowed and first.wait_ms == 0

            # The bucket is empty. The next token arrives in ~2s, within the
            # 3s bound, so this request reserves its slot immediately and is
            # told exactly how long to wait; the bucket is allowed to go
            # negative to prevent another concurrent caller taking the slot.
            second = await limiter.reserve_model_turn("demo")
            assert second.allowed
            assert 0 < second.wait_ms <= 3000
            key = limiter.key_for("model_turn", "demo")
            tokens_after_reservation = float(await client.hget(key, "tokens"))
            assert tokens_after_reservation < 0

            # A further immediate request would need ~4s, beyond the bound.
            # It must be refused without debiting another token.
            with pytest.raises(AppError) as exc:
                await limiter.reserve_model_turn("demo")
            assert exc.value.status_code == 429
            assert exc.value.extra["scope"] == "model_turn"
            assert exc.value.extra["retry_after_ms"] > 3000
            tokens_after_rejection = float(await client.hget(key, "tokens"))
            assert tokens_after_rejection > tokens_after_reservation - 0.5
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_create_rate_limit_fast_fails_and_idempotent_replay_is_free(tmp_path):
    settings = _queue_settings(
        tmp_path,
        rate_limit_rate_per_second=0.1,
        rate_limit_burst=2,
        rate_limit_max_soft_wait_ms=3000,
    )
    application = create_app(settings)
    with TestClient(application) as client:
        keyed_headers = {**DEMO, "Idempotency-Key": "rate-create"}
        first = client.post(
            "/api/v1/applications",
            headers=keyed_headers,
            json={"order_id": "A100"},
        )
        assert first.status_code == 201, first.text
        application_id = first.json()["id"]

        second = client.post(
            "/api/v1/applications",
            headers=DEMO,
            json={"order_id": "A101"},
        )
        assert second.status_code == 201

        # A cached idempotent replay returns before the rate limiter runs. A
        # reused key with a different body is also rejected before the debit.
        mismatch = client.post(
            "/api/v1/applications",
            headers=keyed_headers,
            json={"order_id": "A300"},
        )
        assert mismatch.status_code == 409
        assert mismatch.json()["code"] == "idempotency_key_reused"
        replay = client.post(
            "/api/v1/applications",
            headers=keyed_headers,
            json={"order_id": "A100"},
        )
        assert replay.status_code == 201
        assert replay.json()["id"] == application_id

        blocked = client.post(
            "/api/v1/applications",
            headers=DEMO,
            json={"order_id": "A300"},
        )
        assert blocked.status_code == 429
        assert blocked.json()["code"] == "user_rate_limited"
        assert blocked.json()["scope"] == "create"
        assert int(blocked.headers["Retry-After"]) >= 1

        other = client.post(
            "/api/v1/applications",
            headers={**OTHER, "Idempotency-Key": "rate-other"},
            json={"order_id": "A200"},
        )
        assert other.status_code == 201


def test_model_turn_soft_wait_does_not_hold_application_lock_or_model_slot(tmp_path):
    settings = _queue_settings(
        tmp_path,
        rate_limit_rate_per_second=2.0,
        rate_limit_burst=1,
        rate_limit_max_soft_wait_ms=3000,
    )
    application = create_app(settings)
    with TestClient(application) as client:
        created = create_application(client, "A100")
        assert created.status_code == 201
        application_id = created.json()["id"]
        assert client.portal is not None

        async def scenario():
            services = application.state.services
            first = await services.rate_limiter.reserve_model_turn("demo")
            assert first.wait_ms == 0

            admission = await services.agent.admit_turn(
                Principal(user_id="demo", role="customer"),
                application_id,
            )
            locked = await services.locks.is_locked(application_id)
            stats = services.model_gate.stats()
            return admission, locked, stats

        admission, locked, stats = client.portal.call(scenario)
        assert admission.wait_ms > 0
        assert admission.lease is None
        assert locked is False
        assert stats.in_flight == 0
        assert stats.queued == 0


def test_model_turn_soft_wait_emits_rate_limit_waiting_sse_first(tmp_path):
    settings = _queue_settings(
        tmp_path,
        rate_limit_rate_per_second=10.0,
        rate_limit_burst=1,
        rate_limit_max_soft_wait_ms=3000,
    )
    application = create_app(settings)
    with TestClient(application) as client:
        created = create_application(client, "A100")
        assert created.status_code == 201
        application_id = created.json()["id"]
        assert client.portal is not None

        # Spend the only model-turn token, so the next turn must soft-wait.
        client.portal.call(
            application.state.services.rate_limiter.reserve_model_turn,
            "demo",
        )
        response = client.post(
            f"/api/v1/applications/{application_id}/messages/stream",
            headers=DEMO,
            json={"message": "我想退货"},
        )
        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        assert events[0][0] == "turn.status"
        assert events[0][1]["stage"] == "rate_limit_waiting"
        assert events[0][1]["wait_ms"] > 0
        assert events[0][1]["max_soft_wait_ms"] == 3000
        names = [name for name, _ in events]
        assert "turn.started" in names
        assert names.index("turn.status") < names.index("turn.started")
        assert "turn.error" in names


def test_client_disconnect_during_soft_wait_skips_lock_and_model_queue(tmp_path):
    settings = _queue_settings(
        tmp_path,
        rate_limit_rate_per_second=2.0,
        rate_limit_burst=1,
        rate_limit_max_soft_wait_ms=3000,
    )
    application = create_app(settings)
    with TestClient(application) as client:
        created = create_application(client, "A100")
        assert created.status_code == 201
        application_id = created.json()["id"]
        services = application.state.services
        assert client.portal is not None
        client.portal.call(
            services.rate_limiter.reserve_model_turn,
            "demo",
        )

        acquired: list[str] = []
        original_acquire = services.agent.acquire_turn_lease

        async def tracked_acquire(principal, target_id: str):
            acquired.append(target_id)
            return await original_acquire(principal, target_id)

        services.agent.acquire_turn_lease = tracked_acquire
        redis = SyncRedis.from_url(TEST_REDIS_URL, decode_responses=True)
        lock_key = services.locks.key_for(application_id)
        try:
            with client.stream(
                "POST",
                f"/api/v1/applications/{application_id}/messages/stream",
                headers=DEMO,
                json={"message": "我想退货"},
            ) as response:
                assert response.status_code == 200
                saw_waiting = False
                for line in response.iter_lines():
                    if "rate_limit_waiting" in line:
                        saw_waiting = True
                        break
                assert saw_waiting
                assert redis.exists(lock_key) == 0

            # The wait needs well under a second at two tokens/second. Give the
            # cancelled generator time to proceed if it were not cancelled.
            time.sleep(0.8)
            assert acquired == []
            assert redis.exists(lock_key) == 0
        finally:
            services.agent.acquire_turn_lease = original_acquire
            redis.close()


def test_model_turn_hard_overload_returns_429_before_sse(tmp_path):
    settings = _queue_settings(
        tmp_path,
        rate_limit_rate_per_second=0.1,
        rate_limit_burst=1,
        rate_limit_max_soft_wait_ms=3000,
    )
    application = create_app(settings)
    with TestClient(application) as client:
        created = create_application(client, "A100")
        assert created.status_code == 201
        application_id = created.json()["id"]

        first = client.post(
            f"/api/v1/applications/{application_id}/messages/stream",
            headers=DEMO,
            json={"message": "我想退货"},
        )
        assert first.status_code == 200
        assert "event: turn.error" in first.text

        blocked = client.post(
            f"/api/v1/applications/{application_id}/messages/stream",
            headers=DEMO,
            json={"message": "我想退货"},
        )
        assert blocked.status_code == 429
        assert blocked.json()["code"] == "user_rate_limited"
        assert blocked.json()["scope"] == "model_turn"
        assert blocked.json()["retry_after_ms"] > 3000
        assert int(blocked.headers["Retry-After"]) >= 1


def test_wait_for_rate_limit_cancels_immediately_on_disconnect(tmp_path):
    settings = _queue_settings(tmp_path)
    application = create_app(settings)
    agent = application.state.services.agent

    async def scenario():
        async def disconnected() -> bool:
            return True

        started = time.monotonic()
        waited = await agent.wait_for_rate_limit(
            5000,
            is_disconnected=disconnected,
        )
        return waited, time.monotonic() - started

    waited, elapsed = asyncio.run(scenario())
    assert waited is False
    assert elapsed < 0.5

from __future__ import annotations

import asyncio
from datetime import date

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from redis.asyncio import Redis

from app.application.rate_limit import UserRateLimiter
from app.config import Settings
from app.errors import AppError
from app.factory import create_app
from tests.conftest import DEMO, OTHER, TEST_REDIS_URL


def test_user_rate_limiter_isolates_users_and_scopes():
    async def scenario() -> None:
        client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
        try:
            limiter = UserRateLimiter(
                client,
                window_seconds=60,
                create_limit=2,
                model_limit=1,
            )
            await limiter.check_create("demo")
            await limiter.check_create("demo")
            with pytest.raises(AppError) as exc:
                await limiter.check_create("demo")
            assert exc.value.status_code == 429
            assert exc.value.code == "user_rate_limited"
            assert exc.value.extra["scope"] == "create"
            assert exc.value.extra["retry_after_seconds"] >= 1

            await limiter.check_create("other")
            await limiter.check_model_turn("demo")
            with pytest.raises(AppError):
                await limiter.check_model_turn("demo")
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_create_rate_limit_per_user_and_idempotent_replay(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        evidence_dir=tmp_path / "evidence",
        seed_demo=True,
        business_date=date(2026, 12, 30),
        codex_home=tmp_path / "codex_home",
        codex_workspace_root=tmp_path / "agents",
        deepseek_api_key=None,
        redis_url=TEST_REDIS_URL,
        rate_limit_create_requests=2,
        rate_limit_model_turns=5,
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

        # A cached idempotent replay does not consume another rate-limit token.
        replay = client.post(
            "/api/v1/applications",
            headers=keyed_headers,
            json={"order_id": "A300"},
        )
        assert replay.status_code == 409
        assert replay.json()["code"] == "idempotency_key_reused"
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


def test_model_turn_rate_limit_is_enforced_before_sse(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        evidence_dir=tmp_path / "evidence",
        seed_demo=True,
        business_date=date(2026, 12, 30),
        codex_bin="/definitely/not/a/codex",
        codex_home=tmp_path / "codex_home",
        codex_workspace_root=tmp_path / "agents",
        deepseek_api_key=SecretStr("unit-test-key"),
        redis_url=TEST_REDIS_URL,
        rate_limit_model_turns=1,
        rate_limit_create_requests=10,
    )
    application = create_app(settings)
    with TestClient(application) as client:
        created = client.post(
            "/api/v1/applications",
            headers=DEMO,
            json={"order_id": "A100"},
        )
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
        assert int(blocked.headers["Retry-After"]) >= 1

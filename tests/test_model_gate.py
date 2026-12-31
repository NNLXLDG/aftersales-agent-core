from __future__ import annotations

import asyncio
from datetime import date

import pytest
from pydantic import SecretStr

from app.application.model_gate import ModelConcurrencyGate
from app.auth import Principal
from app.config import Settings
from app.errors import AppError
from app.factory import create_app
from tests.conftest import TEST_REDIS_URL


def test_model_gate_limits_concurrency_and_bounded_queue():
    async def scenario() -> None:
        gate = ModelConcurrencyGate(
            max_concurrent=2,
            max_queue=2,
            queue_timeout_seconds=1.0,
        )
        first = await gate.reserve()
        second = await gate.reserve()
        assert first.acquired and second.acquired
        queued_one = await gate.reserve()
        queued_two = await gate.reserve()
        assert queued_one.queued and queued_one.position == 1
        assert queued_two.queued and queued_two.position == 2

        with pytest.raises(AppError) as exc:
            await gate.reserve()
        assert exc.value.code == "model_queue_full"
        assert gate.stats().in_flight == 2
        assert gate.stats().queued == 2

        waiter = asyncio.create_task(queued_one.acquire())
        await asyncio.sleep(0.05)
        assert not waiter.done()
        await first.release()
        await asyncio.wait_for(waiter, 1.0)
        assert queued_one.acquired
        assert gate.stats().in_flight == 2
        assert gate.stats().queued == 1

        await second.release()
        await queued_two.acquire()
        await queued_one.release()
        await queued_two.release()
        assert gate.stats().in_flight == 0
        assert gate.stats().queued == 0

    asyncio.run(scenario())


def test_model_gate_queue_timeout_cleans_up_waiting_count():
    async def scenario() -> None:
        gate = ModelConcurrencyGate(
            max_concurrent=1,
            max_queue=1,
            queue_timeout_seconds=0.05,
        )
        holder = await gate.reserve()
        waiter = await gate.reserve()
        assert waiter.queued
        with pytest.raises(AppError) as exc:
            await waiter.acquire()
        assert exc.value.code == "model_queue_timeout"
        assert gate.stats().queued == 0
        await holder.release()
        assert gate.stats().in_flight == 0

    asyncio.run(scenario())


def test_queued_turn_is_rejected_when_model_queue_is_full_and_lock_is_released(tmp_path):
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
        model_max_concurrency=1,
        model_max_queue=0,
        rate_limit_model_turns=10,
    )
    application = create_app(settings)
    principal = Principal(user_id="demo", role="customer")

    async def scenario() -> None:
        services = application.state.services
        try:
            view, created = await asyncio.to_thread(
                services.applications.create,
                principal,
                "A100",
            )
            assert created
            holder = await services.model_gate.reserve()
            try:
                with pytest.raises(AppError) as exc:
                    await services.agent.acquire_turn(principal, view.id)
                assert exc.value.code == "model_queue_full"
                assert not await services.locks.is_locked(view.id)
            finally:
                await holder.release()
        finally:
            await application.state.redis.aclose()

    asyncio.run(scenario())

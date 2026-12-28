from __future__ import annotations

from datetime import date

import pytest

from app.gate import MemoryGate
from app.tools import ToolContext, ToolDenied, ToolDispatcher


def test_progressive_disclosure_has_summary_but_not_body(client):
    registry = client.app.state.registry
    catalog = registry.catalog_text()
    assert "无理由退货" in catalog
    assert "质量故障换货" in catalog
    assert "## 办理步骤" not in catalog
    assert "禁止承诺" not in catalog

    full_return = registry.load("return")
    assert "## 办理步骤" in full_return
    assert "支付" not in full_return  # no invented refund promise
    assert len(catalog) < len(full_return) + len(registry.load("exchange"))
    assert registry.match("耳机左耳没声音，想换货") == "exchange"
    assert registry.match("耳机不想要了，想无理由退货") == "return"
    assert registry.match("帮我查一下订单现在到哪了") is None


def test_exact_policy_lookup_and_effective_dates(client):
    policies = client.app.state.policies
    old = policies.lookup("耳机", "exchange", date(2025, 6, 1))
    assert old and all(s.source.startswith("耳机售后手册 2025") for s in old)

    current = policies.lookup("耳机", "exchange", date(2026, 12, 1))
    assert len(current) == 2
    assert all("2026" in s.source for s in current)
    assert "视频凭证" in policy_text(current)
    assert policies.original_text("earphone-2026-exchange-2").startswith("耳机无声")


def policy_text(sections):
    return "\n".join(section.text for section in sections)


def test_tools_reject_context_override_and_cross_tenant_access(client):
    tools: ToolDispatcher = client.app.state.service.tools
    with client.app.state.session_factory() as db:
        ctx = ToolContext(
            user_id="demo",
            actor_role="customer",
            application_id="not-created-yet",
            thread_id="thr_test",
            session=db,
            policies=client.app.state.policies,
        )
        assert tools.invoke("query_order", {"order_id": "A100"}, ctx)["order_id"] == "A100"
        with pytest.raises(ToolDenied) as cross_tenant:
            tools.invoke("query_order", {"order_id": "A200"}, ctx)
        assert cross_tenant.value.code == "order_not_found"
        with pytest.raises(ToolDenied) as override:
            tools.invoke("query_order", {"order_id": "A100", "user_id": "other"}, ctx)
        assert override.value.code == "context_override_denied"
        with pytest.raises(ToolDenied) as unknown:
            tools.invoke("delete_all_orders", {}, ctx)
        assert unknown.value.code == "tool_not_allowed"
        with pytest.raises(ToolDenied) as reviewer_only:
            tools.invoke("create_ticket", {"application_id": "x", "revision": 1}, ctx)
        assert reviewer_only.value.code == "reviewer_required"


@pytest.mark.asyncio
async def test_turn_lock_is_exclusive_and_released():
    gate = MemoryGate()
    token = await gate.acquire_lock("lock:turn:same-thread", 30)
    assert token is not None
    assert await gate.acquire_lock("lock:turn:same-thread", 30) is None
    # A different thread has an independent lock.
    other_token = await gate.acquire_lock("lock:turn:other-thread", 30)
    assert other_token is not None
    await gate.release_lock("lock:turn:same-thread", token)
    assert await gate.acquire_lock("lock:turn:same-thread", 30) is not None
    assert other_token is not None


@pytest.mark.asyncio
async def test_rate_limit_blocks_after_limit():
    gate = MemoryGate()
    first = await gate.allow_request("rate:demo", limit=2, window_seconds=60)
    second = await gate.allow_request("rate:demo", limit=2, window_seconds=60)
    third = await gate.allow_request("rate:demo", limit=2, window_seconds=60)
    assert first == (True, 1)
    assert second == (True, 2)
    assert third[0] is False


def test_user_runtime_has_own_copies_of_skills(settings):
    from app.codex import ensure_user_runtime

    runtime = ensure_user_runtime(settings, "demo")
    skills_dir = runtime.codex_home / "skills"
    assert skills_dir.is_dir() and not skills_dir.is_symlink()
    assert (skills_dir / "return" / "SKILL.md").exists()
    assert (skills_dir / "exchange" / "SKILL.md").exists()
    assert (skills_dir / "return" / "SKILL.md").stat().st_mode & 0o222 == 0
    # Shared source stays untouched by per-user materialization.
    assert not (settings.skills_dir / ".system").exists()


@pytest.mark.asyncio
async def test_memory_gate_extend_lock():
    import asyncio

    gate = MemoryGate()
    token = await gate.acquire_lock("lock:turn:renew", 30)
    assert token is not None
    assert await gate.extend_lock("lock:turn:renew", token, 30) is True
    assert await gate.extend_lock("lock:turn:renew", "wrong-token", 30) is False
    await gate.release_lock("lock:turn:renew", token)
    assert await gate.extend_lock("lock:turn:renew", token, 30) is False


@pytest.mark.asyncio
async def test_redis_gate_lock_renew_release_and_rate_limit():
    from fakeredis.aioredis import FakeRedis

    from app.gate import RedisGate

    redis = FakeRedis(decode_responses=True)
    gate = RedisGate(redis)
    token = await gate.acquire_lock("lock:turn:redis", 30)
    assert token is not None
    assert await gate.acquire_lock("lock:turn:redis", 30) is None
    assert await gate.extend_lock("lock:turn:redis", "wrong", 30) is False
    assert await gate.extend_lock("lock:turn:redis", token, 30) is True

    # A wrong holder must not delete the active lease.
    await gate.release_lock("lock:turn:redis", "wrong")
    assert await gate.acquire_lock("lock:turn:redis", 30) is None
    await gate.release_lock("lock:turn:redis", token)
    new_token = await gate.acquire_lock("lock:turn:redis", 30)
    assert new_token is not None
    await gate.release_lock("lock:turn:redis", new_token)

    assert await gate.allow_request("rate:redis", 2, 60) == (True, 1)
    assert await gate.allow_request("rate:redis", 2, 60) == (True, 2)
    allowed, count = await gate.allow_request("rate:redis", 2, 60)
    assert allowed is False and count == 3
    await gate.close()

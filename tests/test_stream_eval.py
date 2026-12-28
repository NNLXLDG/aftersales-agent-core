from __future__ import annotations

import pytest

from app.agent import AgentEvent, RulesAgent, TurnRequest, build_turn_prompt, parse_decision
from app.evaluation import load_cases, run_offline_evaluation
from app.schemas import AgentDecision
from tests.conftest import DEMO


def test_sse_stream_and_audit_trail(client, settings):
    created = client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A100", "message": "耳机左耳没声音，想换货"},
    ).json()
    app_id = created["id"]

    with client.stream(
        "POST",
        f"/api/v1/applications/{app_id}/messages/stream",
        headers=DEMO,
        json={"message": "视频凭证编号：VID-001"},
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        body = response.read().decode("utf-8")

    assert "event: turn.started" in body
    assert "event: done" in body
    assert "event: error" not in body
    assert '"status": "awaiting_confirmation"' in body
    assert "event: done" in body

    latest = client.get(f"/api/v1/applications/{app_id}", headers=DEMO).json()
    assert latest["revision"] == 1
    assert latest["missing_fields"] == []

    audit = client.get(f"/api/v1/applications/{app_id}/audit", headers=DEMO).json()
    actions = [row["action"] for row in audit]
    assert "application.created" in actions
    assert "turn.started" in actions
    assert "turn.completed" in actions
    assert any(row.get("duration_ms") is not None for row in audit)


def test_evaluation_harness(client, settings):
    result = run_offline_evaluation(
        client.app.state.registry, load_cases(settings.eval_cases_path)
    )
    assert result["total"] == 14
    assert result["passed"] == result["total"]
    assert result["trigger_accuracy"] == 1.0
    assert result["missing_field_accuracy"] == 1.0
    assert result["p95_latency_ms"] >= 0


def test_prompt_places_summary_before_full_skill():
    registry = None
    from app.skills import SkillRegistry

    registry = SkillRegistry("skills")
    base = dict(
        user_id="demo",
        application_id="app",
        thread_id="thread",
        codex_thread_id=None,
        message="耳机左耳没声音，想换货",
        order={"order_id": "A100", "item_name": "耳机", "category": "耳机"},
        skill_catalog=registry.catalog_text(),
    )
    prompt_no_skill = build_turn_prompt(TurnRequest(**base, skill=None))
    assert "## 办理步骤" not in prompt_no_skill
    assert "无理由退货" in prompt_no_skill  # summaries are present
    prompt_skill = build_turn_prompt(
        TurnRequest(**base, skill="exchange", skill_text=registry.load("exchange"))
    )
    assert "## 办理步骤" in prompt_skill
    assert "规则" in prompt_skill


def test_parse_decision_rejects_context_fields():
    assert parse_decision('```json\n{"intent":"return","condition":"已拆封"}\n```').condition == "已拆封"
    with pytest.raises(Exception):
        parse_decision('{"intent":"return","condition":"已拆封","user_id":"other"}')
    with pytest.raises(ValueError):
        parse_decision("我无法判断")


def test_codex_failure_retries_then_falls_back(client):
    from app.agent import RulesAgent
    from app.errors import AgentFailure
    from tests.conftest import DEMO

    class AlwaysFailingCodex:
        name = "codex"
        calls = 0

        async def stream(self, _request):
            type(self).calls += 1
            raise AgentFailure("simulated timeout")
            yield  # pragma: no cover

    service = client.app.state.service
    service.agent = AlwaysFailingCodex()
    service.fallback_agent = RulesAgent()
    response = client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A100", "message": "耳机左耳没声音，想换货"},
    )
    assert response.status_code == 201
    assert response.json()["missing_fields"] == ["evidence"]
    assert AlwaysFailingCodex.calls == 2  # one retry allowed by default
    audit = client.get(
        f"/api/v1/applications/{response.json()['id']}/audit", headers=DEMO
    ).json()
    actions = [row["action"] for row in audit]
    assert "turn.retry" in actions
    assert "turn.fallback" in actions
    completed = [row for row in audit if row["action"] == "turn.completed"][-1]
    assert completed["detail"]["fallback_used"] is True


def test_whole_turn_timeout_is_reported_and_audited(client, settings):
    import asyncio

    class SlowAgent:
        name = "rules"

        async def stream(self, _request):
            await asyncio.sleep(5)
            yield  # pragma: no cover

    service = client.app.state.service
    service.agent = SlowAgent()
    settings.turn_timeout_seconds = 0.05
    response = client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A100", "message": "耳机左耳没声音，想换货"},
    )
    assert response.status_code == 504
    assert response.json()["code"] == "turn_timeout"

    app_id = client.get("/api/v1/applications", headers=DEMO).json()[0]["id"]
    audit = client.get(f"/api/v1/applications/{app_id}/audit", headers=DEMO).json()
    failed = [row for row in audit if row["action"] == "turn.failed"]
    assert failed and failed[-1]["detail"]["code"] == "turn_timeout"

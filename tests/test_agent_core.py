from __future__ import annotations

import asyncio
import json
import random

import pytest
from pydantic import SecretStr, ValidationError

from app.agent.codex_runtime import CodexRuntime, classify_codex_error
from app.agent.prompt import build_turn_prompt
from app.agent.schemas import (
    AgentErrorKind,
    AgentTurnProposal,
    proposal_output_schema,
)
from app.agent.tools import ToolGateway, build_tool_specs
from app.application.orchestrator import rate_limit_wait_seconds
from app.auth import Principal
from app.config import Settings
from app.schemas import ApplicationView
from tests.conftest import OTHER, create_application, propose


def test_prompt_injects_snapshot_and_loads_subskill_progressively(app, client):
    created = create_application(client, "A100")
    view = ApplicationView.model_validate(created.json())
    prompt = build_turn_prompt(
        view=view,
        skills=app.state.skills,
        message="我想退货",
    )
    assert "base_revision=0" in prompt
    assert "base_status=collecting" in prompt
    assert "A100" in prompt
    assert "无理由退货" in prompt
    assert "load_skill" in prompt
    assert "我想退货" in prompt
    assert "## 办理步骤" not in prompt

    catalog = app.state.skills.catalog_text()
    assert "触发：" in catalog
    assert "## 办理步骤" not in catalog
    assert "main:" not in catalog

    selected = propose(client, view.id, 0, "collecting", intent="return")
    assert selected.status_code == 200
    selected_view = ApplicationView.model_validate(selected.json())
    selected_prompt = build_turn_prompt(
        view=selected_view,
        skills=app.state.skills,
        message="还没拆封",
    )
    assert "base_revision=1" in selected_prompt
    assert "## 办理步骤" in selected_prompt
    assert "sealed_state" in selected_prompt


def test_tool_specs_are_read_only_and_have_no_identity_arguments(app):
    specs = build_tool_specs(app.state.skills)
    assert [spec["name"] for spec in specs] == [
        "get_order_context",
        "list_open_applications",
        "load_skill",
        "read_policy",
    ]
    for spec in specs:
        assert spec["type"] == "function"
        assert "user_id" not in json.dumps(spec["inputSchema"])
        assert spec["name"] not in {
            "create_ticket",
            "update_application",
            "confirm_application",
            "review_application",
        }


def test_tool_gateway_is_scoped_and_rejects_writes(app, client):
    demo_application = create_application(client, "A100").json()["id"]
    other_application = create_application(client, "A200", headers=OTHER).json()["id"]
    services = app.state.services
    principal = Principal("demo", "customer")
    view = services.applications.get_application(principal, demo_application)
    gateway = ToolGateway(
        principal=principal,
        view=view,
        skills=app.state.skills,
        policies=app.state.policies,
        orders=services.orders,
        applications=services.applications,
    )

    async def run_checks():
        order = await gateway.execute("get_order_context", {}, call_id="c1")
        assert order.success
        assert order.structured_content is not None
        assert order.structured_content["order_id"] == "A100"

        open_apps = await gateway.execute("list_open_applications", {}, call_id="c2")
        assert open_apps.success
        assert open_apps.structured_content is not None
        ids = [item["id"] for item in open_apps.structured_content["applications"]]
        assert demo_application in ids
        assert other_application not in ids

        skill = await gateway.execute("load_skill", {"skill_name": "return"}, call_id="c3")
        assert skill.success
        assert skill.structured_content is not None
        assert skill.structured_content["required"] == [
            "sealed_state",
            "return_reason",
        ]
        assert "## 办理步骤" in skill.structured_content["raw"]

        policy = await gateway.execute("read_policy", {"intent": "return"}, call_id="c4")
        assert policy.success
        assert policy.structured_content is not None
        assert policy.structured_content["order_date"] == "2026-12-20"
        assert policy.structured_content["policies"][0]["id"] == "earphone-2026-return"

        exchange = await gateway.execute("read_policy", {"intent": "exchange"}, call_id="c5")
        assert exchange.success
        assert exchange.structured_content is not None
        assert exchange.structured_content["policies"][0]["intent"] == "exchange"

        identity_override = await gateway.execute(
            "get_order_context", {"user_id": "other"}, call_id="c6"
        )
        assert not identity_override.success

        write_attempt = await gateway.execute("create_ticket", {}, call_id="c7")
        assert not write_attempt.success

        main_skill = await gateway.execute("load_skill", {"skill_name": "main"}, call_id="c8")
        assert not main_skill.success

        extra_argument = await gateway.execute(
            "read_policy",
            {"intent": "return", "category": "键盘"},
            call_id="c9",
        )
        assert not extra_argument.success

    asyncio.run(run_checks())


def test_proposal_and_output_schema_are_strict():
    payload = {
        "base_revision": 0,
        "base_status": "collecting",
        "intent": "unknown",
        "field_updates": {},
        "clear_fields": [],
        "reply": "请说明您的售后诉求。",
    }
    AgentTurnProposal.model_validate(payload)
    with pytest.raises(ValidationError):
        AgentTurnProposal.model_validate({**payload, "unexpected": "x"})
    schema = proposal_output_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(AgentTurnProposal.model_fields)


def test_rate_limit_backoff_caps_and_jitter():
    class MaxRng:
        def uniform(self, low, high):
            return high

    assert [rate_limit_wait_seconds(number, MaxRng()) for number in range(1, 7)] == [
        0.5,
        1,
        2,
        4,
        8,
        16,
    ]

    rng = random.Random(2026)
    for number, cap in zip(range(1, 7), [0.5, 1, 2, 4, 8, 16]):
        value = rate_limit_wait_seconds(number, rng)
        assert 0 <= value <= cap


def test_codex_error_classification_controls_retry_budget():
    assert classify_codex_error("rateLimitExceeded", "").kind is AgentErrorKind.RATE_LIMITED
    assert (
        classify_codex_error({"httpConnectionFailed": {"httpStatusCode": 429}}, "").kind
        is AgentErrorKind.RATE_LIMITED
    )
    assert classify_codex_error(None, "429 Too Many Requests").kind is AgentErrorKind.RATE_LIMITED
    assert classify_codex_error(None, "request timed out").kind is AgentErrorKind.TIMEOUT
    assert classify_codex_error(None, "invalid json output").kind is AgentErrorKind.INVALID_OUTPUT
    assert (
        classify_codex_error("usageLimitExceeded", "quota exhausted").kind
        is AgentErrorKind.PROVIDER_ERROR
    )
    assert classify_codex_error("serverOverloaded", "").kind is AgentErrorKind.PROVIDER_ERROR


def test_codex_runtime_generates_default_provider_config(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        evidence_dir=tmp_path / "evidence",
        seed_demo=False,
        codex_home=tmp_path / "codex_home",
        codex_workspace_root=tmp_path / "agents",
        deepseek_api_key=SecretStr("unit-test-key"),
    )
    runtime = CodexRuntime(settings)
    config_text = (tmp_path / "codex_home" / "config.toml").read_text(encoding="utf-8")
    assert 'model = "deepseek-v4-pro"' in config_text
    assert 'model_provider = "deepseek"' in config_text
    assert 'wire_api = "responses"' in config_text
    assert 'env_key = "MODEL_API_KEY"' in config_text
    assert "shell_tool = false" in config_text
    assert "web_search = false" in config_text
    assert "unit-test-key" not in config_text
    assert runtime.model == "deepseek-v4-pro"
    assert settings.model_api_key is not None
    assert settings.model_api_key.get_secret_value() == "unit-test-key"
    assert "agent_backend" not in Settings.model_fields


def test_codex_runtime_generates_custom_provider_config(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        evidence_dir=tmp_path / "evidence",
        seed_demo=False,
        codex_home=tmp_path / "codex_home",
        codex_workspace_root=tmp_path / "agents",
        model_provider="openrouter",
        model_provider_name="OpenRouter",
        model_name="vendor/model-x",
        model_base_url="https://openrouter.ai/api/v1",
        model_api_key=SecretStr("unit-test-key"),
        model_api_key_env="OPENROUTER_API_KEY",
    )
    runtime = CodexRuntime(settings)
    config_text = (tmp_path / "codex_home" / "config.toml").read_text(encoding="utf-8")
    assert 'model = "vendor/model-x"' in config_text
    assert 'model_provider = "openrouter"' in config_text
    assert "[model_providers.openrouter]" in config_text
    assert 'name = "OpenRouter"' in config_text
    assert 'base_url = "https://openrouter.ai/api/v1"' in config_text
    assert 'env_key = "OPENROUTER_API_KEY"' in config_text
    assert "unit-test-key" not in config_text
    assert runtime.provider == "openrouter"
    assert runtime.model == "vendor/model-x"
    assert runtime.api_key_env == "OPENROUTER_API_KEY"


def test_custom_model_provider_requires_explicit_model_and_base_url(tmp_path):
    with pytest.raises(ValidationError, match="AFTERSALES_MODEL_NAME"):
        Settings(
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            evidence_dir=tmp_path / "evidence",
            seed_demo=False,
            codex_home=tmp_path / "codex_home",
            codex_workspace_root=tmp_path / "agents",
            model_provider="custom",
            model_api_key=SecretStr("unit-test-key"),
        )

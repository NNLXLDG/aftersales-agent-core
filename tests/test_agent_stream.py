from __future__ import annotations

import json
from datetime import date

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.config import Settings
from app.domain.models import ModelRun
from app.factory import create_app
from tests.conftest import (
    DEMO,
    OTHER,
    REVIEWER,
    TEST_REDIS_URL,
    create_application,
    propose,
)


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


def test_codex_start_failure_emits_error_and_keeps_state_unchanged(tmp_path):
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
        with client.stream(
            "POST",
            f"/api/v1/applications/{application_id}/messages/stream",
            headers=DEMO,
            json={"message": "我想退货"},
        ) as response:
            assert response.status_code == 200
            body = response.read().decode("utf-8")

        events = _parse_sse(body)
        names = [name for name, _ in events]
        assert names[:3] == ["turn.started", "turn.status", "turn.status"]
        assert "turn.error" in names
        assert "application.updated" not in names
        assert "message.delta" not in names
        error = next(data for name, data in events if name == "turn.error")
        assert error["code"] == "model_error"
        assert error["retryable"] is False

        state = client.get(
            f"/api/v1/applications/{application_id}",
            headers=DEMO,
        ).json()
        assert state["status"] == "collecting"
        assert state["revision"] == 0
        assert state["active_skill"] is None

        messages = client.get(
            f"/api/v1/applications/{application_id}/messages",
            headers=DEMO,
        ).json()
        assert [(item["role"], item["content"]) for item in messages] == [("user", "我想退货")]
        with application.state.database.session() as session:
            run = session.scalar(select(ModelRun))
            assert run is not None
            assert run.status == "failed"
            assert run.error_code == "model_error"
            assert run.attempts == 1
            assert run.retries == 0


def test_turn_stream_rejects_non_owner_reviewer_and_terminal_application(client):
    application_id = create_application(client, "A100").json()["id"]

    assert (
        client.post(
            f"/api/v1/applications/{application_id}/messages/stream",
            headers=OTHER,
            json={"message": "我想退货"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/applications/{application_id}/messages/stream",
            headers=REVIEWER,
            json={"message": "我想退货"},
        ).status_code
        == 403
    )

    escalated_id = create_application(client, "A500").json()["id"]
    escalated = propose(client, escalated_id, 0, "collecting", intent="return")
    assert escalated.status_code == 200
    assert escalated.json()["status"] == "escalated"
    terminal = client.post(
        f"/api/v1/applications/{escalated_id}/messages/stream",
        headers=DEMO,
        json={"message": "我想退货"},
    )
    assert terminal.status_code == 409
    assert terminal.json()["code"] == "invalid_state"

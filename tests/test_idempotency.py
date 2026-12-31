from __future__ import annotations

from sqlalchemy import func, select

from app.domain.models import AuditLog, IdempotencyRecord, Ticket
from tests.conftest import (
    DEMO,
    OTHER,
    REVIEWER,
    complete_return,
    confirm,
    create_application,
)


def _headers(base: dict[str, str], key: str) -> dict[str, str]:
    return {**base, "Idempotency-Key": key}


def test_idempotency_key_replays_create_and_rejects_different_payload(client):
    headers = _headers(DEMO, "create-a100")
    first = client.post(
        "/api/v1/applications",
        headers=headers,
        json={"order_id": "A100"},
    )
    assert first.status_code == 201, first.text
    replay = client.post(
        "/api/v1/applications",
        headers=headers,
        json={"order_id": "A100"},
    )
    assert replay.status_code == 201
    assert replay.json() == first.json()

    reused = client.post(
        "/api/v1/applications",
        headers=headers,
        json={"order_id": "A101"},
    )
    assert reused.status_code == 409
    assert reused.json()["code"] == "idempotency_key_reused"

    # The same key is scoped per principal, so another buyer can use it.
    other = client.post(
        "/api/v1/applications",
        headers=_headers(OTHER, "create-a100"),
        json={"order_id": "A200"},
    )
    assert other.status_code == 201
    assert other.json()["id"] != first.json()["id"]


def test_idempotency_key_replays_confirm_and_survives_state_change(client):
    application_id, revision = complete_return(client)
    headers = _headers(DEMO, "confirm-replay")
    first = confirm(client, application_id, revision, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "pending_review"

    replay = confirm(client, application_id, revision, headers=headers)
    assert replay.status_code == 200
    assert replay.json() == first.json()

    without_key = confirm(client, application_id, revision)
    assert without_key.status_code == 409
    assert without_key.json()["code"] in {"invalid_state", "stale_revision"}

    different_payload = confirm(
        client,
        application_id,
        revision + 1,
        headers=headers,
    )
    assert different_payload.status_code == 409
    assert different_payload.json()["code"] == "idempotency_key_reused"

    with client.app.state.database.session() as session:
        confirms = session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(
                AuditLog.application_id == application_id,
                AuditLog.action == "application.confirmed",
            )
        )
        assert confirms == 1


def test_idempotency_key_replays_review_without_duplicate_ticket(client):
    application_id, revision = complete_return(client)
    assert confirm(client, application_id, revision).status_code == 200
    headers = _headers(REVIEWER, "review-replay")
    payload = {"revision": revision, "decision": "approve", "note": "核定无误"}

    first = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=headers,
        json=payload,
    )
    assert first.status_code == 200, first.text
    assert first.json()["ticket"] is not None
    replay = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=headers,
        json=payload,
    )
    assert replay.status_code == 200
    assert replay.json() == first.json()

    without_key = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json=payload,
    )
    assert without_key.status_code == 409
    assert without_key.json()["code"] == "stale_revision"

    with client.app.state.database.session() as session:
        assert session.scalar(select(func.count()).select_from(Ticket)) == 1
        records = session.scalars(select(IdempotencyRecord)).all()
        assert len(records) == 1
        assert records[0].status == "completed"
        assert records[0].response_status == 200


def test_failed_idempotent_request_is_not_cached(client):
    created = create_application(client, "A100")
    application_id = created.json()["id"]
    headers = _headers(DEMO, "confirm-after-fix")

    failed = confirm(client, application_id, 0, headers=headers)
    assert failed.status_code == 409
    assert failed.json()["code"] == "invalid_state"

    from tests.conftest import propose

    proposed = propose(
        client,
        application_id,
        0,
        "collecting",
        intent="return",
        field_updates={"sealed_state": "未拆封", "return_reason": "不合适"},
    )
    assert proposed.status_code == 200, proposed.text
    revision = proposed.json()["revision"]
    retried = confirm(client, application_id, revision, headers=headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "pending_review"


def test_invalid_idempotency_key_is_rejected(client):
    response = client.post(
        "/api/v1/applications",
        headers=_headers(DEMO, "not allowed"),
        json={"order_id": "A100"},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "invalid_idempotency_key"

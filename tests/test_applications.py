from __future__ import annotations

import pytest
from sqlalchemy.exc import IntegrityError

from app.domain.models import Application
from tests.conftest import (
    DEMO,
    OTHER,
    REVIEWER,
    complete_return,
    confirm,
    create_application,
    propose,
    upload_evidence,
)


def test_database_unique_index_blocks_a_second_open_application(app):
    with app.state.database.session() as session:
        session.add(
            Application(
                id="app_guard_one",
                user_id="demo",
                order_id="A100",
                status="collecting",
                active_skill=None,
                current_revision=0,
            )
        )
        session.commit()

    with app.state.database.session() as session:
        session.add(
            Application(
                id="app_guard_two",
                user_id="demo",
                order_id="A100",
                status="awaiting_confirmation",
                active_skill="return",
                current_revision=1,
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()


def test_create_application_assigns_id_and_reuses_open_application(client):
    first = create_application(client, "A100")
    assert first.status_code == 201
    body = first.json()
    assert body["id"].startswith("app_")
    assert body["status"] == "collecting"
    assert body["revision"] == 0
    assert body["active_skill"] is None
    assert body["draft"] is None
    assert body["in_progress"] is True
    assert body["missing_fields"] == []

    second = create_application(client, "A100")
    assert second.status_code == 200
    assert second.json()["id"] == body["id"]
    assert second.json()["revision"] == 0


def test_return_flow_collects_fields_then_generates_draft(client):
    application_id = create_application(client, "A100").json()["id"]

    first = propose(client, application_id, 0, "collecting", intent="return")
    assert first.status_code == 200
    body = first.json()
    assert body["active_skill"] == "return"
    assert body["revision"] == 1
    assert body["status"] == "collecting"
    assert body["missing_fields"] == ["sealed_state", "return_reason"]
    assert body["draft"] is None

    second = propose(
        client,
        application_id,
        body["revision"],
        body["status"],
        field_updates={
            "sealed_state": "未拆封",
            "return_reason": "不合适",
        },
    )
    assert second.status_code == 200
    body = second.json()
    assert body["status"] == "awaiting_confirmation"
    assert body["revision"] == 2
    assert body["missing_fields"] == []
    assert body["risk_flags"] == []
    assert body["draft"] is not None
    assert body["draft"]["intent"] == "return"
    assert body["draft"]["fields"]["return_reason"] == "不合适"
    assert body["policy_sources"][0]["source"] == "耳机售后手册 2026 §1"
    assert "签收七天内" in body["policy_sources"][0]["text"]

    # The draft is a persisted snapshot, so a fresh read returns the same data.
    fetched = client.get(
        f"/api/v1/applications/{application_id}",
        headers=DEMO,
    ).json()
    assert fetched["draft"] == body["draft"]


def test_opened_and_overdue_are_risk_flags_not_rejections(client):
    application_id = create_application(client, "A100").json()["id"]
    opened = propose(
        client,
        application_id,
        0,
        "collecting",
        intent="return",
        field_updates={"sealed_state": "已拆封", "return_reason": "不想要"},
    )
    assert opened.status_code == 200
    body = opened.json()
    assert body["status"] == "awaiting_confirmation"
    assert "opened" in body["risk_flags"]
    # Ordered 10 days ago but delivered 6 days ago; the deadline uses delivery.
    assert "overdue" not in body["risk_flags"]
    assert body["draft"]["risk_flags"] == body["risk_flags"]

    old_application = create_application(client, "A300").json()["id"]
    overdue = propose(
        client,
        old_application,
        0,
        "collecting",
        intent="return",
        field_updates={"sealed_state": "未拆封", "return_reason": "不想要"},
    )
    assert overdue.status_code == 200
    overdue_body = overdue.json()
    assert overdue_body["status"] == "awaiting_confirmation"
    assert "overdue" in overdue_body["risk_flags"]


def test_policy_version_uses_order_date_and_window_uses_delivery_date(client):
    application_id = create_application(client, "A400").json()["id"]
    response = propose(
        client,
        application_id,
        0,
        "collecting",
        intent="return",
        field_updates={"sealed_state": "未拆封", "return_reason": "不想要"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "awaiting_confirmation"
    assert "2025" in body["policy_sources"][0]["source"]
    assert "overdue" in body["risk_flags"]


def test_no_policy_escalates_even_when_fields_are_missing(client):
    application_id = create_application(client, "A500").json()["id"]
    response = propose(client, application_id, 0, "collecting", intent="return")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "escalated"
    assert body["revision"] == 1
    assert body["in_progress"] is False
    assert "no_policy" in body["risk_flags"]
    assert body["draft"] is None

    order = client.get("/api/v1/orders/A500", headers=DEMO).json()
    assert order["open_application"] is None
    denied = confirm(client, application_id, body["revision"])
    assert denied.status_code == 409
    assert denied.json()["code"] == "invalid_state"


def test_high_risk_keyword_escalates_regardless_of_missing_fields(client):
    application_id = create_application(client, "A100").json()["id"]
    response = propose(
        client,
        application_id,
        0,
        "collecting",
        intent="exchange",
        buyer_message="耳机充电时起火了，我要投诉",
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "escalated"
    assert "high_risk_keyword" in body["risk_flags"]
    assert body["draft"] is None
    assert body["active_skill"] == "exchange"


def test_invalid_field_updates_do_not_advance_state(client):
    application_id = create_application(client, "A100").json()["id"]
    no_intent = propose(client, application_id, 0, "collecting")
    assert no_intent.status_code == 422
    assert no_intent.json()["code"] == "intent_required"

    first = propose(client, application_id, 0, "collecting", intent="return")
    assert first.status_code == 200
    revision = first.json()["revision"]

    bad_enum = propose(
        client,
        application_id,
        revision,
        "collecting",
        field_updates={"sealed_state": "拆过了"},
    )
    assert bad_enum.status_code == 422
    assert bad_enum.json()["code"] == "invalid_field"

    unknown = propose(
        client,
        application_id,
        revision,
        "collecting",
        field_updates={"unknown": "x"},
    )
    assert unknown.status_code == 422
    assert unknown.json()["code"] == "unknown_field"

    invalid_evidence = propose(
        client,
        application_id,
        revision,
        "collecting",
        intent="exchange",
        field_updates={"evidence_id": "http://example.com/video.mp4"},
    )
    assert invalid_evidence.status_code == 422
    assert invalid_evidence.json()["code"] == "invalid_field"

    missing_evidence = propose(
        client,
        application_id,
        revision,
        "collecting",
        intent="exchange",
        field_updates={"evidence_id": "ev_0000000000000000"},
    )
    assert missing_evidence.status_code == 422
    assert missing_evidence.json()["code"] == "invalid_evidence"

    current = client.get(
        f"/api/v1/applications/{application_id}",
        headers=DEMO,
    ).json()
    assert current["revision"] == revision
    assert current["status"] == "collecting"
    assert current["active_skill"] == "return"


def test_stale_base_revision_is_rejected(client):
    application_id = create_application(client, "A100").json()["id"]
    assert propose(client, application_id, 0, "collecting", intent="return").status_code == 200
    stale = propose(client, application_id, 0, "collecting", intent="return")
    assert stale.status_code == 409
    assert stale.json()["code"] == "stale_revision"
    assert stale.json()["current_revision"] == 1
    assert stale.json()["current_status"] == "collecting"


def test_clearing_required_field_returns_to_collecting(client):
    application_id, revision = complete_return(client, "A100")
    cleared = propose(
        client,
        application_id,
        revision,
        "awaiting_confirmation",
        intent="return",
        clear_fields=["sealed_state"],
    )
    assert cleared.status_code == 200
    body = cleared.json()
    assert body["status"] == "collecting"
    assert body["revision"] == revision + 1
    assert body["missing_fields"] == ["sealed_state"]
    assert body["fields"] == {"return_reason": "不合适"}
    assert body["draft"] is None

    refilled = propose(
        client,
        application_id,
        body["revision"],
        body["status"],
        field_updates={"sealed_state": "未拆封"},
    )
    assert refilled.status_code == 200
    assert refilled.json()["status"] == "awaiting_confirmation"
    assert refilled.json()["missing_fields"] == []


def test_intent_switch_in_pending_review_returns_to_collecting(client):
    application_id, revision = complete_return(client, "A100")
    pending = confirm(client, application_id, revision)
    assert pending.status_code == 200
    assert pending.json()["status"] == "pending_review"
    assert pending.json()["confirmed_revision"] == revision

    # Evidence may still be uploaded before the review is completed.
    evidence = upload_evidence(client, application_id)
    assert evidence.status_code == 200

    switched = propose(
        client,
        application_id,
        revision,
        "pending_review",
        intent="exchange",
    )
    assert switched.status_code == 200
    body = switched.json()
    assert body["status"] == "collecting"
    assert body["active_skill"] == "exchange"
    assert body["fields"] == {}
    assert body["missing_fields"] == ["fault_description", "evidence_id"]
    assert body["confirmed_revision"] is None
    assert body["revision"] == revision + 1

    old_confirm = confirm(client, application_id, revision)
    assert old_confirm.status_code == 409
    assert old_confirm.json()["code"] == "stale_revision"

    old_review = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": revision, "decision": "approve"},
    )
    assert old_review.status_code == 409
    assert old_review.json()["code"] == "stale_revision"

    filled = propose(
        client,
        application_id,
        body["revision"],
        body["status"],
        field_updates={
            "fault_description": "左耳无声",
            "evidence_id": evidence.json()["evidence_id"],
        },
    )
    assert filled.status_code == 200
    assert filled.json()["status"] == "awaiting_confirmation"
    new_revision = filled.json()["revision"]
    assert confirm(client, application_id, new_revision).status_code == 200
    approved = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": new_revision, "decision": "approve"},
    )
    assert approved.status_code == 200
    assert approved.json()["application"]["status"] == "approved"


def test_intent_switch_ignores_leftover_fields_from_old_skill(client):
    application_id, revision = complete_return(client, "A100")
    switched = propose(
        client,
        application_id,
        revision,
        "awaiting_confirmation",
        intent="exchange",
        field_updates={
            "sealed_state": "未拆封",
            "return_reason": "买错了",
            "fault_description": "左耳无声",
        },
        clear_fields=["sealed_state"],
    )
    assert switched.status_code == 200, switched.text
    body = switched.json()
    assert body["status"] == "collecting"
    assert body["active_skill"] == "exchange"
    assert body["fields"] == {"fault_description": "左耳无声"}
    assert body["missing_fields"] == ["evidence_id"]

    unknown = propose(
        client,
        application_id,
        body["revision"],
        "collecting",
        field_updates={"not_a_real_field": "x"},
    )
    assert unknown.status_code == 422
    assert unknown.json()["code"] == "unknown_field"


def test_open_only_list_returns_the_buyers_in_progress_applications(client):
    open_one = create_application(client, "A100").json()["id"]
    open_two = create_application(client, "A101").json()["id"]
    escalated = create_application(client, "A500").json()["id"]
    assert propose(client, escalated, 0, "collecting", intent="return").status_code == 200
    assert create_application(client, "A200", OTHER).status_code == 201

    open_list = client.get(
        "/api/v1/applications?open_only=true",
        headers=DEMO,
    )
    assert open_list.status_code == 200
    ids = {item["id"] for item in open_list.json()}
    assert ids == {open_one, open_two}

    all_ids = {item["id"] for item in client.get("/api/v1/applications", headers=DEMO).json()}
    assert escalated in all_ids
    assert all_ids == {open_one, open_two, escalated}

    other_ids = {item["id"] for item in client.get("/api/v1/applications", headers=OTHER).json()}
    assert open_one not in other_ids

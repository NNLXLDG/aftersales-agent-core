from __future__ import annotations

from tests.conftest import (
    DEMO,
    OTHER,
    REVIEWER,
    complete_return,
    confirm,
    create_application,
    propose,
)


def _pending_return(client, order_id: str = "A100") -> tuple[str, int]:
    application_id, revision = complete_return(client, order_id)
    pending = confirm(client, application_id, revision)
    assert pending.status_code == 200, pending.text
    return application_id, revision


def test_review_queue_approve_creates_one_ticket_and_releases_order(client):
    application_id, revision = _pending_return(client)

    queue = client.get("/api/v1/review/queue", headers=REVIEWER)
    assert queue.status_code == 200
    queued_ids = [item["id"] for item in queue.json()]
    assert application_id in queued_ids

    approved = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": revision, "decision": "approve", "note": "材料齐全"},
    )
    assert approved.status_code == 200, approved.text
    result = approved.json()
    assert result["application"]["status"] == "approved"
    assert result["application"]["in_progress"] is False
    assert result["application"]["confirmed_revision"] == revision
    assert result["application"]["reviewed_revision"] == revision
    assert result["ticket"]["application_id"] == application_id
    assert result["ticket"]["status"] == "created"
    assert result["ticket"]["snapshot"]["revision"] == revision
    ticket_id = result["ticket"]["id"]
    open_after_approval = client.get(
        "/api/v1/applications?open_only=true",
        headers=DEMO,
    )
    assert application_id not in [item["id"] for item in open_after_approval.json()]

    fetched = client.get(
        f"/api/v1/applications/{application_id}",
        headers=DEMO,
    ).json()
    assert fetched["ticket_id"] == ticket_id
    assert fetched["status"] == "approved"

    order = client.get("/api/v1/orders/A100", headers=DEMO).json()
    assert order["open_application"] is None

    # A repeated approval cannot create a second ticket.
    repeated = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": revision, "decision": "approve"},
    )
    assert repeated.status_code == 409
    assert repeated.json()["code"] == "stale_revision"

    queue_after = client.get("/api/v1/review/queue", headers=REVIEWER)
    assert application_id not in [item["id"] for item in queue_after.json()]

    # Terminal applications release the one-open-application slot for the order.
    new_application = create_application(client, "A100")
    assert new_application.status_code == 201
    assert new_application.json()["id"] != application_id


def test_reject_is_terminal_without_ticket_and_allows_new_application(client):
    application_id, revision = _pending_return(client)
    rejected = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": revision, "decision": "reject", "note": "凭证不清晰"},
    )
    assert rejected.status_code == 200, rejected.text
    result = rejected.json()
    assert result["application"]["status"] == "rejected"
    assert result["application"]["in_progress"] is False
    assert result["ticket"] is None
    assert result["application"]["ticket_id"] is None

    second_review = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": revision, "decision": "approve"},
    )
    assert second_review.status_code == 409

    old_proposal = propose(
        client,
        application_id,
        revision,
        "rejected",
        intent="return",
    )
    assert old_proposal.status_code == 409
    assert old_proposal.json()["code"] == "invalid_state"

    order = client.get("/api/v1/orders/A100", headers=DEMO).json()
    assert order["open_application"] is None
    new_application = create_application(client, "A100")
    assert new_application.status_code == 201
    assert new_application.json()["id"] != application_id


def test_buyer_change_invalidates_reviewer_version(client):
    application_id, revision = _pending_return(client)

    changed = propose(
        client,
        application_id,
        revision,
        "pending_review",
        intent="return",
        field_updates={"return_reason": "买错了颜色"},
    )
    assert changed.status_code == 200, changed.text
    changed_body = changed.json()
    assert changed_body["status"] == "awaiting_confirmation"
    assert changed_body["revision"] == revision + 1
    assert changed_body["confirmed_revision"] is None

    stale_review = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": revision, "decision": "approve"},
    )
    assert stale_review.status_code == 409
    assert stale_review.json()["code"] == "stale_revision"
    assert stale_review.json()["current_revision"] == revision + 1
    assert stale_review.json()["current_status"] == "awaiting_confirmation"

    # Reviewer cannot approve the new revision until the buyer confirms it again.
    early_review = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": revision + 1, "decision": "approve"},
    )
    assert early_review.status_code == 409

    new_revision = changed_body["revision"]
    assert confirm(client, application_id, new_revision).status_code == 200
    approved = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": new_revision, "decision": "approve"},
    )
    assert approved.status_code == 200
    assert approved.json()["application"]["status"] == "approved"
    assert approved.json()["ticket"]["snapshot"]["fields"]["return_reason"] == "买错了颜色"


def test_identical_proposal_while_pending_review_does_not_invalidate_confirmation(client):
    application_id, revision = _pending_return(client)
    same = propose(
        client,
        application_id,
        revision,
        "pending_review",
        intent="return",
        field_updates={
            "sealed_state": "未拆封",
            "return_reason": "不合适",
        },
    )
    assert same.status_code == 200, same.text
    body = same.json()
    assert body["status"] == "pending_review"
    assert body["revision"] == revision
    assert body["confirmed_revision"] == revision

    approved = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": revision, "decision": "approve"},
    )
    assert approved.status_code == 200
    assert approved.json()["application"]["status"] == "approved"


def test_audit_trail_and_cross_tenant_access(client):
    application_id, revision = _pending_return(client)
    approved = client.post(
        f"/api/v1/applications/{application_id}/review",
        headers=REVIEWER,
        json={"revision": revision, "decision": "approve"},
    )
    assert approved.status_code == 200

    audit = client.get(
        f"/api/v1/applications/{application_id}/audit",
        headers=DEMO,
    )
    assert audit.status_code == 200
    actions = [row["action"] for row in audit.json()]
    assert "application.created" in actions
    assert "application.proposed" in actions
    assert "application.confirmed" in actions
    assert "application.approved" in actions
    assert "ticket.created" in actions
    assert "evidence.uploaded" not in actions

    assert (
        client.get(
            f"/api/v1/applications/{application_id}/audit",
            headers=OTHER,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/applications/{application_id}/audit",
            headers=REVIEWER,
        ).status_code
        == 200
    )

from __future__ import annotations

from tests.conftest import DEMO, REVIEWER


def _create(client, message="耳机左耳没声音，想换货"):
    return client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A100", "message": message},
    )


def test_happy_path_exchange_and_single_ticket(client):
    response = _create(client)
    assert response.status_code == 201
    application = response.json()
    app_id = application["id"]
    assert application["skill"] == "exchange"
    assert application["status"] == "collecting"
    assert application["missing_fields"] == ["evidence"]
    assert application["revision"] == 0

    response = client.post(
        f"/api/v1/applications/{app_id}/messages",
        headers=DEMO,
        json={"message": "视频凭证编号：VID-001"},
    )
    assert response.status_code == 200
    application = response.json()
    assert application["fields"]["evidence"] == "VID-001"
    assert application["missing_fields"] == []
    assert application["status"] == "awaiting_confirmation"
    assert application["revision"] == 1
    assert application["draft"]["policy_sources"][0]["source"] == "耳机售后手册 2026 §2"

    # Cannot review before the user confirms.
    premature = client.post(
        f"/api/v1/applications/{app_id}/review",
        headers=REVIEWER,
        json={"decision": "approve", "revision": 1},
    )
    assert premature.status_code == 409
    assert premature.json()["code"] == "invalid_state"

    confirmed = client.post(
        f"/api/v1/applications/{app_id}/confirm",
        headers=DEMO,
        json={"revision": 1},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "pending_review"

    queue = client.get("/api/v1/review/queue", headers=REVIEWER).json()
    assert [item["id"] for item in queue] == [app_id]

    stale = client.post(
        f"/api/v1/applications/{app_id}/review",
        headers=REVIEWER,
        json={"decision": "approve", "revision": 999},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "stale_revision"

    approved = client.post(
        f"/api/v1/applications/{app_id}/review",
        headers=REVIEWER,
        json={"decision": "approve", "revision": 1},
    )
    assert approved.status_code == 200
    body = approved.json()
    assert body["status"] == "approved"
    ticket_id = body["ticket"]["id"]
    assert body["ticket"]["application_id"] == app_id

    # Approval retry is idempotent and the unique ticket constraint is intact.
    repeated = client.post(
        f"/api/v1/applications/{app_id}/review",
        headers=REVIEWER,
        json={"decision": "approve", "revision": 1},
    )
    assert repeated.status_code == 200
    assert repeated.json()["ticket"]["id"] == ticket_id

    with client.app.state.session_factory() as db:
        from sqlalchemy import func, select

        from app.models import Ticket

        count = db.scalar(select(func.count()).select_from(Ticket).where(Ticket.application_id == app_id))
        assert count == 1

    closed = client.post(
        f"/api/v1/applications/{app_id}/messages",
        headers=DEMO,
        json={"message": "我还有问题"},
    )
    assert closed.status_code == 409
    assert closed.json()["code"] == "application_closed"


def test_return_flow_revision_and_stale_approval(client):
    created = _create(client, "耳机不想要了，想无理由退货").json()
    app_id = created["id"]
    assert created["skill"] == "return"
    assert created["missing_fields"] == ["condition"]

    supplemented = client.post(
        f"/api/v1/applications/{app_id}/messages",
        headers=DEMO,
        json={"message": "耳机还没拆封，不想要了，想无理由退货"},
    ).json()
    assert supplemented["fields"]["condition"] == "未拆封"
    assert supplemented["revision"] == 1
    assert supplemented["status"] == "awaiting_confirmation"

    assert client.post(
        f"/api/v1/applications/{app_id}/confirm",
        headers=DEMO,
        json={"revision": 1},
    ).status_code == 200

    # A supplement after confirmation invalidates the old revision.
    changed = client.post(
        f"/api/v1/applications/{app_id}/messages",
        headers=DEMO,
        json={"message": "改成已拆封吧"},
    ).json()
    assert changed["fields"]["condition"] == "已拆封"
    assert changed["revision"] == 2
    assert changed["status"] == "awaiting_confirmation"

    stale_confirm = client.post(
        f"/api/v1/applications/{app_id}/confirm",
        headers=DEMO,
        json={"revision": 1},
    )
    assert stale_confirm.status_code == 409
    assert stale_confirm.json()["code"] == "stale_revision"

    assert client.post(
        f"/api/v1/applications/{app_id}/confirm",
        headers=DEMO,
        json={"revision": 2},
    ).status_code == 200

    stale_review = client.post(
        f"/api/v1/applications/{app_id}/review",
        headers=REVIEWER,
        json={"decision": "approve", "revision": 1},
    )
    assert stale_review.status_code == 409
    assert stale_review.json()["code"] == "stale_revision"

    approved = client.post(
        f"/api/v1/applications/{app_id}/review",
        headers=REVIEWER,
        json={"decision": "approve", "revision": 2},
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"
    assert approved.json()["ticket"] is not None


def test_unknown_intent_asks_for_clarification(client):
    response = _create(client, "帮我查一下订单 A100 现在到哪了")
    assert response.status_code == 201
    body = response.json()
    assert body["skill"] is None
    assert body["revision"] == 0
    assert body["draft"] is None
    assert "无理由退货" in body["reply"]
    assert "质量故障换货" in body["reply"]


def test_confirm_and_review_share_the_thread_lease(client):
    import asyncio

    created = _create(client, "耳机左耳没声音，想换货").json()
    app_id = created["id"]
    thread_id = created["thread_id"]
    supplemented = client.post(
        f"/api/v1/applications/{app_id}/messages",
        headers=DEMO,
        json={"message": "视频凭证编号：VID-001"},
    ).json()
    revision = supplemented["revision"]
    gate = client.app.state.gate
    lease_key = f"lock:turn:{thread_id}"

    token = asyncio.run(gate.acquire_lock(lease_key, 30))
    assert token is not None
    try:
        blocked = client.post(
            f"/api/v1/applications/{app_id}/confirm",
            headers=DEMO,
            json={"revision": revision},
        )
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "turn_in_progress"
    finally:
        asyncio.run(gate.release_lock(lease_key, token))

    assert client.post(
        f"/api/v1/applications/{app_id}/confirm",
        headers=DEMO,
        json={"revision": revision},
    ).status_code == 200

    token = asyncio.run(gate.acquire_lock(lease_key, 30))
    assert token is not None
    try:
        blocked = client.post(
            f"/api/v1/applications/{app_id}/review",
            headers=REVIEWER,
            json={"decision": "approve", "revision": revision},
        )
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "turn_in_progress"
    finally:
        asyncio.run(gate.release_lock(lease_key, token))

    approved = client.post(
        f"/api/v1/applications/{app_id}/review",
        headers=REVIEWER,
        json={"decision": "approve", "revision": revision},
    )
    assert approved.status_code == 200

from __future__ import annotations

import pytest

from tests.conftest import DEMO, OTHER, REVIEWER


def test_missing_and_invalid_token_are_rejected(client):
    assert client.get("/api/v1/me").status_code == 401
    assert client.get("/api/v1/me", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_orders_and_applications_are_tenant_scoped(client):
    # The other user's order exists in the DB but is not visible to demo.
    assert client.get("/api/v1/orders", headers=DEMO).json()[0]["order_id"] == "A100"
    assert client.get("/api/v1/orders/A200", headers=DEMO).status_code == 404
    assert client.get("/api/v1/orders/A100", headers=OTHER).status_code == 404
    assert "A200" not in [o["order_id"] for o in client.get("/api/v1/orders", headers=DEMO).json()]

    # Cannot create an application against another user's order.
    response = client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A200", "message": "想换货"},
    )
    assert response.status_code == 404

    created = client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A100", "message": "耳机左耳没声音，想换货"},
    ).json()
    app_id = created["id"]

    # Guessing an application id does not reveal it to another tenant.
    assert client.get(f"/api/v1/applications/{app_id}", headers=OTHER).status_code == 404
    assert client.post(
        f"/api/v1/applications/{app_id}/messages",
        headers=OTHER,
        json={"message": "我可以看到吗"},
    ).status_code == 404
    assert client.post(
        f"/api/v1/applications/{app_id}/confirm",
        headers=OTHER,
        json={"revision": 1},
    ).status_code == 404

    # Reviewer can inspect by design (but cannot send customer turns).
    assert client.get(f"/api/v1/applications/{app_id}", headers=REVIEWER).status_code == 200
    assert client.post(
        f"/api/v1/applications/{app_id}/messages",
        headers=REVIEWER,
        json={"message": "越权客户消息"},
    ).status_code == 404


def test_request_context_override_is_rejected(client):
    response = client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={
            "order_id": "A100",
            "message": "想换货",
            "user_id": "other",
        },
    )
    assert response.status_code == 422

    created = client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A100", "message": "耳机左耳没声音，想换货"},
    ).json()
    response = client.post(
        f"/api/v1/applications/{created['id']}/messages",
        headers=DEMO,
        json={"message": "凭证编号：VID-001", "thread_id": "another-thread"},
    )
    assert response.status_code == 422


def test_reviewer_endpoints_require_reviewer_role(client):
    assert client.get("/api/v1/review/queue", headers=DEMO).status_code == 403
    assert client.post(
        "/api/v1/applications/nope/review",
        headers=DEMO,
        json={"decision": "approve", "revision": 1},
    ).status_code == 403

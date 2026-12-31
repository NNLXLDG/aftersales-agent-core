from __future__ import annotations

from tests.conftest import DEMO, OTHER, REVIEWER, create_application


def test_missing_and_invalid_tokens_are_rejected(client):
    assert client.get("/api/v1/orders").status_code == 401
    invalid = client.get(
        "/api/v1/orders",
        headers={"Authorization": "Bearer not-a-token"},
    )
    assert invalid.status_code == 401
    assert invalid.json()["code"] == "unauthorized"

    me = client.get("/api/v1/me", headers=DEMO)
    assert me.status_code == 200
    assert me.json() == {"user_id": "demo", "role": "customer"}
    assert client.get("/api/v1/me", headers=REVIEWER).json()["role"] == "reviewer"


def test_orders_and_application_are_tenant_scoped(client):
    orders = client.get("/api/v1/orders", headers=DEMO)
    assert orders.status_code == 200
    order_ids = [item["order_id"] for item in orders.json()]
    assert "A100" in order_ids
    assert "A200" not in order_ids
    assert client.get("/api/v1/orders/A200", headers=DEMO).status_code == 404
    assert client.get("/api/v1/orders/A100", headers=OTHER).status_code == 404

    # A buyer cannot open an application against someone else's order.
    assert create_application(client, "A200", DEMO).status_code == 404

    created = create_application(client, "A100", DEMO)
    assert created.status_code == 201
    application_id = created.json()["id"]
    assert client.get(f"/api/v1/applications/{application_id}", headers=OTHER).status_code == 404
    assert client.get(f"/api/v1/applications/{application_id}", headers=REVIEWER).status_code == 200
    assert (
        client.get(f"/api/v1/applications/{application_id}/audit", headers=OTHER).status_code == 404
    )


def test_role_boundaries(client):
    assert client.get("/api/v1/orders", headers=REVIEWER).status_code == 403
    assert create_application(client, "A100", REVIEWER).status_code == 403
    assert client.get("/api/v1/review/queue", headers=DEMO).status_code == 403

    created = create_application(client, "A100", DEMO)
    application_id = created.json()["id"]
    assert (
        client.post(
            f"/api/v1/applications/{application_id}/confirm",
            headers=REVIEWER,
            json={"revision": 0},
        ).status_code
        == 403
    )


def test_order_card_shows_direct_open_application_summary(client):
    created = create_application(client, "A100", DEMO)
    application_id = created.json()["id"]

    order = client.get("/api/v1/orders/A100", headers=DEMO)
    assert order.status_code == 200
    assert order.json()["open_application"] == {
        "id": application_id,
        "status": "collecting",
        "active_skill": None,
    }

    # The order card path stays a direct persisted read; it needs no chat turn.
    assert order.json()["open_application"]["id"] == application_id

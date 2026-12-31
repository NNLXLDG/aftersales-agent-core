from __future__ import annotations

import os
from datetime import date

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import RedisError

from app.config import Settings
from app.domain.models import Order
from app.factory import create_app

DEMO = {"Authorization": "Bearer demo-buyer-token"}
OTHER = {"Authorization": "Bearer other-buyer-token"}
REVIEWER = {"Authorization": "Bearer reviewer-token"}

TEST_REDIS_URL = os.environ.get(
    "AFTERSALES_TEST_REDIS_URL",
    "redis://127.0.0.1:6379/15",
)

ORDER_ROWS = [
    {
        "order_id": "A100",
        "user_id": "demo",
        "item_name": "降噪蓝牙耳机 Pro",
        "category": "耳机",
        "ordered_at": date(2026, 12, 20),
        "delivered_at": date(2026, 12, 24),
    },
    {
        "order_id": "A101",
        "user_id": "demo",
        "item_name": "运动耳机 Mini",
        "category": "耳机",
        "ordered_at": date(2026, 12, 26),
        "delivered_at": date(2026, 12, 28),
    },
    {
        "order_id": "A300",
        "user_id": "demo",
        "item_name": "机械键盘 K2",
        "category": "键盘",
        "ordered_at": date(2026, 12, 10),
        "delivered_at": date(2026, 12, 12),
    },
    {
        "order_id": "A200",
        "user_id": "other",
        "item_name": "降噪蓝牙耳机 Pro",
        "category": "耳机",
        "ordered_at": date(2026, 12, 20),
        "delivered_at": date(2026, 12, 24),
    },
    {
        "order_id": "A301",
        "user_id": "other",
        "item_name": "机械键盘 K2",
        "category": "键盘",
        "ordered_at": date(2026, 12, 10),
        "delivered_at": date(2026, 12, 12),
    },
    {
        "order_id": "A400",
        "user_id": "demo",
        "item_name": "旧款蓝牙耳机",
        "category": "耳机",
        "ordered_at": date(2025, 6, 1),
        "delivered_at": date(2025, 6, 3),
    },
    {
        "order_id": "A500",
        "user_id": "demo",
        "item_name": "移动电源",
        "category": "充电宝",
        "ordered_at": date(2026, 12, 1),
        "delivered_at": date(2026, 12, 2),
    },
]


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        evidence_dir=tmp_path / "evidence",
        evidence_max_bytes=1024,
        seed_demo=False,
        business_date=date(2026, 12, 30),
        codex_workspace_root=tmp_path / "agents",
        codex_home=tmp_path / "codex_home",
        deepseek_api_key=None,
        redis_url=TEST_REDIS_URL,
    )


@pytest.fixture(scope="session", autouse=True)
def _require_redis():
    client = Redis.from_url(TEST_REDIS_URL)
    try:
        client.ping()
    except RedisError:
        client.close()
        pytest.exit(
            "Phase 3 tests require a real Redis 7. "
            f"Could not reach {TEST_REDIS_URL}. Run `docker compose up -d redis` first.",
            returncode=2,
        )
    client.close()


@pytest.fixture(autouse=True)
def _clean_test_redis():
    client = Redis.from_url(TEST_REDIS_URL)
    client.flushdb()
    try:
        yield
    finally:
        client.flushdb()
        client.close()


@pytest.fixture
def app(settings: Settings):
    application = create_app(settings)
    with application.state.database.session() as session:
        session.add_all([Order(**row) for row in ORDER_ROWS])
        session.commit()
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def create_application(client: TestClient, order_id: str = "A100", headers=None):
    return client.post(
        "/api/v1/applications",
        headers=headers or DEMO,
        json={"order_id": order_id},
    )


def propose(
    client: TestClient,
    application_id: str,
    base_revision: int,
    base_status: str,
    *,
    headers=None,
    **payload,
):
    return client.post(
        f"/api/v1/applications/{application_id}/proposals",
        headers=headers or DEMO,
        json={
            "base_revision": base_revision,
            "base_status": base_status,
            **payload,
        },
    )


def confirm(client: TestClient, application_id: str, revision: int, *, headers=None):
    return client.post(
        f"/api/v1/applications/{application_id}/confirm",
        headers=headers or DEMO,
        json={"revision": revision},
    )


def upload_evidence(
    client: TestClient,
    application_id: str,
    *,
    headers=None,
    filename: str = "fault.mp4",
    content: bytes = b"fake-mp4-bytes",
):
    return client.post(
        f"/api/v1/applications/{application_id}/evidence",
        headers=headers or DEMO,
        files={"file": (filename, content, "video/mp4")},
    )


def complete_return(client: TestClient, order_id: str = "A100", **extra):
    created = create_application(client, order_id)
    application_id = created.json()["id"]
    first = propose(
        client,
        application_id,
        0,
        "collecting",
        intent="return",
        field_updates={
            "sealed_state": "未拆封",
            "return_reason": "不合适",
        },
        **extra,
    )
    assert first.status_code == 200, first.text
    return application_id, first.json()["revision"]


def complete_exchange(client: TestClient, order_id: str = "A100"):
    created = create_application(client, order_id)
    application_id = created.json()["id"]
    evidence = upload_evidence(client, application_id)
    assert evidence.status_code == 200, evidence.text
    response = propose(
        client,
        application_id,
        0,
        "collecting",
        intent="exchange",
        field_updates={
            "fault_description": "左耳无声",
            "evidence_id": evidence.json()["evidence_id"],
        },
    )
    assert response.status_code == 200, response.text
    return application_id, response.json()["revision"]

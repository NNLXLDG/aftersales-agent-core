from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy import func, select

from app.config import Settings
from app.db import Database
from app.domain.models import (
    Application,
    AuditLog,
    Base,
    IdempotencyRecord,
    Order,
    Ticket,
)
from app.factory import create_app
from tests.conftest import (
    DEMO,
    ORDER_ROWS,
    REVIEWER,
    TEST_REDIS_URL,
    complete_return,
    confirm,
)

MYSQL_URL = os.environ.get("AFTERSALES_TEST_MYSQL_URL")

pytestmark = pytest.mark.skipif(
    not MYSQL_URL,
    reason="Set AFTERSALES_TEST_MYSQL_URL to run real MySQL 8 integration tests",
)


@pytest.fixture
def mysql_settings(tmp_path) -> Settings:
    assert MYSQL_URL
    probe = Database(MYSQL_URL)
    Base.metadata.drop_all(probe.engine)
    probe.engine.dispose()
    return Settings(
        database_url=MYSQL_URL,
        evidence_dir=tmp_path / "evidence",
        evidence_max_bytes=1024,
        seed_demo=False,
        business_date=date(2026, 12, 30),
        codex_workspace_root=tmp_path / "agents",
        codex_home=tmp_path / "codex_home",
        deepseek_api_key=None,
        redis_url=TEST_REDIS_URL,
    )


@pytest.fixture
def mysql_app(mysql_settings: Settings):
    application = create_app(mysql_settings)
    with application.state.database.session() as session:
        session.add_all([Order(**row) for row in ORDER_ROWS])
        session.commit()
    return application


@pytest.fixture
def mysql_client(mysql_app):
    with TestClient(mysql_app) as client:
        yield client


def _post_concurrently(apps, path: str, make_request):
    barrier = Barrier(len(apps))

    def worker(app, index: int):
        with TestClient(app) as client:
            barrier.wait(timeout=15)
            response = client.post(path, **make_request(index))
            return response.status_code, response.json()

    with ThreadPoolExecutor(max_workers=len(apps)) as pool:
        futures = [pool.submit(worker, app, index) for index, app in enumerate(apps)]
        return [future.result(timeout=30) for future in futures]


def test_mysql_open_order_unique_and_dialect(mysql_client):
    assert mysql_client.app.state.database.dialect_name == "mysql"
    first = mysql_client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A100"},
    )
    assert first.status_code == 201, first.text
    second = mysql_client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A100"},
    )
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]

    with mysql_client.app.state.database.session() as session:
        count = session.scalar(
            select(func.count()).select_from(Application).where(Application.order_id == "A100")
        )
        assert count == 1


def test_redis_lock_blocks_turn_confirm_and_review_across_workers(mysql_client):
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    application_id, revision = complete_return(mysql_client)
    lock_key = f"lock:application:{application_id}"
    try:
        assert redis.set(lock_key, "other-worker", nx=True, px=30_000)

        blocked_turn = mysql_client.post(
            f"/api/v1/applications/{application_id}/messages/stream",
            headers=DEMO,
            json={"message": "我想退货"},
        )
        assert blocked_turn.status_code == 409
        assert blocked_turn.json()["code"] == "turn_in_progress"

        blocked_confirm = confirm(mysql_client, application_id, revision)
        assert blocked_confirm.status_code == 409
        assert blocked_confirm.json()["code"] == "application_busy"
        state = mysql_client.get(
            f"/api/v1/applications/{application_id}",
            headers=DEMO,
        ).json()
        assert state["status"] == "awaiting_confirmation"

        assert redis.delete(lock_key) == 1
        confirmed = confirm(mysql_client, application_id, revision)
        assert confirmed.status_code == 200, confirmed.text

        assert redis.set(lock_key, "other-worker", nx=True, px=30_000)
        review_payload = {"revision": revision, "decision": "approve"}
        blocked_review = mysql_client.post(
            f"/api/v1/applications/{application_id}/review",
            headers=REVIEWER,
            json=review_payload,
        )
        assert blocked_review.status_code == 409
        assert blocked_review.json()["code"] == "application_busy"
        with mysql_client.app.state.database.session() as session:
            assert session.scalar(select(func.count()).select_from(Ticket)) == 0

        assert redis.delete(lock_key) == 1
        reviewed = mysql_client.post(
            f"/api/v1/applications/{application_id}/review",
            headers=REVIEWER,
            json=review_payload,
        )
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["ticket"] is not None
    finally:
        redis.delete(lock_key)
        redis.close()


def test_concurrent_confirm_only_one_succeeds(mysql_settings, mysql_app):
    with TestClient(mysql_app) as client:
        application_id, revision = complete_return(client)
    second_app = create_app(mysql_settings)
    results = _post_concurrently(
        [mysql_app, second_app],
        f"/api/v1/applications/{application_id}/confirm",
        lambda _index: {"headers": DEMO, "json": {"revision": revision}},
    )
    statuses = [status for status, _body in results]
    assert statuses.count(200) == 1
    assert statuses.count(409) == 1
    assert results[statuses.index(409)][1]["code"] in {
        "application_busy",
        "invalid_state",
        "stale_revision",
    }
    state = second_app.state.database.SessionLocal()
    try:
        app_row = state.get(Application, application_id)
        assert app_row is not None
        assert app_row.status == "pending_review"
        confirmations = state.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(
                AuditLog.application_id == application_id,
                AuditLog.action == "application.confirmed",
            )
        )
        assert confirmations == 1
    finally:
        state.close()


def test_concurrent_review_produces_one_ticket(mysql_settings, mysql_app):
    with TestClient(mysql_app) as client:
        application_id, revision = complete_return(client)
        assert confirm(client, application_id, revision).status_code == 200
    second_app = create_app(mysql_settings)
    payload = {"revision": revision, "decision": "approve"}
    results = _post_concurrently(
        [mysql_app, second_app],
        f"/api/v1/applications/{application_id}/review",
        lambda _index: {"headers": REVIEWER, "json": payload},
    )
    statuses = [status for status, _body in results]
    assert statuses.count(200) == 1
    assert statuses.count(409) == 1

    with second_app.state.database.session() as session:
        assert session.scalar(select(func.count()).select_from(Ticket)) == 1
        ticket_audits = session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(
                AuditLog.application_id == application_id,
                AuditLog.action == "ticket.created",
            )
        )
        assert ticket_audits == 1


def test_concurrent_idempotent_create_returns_same_result(mysql_settings, mysql_app):
    second_app = create_app(mysql_settings)
    headers = {**DEMO, "Idempotency-Key": "concurrent-create"}
    results = _post_concurrently(
        [mysql_app, second_app],
        "/api/v1/applications",
        lambda _index: {"headers": headers, "json": {"order_id": "A100"}},
    )
    assert [status for status, _body in results] == [201, 201]
    assert results[0][1] == results[1][1]

    with mysql_app.state.database.session() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(Application).where(Application.order_id == "A100")
            )
            == 1
        )
        records = session.scalars(
            select(IdempotencyRecord).where(
                IdempotencyRecord.scope == "create:demo",
                IdempotencyRecord.idem_key == "concurrent-create",
            )
        ).all()
        assert len(records) == 1
        assert records[0].status == "completed"


def test_concurrent_create_without_idempotency_reuses_same_application(
    mysql_settings,
    mysql_app,
):
    second_app = create_app(mysql_settings)
    results = _post_concurrently(
        [mysql_app, second_app],
        "/api/v1/applications",
        lambda _index: {"headers": DEMO, "json": {"order_id": "A100"}},
    )
    statuses = sorted(status for status, _body in results)
    assert statuses == [200, 201]
    assert results[0][1]["id"] == results[1][1]["id"]

    with mysql_app.state.database.session() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(Application).where(Application.order_id == "A100")
            )
            == 1
        )
        created_audits = session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "application.created")
        )
        assert created_audits == 1


def test_concurrent_idempotent_review_returns_same_ticket(mysql_settings, mysql_app):
    with TestClient(mysql_app) as client:
        application_id, revision = complete_return(client)
        assert confirm(client, application_id, revision).status_code == 200
    second_app = create_app(mysql_settings)
    headers = {**REVIEWER, "Idempotency-Key": "concurrent-review"}
    payload = {"revision": revision, "decision": "approve"}
    results = _post_concurrently(
        [mysql_app, second_app],
        f"/api/v1/applications/{application_id}/review",
        lambda _index: {"headers": headers, "json": payload},
    )
    assert [status for status, _body in results] == [200, 200]
    assert results[0][1] == results[1][1]

    with second_app.state.database.session() as session:
        assert session.scalar(select(func.count()).select_from(Ticket)) == 1
        records = session.scalars(
            select(IdempotencyRecord).where(
                IdempotencyRecord.scope == f"review:reviewer:{application_id}",
                IdempotencyRecord.idem_key == "concurrent-review",
            )
        ).all()
        assert len(records) == 1
        assert records[0].status == "completed"

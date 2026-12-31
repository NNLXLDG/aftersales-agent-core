#!/usr/bin/env python3
"""Real Phase 3 check: two Uvicorn workers + MySQL 8 + Redis 7.

The script prepares an isolated test database, starts a two-worker server,
then verifies shared Redis locking, durable Idempotency-Key handling and
concurrent confirm/review behaviour over real HTTP.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import httpx
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

from app.db import Database
from app.domain.models import (
    Application,
    AuditLog,
    Base,
    IdempotencyRecord,
    Ticket,
)
from app.infra.seed import seed_orders

DEMO = {"Authorization": "Bearer demo-buyer-token"}
REVIEWER = {"Authorization": "Bearer reviewer-token"}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _post_many(base: str, requests: list[dict]) -> list[tuple[int, dict]]:
    barrier = Barrier(len(requests))

    def worker(request: dict) -> tuple[int, dict]:
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
            barrier.wait(timeout=15)
            response = client.post(
                f"{base}{request['path']}",
                headers=request["headers"],
                json=request["json"],
            )
            return response.status_code, response.json()

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return list(pool.map(worker, requests))


def _wait_healthy(client: httpx.Client, base: str, deadline: float) -> None:
    while True:
        try:
            health = client.get(f"{base}/health")
            if health.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        if time.time() > deadline:
            raise RuntimeError("server did not become healthy")
        time.sleep(0.25)


def main() -> int:
    mysql_url = os.environ.get(
        "AFTERSALES_TEST_MYSQL_URL",
        "mysql+pymysql://after_sales:after_sales@127.0.0.1:3307/after_sales_test",
    )
    redis_url = os.environ.get(
        "AFTERSALES_E2E_REDIS_URL",
        "redis://127.0.0.1:6379/12",
    )

    database = Database(mysql_url)
    redis = Redis.from_url(redis_url, socket_timeout=5.0)
    try:
        with database.engine.connect() as connection:
            mysql_version = str(connection.execute(text("SELECT VERSION()")).scalar_one())
        redis.ping()
        redis_version = str(redis.info("server").get("redis_version", ""))
        if int(mysql_version.split(".", 1)[0]) < 8:
            print(f"MySQL 8+ is required; got {mysql_version}", file=sys.stderr)
            return 2
        if int(redis_version.split(".", 1)[0]) < 7:
            print(f"Redis 7+ is required; got {redis_version}", file=sys.stderr)
            return 2
        Base.metadata.drop_all(database.engine)
        Base.metadata.create_all(database.engine)
        seed_orders(database, PROJECT_ROOT / "knowledge" / "seed.json")
        redis.flushdb()
    except (SQLAlchemyError, RedisError, OSError) as exc:
        print(
            "MySQL 8 + Redis 7 are required. Run `docker compose up -d` first.\n"
            "Check AFTERSALES_TEST_MYSQL_URL / AFTERSALES_E2E_REDIS_URL. "
            f"Error: {exc}",
            file=sys.stderr,
        )
        return 2
    finally:
        database.engine.dispose()
        redis.close()

    print(f"mysql={mysql_version} redis={redis_version} workers=2")

    with tempfile.TemporaryDirectory(prefix="after-sales-phase3-") as temp:
        temp_path = Path(temp)
        port = _free_port()
        base = f"http://127.0.0.1:{port}/api/v1"
        log_path = temp_path / "server.log"
        env = os.environ.copy()
        env.update(
            {
                "AFTERSALES_DATABASE_URL": mysql_url,
                "AFTERSALES_REDIS_URL": redis_url,
                "AFTERSALES_EVIDENCE_DIR": str(temp_path / "evidence"),
                "AFTERSALES_SEED_DEMO": "false",
                "AFTERSALES_BUSINESS_DATE": "2026-12-30",
                "AFTERSALES_CODEX_HOME": str(temp_path / "codex_home"),
                "AFTERSALES_CODEX_WORKSPACE_ROOT": str(temp_path / "agents"),
            }
        )
        log_handle = log_path.open("wb")
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--workers",
                "2",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
                _wait_healthy(client, base, time.time() + 45)

                create_key = "phase3-create"
                created = _post_many(
                    base,
                    [
                        {
                            "path": "/applications",
                            "headers": {**DEMO, "Idempotency-Key": create_key},
                            "json": {"order_id": "A100"},
                        },
                        {
                            "path": "/applications",
                            "headers": {**DEMO, "Idempotency-Key": create_key},
                            "json": {"order_id": "A100"},
                        },
                    ],
                )
                if [status for status, _body in created] != [201, 201]:
                    raise RuntimeError(f"concurrent idempotent create failed: {created}")
                if created[0][1] != created[1][1]:
                    raise RuntimeError("concurrent idempotent create returned different bodies")
                application_id = created[0][1]["id"]

                proposed = client.post(
                    f"{base}/applications/{application_id}/proposals",
                    headers=DEMO,
                    json={
                        "base_revision": 0,
                        "base_status": "collecting",
                        "intent": "return",
                        "field_updates": {
                            "sealed_state": "未拆封",
                            "return_reason": "买错了",
                        },
                    },
                )
                if proposed.status_code != 200:
                    raise RuntimeError(f"proposal failed: {proposed.text}")
                revision = proposed.json()["revision"]

                confirm_key = "phase3-confirm"
                confirmed = _post_many(
                    base,
                    [
                        {
                            "path": f"/applications/{application_id}/confirm",
                            "headers": {**DEMO, "Idempotency-Key": confirm_key},
                            "json": {"revision": revision},
                        },
                        {
                            "path": f"/applications/{application_id}/confirm",
                            "headers": {**DEMO, "Idempotency-Key": confirm_key},
                            "json": {"revision": revision},
                        },
                    ],
                )
                if [status for status, _body in confirmed] != [200, 200]:
                    raise RuntimeError(f"concurrent idempotent confirm failed: {confirmed}")
                if confirmed[0][1]["status"] != "pending_review":
                    raise RuntimeError("confirm did not enter pending_review")

                review_key = "phase3-review"
                reviewed = _post_many(
                    base,
                    [
                        {
                            "path": f"/applications/{application_id}/review",
                            "headers": {**REVIEWER, "Idempotency-Key": review_key},
                            "json": {"revision": revision, "decision": "approve"},
                        },
                        {
                            "path": f"/applications/{application_id}/review",
                            "headers": {**REVIEWER, "Idempotency-Key": review_key},
                            "json": {"revision": revision, "decision": "approve"},
                        },
                    ],
                )
                if [status for status, _body in reviewed] != [200, 200]:
                    raise RuntimeError(f"concurrent idempotent review failed: {reviewed}")
                if reviewed[0][1] != reviewed[1][1]:
                    raise RuntimeError("concurrent idempotent review returned different bodies")
                ticket_id = reviewed[0][1]["ticket"]["id"]

                second = client.post(
                    f"{base}/applications",
                    headers=DEMO,
                    json={"order_id": "A101"},
                )
                if second.status_code != 201:
                    raise RuntimeError(f"second application failed: {second.text}")
                second_id = second.json()["id"]
                second_proposed = client.post(
                    f"{base}/applications/{second_id}/proposals",
                    headers=DEMO,
                    json={
                        "base_revision": 0,
                        "base_status": "collecting",
                        "intent": "return",
                        "field_updates": {
                            "sealed_state": "未拆封",
                            "return_reason": "买错了",
                        },
                    },
                )
                if second_proposed.status_code != 200:
                    raise RuntimeError(f"second proposal failed: {second_proposed.text}")
                second_revision = second_proposed.json()["revision"]

                lock_owner = Redis.from_url(redis_url, decode_responses=True)
                lock_key = f"lock:application:{second_id}"
                try:
                    if not lock_owner.set(lock_key, "external-worker", nx=True, px=30_000):
                        raise RuntimeError("could not take the Redis lock")
                    blocked_turn = client.post(
                        f"{base}/applications/{second_id}/messages/stream",
                        headers=DEMO,
                        json={"message": "我想退货"},
                    )
                    blocked_confirm = client.post(
                        f"{base}/applications/{second_id}/confirm",
                        headers=DEMO,
                        json={"revision": second_revision},
                    )
                finally:
                    lock_owner.delete(lock_key)
                    lock_owner.close()
                if blocked_turn.status_code != 409:
                    raise RuntimeError(f"turn bypassed the Redis lock: {blocked_turn.text}")
                if blocked_confirm.status_code != 409:
                    raise RuntimeError(f"confirm bypassed the Redis lock: {blocked_confirm.text}")
                if blocked_confirm.json().get("code") != "application_busy":
                    raise RuntimeError(f"unexpected lock error: {blocked_confirm.text}")
                released_confirm = client.post(
                    f"{base}/applications/{second_id}/confirm",
                    headers=DEMO,
                    json={"revision": second_revision},
                )
                if released_confirm.status_code != 200:
                    raise RuntimeError(
                        f"confirm after lock release failed: {released_confirm.text}"
                    )
        except Exception:
            log_handle.flush()
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
            print("server log tail:\n" + tail, file=sys.stderr)
            raise
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            log_handle.close()

    database = Database(mysql_url)
    try:
        with database.session() as session:
            applications = session.scalar(select(func.count()).select_from(Application))
            tickets = session.scalar(select(func.count()).select_from(Ticket))
            confirmations = session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.action == "application.confirmed")
            )
            idempotency_records = session.scalar(
                select(func.count()).select_from(IdempotencyRecord)
            )
    finally:
        database.engine.dispose()
    redis = Redis.from_url(redis_url, socket_timeout=5.0)
    try:
        redis.flushdb()
    finally:
        redis.close()

    if applications != 2 or tickets != 1 or confirmations != 2 or idempotency_records != 3:
        raise RuntimeError(
            "unexpected final counts: "
            f"applications={applications} tickets={tickets} "
            f"confirmations={confirmations} idempotency_records={idempotency_records}"
        )

    print("Phase 3 E2E OK")
    print(
        json.dumps(
            {
                "application_id": application_id,
                "ticket_id": ticket_id,
                "applications": applications,
                "tickets": tickets,
                "confirm_audits": confirmations,
                "idempotency_records": idempotency_records,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RedisError as exc:
        print(f"Redis error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

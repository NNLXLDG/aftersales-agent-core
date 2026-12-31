#!/usr/bin/env python3
"""Phase 4 load test: order-card reads and model timeout/retry admission.

The model-retry phase injects a non-responsive local model-provider endpoint.
Codex itself is real and times out through the real orchestrator retry path;
no DeepSeek tokens are consumed by this script. The order-card phase runs
against a real MySQL 8 server.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
from redis import Redis
from sqlalchemy import text

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

from app.db import Database
from app.domain.models import Base
from app.infra.seed import seed_orders

DEMO = {"Authorization": "Bearer demo-buyer-token"}
OTHER = {"Authorization": "Bearer other-buyer-token"}
ORDER_IDS = ["A100", "A101", "A300"]
APP_REQUESTS = [
    (DEMO, "A100"),
    (DEMO, "A101"),
    (DEMO, "A300"),
    (OTHER, "A200"),
    (OTHER, "A301"),
]


class BlankProviderHandler(socketserver.BaseRequestHandler):
    """Accept a provider request, then stay silent so Codex times out."""

    def handle(self):
        try:
            self.request.settimeout(0.5)
            self.request.recv(65536)
        except OSError:
            pass
        time.sleep(30)


class BlankProviderServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    position = (len(sorted_values) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    if lower == upper:
        return sorted_values[lower]
    weight = position - lower
    return sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight


def _latency_report(latencies: list[float]) -> dict[str, float]:
    values = sorted(latencies)
    return {
        "p50_ms": round(_percentile(values, 0.50), 2),
        "p95_ms": round(_percentile(values, 0.95), 2),
        "p99_ms": round(_percentile(values, 0.99), 2),
        "max_ms": round(values[-1], 2) if values else 0.0,
    }


async def _wait_healthy(client: httpx.AsyncClient, base: str, deadline: float) -> None:
    while True:
        try:
            response = await client.get(f"{base}/health")
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        if time.time() > deadline:
            raise RuntimeError("server did not become healthy")
        await asyncio.sleep(0.25)


async def _order_load(
    base: str,
    *,
    total: int,
    concurrency: int,
) -> dict:
    latencies: list[float] = []
    status_counts: dict[str, int] = {}
    failures: list[str] = []
    semaphore = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(
        max_connections=max(concurrency * 2, 20),
        max_keepalive_connections=max(concurrency, 10),
    )
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=5.0),
        limits=limits,
    )

    async def one(index: int) -> None:
        async with semaphore:
            if index % 2 == 0:
                path = "/orders"
            else:
                path = f"/orders/{ORDER_IDS[index % len(ORDER_IDS)]}"
            started = time.perf_counter()
            try:
                response = await client.get(
                    f"{base}{path}",
                    headers=DEMO,
                )
                latencies.append((time.perf_counter() - started) * 1000)
                key = str(response.status_code)
                status_counts[key] = status_counts.get(key, 0) + 1
                if response.status_code != 200:
                    failures.append(response.text[:200])
            except Exception as exc:  # noqa: BLE001
                status_counts["exception"] = status_counts.get("exception", 0) + 1
                failures.append(repr(exc))

    started = time.perf_counter()
    try:
        await asyncio.gather(*(one(index) for index in range(total)))
    finally:
        await client.aclose()
    wall_seconds = max(time.perf_counter() - started, 0.001)
    return {
        "requests": total,
        "concurrency": concurrency,
        "statuses": status_counts,
        "failures": failures[:5],
        "rps": round(total / wall_seconds, 1),
        "wall_seconds": round(wall_seconds, 3),
        **_latency_report(latencies),
    }


async def _create_model_apps(client: httpx.AsyncClient, base: str) -> list[dict]:
    applications = []
    for index, (token, order_id) in enumerate(APP_REQUESTS):
        response = await client.post(
            f"{base}/applications",
            headers={**token, "Idempotency-Key": f"load-create-{index}-{order_id}"},
            json={"order_id": order_id},
        )
        if response.status_code != 201:
            raise RuntimeError(f"could not create load application: {response.text}")
        applications.append(
            {
                "id": response.json()["id"],
                "token": token,
                "order_id": order_id,
            }
        )
    return applications


async def _model_turn(
    client: httpx.AsyncClient,
    base: str,
    application: dict,
    barrier: asyncio.Event,
) -> dict:
    await barrier.wait()
    started = time.perf_counter()
    events: list[tuple[str, dict]] = []
    status_code = 0
    error_body: dict | None = None
    async with client.stream(
        "POST",
        f"{base}/applications/{application['id']}/messages/stream",
        headers=application["token"],
        json={"message": "我想无理由退货，耳机还没拆封，买错了。"},
    ) as response:
        status_code = response.status_code
        if status_code == 200:
            event_name: str | None = None
            async for line in response.aiter_lines():
                if line.startswith("event: "):
                    event_name = line[len("event: ") :]
                elif line.startswith("data: ") and event_name is not None:
                    events.append((event_name, json.loads(line[len("data: ") :])))
        else:
            raw = await response.aread()
            try:
                error_body = json.loads(raw)
            except json.JSONDecodeError:
                error_body = {"raw": raw.decode("utf-8", "replace")}
    return {
        "order_id": application["order_id"],
        "status_code": status_code,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "error_body": error_body,
        "events": events,
    }


async def _model_retry_load(base: str) -> dict:
    timeout = httpx.Timeout(90.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        applications = await _create_model_apps(client, base)
        barrier = asyncio.Event()
        tasks = [
            asyncio.create_task(_model_turn(client, base, application, barrier))
            for application in applications
        ]
        await asyncio.sleep(0.4)
        barrier.set()
        results = await asyncio.gather(*tasks)

    summaries = []
    for result in results:
        retries = [data for name, data in result["events"] if name == "turn.retrying"]
        turn_errors = [data for name, data in result["events"] if name == "turn.error"]
        queued = [
            data
            for name, data in result["events"]
            if name == "turn.status" and data.get("stage") == "queued"
        ]
        summaries.append(
            {
                "order_id": result["order_id"],
                "status_code": result["status_code"],
                "elapsed_ms": result["elapsed_ms"],
                "queued": [item.get("queue_position") for item in queued],
                "retry_reasons": [item.get("reason") for item in retries],
                "error_codes": [item.get("code") for item in turn_errors],
                "error_body": result["error_body"],
            }
        )
    http_200 = sum(1 for result in results if result["status_code"] == 200)
    queue_full = sum(
        1
        for result in results
        if result["status_code"] == 503
        and (result["error_body"] or {}).get("code") == "model_queue_full"
    )
    for result in results:
        if result["status_code"] != 200:
            continue
        retry_reasons = [
            data.get("reason") for name, data in result["events"] if name == "turn.retrying"
        ]
        if "timeout" not in retry_reasons:
            raise RuntimeError(f"expected a timeout retry, got {retry_reasons}")
        error_codes = [data.get("code") for name, data in result["events"] if name == "turn.error"]
        if "model_timeout" not in error_codes:
            raise RuntimeError(f"expected model_timeout after retry, got {error_codes}")
    if queue_full < 1:
        raise RuntimeError(f"expected at least one model_queue_full response; got {summaries}")
    if http_200 + queue_full != len(results):
        raise RuntimeError(f"unexpected model statuses: {summaries}")

    latencies = [result["elapsed_ms"] for result in results]
    return {
        "turns": len(results),
        "http_200": http_200,
        "queue_full": queue_full,
        "queued_turns": sum(1 for summary in summaries if summary["queued"]),
        "retrying_turns": sum(1 for summary in summaries if "timeout" in summary["retry_reasons"]),
        "model_timeout_turns": sum(
            1 for summary in summaries if "model_timeout" in summary["error_codes"]
        ),
        "latency": _latency_report(latencies),
        "details": summaries,
    }


async def _run(args: argparse.Namespace, *, mysql_url: str, redis_url: str) -> int:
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
    except Exception as exc:  # noqa: BLE001
        print(
            "MySQL 8 + Redis 7 are required. Run `docker compose up -d` first.\n"
            "Check AFTERSALES_TEST_MYSQL_URL and AFTERSALES_E2E_REDIS_URL. "
            f"Error: {exc}",
            file=sys.stderr,
        )
        return 2
    finally:
        database.engine.dispose()
        redis.close()

    print(f"mysql={mysql_version} redis={redis_version} workers=1")

    provider = BlankProviderServer(("127.0.0.1", 0), BlankProviderHandler)
    provider_port = provider.server_address[1]
    provider_thread = threading.Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()

    with tempfile.TemporaryDirectory(prefix="after-sales-load-") as temp:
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
                "AFTERSALES_MODEL_PROVIDER": "loadtest",
                "AFTERSALES_MODEL_PROVIDER_NAME": "Load Test Provider",
                "AFTERSALES_MODEL_NAME": "load-test-model",
                "AFTERSALES_MODEL_BASE_URL": f"http://127.0.0.1:{provider_port}/",
                "AFTERSALES_MODEL_API_KEY": "load-test-placeholder",
                "AFTERSALES_MODEL_API_KEY_ENV": "LOAD_TEST_API_KEY",
                "AFTERSALES_CODEX_TIMEOUT_SECONDS": "1.0",
                "AFTERSALES_MODEL_MAX_CONCURRENCY": "2",
                "AFTERSALES_MODEL_MAX_QUEUE": "2",
                "AFTERSALES_MODEL_QUEUE_TIMEOUT_SECONDS": "30",
                "AFTERSALES_RATE_LIMIT_RATE_PER_SECOND": "1000",
                "AFTERSALES_RATE_LIMIT_BURST": "1000",
                "AFTERSALES_RATE_LIMIT_MAX_SOFT_WAIT_MS": "0",
            }
        )
        log_handle = log_path.open("wb")
        server = subprocess.Popen(  # noqa: ASYNC220 - long-lived server, not blocking work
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
                "1",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                await _wait_healthy(client, base, time.time() + 45)

            results: dict[str, object] = {}
            if args.mode in {"all", "orders"}:
                results["orders"] = await _order_load(
                    base,
                    total=args.orders,
                    concurrency=args.concurrency,
                )
                async with httpx.AsyncClient(timeout=10.0) as client:
                    health = (await client.get(f"{base}/health")).json()
                results["orders"]["health_after"] = {
                    "model_in_flight": health["model_in_flight"],
                    "model_queued": health["model_queued"],
                    "database": health["database"],
                }
            if args.mode in {"all", "model"}:
                results["model_retry"] = await _model_retry_load(base)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    health = (await client.get(f"{base}/health")).json()
                results["model_retry"]["health_after"] = {
                    "model_in_flight": health["model_in_flight"],
                    "model_queued": health["model_queued"],
                }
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

    provider.shutdown()
    provider.server_close()
    redis = Redis.from_url(redis_url, socket_timeout=5.0)
    try:
        redis.flushdb()
    finally:
        redis.close()

    print("Phase 4 load test OK")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["all", "orders", "model"], default="all")
    parser.add_argument("--orders", type=int, default=2000)
    parser.add_argument("--concurrency", type=int, default=50)
    args = parser.parse_args()
    mysql_url = os.environ.get(
        "AFTERSALES_TEST_MYSQL_URL",
        "mysql+pymysql://after_sales:after_sales@127.0.0.1:3307/after_sales_test",
    )
    redis_url = os.environ.get(
        "AFTERSALES_E2E_REDIS_URL",
        "redis://127.0.0.1:6379/12",
    )
    return asyncio.run(_run(args, mysql_url=mysql_url, redis_url=redis_url))


if __name__ == "__main__":
    raise SystemExit(main())

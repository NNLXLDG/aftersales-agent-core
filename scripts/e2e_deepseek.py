#!/usr/bin/env python3
"""Real end-to-end check: live FastAPI + Codex app-server + DeepSeek.

This script intentionally uses the real configured model. It starts a
temporary server/database, runs an Agent conversation, switches intent,
uploads an evidence id, confirms, and has a reviewer approve the ticket.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from redis import Redis
from redis.exceptions import RedisError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

from app.config import Settings

DEMO = {"Authorization": "Bearer demo-buyer-token"}
REVIEWER = {"Authorization": "Bearer reviewer-token"}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _parse_sse(response: httpx.Response) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    event_name: str | None = None
    for line in response.iter_lines():
        if line.startswith("event: "):
            event_name = line[len("event: ") :]
        elif line.startswith("data: ") and event_name is not None:
            events.append((event_name, json.loads(line[len("data: ") :])))
    return events


def _turn(
    client: httpx.Client,
    base: str,
    application_id: str,
    message: str,
) -> list[tuple[str, dict]]:
    with client.stream(
        "POST",
        f"{base}/applications/{application_id}/messages/stream",
        headers=DEMO,
        json={"message": message},
    ) as response:
        if response.status_code != 200:
            raise RuntimeError(
                f"turn failed before SSE: {response.status_code} {response.read()!r}"
            )
        events = _parse_sse(response)
    errors = [data for name, data in events if name == "turn.error"]
    if errors:
        raise RuntimeError(f"agent turn returned turn.error: {errors[-1]}")
    if not any(name == "turn.completed" for name, _ in events):
        raise RuntimeError("agent turn ended without turn.completed")
    return events


def _state(client: httpx.Client, base: str, application_id: str) -> dict:
    response = client.get(f"{base}/applications/{application_id}", headers=DEMO)
    response.raise_for_status()
    return response.json()


def _thread_id(db_path: Path) -> str | None:
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            "select codex_thread_id from agent_threads order by created_at limit 1"
        ).fetchone()
        return row[0] if row else None
    finally:
        connection.close()


def main() -> int:
    settings = Settings()
    if settings.model_provider != "deepseek":
        print(
            "e2e_deepseek.py is the DeepSeek provider example. "
            "Configure AFTERSALES_MODEL_PROVIDER=deepseek to run it.",
            file=sys.stderr,
        )
        return 2
    configured = settings.model_api_key
    if configured is None or not configured.get_secret_value():
        print(
            "The configured model API key is missing. "
            "Set AFTERSALES_MODEL_API_KEY (or the legacy AFTERSALES_DEEPSEEK_API_KEY).",
            file=sys.stderr,
        )
        return 2
    redis_url = os.environ.get(
        "AFTERSALES_E2E_REDIS_URL",
        "redis://127.0.0.1:6379/13",
    )
    redis = Redis.from_url(redis_url, socket_timeout=5.0)
    try:
        redis.ping()
        redis.flushdb()
    except RedisError:
        print(
            f"Redis 7 is required at {redis_url}. Run `docker compose up -d redis` first.",
            file=sys.stderr,
        )
        return 2
    finally:
        redis.close()

    with tempfile.TemporaryDirectory(prefix="after-sales-e2e-") as temp:
        temp_path = Path(temp)
        port = _free_port()
        base = f"http://127.0.0.1:{port}/api/v1"
        db_path = temp_path / "e2e.db"
        log_path = temp_path / "server.log"
        env = os.environ.copy()
        env.update(
            {
                "AFTERSALES_DATABASE_URL": f"sqlite:///{db_path}",
                "AFTERSALES_EVIDENCE_DIR": str(temp_path / "evidence"),
                "AFTERSALES_SEED_DEMO": "true",
                "AFTERSALES_BUSINESS_DATE": "2026-12-30",
                "AFTERSALES_CODEX_HOME": str(temp_path / "codex_home"),
                "AFTERSALES_CODEX_WORKSPACE_ROOT": str(temp_path / "agents"),
                "AFTERSALES_REDIS_URL": redis_url,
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
            ],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(timeout=httpx.Timeout(300.0, connect=5.0)) as client:
                deadline = time.time() + 30
                while True:
                    try:
                        health = client.get(f"{base}/health")
                        if health.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    if time.time() > deadline:
                        raise RuntimeError("server did not become healthy")
                    time.sleep(0.25)

                created = client.post(
                    f"{base}/applications",
                    headers=DEMO,
                    json={"order_id": "A100"},
                )
                created.raise_for_status()
                application_id = created.json()["id"]

                first_events = _turn(
                    client,
                    base,
                    application_id,
                    "我想无理由退货，耳机还没拆封，买错了。",
                )
                tool_names = {data["name"] for name, data in first_events if name == "tool.started"}
                if not {"load_skill", "read_policy"}.issubset(tool_names):
                    raise RuntimeError(f"expected skill/policy tools, got {tool_names}")
                state = _state(client, base, application_id)
                if state["status"] != "awaiting_confirmation":
                    raise RuntimeError(f"unexpected first-turn state: {state['status']}")

                thread_before = _thread_id(db_path)
                _turn(
                    client,
                    base,
                    application_id,
                    "我改主意了，还是按质量故障换货吧，左耳没声音。",
                )
                switched = _state(client, base, application_id)
                if switched["status"] != "collecting":
                    raise RuntimeError(f"intent switch did not return to collecting: {switched}")
                if switched["active_skill"] != "exchange":
                    raise RuntimeError("intent switch did not select exchange")
                if switched["fields"] != {"fault_description": "左耳没声音"}:
                    raise RuntimeError(f"old-skill fields leaked: {switched['fields']}")
                if _thread_id(db_path) != thread_before:
                    raise RuntimeError("Codex thread was not resumed across turns")

                evidence = client.post(
                    f"{base}/applications/{application_id}/evidence",
                    headers=DEMO,
                    files={"file": ("fault.mp4", b"e2e-video-bytes", "video/mp4")},
                )
                evidence.raise_for_status()
                evidence_id = evidence.json()["evidence_id"]
                final_events = _turn(
                    client,
                    base,
                    application_id,
                    f"已上传故障视频，凭证编号是 {evidence_id}，故障是左耳没声音。",
                )
                complete = _state(client, base, application_id)
                if complete["status"] != "awaiting_confirmation":
                    raise RuntimeError(f"exchange draft not ready: {complete['status']}")
                if complete["fields"].get("evidence_id") != evidence_id:
                    raise RuntimeError("evidence id was not attached to the exchange draft")
                if not complete["draft"]:
                    raise RuntimeError("draft was not generated")
                if not any(name == "message.delta" for name, _ in final_events):
                    raise RuntimeError("no user-visible message.delta was streamed")

                revision = complete["revision"]
                confirmed = client.post(
                    f"{base}/applications/{application_id}/confirm",
                    headers=DEMO,
                    json={"revision": revision},
                )
                confirmed.raise_for_status()
                if confirmed.json()["status"] != "pending_review":
                    raise RuntimeError("buyer confirmation failed")

                review = client.post(
                    f"{base}/applications/{application_id}/review",
                    headers=REVIEWER,
                    json={
                        "revision": revision,
                        "decision": "approve",
                        "note": "e2e 核对通过",
                    },
                )
                review.raise_for_status()
                reviewed = review.json()
                if reviewed["application"]["status"] != "approved":
                    raise RuntimeError("reviewer approval failed")
                if not reviewed.get("ticket"):
                    raise RuntimeError("ticket was not created")

                messages = client.get(
                    f"{base}/applications/{application_id}/messages",
                    headers=DEMO,
                ).json()
                if len(messages) != 6 or {item["role"] for item in messages} != {
                    "user",
                    "assistant",
                }:
                    raise RuntimeError(f"unexpected message history: {messages}")

                print("DeepSeek E2E OK")
                print(f"application={application_id} thread={thread_before}")
                print(f"first_tools={sorted(tool_names)}")
                print(
                    f"final_status={reviewed['application']['status']} "
                    f"ticket={reviewed['ticket']['id']} messages={len(messages)}"
                )
        except Exception:
            log_handle.flush()
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-5000:]
            if tail:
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

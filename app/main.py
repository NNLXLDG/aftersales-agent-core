from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.agent import RulesAgent
from app.auth import Principal, get_principal, require_reviewer
from app.codex import CodexAppServerAgent
from app.config import Settings
from app.db import create_schema, create_sessionmaker, build_engine
from app.errors import AppError
from app.gate import Gate, build_gate
from app.memory import MemoryService
from app.policy import PolicyLibrary
from app.schemas import (
    ApplicationCreate,
    ApplicationView,
    ConfirmRequest,
    HealthView,
    MeView,
    MessageCreate,
    MemoryCreate,
    MemoryUpdate,
    MemoryView,
    OrderView,
    ReviewRequest,
)
from app.seed import seed_demo_data
from app.service import AfterSalesService
from app.skills import SkillRegistry
from app.tools import ToolDispatcher

logger = logging.getLogger(__name__)


def _sse(event: dict[str, Any]) -> str:
    return (
        f"event: {event['event']}\n"
        f"data: {json.dumps(event['data'], ensure_ascii=False)}\n\n"
    )


def _service(request: Request) -> AfterSalesService:
    return request.app.state.service


def create_app(settings: Settings | None = None, *, gate: Gate | None = None) -> FastAPI:
    settings = settings or Settings()
    claims = settings.token_claims()
    engine = build_engine(settings.database_url)
    create_schema(engine)
    session_factory = create_sessionmaker(engine)
    with session_factory() as db:
        seed_demo_data(db, str(settings.seed_path))

    registry = SkillRegistry(settings.skills_dir)
    policies = PolicyLibrary(settings.policies_path)
    tools = ToolDispatcher(policies)
    memory_service = MemoryService(session_factory)
    agent = CodexAppServerAgent(settings) if settings.agent_backend == "codex" else RulesAgent()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        active_gate = gate or await build_gate(settings)
        app.state.gate = active_gate
        app.state.service = AfterSalesService(
            settings=settings,
            session_factory=session_factory,
            registry=registry,
            policies=policies,
            tools=tools,
            gate=active_gate,
            agent=agent,
        )
        try:
            yield
        finally:
            await active_gate.close()
            engine.dispose()

    app = FastAPI(
        title="多用户电商售后工单 Agent",
        version="0.2.0",
        description=(
            "FastAPI gateway + Codex app-server. "
            "Per-user workspace/CODEX_HOME, progressive Skill loading, "
            "Redis turn locks and revisioned customer-service review."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.principal_claims = claims
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.registry = registry
    app.state.policies = policies
    app.state.memory_service = memory_service

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": exc.code, "message": exc.message},
        )

    # -------------------------------------------------------------- health/me
    @app.get("/healthz", response_model=HealthView)
    def healthz(request: Request) -> HealthView:
        with session_factory() as db:
            db.execute(text("SELECT 1"))
        return HealthView(
            database=make_url(settings.database_url).get_backend_name(),
            agent_backend=settings.agent_backend,
            redis=request.app.state.gate.kind,
        )

    @app.get("/api/v1/me", response_model=MeView)
    def me(request: Request, principal: Principal = Depends(get_principal)) -> MeView:
        return _service(request).me(principal)

    @app.get("/api/v1/memories", response_model=list[MemoryView])
    def list_memories(
        request: Request, principal: Principal = Depends(get_principal)
    ) -> list[MemoryView]:
        return request.app.state.memory_service.list(principal)

    @app.get("/api/v1/memories/{key}", response_model=MemoryView)
    def get_memory(
        key: str, request: Request, principal: Principal = Depends(get_principal)
    ) -> MemoryView:
        return request.app.state.memory_service.get(principal, key)

    @app.post("/api/v1/memories", response_model=MemoryView, status_code=201)
    def create_memory(
        payload: MemoryCreate,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> MemoryView:
        return request.app.state.memory_service.create(principal, payload)

    @app.patch("/api/v1/memories/{key}", response_model=MemoryView)
    def update_memory(
        key: str,
        payload: MemoryUpdate,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> MemoryView:
        return request.app.state.memory_service.update(principal, key, payload)

    @app.delete("/api/v1/memories/{key}", status_code=204)
    def delete_memory(
        key: str,
        request: Request,
        expected_version: int = Query(ge=1),
        principal: Principal = Depends(get_principal),
    ) -> Response:
        request.app.state.memory_service.delete(principal, key, expected_version)
        return Response(status_code=204)

    @app.get("/api/v1/orders", response_model=list[OrderView])
    def list_orders(
        request: Request, principal: Principal = Depends(get_principal)
    ) -> list[OrderView]:
        return _service(request).list_orders(principal)

    @app.get("/api/v1/orders/{order_id}", response_model=OrderView)
    def get_order(
        order_id: str, request: Request, principal: Principal = Depends(get_principal)
    ) -> OrderView:
        return _service(request).get_order(principal, order_id)

    # ------------------------------------------------------------ applications
    @app.post("/api/v1/applications", response_model=ApplicationView, status_code=201)
    async def create_application(
        payload: ApplicationCreate,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> ApplicationView:
        return await _service(request).create_application(principal, payload)

    @app.get("/api/v1/applications", response_model=list[ApplicationView])
    def list_applications(
        request: Request,
        principal: Principal = Depends(get_principal),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[ApplicationView]:
        return _service(request).list_applications(principal, limit=limit)

    @app.get("/api/v1/applications/{application_id}", response_model=ApplicationView)
    def get_application(
        application_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> ApplicationView:
        return _service(request).get_application(principal, application_id)

    @app.post(
        "/api/v1/applications/{application_id}/messages",
        response_model=ApplicationView,
    )
    async def send_message(
        application_id: str,
        payload: MessageCreate,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> ApplicationView:
        return await _service(request).send_message(principal, application_id, payload)

    @app.post("/api/v1/applications/{application_id}/messages/stream")
    async def stream_message(
        application_id: str,
        payload: MessageCreate,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> StreamingResponse:
        """SSE bridge over the app-server turn notifications."""

        async def event_stream():
            try:
                async for event in _service(request).stream_message(
                    principal, application_id, payload
                ):
                    yield _sse(event)
            except AppError as exc:
                # Headers are already sent for a streaming response; deliver a
                # structured error event so the client can still react to it.
                yield _sse(
                    {
                        "event": "error",
                        "data": {"code": exc.code, "message": exc.message},
                    }
                )

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post(
        "/api/v1/applications/{application_id}/confirm",
        response_model=ApplicationView,
    )
    async def confirm(
        application_id: str,
        payload: ConfirmRequest,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> ApplicationView:
        return await _service(request).confirm(principal, application_id, payload.revision)

    @app.post(
        "/api/v1/applications/{application_id}/review",
        response_model=ApplicationView,
    )
    async def review(
        application_id: str,
        payload: ReviewRequest,
        request: Request,
        principal: Principal = Depends(require_reviewer),
    ) -> ApplicationView:
        return await _service(request).review(principal, application_id, payload)

    @app.get("/api/v1/review/queue", response_model=list[ApplicationView])
    def review_queue(
        request: Request,
        principal: Principal = Depends(require_reviewer),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[ApplicationView]:
        return _service(request).review_queue(principal, limit=limit)

    @app.get("/api/v1/applications/{application_id}/audit")
    def audit_trail(
        application_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> list[dict[str, Any]]:
        return _service(request).audit_trail(principal, application_id)

    return app


app = create_app()

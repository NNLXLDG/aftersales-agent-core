from __future__ import annotations

import math
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis

from app.agent.codex_runtime import CodexRuntime
from app.api.routes import router
from app.application.applications import ApplicationService
from app.application.clock import BusinessClock
from app.application.conversations import ConversationService
from app.application.evidence import EvidenceService
from app.application.idempotency import IdempotencyService
from app.application.model_gate import ModelConcurrencyGate
from app.application.orchestrator import AgentTurnOrchestrator
from app.application.orders import OrderReadService
from app.application.rate_limit import UserRateLimiter
from app.application.reviews import ReviewService
from app.application.turn_lock import ApplicationLockManager
from app.config import Settings
from app.container import Services
from app.db import Database
from app.domain.policy import PolicyLibrary
from app.domain.skills import SkillRegistry
from app.errors import AppError
from app.infra.evidence_store import LocalEvidenceStore
from app.infra.seed import seed_orders


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    # Accessing the property validates the token table before serving requests.
    principal_claims = settings.principal_claims
    database = Database(settings.database_url)
    database.create_schema()
    if settings.seed_demo:
        seed_orders(database, settings.seed_path)

    skills = SkillRegistry.from_directory(settings.skills_dir)
    policies = PolicyLibrary(settings.policies_path)
    clock = BusinessClock(settings.business_date)
    store = LocalEvidenceStore(settings.evidence_dir)
    redis = Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=settings.redis_socket_timeout_seconds,
        socket_connect_timeout=settings.redis_socket_timeout_seconds,
    )
    locks = ApplicationLockManager(redis, ttl_ms=settings.application_lock_ttl_ms)
    idempotency = IdempotencyService(
        database.SessionLocal,
        wait_timeout_seconds=settings.idempotency_wait_timeout_seconds,
        poll_interval_seconds=settings.idempotency_poll_interval_seconds,
        stale_after_seconds=settings.idempotency_stale_after_seconds,
    )
    rate_limiter = UserRateLimiter(
        redis,
        window_seconds=settings.rate_limit_window_seconds,
        create_limit=settings.rate_limit_create_requests,
        model_limit=settings.rate_limit_model_turns,
    )
    model_gate = ModelConcurrencyGate(
        max_concurrent=settings.model_max_concurrency,
        max_queue=settings.model_max_queue,
        queue_timeout_seconds=settings.model_queue_timeout_seconds,
    )

    orders = OrderReadService(database.SessionLocal)
    applications = ApplicationService(
        database.SessionLocal,
        skills,
        policies,
        clock,
        settings.risk_keywords,
    )
    conversations = ConversationService(database.SessionLocal)
    runtime = CodexRuntime(settings)
    agent = AgentTurnOrchestrator(
        applications=applications,
        conversations=conversations,
        orders=orders,
        skills=skills,
        policies=policies,
        runtime=runtime,
        locks=locks,
        rate_limiter=rate_limiter,
        model_gate=model_gate,
    )
    services = Services(
        orders=orders,
        applications=applications,
        evidence=EvidenceService(
            database.SessionLocal,
            store,
            max_bytes=settings.evidence_max_bytes,
            allowed_extensions=settings.allowed_extensions,
        ),
        review=ReviewService(database.SessionLocal, skills),
        conversations=conversations,
        agent=agent,
        locks=locks,
        idempotency=idempotency,
        rate_limiter=rate_limiter,
        model_gate=model_gate,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            await redis.aclose()

    app = FastAPI(
        title="after-sales-agent",
        version="0.4.0",
        description=(
            "Phase 4: after-sales state machine with MySQL 8, Redis 7, "
            "Codex app-server Agent, SSE, rate limits, model queue and demo page."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.database = database
    app.state.skills = skills
    app.state.policies = policies
    app.state.evidence_store = store
    app.state.clock = clock
    app.state.agent_runtime = runtime
    app.state.redis = redis
    app.state.application_locks = locks
    app.state.idempotency = idempotency
    app.state.rate_limiter = rate_limiter
    app.state.model_gate = model_gate
    app.state.services = services
    app.state.principal_claims = principal_claims

    @app.exception_handler(AppError)
    async def _handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        headers: dict[str, str] = {}
        retry_after = exc.extra.get("retry_after_seconds")
        if isinstance(retry_after, (int, float)) and retry_after > 0:
            headers["Retry-After"] = str(math.ceil(retry_after))
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": exc.code, "message": exc.message, **exc.extra},
            headers=headers or None,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "code": "validation_error",
                "message": "请求参数不合法",
                "errors": jsonable_encoder(exc.errors()),
            },
        )

    @app.get("/", include_in_schema=False)
    def root() -> dict[str, str]:
        return {
            "service": settings.app_name,
            "phase": "Phase 4",
            "docs": "/docs",
            "demo": "/demo/",
        }

    app.include_router(router)
    app.mount(
        "/demo",
        StaticFiles(directory=Path(__file__).resolve().parent / "web", html=True),
        name="demo",
    )
    return app

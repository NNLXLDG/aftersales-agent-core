from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, File, Header, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

from app.application.idempotency import OperationResult
from app.auth import (
    Principal,
    get_principal,
    require_customer,
    require_reviewer,
)
from app.container import Services
from app.errors import AppError, conflict
from app.schemas import (
    ApplicationCreate,
    ApplicationView,
    AuditView,
    ConfirmRequest,
    EvidenceView,
    HealthView,
    MessageView,
    MeView,
    OrderView,
    ProposalRequest,
    ReviewRequest,
    ReviewResult,
    TurnMessageRequest,
)

router = APIRouter(prefix="/api/v1")


def get_services(request: Request) -> Services:
    return request.app.state.services


async def _acquire_application_lock(services: Services, application_id: str):
    lease = await services.locks.acquire(application_id)
    if lease is None:
        raise conflict(
            "application_busy",
            "该申请正在处理其他操作，请稍后重试",
            retryable=True,
        )
    return lease


def _sse(event: dict) -> str:
    return f"event: {event['event']}\ndata: {json.dumps(event['data'], ensure_ascii=False)}\n\n"


@router.get("/health", response_model=HealthView, tags=["system"])
def health(request: Request) -> HealthView:
    settings = request.app.state.settings
    database = request.app.state.database
    gate = request.app.state.model_gate.stats()
    return HealthView(
        service=settings.app_name,
        phase="Phase 4 - MySQL/Redis + Codex app-server + SSE + rate limits + model queue",
        database=database.dialect_name,
        model_in_flight=gate.in_flight,
        model_queued=gate.queued,
        model_max_concurrency=gate.max_concurrent,
        model_max_queue=gate.max_queue,
    )


@router.get("/me", response_model=MeView, tags=["system"])
def me(principal: Principal = Depends(get_principal)) -> MeView:
    return MeView(user_id=principal.user_id, role=principal.role)


@router.get("/orders", response_model=list[OrderView], tags=["orders"])
def list_orders(
    principal: Principal = Depends(require_customer),
    services: Services = Depends(get_services),
) -> list[OrderView]:
    return services.orders.list_orders(principal.user_id)


@router.get("/orders/{order_id}", response_model=OrderView, tags=["orders"])
def get_order(
    order_id: str,
    principal: Principal = Depends(require_customer),
    services: Services = Depends(get_services),
) -> OrderView:
    return services.orders.get_order(principal.user_id, order_id)


@router.post(
    "/applications",
    response_model=ApplicationView,
    status_code=201,
    tags=["applications"],
)
async def create_application(
    payload: ApplicationCreate,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(require_customer),
    services: Services = Depends(get_services),
) -> ApplicationView:
    async def operation():
        await services.rate_limiter.check_create(principal.user_id)
        view, created = await asyncio.to_thread(
            services.applications.create,
            principal,
            payload.order_id,
        )
        return OperationResult(
            status_code=201 if created else 200,
            body=view.model_dump(mode="json"),
        )

    result = await services.idempotency.execute(
        scope=f"create:{principal.user_id}",
        key=idempotency_key,
        payload=payload.model_dump(mode="json"),
        operation=operation,
    )
    response.status_code = result.status_code
    return result.body


@router.get("/applications", response_model=list[ApplicationView], tags=["applications"])
def list_applications(
    open_only: bool = Query(default=False),
    principal: Principal = Depends(require_customer),
    services: Services = Depends(get_services),
) -> list[ApplicationView]:
    return services.applications.list_applications(
        principal.user_id,
        open_only=open_only,
    )


@router.get(
    "/applications/{application_id}",
    response_model=ApplicationView,
    tags=["applications"],
)
def get_application(
    application_id: str,
    principal: Principal = Depends(get_principal),
    services: Services = Depends(get_services),
) -> ApplicationView:
    return services.applications.get_application(principal, application_id)


@router.post(
    "/applications/{application_id}/messages/stream",
    tags=["agent"],
)
async def stream_agent_message(
    application_id: str,
    payload: TurnMessageRequest,
    request: Request,
    principal: Principal = Depends(require_customer),
    services: Services = Depends(get_services),
) -> StreamingResponse:
    # User-level rate limiting happens before the application lock. A soft
    # wait is handled inside the SSE stream so the client sees progress while
    # no Redis lock or model-queue slot is held.
    admission = await services.agent.admit_turn(principal, application_id)
    lease_box = [admission.lease]

    async def release_current_lease() -> None:
        lease = lease_box[0]
        lease_box[0] = None
        if lease is not None:
            await services.agent.release_turn(lease)

    async def event_stream():
        try:
            if admission.wait_ms > 0:
                yield _sse(
                    services.agent.rate_limit_waiting_event(
                        admission.turn_id,
                        admission.wait_ms,
                    )
                )
                waiting = await services.agent.wait_for_rate_limit(
                    admission.wait_ms,
                    is_disconnected=request.is_disconnected,
                )
                if not waiting:
                    return
                try:
                    lease = await services.agent.acquire_turn_lease(
                        principal,
                        application_id,
                    )
                except AppError as exc:
                    yield _sse(
                        services.agent.turn_error_event(
                            admission.turn_id,
                            exc,
                        )
                    )
                    return
                lease_box[0] = lease

            lease = lease_box[0]
            if lease is None:
                return
            agent_stream = services.agent.stream_turn(
                principal,
                application_id,
                payload.message,
                lease=lease,
                turn_id=admission.turn_id,
            )
            try:
                async for event in agent_stream:
                    yield _sse(event)
            finally:
                await agent_stream.aclose()
        finally:
            await release_current_lease()

    try:
        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
            background=BackgroundTask(release_current_lease),
        )
    except Exception:
        await release_current_lease()
        raise


@router.get(
    "/applications/{application_id}/messages",
    response_model=list[MessageView],
    tags=["agent"],
)
def list_application_messages(
    application_id: str,
    limit: int = Query(default=200, ge=1, le=500),
    principal: Principal = Depends(get_principal),
    services: Services = Depends(get_services),
) -> list[MessageView]:
    services.applications.get_application(principal, application_id)
    return services.conversations.list_messages(application_id, limit=limit)


@router.post(
    "/applications/{application_id}/proposals",
    response_model=ApplicationView,
    tags=["applications"],
)
async def apply_proposal(
    application_id: str,
    payload: ProposalRequest,
    principal: Principal = Depends(require_customer),
    services: Services = Depends(get_services),
) -> ApplicationView:
    await asyncio.to_thread(
        services.applications.get_application,
        principal,
        application_id,
    )
    lease = await _acquire_application_lock(services, application_id)
    try:
        return await asyncio.to_thread(
            services.applications.apply_proposal,
            principal,
            application_id,
            payload,
        )
    finally:
        await lease.release()


@router.post(
    "/applications/{application_id}/confirm",
    response_model=ApplicationView,
    tags=["applications"],
)
async def confirm_application(
    application_id: str,
    payload: ConfirmRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(require_customer),
    services: Services = Depends(get_services),
) -> ApplicationView:
    await asyncio.to_thread(
        services.applications.get_application,
        principal,
        application_id,
    )

    async def operation():
        lease = await _acquire_application_lock(services, application_id)
        try:
            view = await asyncio.to_thread(
                services.applications.confirm,
                principal,
                application_id,
                payload,
            )
            return OperationResult(
                status_code=200,
                body=view.model_dump(mode="json"),
            )
        finally:
            await lease.release()

    result = await services.idempotency.execute(
        scope=f"confirm:{principal.user_id}:{application_id}",
        key=idempotency_key,
        payload=payload.model_dump(mode="json"),
        operation=operation,
    )
    response.status_code = result.status_code
    return result.body


@router.get(
    "/applications/{application_id}/audit",
    response_model=list[AuditView],
    tags=["applications"],
)
def audit_trail(
    application_id: str,
    principal: Principal = Depends(get_principal),
    services: Services = Depends(get_services),
) -> list[AuditView]:
    return services.applications.audit_trail(principal, application_id)


@router.post(
    "/applications/{application_id}/evidence",
    response_model=EvidenceView,
    tags=["evidence"],
)
def upload_evidence(
    application_id: str,
    file: UploadFile = File(...),
    principal: Principal = Depends(require_customer),
    services: Services = Depends(get_services),
) -> EvidenceView:
    return services.evidence.upload(
        principal,
        application_id,
        filename=file.filename,
        content_type=file.content_type,
        stream=file.file,
    )


@router.get("/evidence/{evidence_id}", response_model=EvidenceView, tags=["evidence"])
def get_evidence(
    evidence_id: str,
    principal: Principal = Depends(get_principal),
    services: Services = Depends(get_services),
) -> EvidenceView:
    return services.evidence.get(principal, evidence_id)


@router.get("/evidence/{evidence_id}/download", tags=["evidence"])
def download_evidence(
    evidence_id: str,
    principal: Principal = Depends(get_principal),
    services: Services = Depends(get_services),
) -> FileResponse:
    path, metadata = services.evidence.download(principal, evidence_id)
    return FileResponse(
        path,
        media_type=metadata.content_type or "application/octet-stream",
        filename=metadata.filename,
    )


@router.get(
    "/review/queue",
    response_model=list[ApplicationView],
    tags=["review"],
)
def review_queue(
    principal: Principal = Depends(require_reviewer),
    services: Services = Depends(get_services),
) -> list[ApplicationView]:
    return services.review.queue(principal)


@router.post(
    "/applications/{application_id}/review",
    response_model=ReviewResult,
    tags=["review"],
)
async def review_application(
    application_id: str,
    payload: ReviewRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(require_reviewer),
    services: Services = Depends(get_services),
) -> ReviewResult:
    await asyncio.to_thread(
        services.applications.get_application,
        principal,
        application_id,
    )

    async def operation():
        lease = await _acquire_application_lock(services, application_id)
        try:
            result = await asyncio.to_thread(
                services.review.review,
                principal,
                application_id,
                payload,
            )
            return OperationResult(
                status_code=200,
                body=result.model_dump(mode="json"),
            )
        finally:
            await lease.release()

    result = await services.idempotency.execute(
        scope=f"review:{principal.user_id}:{application_id}",
        key=idempotency_key,
        payload=payload.model_dump(mode="json"),
        operation=operation,
    )
    response.status_code = result.status_code
    return result.body

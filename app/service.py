from __future__ import annotations

import asyncio
import logging
import secrets
import time
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.agent import AgentEvent, RulesAgent, TurnRequest
from app.config import Settings
from app.errors import AgentFailure, AppError, conflict, forbidden, not_found
from app.gate import Gate
from app.models import (
    Application,
    AuditLog,
    MemoryEntry,
    Message,
    Order,
    ThreadRecord,
    Ticket,
)
from app.policy import PolicyLibrary, policy_context
from app.schemas import (
    AgentDecision,
    ApplicationCreate,
    ApplicationView,
    MeView,
    MessageCreate,
    MessageView,
    OrderView,
    ReviewRequest,
    TicketView,
)
from app.skills import Skill, SkillRegistry
from app.tools import ToolContext, ToolDenied, ToolDispatcher

logger = logging.getLogger(__name__)


async def _until_deadline(source, deadline: float):
    """Iterate an async event stream, enforcing one whole-turn deadline."""
    iterator = source.__aiter__()
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError("turn deadline exceeded")
        try:
            event = await asyncio.wait_for(iterator.__anext__(), timeout=remaining)
        except StopAsyncIteration:
            return
        yield event


class AfterSalesService:
    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker[Session],
        registry: SkillRegistry,
        policies: PolicyLibrary,
        tools: ToolDispatcher,
        gate: Gate,
        agent,
    ) -> None:
        self.settings = settings
        self.sf = session_factory
        self.registry = registry
        self.policies = policies
        self.tools = tools
        self.gate = gate
        self.agent = agent
        self.fallback_agent = (
            RulesAgent()
            if settings.agent_fallback_enabled and getattr(agent, "name", "") == "codex"
            else None
        )

    # ------------------------------------------------------------------ views
    def _view(self, db: Session, app: Application) -> ApplicationView:
        ticket = db.scalar(select(Ticket).where(Ticket.application_id == app.id))
        messages = db.scalars(
            select(Message).where(Message.application_id == app.id).order_by(Message.id)
        ).all()
        return ApplicationView(
            id=app.id,
            order_id=app.order_id,
            thread_id=app.thread_id,
            status=app.status,
            skill=app.skill,
            fields=dict(app.fields or {}),
            missing_fields=list(app.missing or []),
            reply=app.reply,
            revision=app.revision,
            draft=app.draft,
            ticket=(
                TicketView(
                    id=ticket.id,
                    application_id=ticket.application_id,
                    status=ticket.status,
                    created_at=ticket.created_at,
                )
                if ticket
                else None
            ),
            created_at=app.created_at,
            updated_at=app.updated_at,
            messages=[
                MessageView(
                    id=message.id,
                    role=message.role,
                    content=message.content,
                    created_at=message.created_at,
                )
                for message in messages
            ],
        )

    @staticmethod
    def _authorize_owner(app: Application, principal) -> None:
        # Do not leak whether another tenant's application id exists.
        if app.user_id != principal.user_id:
            raise not_found("application_not_found", "申请不存在")

    def _get_app(self, db: Session, app_id: str) -> Application:
        app = db.get(Application, app_id)
        if app is None:
            raise not_found("application_not_found", "申请不存在")
        return app

    def _get_order(self, db: Session, user_id: str, order_id: str) -> Order:
        order = db.scalar(select(Order).where(Order.order_id == order_id))
        if order is None or order.user_id != user_id:
            raise not_found("order_not_found", "当前用户没有该订单")
        return order

    @staticmethod
    def _audit(
        db: Session,
        *,
        user_id: str,
        action: str,
        status: str = "ok",
        application_id: str | None = None,
        thread_id: str | None = None,
        turn_id: str | None = None,
        detail: dict[str, Any] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        db.add(
            AuditLog(
                user_id=user_id,
                action=action,
                status=status,
                application_id=application_id,
                thread_id=thread_id,
                turn_id=turn_id,
                detail=detail or {},
                duration_ms=duration_ms,
            )
        )

    # --------------------------------------------------------------- read APIs
    def get_application(self, principal, app_id: str) -> ApplicationView:
        with self.sf() as db:
            app = self._get_app(db, app_id)
            if not principal.is_reviewer:
                self._authorize_owner(app, principal)
            return self._view(db, app)

    def list_applications(self, principal, limit: int = 50) -> list[ApplicationView]:
        with self.sf() as db:
            query = select(Application).order_by(Application.created_at.desc()).limit(limit)
            if not principal.is_reviewer:
                query = query.where(Application.user_id == principal.user_id)
            return [self._view(db, app) for app in db.scalars(query).all()]

    def review_queue(self, principal, limit: int = 50) -> list[ApplicationView]:
        with self.sf() as db:
            query = (
                select(Application)
                .where(Application.status == "pending_review")
                .order_by(Application.updated_at)
                .limit(limit)
            )
            return [self._view(db, app) for app in db.scalars(query).all()]

    def list_orders(self, principal) -> list[OrderView]:
        with self.sf() as db:
            orders = db.scalars(
                select(Order).where(Order.user_id == principal.user_id).order_by(Order.order_id)
            ).all()
            return [self._order_view(order) for order in orders]

    def get_order(self, principal, order_id: str) -> OrderView:
        with self.sf() as db:
            return self._order_view(self._get_order(db, principal.user_id, order_id))

    @staticmethod
    def _order_view(order: Order) -> OrderView:
        return OrderView(
            order_id=order.order_id,
            item_name=order.item_name,
            category=order.category,
            ordered_at=order.ordered_at,
            delivered_at=order.delivered_at,
        )

    def me(self, principal) -> MeView:
        with self.sf() as db:
            memory = {
                row.key: row.value
                for row in db.scalars(
                    select(MemoryEntry).where(MemoryEntry.user_id == principal.user_id)
                ).all()
            }
            open_ids = list(
                db.scalars(
                    select(Application.id)
                    .where(
                        Application.user_id == principal.user_id,
                        Application.status.in_(["collecting", "awaiting_confirmation", "pending_review"]),
                    )
                    .order_by(Application.created_at.desc())
                ).all()
            )
            return MeView(
                user_id=principal.user_id,
                role=principal.role,
                memory=memory,
                open_applications=open_ids,
            )

    # -------------------------------------------------------------- write APIs
    async def create_application(self, principal, payload: ApplicationCreate) -> ApplicationView:
        with self.sf() as db:
            order = self._get_order(db, principal.user_id, payload.order_id)
            thread_id = "thr_" + uuid.uuid4().hex
            app_id = self._new_application_id(db)
            workspace = str(self.settings.codex_user_root / principal.user_id / "workspace")
            db.add(
                ThreadRecord(
                    id=thread_id,
                    user_id=principal.user_id,
                    workspace=workspace,
                )
            )
            db.flush()  # no ORM relationship declared: make FK ordering explicit
            db.add(
                Application(
                    id=app_id,
                    user_id=principal.user_id,
                    order_id=order.order_id,
                    thread_id=thread_id,
                    status="collecting",
                    fields={},
                    missing=[],
                    reply="",
                    revision=0,
                )
            )
            self._audit(
                db,
                user_id=principal.user_id,
                action="application.created",
                application_id=app_id,
                thread_id=thread_id,
                detail={"order_id": order.order_id},
            )
            db.commit()
        return await self.send_message(
            principal,
            app_id,
            MessageCreate(
                message=payload.message,
                condition=payload.condition,
                evidence=payload.evidence,
            ),
        )

    def _new_application_id(self, db: Session) -> str:
        for _ in range(10):
            candidate = (
                "AS-" + datetime.now(timezone.utc).strftime("%Y%m%d") + "-"
                + secrets.token_hex(3).upper()
            )
            if db.get(Application, candidate) is None:
                return candidate
        raise RuntimeError("could not allocate an application id")

    async def send_message(
        self, principal, app_id: str, payload: MessageCreate
    ) -> ApplicationView:
        final: ApplicationView | None = None
        async for event in self.stream_message(principal, app_id, payload):
            if event["event"] == "done":
                final = ApplicationView.model_validate(event["data"])
        if final is None:
            raise AgentFailure("turn ended without a final view")
        return final

    async def stream_message(
        self, principal, app_id: str, payload: MessageCreate
    ) -> AsyncIterator[dict[str, Any]]:
        """Process a user turn and yield SSE-friendly events.

        Acquires a per-thread distributed lease before reading the thread,
        then reloads state inside the lease to avoid lost updates.
        """
        with self.sf() as db:
            initial = self._get_app(db, app_id)
            self._authorize_owner(initial, principal)
            thread_id = initial.thread_id

        allowed, count = await self.gate.allow_request(
            f"rate:{principal.user_id}",
            self.settings.rate_limit_per_minute,
            60,
        )
        if not allowed:
            raise AppError(429, "rate_limited", "请求过于频繁，请稍后再试")

        lease_key = f"lock:turn:{thread_id}"
        token = await self.gate.acquire_lock(lease_key, self.settings.turn_lock_ttl_seconds)
        if token is None:
            raise conflict("turn_in_progress", "该 thread 正在处理上一轮请求，请稍后重试")

        renewal = asyncio.create_task(
            self._renew_turn_lock(lease_key, token), name="turn-lock-renewal"
        )
        started = time.perf_counter()
        try:
            with self.sf() as db:
                app = self._get_app(db, app_id)
                self._authorize_owner(app, principal)
                if app.status in {"approved", "rejected"}:
                    raise conflict("application_closed", "该申请已办结，不能继续发送消息")
                thread = db.get(ThreadRecord, app.thread_id)
                if thread is None or thread.user_id != principal.user_id:
                    raise not_found("thread_not_found", "会话不存在")
                order = self._get_order(db, principal.user_id, app.order_id)

                # Skill router runs in the gateway, not the prompt.  First turn:
                # inject the catalog and the matched skill body only.
                matched = self.registry.match(payload.message, current=app.skill)
                if matched and app.skill is None:
                    app.skill = matched
                skill = self.registry.get(app.skill)
                sections = (
                    self.policies.lookup(order.category, skill.name, order.ordered_at)
                    if skill
                    else []
                )
                hints: dict[str, Any] = {}
                if payload.condition:
                    hints["condition"] = payload.condition
                if payload.evidence:
                    hints["evidence"] = payload.evidence

                memory = {
                    row.key: row.value
                    for row in db.scalars(
                        select(MemoryEntry)
                        .where(MemoryEntry.user_id == principal.user_id)
                        .order_by(MemoryEntry.key)
                    ).all()
                }
                db.add(Message(application_id=app.id, role="user", content=payload.message))
                self._audit(
                    db,
                    user_id=principal.user_id,
                    action="turn.started",
                    application_id=app.id,
                    thread_id=app.thread_id,
                    detail={
                        "skill": skill.name if skill else None,
                        "summary_chars": skill.summary_chars if skill else 0,
                        "full_chars": skill.full_chars if skill else 0,
                        "revision": app.revision,
                    },
                )
                request = TurnRequest(
                    user_id=principal.user_id,
                    application_id=app.id,
                    thread_id=app.thread_id,
                    codex_thread_id=thread.codex_thread_id,
                    message=payload.message,
                    order={
                        "order_id": order.order_id,
                        "item_name": order.item_name,
                        "category": order.category,
                        "ordered_at": order.ordered_at.isoformat(),
                        "delivered_at": order.delivered_at.isoformat(),
                    },
                    existing_fields=dict(app.fields or {}),
                    skill=skill.name if skill else None,
                    skill_catalog=self.registry.catalog_text(),
                    skill_text=self.registry.load(skill.name) if skill else None,
                    policy_context=policy_context(sections),
                    hints=hints,
                    memory=memory,
                )
                db.commit()

                yield {"event": "turn.started", "data": {"application_id": app.id, "skill": request.skill}}

            decision: AgentDecision | None = None
            codex_thread_id: str | None = None
            is_codex = getattr(self.agent, "name", "") == "codex"
            max_attempts = 1 + (self.settings.agent_max_retries if is_codex else 0)
            attempt = 0
            fallback_used = False

            turn_deadline = asyncio.get_running_loop().time() + self.settings.turn_timeout_seconds
            while True:
                attempt += 1
                decision = None
                try:
                    async for event in _until_deadline(self.agent.stream(request), turn_deadline):
                        if event.type == "thread":
                            codex_thread_id = event.data.get("codex_thread_id")
                            yield {"event": "thread", "data": {"codex_thread_id": codex_thread_id}}
                        elif event.type == "delta":
                            yield {"event": "delta", "data": {"text": event.data.get("text", "")}}
                        elif event.type == "decision":
                            try:
                                decision = AgentDecision.model_validate(event.data["decision"])
                            except ValidationError as exc:
                                raise AgentFailure("Agent 返回的决策结构无效") from exc
                    if decision is None:
                        raise AgentFailure("Agent 未返回可用决策")
                    break
                except AgentFailure as exc:
                    # The app-server attempt failed or returned unusable output.
                    # Retry a bounded number of times, then fall back to the
                    # deterministic rules backend instead of losing the user's
                    # message.  Every transition is audited.
                    if is_codex and attempt < max_attempts:
                        with self.sf() as db:
                            app = db.get(Application, app_id)
                            if app is not None:
                                self._audit(
                                    db,
                                    user_id=principal.user_id,
                                    action="turn.retry",
                                    status="error",
                                    application_id=app.id,
                                    thread_id=app.thread_id,
                                    detail={"attempt": attempt, "message": str(exc)[:1000]},
                                    duration_ms=int((time.perf_counter() - started) * 1000),
                                )
                                db.commit()
                        if codex_thread_id:
                            request.codex_thread_id = codex_thread_id
                        continue

                    if is_codex and self.settings.agent_fallback_enabled and self.fallback_agent is not None:
                        with self.sf() as db:
                            app = db.get(Application, app_id)
                            if app is not None:
                                self._audit(
                                    db,
                                    user_id=principal.user_id,
                                    action="turn.fallback",
                                    status="error",
                                    application_id=app.id,
                                    thread_id=app.thread_id,
                                    detail={"message": str(exc)[:1000]},
                                    duration_ms=int((time.perf_counter() - started) * 1000),
                                )
                                db.commit()
                        decision = None
                        async for event in self.fallback_agent.stream(request):
                            if event.type == "decision":
                                try:
                                    decision = AgentDecision.model_validate(event.data["decision"])
                                except ValidationError:
                                    decision = None
                        if decision is not None:
                            fallback_used = True
                            break

                    with self.sf() as db:
                        app = db.get(Application, app_id)
                        if app is not None:
                            self._audit(
                                db,
                                user_id=principal.user_id,
                                action="turn.failed",
                                status="error",
                                application_id=app.id,
                                thread_id=app.thread_id,
                                detail={"message": str(exc)[:1000]},
                                duration_ms=int((time.perf_counter() - started) * 1000),
                            )
                            db.commit()
                    raise AppError(502, "agent_failed", "售后 Agent 暂时不可用，请稍后重试") from exc
                except TimeoutError as exc:
                    with self.sf() as db:
                        app = db.get(Application, app_id)
                        if app is not None:
                            self._audit(
                                db,
                                user_id=principal.user_id,
                                action="turn.failed",
                                status="error",
                                application_id=app.id,
                                thread_id=app.thread_id,
                                detail={"code": "turn_timeout", "attempt": attempt},
                                duration_ms=int((time.perf_counter() - started) * 1000),
                            )
                            db.commit()
                    raise AppError(504, "turn_timeout", "本轮处理超时，请稍后重试") from exc

            if decision is None:
                raise AppError(502, "agent_failed", "售后 Agent 未返回可用结果")

            with self.sf() as db:
                app = self._get_app(db, app_id)
                self._authorize_owner(app, principal)
                thread = db.get(ThreadRecord, app.thread_id)
                if thread is None:
                    raise not_found("thread_not_found", "会话不存在")
                if codex_thread_id:
                    if thread.codex_thread_id and thread.codex_thread_id != codex_thread_id:
                        raise AppError(409, "thread_mismatch", "Agent thread 归属不一致")
                    thread.codex_thread_id = codex_thread_id

                self._apply_decision(db, app, decision, payload, hints)
                self._audit(
                    db,
                    user_id=principal.user_id,
                    action="turn.completed",
                    application_id=app.id,
                    thread_id=app.thread_id,
                    detail={
                        "skill": app.skill,
                        "revision": app.revision,
                        "missing_fields": list(app.missing or []),
                        "fallback_used": fallback_used,
                    },
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
                db.add(Message(application_id=app.id, role="assistant", content=app.reply))
                db.commit()
                view = self._view(db, app)
                yield {"event": "done", "data": view.model_dump(mode="json")}
        finally:
            renewal.cancel()
            with suppress(asyncio.CancelledError):
                await renewal
            await self.gate.release_lock(lease_key, token)

    async def _renew_turn_lock(self, key: str, token: str) -> None:
        interval = max(0.05, self.settings.turn_lock_ttl_seconds / 3)
        while True:
            await asyncio.sleep(interval)
            try:
                extended = await self.gate.extend_lock(
                    key, token, self.settings.turn_lock_ttl_seconds
                )
            except Exception:
                logger.exception("failed to renew turn lock: %s", key)
                return
            if not extended:
                logger.warning("turn lock lost or expired: %s", key)
                return

    def _apply_decision(
        self,
        db: Session,
        app: Application,
        decision: AgentDecision,
        payload: MessageCreate,
        hints: dict[str, Any],
    ) -> None:
        skill = self.registry.get(app.skill)
        if skill is None:
            # No skill triggered yet: ask for clarification and do not create a
            # draft or change the revision.
            app.reply = "请确认要办理无理由退货，还是质量故障换货？"
            app.missing = []
            return

        new_fields = dict(app.fields or {})
        for field in skill.required:
            value: Any = None
            if field == "condition":
                value = hints.get("condition") or decision.condition
            elif field == "fault":
                value = decision.fault
            elif field == "evidence":
                value = hints.get("evidence") or decision.evidence
            if value is not None and str(value).strip():
                new_fields[field] = str(value).strip()
        app.fields = {field: new_fields[field] for field in skill.required if field in new_fields}

        missing = [field for field in skill.required if not app.fields.get(field)]
        app.missing = missing
        if missing:
            app.status = "collecting"
            app.reply = "还需要补充信息：" + "；".join(skill.question(field) for field in missing)
            return

        order = db.get(Order, app.order_id)
        assert order is not None
        sections = self.policies.lookup(order.category, skill.name, order.ordered_at)
        # A hard compliance gate: without a valid original section, do not let
        # an automatic draft imply policy coverage.
        if not sections:
            app.status = "escalated"
            app.reply = "未匹配到有效条款，已转人工客服处理。"
            self._audit(
                db,
                user_id=app.user_id,
                action="policy.missing",
                status="error",
                application_id=app.id,
                thread_id=app.thread_id,
                detail={"skill": skill.name, "order_id": app.order_id},
            )
            return

        draft = {
            "order_id": app.order_id,
            "skill": skill.name,
            "fields": dict(app.fields),
            "policy_sources": [section.as_dict() for section in sections],
        }
        changed = draft != app.draft
        if changed:
            app.draft = draft
            app.revision += 1
            app.confirmed_revision = None
            app.status = "awaiting_confirmation"
            app.reply = (
                f"信息已齐全，已生成第 {app.revision} 版申请草稿。"
                "请确认后提交客服审核。"
            )
        elif app.status == "collecting":
            # Defensive: fields were already complete from a legacy row.
            app.status = "awaiting_confirmation"
            app.reply = f"信息已齐全，请确认第 {app.revision} 版申请草稿后提交客服审核。"
        elif app.status == "awaiting_confirmation":
            app.reply = f"请确认第 {app.revision} 版申请草稿后提交客服审核。"
        elif app.status == "pending_review":
            app.reply = f"申请已提交客服审核（第 {app.revision} 版）。"

    async def confirm(self, principal, app_id: str, revision: int) -> ApplicationView:
        with self.sf() as db:
            initial = self._get_app(db, app_id)
            self._authorize_owner(initial, principal)
            thread_id = initial.thread_id

        # confirm, review and message turns all serialize on the same thread
        # lease.  A review cannot race a supplement/revision change.
        lease_key = f"lock:turn:{thread_id}"
        token = await self.gate.acquire_lock(
            lease_key, self.settings.turn_lock_ttl_seconds
        )
        if token is None:
            raise conflict("turn_in_progress", "该 thread 正在处理上一轮请求，请稍后重试")
        try:
            with self.sf() as db:
                app = self._get_app(db, app_id)
                self._authorize_owner(app, principal)
                if app.confirmed_revision == revision and app.status == "pending_review":
                    return self._view(db, app)  # idempotent retry
                if app.status != "awaiting_confirmation":
                    raise conflict("invalid_state", "当前申请不在待确认状态")
                if app.revision != revision:
                    raise conflict("stale_revision", "草稿版本已更新，请刷新后再确认")
                app.confirmed_revision = revision
                app.status = "pending_review"
                app.reply = f"申请已提交客服审核（第 {revision} 版）。"
                self._audit(
                    db,
                    user_id=principal.user_id,
                    action="application.confirmed",
                    application_id=app.id,
                    thread_id=app.thread_id,
                    detail={"revision": revision},
                )
                db.commit()
                return self._view(db, app)
        finally:
            await self.gate.release_lock(lease_key, token)

    async def review(self, principal, app_id: str, payload: ReviewRequest) -> ApplicationView:
        if not principal.is_reviewer:
            raise forbidden("该接口仅客服审核角色可用")
        with self.sf() as db:
            initial = self._get_app(db, app_id)
            thread_id = initial.thread_id

        lease_key = f"lock:turn:{thread_id}"
        token = await self.gate.acquire_lock(
            lease_key, self.settings.turn_lock_ttl_seconds
        )
        if token is None:
            raise conflict("turn_in_progress", "该 thread 正在处理请求，请稍后重试")
        try:
            with self.sf() as db:
                app = self._get_app(db, app_id)

                # An idempotent repeat of the successful approval returns the same
                # ticket instead of trying to insert another one.
                if (
                    app.status == "approved"
                    and payload.decision == "approve"
                    and app.revision == payload.revision
                ):
                    return self._view(db, app)
                if app.status != "pending_review":
                    raise conflict("invalid_state", "当前申请不在待审核状态")
                if app.revision != payload.revision:
                    raise conflict("stale_revision", "审批版本已过期，请刷新后重试")

                if payload.decision == "approve":
                    ctx = ToolContext(
                        user_id=principal.user_id,
                        actor_role=principal.role,
                        application_id=app.id,
                        thread_id=app.thread_id,
                        session=db,
                        policies=self.policies,
                    )
                    try:
                        result = self.tools.invoke(
                            "create_ticket",
                            {"application_id": app.id, "revision": payload.revision},
                            ctx,
                        )
                    except ToolDenied as exc:
                        raise conflict(exc.code, exc.message) from exc
                    app.status = "approved"
                    app.reply = f"客服审核通过，工单已创建（{result['ticket_id']}）。"
                    self._audit(
                        db,
                        user_id=principal.user_id,
                        action="ticket.created",
                        application_id=app.id,
                        thread_id=app.thread_id,
                        detail={"ticket_id": result["ticket_id"], "existing": result["existing"]},
                    )
                else:
                    app.status = "rejected"
                    app.reply = "客服审核未通过。" + (f"说明：{payload.note}" if payload.note else "")
                    self._audit(
                        db,
                        user_id=principal.user_id,
                        action="application.rejected",
                        application_id=app.id,
                        thread_id=app.thread_id,
                        detail={"note": payload.note or "", "revision": payload.revision},
                    )
                db.commit()
                return self._view(db, app)
        finally:
            await self.gate.release_lock(lease_key, token)

    def audit_trail(self, principal, app_id: str) -> list[dict[str, Any]]:
        with self.sf() as db:
            app = self._get_app(db, app_id)
            if not principal.is_reviewer:
                self._authorize_owner(app, principal)
            rows = db.scalars(
                select(AuditLog)
                .where(AuditLog.application_id == app_id)
                .order_by(AuditLog.id)
            ).all()
            return [
                {
                    "id": row.id,
                    "action": row.action,
                    "status": row.status,
                    "detail": row.detail,
                    "duration_ms": row.duration_ms,
                    "created_at": row.created_at.isoformat(),
                }
                for row in rows
            ]

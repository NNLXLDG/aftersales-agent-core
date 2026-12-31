from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from app.agent.prompt import build_snapshot, build_turn_prompt
from app.agent.schemas import (
    AgentErrorKind,
    AgentRuntime,
    AgentRuntimeError,
    AgentTurnContext,
    AgentTurnProposal,
)
from app.agent.tools import ToolGateway
from app.application.applications import ApplicationService
from app.application.common import new_id
from app.application.conversations import ConversationService
from app.application.model_gate import ModelConcurrencyGate, ModelSlotTicket
from app.application.orders import OrderReadService
from app.application.rate_limit import UserRateLimiter
from app.application.turn_lock import ApplicationLockManager, LockLease
from app.auth import Principal
from app.domain.policy import PolicyLibrary
from app.domain.skills import SkillRegistry
from app.domain.state import is_open
from app.errors import AppError, conflict
from app.schemas import ApplicationView, ProposalRequest

logger = logging.getLogger(__name__)

MAX_RATE_LIMIT_RETRIES = 6
MAX_QUICK_RETRIES = 1
RATE_LIMIT_BASE_SECONDS = 0.5
RATE_LIMIT_MAX_SECONDS = 16.0

MODEL_ERROR_CODES: dict[AgentErrorKind, tuple[str, str, bool]] = {
    AgentErrorKind.RATE_LIMITED: (
        "rate_limited",
        "模型当前限流，重试后仍未成功，请稍后再试。",
        True,
    ),
    AgentErrorKind.TIMEOUT: (
        "model_timeout",
        "模型响应超时，本次未修改申请状态，请稍后再试。",
        True,
    ),
    AgentErrorKind.INVALID_OUTPUT: (
        "invalid_model_output",
        "模型返回内容无法通过校验，本次未修改申请状态，请重试。",
        True,
    ),
    AgentErrorKind.PROVIDER_ERROR: (
        "model_error",
        "模型服务暂时不可用，本次未修改申请状态，请稍后再试。",
        False,
    ),
}


def rate_limit_wait_seconds(retry_number: int, rng: random.Random) -> float:
    """Jittered exponential backoff: cap = 0.5, 1, 2, 4, 8, 16 seconds."""

    if retry_number < 1:
        raise ValueError("retry_number must be positive")
    cap = min(
        RATE_LIMIT_MAX_SECONDS,
        RATE_LIMIT_BASE_SECONDS * (2 ** (retry_number - 1)),
    )
    return rng.uniform(0.0, cap)


@dataclass(frozen=True, slots=True)
class TurnLease:
    view: ApplicationView
    lock: LockLease
    model_ticket: ModelSlotTicket | None = None

    @property
    def token(self) -> str:
        return self.lock.token


@dataclass(frozen=True, slots=True)
class TurnAdmission:
    """A turn that has passed user-level rate limiting.

    When ``wait_ms`` is positive the caller must emit the waiting status and
    wait before calling :meth:`acquire_turn_lease`; no application lock or
    model-queue slot is held during that wait. For an immediate reservation the
    lease is already present.
    """

    turn_id: str
    wait_ms: int
    lease: TurnLease | None = None


class AgentTurnOrchestrator:
    """Validates and commits an Agent proposal before sending any visible reply."""

    def __init__(
        self,
        *,
        applications: ApplicationService,
        conversations: ConversationService,
        orders: OrderReadService,
        skills: SkillRegistry,
        policies: PolicyLibrary,
        runtime: AgentRuntime,
        locks: ApplicationLockManager,
        rate_limiter: UserRateLimiter,
        model_gate: ModelConcurrencyGate,
    ) -> None:
        self.applications = applications
        self.conversations = conversations
        self.orders = orders
        self.skills = skills
        self.policies = policies
        self.runtime = runtime
        self.locks = locks
        self.rate_limiter = rate_limiter
        self.model_gate = model_gate
        self._rng = random.Random()

    async def admit_turn(self, principal: Principal, application_id: str) -> TurnAdmission:
        """Authorize and apply the user-level model-turn budget before any lock.

        A soft-wait decision returns without holding the application lock or a
        model slot. The SSE layer can then emit ``rate_limit_waiting`` and wait
        before asking for those resources.
        """

        view = await asyncio.to_thread(
            self.applications.get_application,
            principal,
            application_id,
        )
        if not is_open(view.status):
            raise conflict(
                "invalid_state",
                "申请已结束，不能继续对话",
                current_revision=view.revision,
                current_status=view.status,
            )
        decision = await self.rate_limiter.reserve_model_turn(principal.user_id)
        turn_id = new_id("turn")
        if decision.wait_ms > 0:
            return TurnAdmission(turn_id=turn_id, wait_ms=decision.wait_ms)
        lease = await self.acquire_turn_lease(principal, application_id)
        return TurnAdmission(turn_id=turn_id, wait_ms=0, lease=lease)

    async def acquire_turn_lease(
        self,
        principal: Principal,
        application_id: str,
    ) -> TurnLease:
        """Acquire the application lock, then a model queue slot.

        The caller must already have passed user-level rate limiting. Redis is
        deliberately not held during a soft rate-limit wait: the wait happens
        before this method is called.
        """

        lock = await self.locks.acquire(application_id)
        if lock is None:
            raise conflict(
                "turn_in_progress",
                "该申请正在处理其他操作或另一轮对话，请稍后重试",
                retryable=True,
            )
        try:
            # The authoritative snapshot must be read while holding the lock:
            # another operation may have committed between the ownership check
            # and the successful Redis SET NX.
            view = await asyncio.to_thread(
                self.applications.get_application,
                principal,
                application_id,
            )
        except BaseException:
            await lock.release()
            raise
        if not is_open(view.status):
            await lock.release()
            raise conflict(
                "invalid_state",
                "申请已结束，不能继续对话",
                current_revision=view.revision,
                current_status=view.status,
            )
        try:
            model_ticket = await self.model_gate.reserve()
        except BaseException:
            await lock.release()
            raise
        return TurnLease(view=view, lock=lock, model_ticket=model_ticket)

    async def wait_for_rate_limit(
        self,
        wait_ms: int,
        *,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        """Wait for a reserved token-bucket slot.

        Returns False if the client disconnected while waiting. The caller must
        then skip acquiring the application lock and model queue slot.
        """

        if wait_ms <= 0:
            return True
        deadline = time.monotonic() + wait_ms / 1000
        while True:
            if is_disconnected is not None and await is_disconnected():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(0.025, remaining))

    def rate_limit_waiting_event(self, turn_id: str, wait_ms: int) -> dict[str, Any]:
        return self._status(
            turn_id,
            "rate_limit_waiting",
            wait_ms=wait_ms,
            max_soft_wait_ms=self.rate_limiter.max_soft_wait_ms,
        )

    @staticmethod
    def turn_error_event(turn_id: str, exc: AppError) -> dict[str, Any]:
        return {
            "event": "turn.error",
            "data": {
                "turn_id": turn_id,
                "code": exc.code,
                "message": exc.message,
                "retryable": bool(exc.extra.get("retryable", False)),
                **{key: value for key, value in exc.extra.items() if key != "retryable"},
            },
        }

    async def release_turn(self, lease: TurnLease) -> bool:
        released_model = True
        if lease.model_ticket is not None:
            released_model = await lease.model_ticket.release()
        released_lock = await lease.lock.release()
        return released_lock or released_model

    @staticmethod
    def _event(event: str, data: dict[str, Any]) -> dict[str, Any]:
        return {"event": event, "data": data}

    def _status(self, turn_id: str, stage: str, **extra: Any) -> dict[str, Any]:
        return self._event(
            "turn.status",
            {"turn_id": turn_id, "stage": stage, **extra},
        )

    @staticmethod
    def _elapsed_ms(started_at: float) -> int:
        return max(0, int((time.monotonic() - started_at) * 1000))

    @staticmethod
    def _model_error_event(
        turn_id: str,
        kind: AgentErrorKind,
        *,
        retryable_override: bool | None = None,
    ) -> dict[str, Any]:
        code, message, retryable = MODEL_ERROR_CODES[kind]
        return {
            "event": "turn.error",
            "data": {
                "turn_id": turn_id,
                "code": code,
                "message": message,
                "retryable": (retryable if retryable_override is None else retryable_override),
            },
        }

    @staticmethod
    async def _close_runtime_stream(stream: Any) -> None:
        close = getattr(stream, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except Exception:
            logger.exception("failed to close agent runtime stream")

    def _finish_run_sync(
        self,
        turn_id: str,
        *,
        status: str,
        error_code: str | None,
        elapsed_ms: int,
        codex_thread_id: str | None,
    ) -> None:
        try:
            self.conversations.finish_model_run(
                turn_id,
                status=status,
                error_code=error_code,
                elapsed_ms=elapsed_ms,
                codex_thread_id=codex_thread_id,
            )
        except Exception:
            logger.exception("failed to finish model run %s", turn_id)

    async def _finish_run(
        self,
        turn_id: str,
        *,
        status: str,
        error_code: str | None,
        elapsed_ms: int,
        codex_thread_id: str | None,
    ) -> None:
        await asyncio.to_thread(
            self._finish_run_sync,
            turn_id,
            status=status,
            error_code=error_code,
            elapsed_ms=elapsed_ms,
            codex_thread_id=codex_thread_id,
        )

    @staticmethod
    def _lock_lost_error() -> AppError:
        return conflict(
            "application_lock_lost",
            "申请锁已失效，本次未修改申请状态，请重试",
            retryable=True,
        )

    @staticmethod
    async def _wait_retry_delay(delay: float, lease: TurnLease) -> bool:
        if lease.lock.is_lost:
            return False
        if delay <= 0:
            await asyncio.sleep(0)
            return not lease.lock.is_lost
        try:
            await asyncio.wait_for(lease.lock.lost.wait(), timeout=delay)
        except TimeoutError:
            return not lease.lock.is_lost
        return False

    async def stream_turn(
        self,
        principal: Principal,
        application_id: str,
        message: str,
        *,
        lease: TurnLease,
        turn_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        started_at = time.monotonic()
        turn_id = turn_id or new_id("turn")
        view = lease.view

        yield self._event(
            "turn.started",
            {
                "turn_id": turn_id,
                "application_id": application_id,
                "base_revision": view.revision,
                "base_status": view.status,
            },
        )
        if lease.model_ticket is not None and lease.model_ticket.queued:
            yield self._status(
                turn_id,
                "queued",
                queue_position=lease.model_ticket.position,
                max_concurrent=self.model_gate.max_concurrent,
            )
            try:
                await lease.model_ticket.acquire()
            except AppError as exc:
                yield self._event(
                    "turn.error",
                    {
                        "turn_id": turn_id,
                        "code": exc.code,
                        "message": exc.message,
                        "retryable": bool(exc.extra.get("retryable", False)),
                        **{key: value for key, value in exc.extra.items() if key != "retryable"},
                    },
                )
                return
        if not is_open(view.status):
            yield self._event(
                "turn.error",
                {
                    "turn_id": turn_id,
                    "code": "invalid_state",
                    "message": "申请已结束，不能继续对话",
                    "retryable": False,
                    "current_revision": view.revision,
                    "current_status": view.status,
                },
            )
            return

        conversation_id: str | None = None
        thread_id: str | None = None
        model_run_created = False
        model_run_finished = False

        try:
            yield self._status(turn_id, "loading_context")
            conversation = await asyncio.to_thread(
                self.conversations.get_or_create,
                principal.user_id,
                application_id,
            )
            conversation_id = conversation.conversation_id
            thread_id = conversation.codex_thread_id
            tool_gateway = ToolGateway(
                principal=principal,
                view=view,
                skills=self.skills,
                policies=self.policies,
                orders=self.orders,
                applications=self.applications,
            )
            snapshot = build_snapshot(view)
            prompt = build_turn_prompt(
                view=view,
                skills=self.skills,
                message=message,
            )
            await asyncio.to_thread(
                self.conversations.add_message,
                conversation_id,
                turn_id,
                "user",
                message,
            )
            runtime_name = getattr(self.runtime, "name", "codex")
            model_name = getattr(self.runtime, "model", None)
            await asyncio.to_thread(
                self.conversations.start_model_run,
                turn_id=turn_id,
                conversation_id=conversation_id,
                runtime=runtime_name,
                model=model_name,
            )
            model_run_created = True
            context = AgentTurnContext(
                turn_id=turn_id,
                user_id=principal.user_id,
                application_id=application_id,
                conversation_id=conversation_id,
                message=message,
                prompt=prompt,
                base_revision=view.revision,
                base_status=view.status,
                snapshot=snapshot,
                codex_thread_id=thread_id,
                tool_specs=tool_gateway.specs,
                tool_gateway=tool_gateway,
            )
            attempts = 0
            rate_retries = 0
            quick_retries = 0
            proposal: AgentTurnProposal | None = None

            while True:
                attempts += 1
                proposal = None
                yield self._status(turn_id, "calling_model")
                await asyncio.to_thread(
                    self.conversations.mark_attempt,
                    turn_id,
                    attempts=attempts,
                    retries=rate_retries + quick_retries,
                    codex_thread_id=thread_id,
                )
                runtime_error: AgentRuntimeError | None = None
                runtime_stream = self.runtime.stream_turn(context)
                try:
                    async for runtime_event in runtime_stream:
                        if runtime_event.type == "thread":
                            new_thread_id = runtime_event.data.get("codex_thread_id")
                            if isinstance(new_thread_id, str) and new_thread_id:
                                thread_id = new_thread_id
                                await asyncio.to_thread(
                                    self.conversations.remember_thread,
                                    conversation_id,
                                    thread_id,
                                    runtime_event.data.get("workspace"),
                                )
                                context = replace(
                                    context,
                                    codex_thread_id=thread_id,
                                )
                        elif runtime_event.type == "tool.started":
                            yield self._event(
                                "tool.started",
                                {
                                    "turn_id": turn_id,
                                    "name": str(runtime_event.data.get("name") or ""),
                                    "call_id": str(runtime_event.data.get("call_id") or ""),
                                },
                            )
                        elif runtime_event.type == "tool.completed":
                            yield self._event(
                                "tool.completed",
                                {
                                    "turn_id": turn_id,
                                    "name": str(runtime_event.data.get("name") or ""),
                                    "call_id": str(runtime_event.data.get("call_id") or ""),
                                    "status": str(runtime_event.data.get("status") or "unknown"),
                                },
                            )
                        elif runtime_event.type == "proposal":
                            raw_proposal = runtime_event.data.get("proposal")
                            try:
                                proposal = (
                                    raw_proposal
                                    if isinstance(raw_proposal, AgentTurnProposal)
                                    else AgentTurnProposal.model_validate(raw_proposal)
                                )
                            except Exception as exc:
                                raise AgentRuntimeError(
                                    AgentErrorKind.INVALID_OUTPUT,
                                    "模型输出不是合法提案",
                                    code="invalid_output",
                                ) from exc
                except AgentRuntimeError as exc:
                    runtime_error = exc
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("agent runtime failed unexpectedly")
                    runtime_error = AgentRuntimeError(
                        AgentErrorKind.PROVIDER_ERROR,
                        "模型调用失败",
                        code="provider_error",
                    )
                finally:
                    await self._close_runtime_stream(runtime_stream)

                if lease.lock.is_lost:
                    raise self._lock_lost_error()
                if runtime_error is None:
                    break
                if (
                    runtime_error.kind == AgentErrorKind.RATE_LIMITED
                    and rate_retries < MAX_RATE_LIMIT_RETRIES
                ):
                    rate_retries += 1
                    delay = rate_limit_wait_seconds(rate_retries, self._rng)
                    yield self._event(
                        "turn.retrying",
                        {
                            "turn_id": turn_id,
                            "attempt": rate_retries,
                            "max_retries": MAX_RATE_LIMIT_RETRIES,
                            "delay_ms": round(delay * 1000),
                            "reason": "rate_limited",
                        },
                    )
                    if not await self._wait_retry_delay(delay, lease):
                        raise self._lock_lost_error()
                    continue
                if (
                    runtime_error.kind in {AgentErrorKind.TIMEOUT, AgentErrorKind.INVALID_OUTPUT}
                    and quick_retries < MAX_QUICK_RETRIES
                ):
                    quick_retries += 1
                    yield self._event(
                        "turn.retrying",
                        {
                            "turn_id": turn_id,
                            "attempt": quick_retries,
                            "max_retries": MAX_QUICK_RETRIES,
                            "delay_ms": 0,
                            "reason": runtime_error.kind.value,
                        },
                    )
                    if not await self._wait_retry_delay(0, lease):
                        raise self._lock_lost_error()
                    continue
                await self._finish_run(
                    turn_id,
                    status="failed",
                    error_code=MODEL_ERROR_CODES[runtime_error.kind][0],
                    elapsed_ms=self._elapsed_ms(started_at),
                    codex_thread_id=thread_id,
                )
                model_run_finished = True
                yield self._model_error_event(turn_id, runtime_error.kind)
                return

            if proposal is None:
                await self._finish_run(
                    turn_id,
                    status="failed",
                    error_code="invalid_model_output",
                    elapsed_ms=self._elapsed_ms(started_at),
                    codex_thread_id=thread_id,
                )
                model_run_finished = True
                yield self._model_error_event(
                    turn_id,
                    AgentErrorKind.INVALID_OUTPUT,
                )
                return

            yield self._status(turn_id, "validating")
            if not await lease.lock.ensure_owned():
                raise self._lock_lost_error()
            yield self._status(turn_id, "committing")
            proposal_request = ProposalRequest(
                base_revision=proposal.base_revision,
                base_status=proposal.base_status,
                intent=proposal.intent,
                field_updates=proposal.field_updates,
                clear_fields=proposal.clear_fields,
                buyer_message=message,
            )
            try:
                new_view = await asyncio.to_thread(
                    self.applications.apply_proposal,
                    principal,
                    application_id,
                    proposal_request,
                )
            except AppError as exc:
                await self._finish_run(
                    turn_id,
                    status="failed",
                    error_code=exc.code,
                    elapsed_ms=self._elapsed_ms(started_at),
                    codex_thread_id=thread_id,
                )
                model_run_finished = True
                yield self._event(
                    "turn.error",
                    {
                        "turn_id": turn_id,
                        "code": exc.code,
                        "message": exc.message,
                        "retryable": False,
                        **exc.extra,
                    },
                )
                return
            except Exception:
                logger.exception("applying agent proposal failed")
                await self._finish_run(
                    turn_id,
                    status="failed",
                    error_code="internal_error",
                    elapsed_ms=self._elapsed_ms(started_at),
                    codex_thread_id=thread_id,
                )
                model_run_finished = True
                yield self._event(
                    "turn.error",
                    {
                        "turn_id": turn_id,
                        "code": "internal_error",
                        "message": "提交申请状态失败，本次未确认成功。",
                        "retryable": False,
                    },
                )
                return

            await self._finish_run(
                turn_id,
                status="completed",
                error_code=None,
                elapsed_ms=self._elapsed_ms(started_at),
                codex_thread_id=thread_id,
            )
            model_run_finished = True

            message_id: int | None = None
            try:
                saved_message = await asyncio.to_thread(
                    self.conversations.add_message,
                    conversation_id,
                    turn_id,
                    "assistant",
                    proposal.reply,
                )
                message_id = saved_message.id
            except Exception:
                logger.exception("failed to persist assistant message")

            yield self._event(
                "application.updated",
                {
                    "turn_id": turn_id,
                    "revision": new_view.revision,
                    "status": new_view.status,
                    "missing_fields": new_view.missing_fields,
                    "risk_flags": new_view.risk_flags,
                    "draft": new_view.draft,
                    "application": new_view.model_dump(mode="json"),
                },
            )
            for chunk in self._chunks(proposal.reply):
                yield self._event(
                    "message.delta",
                    {
                        "turn_id": turn_id,
                        "message_id": message_id,
                        "text": chunk,
                    },
                )
                await asyncio.sleep(0)
            yield self._event(
                "turn.completed",
                {
                    "turn_id": turn_id,
                    "revision": new_view.revision,
                    "status": new_view.status,
                    "message_id": message_id,
                },
            )
        except asyncio.CancelledError:
            raise
        except AppError as exc:
            if model_run_created and not model_run_finished:
                await self._finish_run(
                    turn_id,
                    status="failed",
                    error_code=exc.code,
                    elapsed_ms=self._elapsed_ms(started_at),
                    codex_thread_id=thread_id,
                )
                model_run_finished = True
            yield self._event(
                "turn.error",
                {
                    "turn_id": turn_id,
                    "code": exc.code,
                    "message": exc.message,
                    "retryable": False,
                    **exc.extra,
                },
            )
        except Exception:
            logger.exception("agent turn failed")
            if model_run_created and not model_run_finished:
                await self._finish_run(
                    turn_id,
                    status="failed",
                    error_code="internal_error",
                    elapsed_ms=self._elapsed_ms(started_at),
                    codex_thread_id=thread_id,
                )
                model_run_finished = True
            yield self._event(
                "turn.error",
                {
                    "turn_id": turn_id,
                    "code": "internal_error",
                    "message": "处理对话失败，本次未修改申请状态。",
                    "retryable": False,
                },
            )
        finally:
            if model_run_created and not model_run_finished:
                self._finish_run_sync(
                    turn_id,
                    status="cancelled",
                    error_code="cancelled",
                    elapsed_ms=self._elapsed_ms(started_at),
                    codex_thread_id=thread_id,
                )

    @staticmethod
    def _chunks(text: str, size: int = 32) -> list[str]:
        return [text[index : index + size] for index in range(0, len(text), size)]

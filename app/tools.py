from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Application, Order, Ticket
from app.policy import PolicyLibrary, PolicySection

ALLOWED_TOOL_NAMES = frozenset({"query_order", "read_policy", "create_ticket"})
CONTEXT_KEYS = frozenset({"user_id", "thread_id", "owner_id", "actor_role"})


class ToolDenied(Exception):
    """The gateway rejected a tool call before any data was returned."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QueryOrderArgs(_ToolArgs):
    order_id: str = Field(min_length=1, max_length=64)


class ReadPolicyArgs(_ToolArgs):
    category: str = Field(min_length=1, max_length=32)
    intent: str = Field(min_length=1, max_length=32)
    on_date: date


class CreateTicketArgs(_ToolArgs):
    application_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)


@dataclass(slots=True)
class ToolContext:
    """Trusted execution context supplied by the gateway.

    The model never gets to set any field here.  Every ``user_id`` used by a
    tool comes from this dataclass (ultimately from the Bearer token).
    """

    user_id: str
    actor_role: str
    application_id: str
    thread_id: str
    session: Session
    policies: PolicyLibrary


def _order_dict(order: Order) -> dict[str, Any]:
    return {
        "order_id": order.order_id,
        "item_name": order.item_name,
        "category": order.category,
        "ordered_at": order.ordered_at.isoformat(),
        "delivered_at": order.delivered_at.isoformat(),
    }


class ToolDispatcher:
    """The only surface through which business data can be read/written.

    Only the three allowlisted tools exist.  Arguments are validated with
    ``extra='forbid'``; any attempt to inject ``user_id``/``thread_id`` is
    rejected rather than silently ignored.
    """

    def __init__(self, policies: PolicyLibrary) -> None:
        self.policies = policies

    def invoke(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> Any:
        if name not in ALLOWED_TOOL_NAMES:
            raise ToolDenied("tool_not_allowed", f"工具未在白名单中：{name}")
        if any(key in arguments for key in CONTEXT_KEYS):
            raise ToolDenied(
                "context_override_denied",
                "user_id / thread_id 只能由服务端上下文注入，拒绝模型或客户端覆盖",
            )
        try:
            args = {
                "query_order": QueryOrderArgs,
                "read_policy": ReadPolicyArgs,
                "create_ticket": CreateTicketArgs,
            }[name].model_validate(arguments)
        except ValidationError as exc:
            raise ToolDenied("invalid_tool_arguments", "工具参数格式不正确") from exc

        if name == "query_order":
            return self._query_order(args, ctx)
        if name == "read_policy":
            return self._read_policy(args, ctx)
        return self._create_ticket(args, ctx)

    def _query_order(self, args: QueryOrderArgs, ctx: ToolContext) -> dict[str, Any]:
        order = ctx.session.scalar(select(Order).where(Order.order_id == args.order_id))
        if order is None or order.user_id != ctx.user_id:
            # Do not reveal whether another tenant's order exists.
            raise ToolDenied("order_not_found", "当前用户没有该订单")
        return _order_dict(order)

    def _read_policy(self, args: ReadPolicyArgs, ctx: ToolContext) -> list[dict[str, str]]:
        sections: list[PolicySection] = self.policies.lookup(
            args.category, args.intent, args.on_date
        )
        return [section.as_dict() for section in sections]

    def _create_ticket(self, args: CreateTicketArgs, ctx: ToolContext) -> dict[str, Any]:
        if ctx.actor_role != "reviewer":
            raise ToolDenied("reviewer_required", "只有客服审核通过后才能创建工单")
        application = ctx.session.get(Application, args.application_id)
        if application is None:
            raise ToolDenied("application_not_found", "申请不存在")
        if application.status != "pending_review":
            raise ToolDenied("invalid_state", "申请不在待审核状态")
        if application.revision != args.revision:
            raise ToolDenied("stale_revision", "审批版本已过期，请刷新后重试")
        existing = ctx.session.scalar(
            select(Ticket).where(Ticket.application_id == application.id)
        )
        if existing is not None:
            return {"ticket_id": existing.id, "existing": True}
        ticket = Ticket(
            id="tk_" + uuid.uuid4().hex[:20],
            application_id=application.id,
            user_id=application.user_id,
            order_id=application.order_id,
        )
        ctx.session.add(ticket)
        ctx.session.flush()
        return {"ticket_id": ticket.id, "existing": False}

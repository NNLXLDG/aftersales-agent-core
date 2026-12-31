from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ApplicationCreate(StrictModel):
    order_id: str = Field(min_length=1, max_length=64)


class ProposalRequest(StrictModel):
    base_revision: int = Field(ge=0)
    base_status: str = Field(min_length=1, max_length=32)
    intent: Literal["return", "exchange", "unknown"] | None = None
    field_updates: dict[str, str] = Field(default_factory=dict)
    clear_fields: list[str] = Field(default_factory=list)
    buyer_message: str | None = Field(default=None, max_length=4000)


class ConfirmRequest(StrictModel):
    revision: int = Field(ge=0)


class ReviewRequest(StrictModel):
    revision: int = Field(ge=0)
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=1000)


class TurnMessageRequest(StrictModel):
    message: str = Field(min_length=1, max_length=4000)


class MeView(BaseModel):
    user_id: str
    role: str


class HealthView(BaseModel):
    status: Literal["ok"] = "ok"
    service: str
    phase: str
    database: str
    model_in_flight: int = 0
    model_queued: int = 0
    model_max_concurrency: int = 0
    model_max_queue: int = 0


class OrderSnapshot(BaseModel):
    order_id: str
    item_name: str
    category: str
    ordered_at: date
    delivered_at: date


class OpenApplicationRef(BaseModel):
    id: str
    status: str
    active_skill: str | None


class OrderView(OrderSnapshot):
    open_application: OpenApplicationRef | None = None


class EvidenceView(BaseModel):
    evidence_id: str
    user_id: str
    application_id: str
    kind: str
    filename: str
    content_type: str | None
    size: int
    sha256: str
    status: str
    created_at: datetime


class TicketView(BaseModel):
    id: str
    application_id: str
    status: str
    snapshot: dict[str, Any]
    created_at: datetime


class ApplicationView(BaseModel):
    id: str
    user_id: str
    order: OrderSnapshot
    status: str
    active_skill: str | None
    revision: int
    confirmed_revision: int | None
    reviewed_revision: int | None
    fields: dict[str, str]
    missing_fields: list[str]
    draft: dict[str, Any] | None
    policy_sources: list[dict[str, Any]]
    risk_flags: list[str]
    evidence: list[EvidenceView]
    ticket_id: str | None
    in_progress: bool
    created_at: datetime
    updated_at: datetime


class ReviewResult(BaseModel):
    application: ApplicationView
    ticket: TicketView | None = None


class AuditView(BaseModel):
    id: int
    action: str
    actor_id: str
    actor_role: str
    revision: int | None
    detail: dict[str, Any]
    created_at: datetime


class MessageView(BaseModel):
    id: int
    conversation_id: str
    turn_id: str
    role: str
    content: str
    created_at: datetime

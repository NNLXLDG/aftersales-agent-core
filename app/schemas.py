from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ApplicationCreate(StrictModel):
    order_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=4000)
    condition: Literal["已拆封", "未拆封"] | None = Field(
        default=None, description="可选：用户已明确告知的拆封状态"
    )
    evidence: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9_-]{1,64}$",
        description="可选：视频/凭证编号，非 URL",
    )


class MessageCreate(StrictModel):
    message: str = Field(min_length=1, max_length=4000)
    condition: Literal["已拆封", "未拆封"] | None = None
    evidence: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")


class ConfirmRequest(StrictModel):
    revision: int = Field(ge=1)


class ReviewRequest(StrictModel):
    revision: int = Field(ge=1)
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=1000)


class MemoryCreate(StrictModel):
    """A user-confirmed long-term memory item."""

    key: str = Field(
        min_length=2,
        max_length=48,
        pattern=r"^[a-z][a-z0-9_]{1,47}$",
        description="稳定键名，如 shipping_address / preferred_return_address",
    )
    value: str = Field(min_length=1, max_length=1000)
    source_application_id: str | None = Field(default=None, max_length=64)


class MemoryUpdate(StrictModel):
    value: str = Field(min_length=1, max_length=1000)
    expected_version: int = Field(ge=1)


class MemoryView(BaseModel):
    id: int
    key: str
    value: str
    version: int
    source: str
    source_application_id: str | None = None
    confirmed_at: datetime | None = None
    updated_at: datetime


class AgentDecision(StrictModel):
    """Structured output requested from the agent backend.

    ``extra='forbid'`` is deliberate: the model cannot smuggle a ``user_id``
    or ``thread_id`` into a tool/application decision.
    """

    intent: Literal["return", "exchange", "unknown"] = "unknown"
    condition: Literal["已拆封", "未拆封"] | None = None
    fault: str | None = Field(default=None, max_length=1000)
    evidence: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")


class MessageView(BaseModel):
    id: int
    role: str
    content: str
    created_at: datetime


class TicketView(BaseModel):
    id: str
    application_id: str
    status: str
    created_at: datetime


class ApplicationView(BaseModel):
    id: str
    order_id: str
    thread_id: str
    status: str
    skill: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    reply: str = ""
    revision: int = 0
    draft: dict[str, Any] | None = None
    ticket: TicketView | None = None
    created_at: datetime
    updated_at: datetime
    messages: list[MessageView] = Field(default_factory=list)


class OrderView(BaseModel):
    order_id: str
    item_name: str
    category: str
    ordered_at: date
    delivered_at: date


class MeView(BaseModel):
    user_id: str
    role: str
    memory: dict[str, str] = Field(default_factory=dict)
    open_applications: list[str] = Field(default_factory=list)


class AuditView(BaseModel):
    id: int
    action: str
    status: str
    application_id: str | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    user_id: str
    detail: dict[str, Any] = Field(default_factory=dict)
    duration_ms: int | None = None
    created_at: datetime


class HealthView(BaseModel):
    status: Literal["ok"] = "ok"
    database: str
    agent_backend: str
    redis: str

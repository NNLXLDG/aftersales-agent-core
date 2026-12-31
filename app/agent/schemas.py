from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


class AgentTurnProposal(BaseModel):
    """The only final payload an Agent may hand back to the gateway."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    base_revision: int = Field(ge=0)
    base_status: str = Field(min_length=1, max_length=32)
    intent: Literal["return", "exchange", "unknown"] | None
    field_updates: dict[str, str] = Field(default_factory=dict)
    clear_fields: list[str] = Field(default_factory=list)
    reply: str = Field(min_length=1, max_length=4000)


def proposal_output_schema() -> dict[str, Any]:
    """Strict JSON schema passed as turn/start.outputSchema."""

    return {
        "type": "object",
        "properties": {
            "base_revision": {"type": "integer", "minimum": 0},
            "base_status": {"type": "string", "minLength": 1, "maxLength": 32},
            "intent": {
                "anyOf": [
                    {
                        "type": "string",
                        "enum": ["return", "exchange", "unknown"],
                    },
                    {"type": "null"},
                ]
            },
            "field_updates": {
                "type": "object",
                "additionalProperties": {"type": "string"},
            },
            "clear_fields": {
                "type": "array",
                "items": {"type": "string"},
            },
            "reply": {"type": "string", "minLength": 1, "maxLength": 4000},
        },
        "required": [
            "base_revision",
            "base_status",
            "intent",
            "field_updates",
            "clear_fields",
            "reply",
        ],
        "additionalProperties": False,
    }


class AgentErrorKind(str, Enum):
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    INVALID_OUTPUT = "invalid_output"
    PROVIDER_ERROR = "provider_error"


class AgentRuntimeError(Exception):
    def __init__(
        self,
        kind: AgentErrorKind,
        message: str,
        *,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code or kind.value


@dataclass(frozen=True, slots=True)
class ToolResult:
    success: bool
    structured_content: dict[str, Any] | None = None
    error_message: str | None = None


class ToolGatewayProtocol(Protocol):
    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        call_id: str,
    ) -> ToolResult: ...


@dataclass(frozen=True, slots=True)
class AgentTurnContext:
    turn_id: str
    user_id: str
    application_id: str
    conversation_id: str
    message: str
    prompt: str
    base_revision: int
    base_status: str
    snapshot: dict[str, Any]
    codex_thread_id: str | None
    tool_specs: list[dict[str, Any]]
    tool_gateway: ToolGatewayProtocol


@dataclass(frozen=True, slots=True)
class AgentRuntimeEvent:
    type: Literal["thread", "tool.started", "tool.completed", "proposal"]
    data: dict[str, Any] = field(default_factory=dict)


class AgentRuntime(Protocol):
    name: str

    def stream_turn(
        self,
        context: AgentTurnContext,
    ) -> AsyncIterator[AgentRuntimeEvent]: ...

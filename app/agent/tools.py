from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agent.schemas import ToolResult
from app.application.applications import ApplicationService
from app.application.orders import OrderReadService
from app.auth import Principal
from app.domain.policy import PolicyLibrary
from app.domain.skills import SkillRegistry
from app.schemas import ApplicationView

logger = logging.getLogger(__name__)


class _ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _EmptyArgs(_ToolArgs):
    pass


class LoadSkillArgs(_ToolArgs):
    skill_name: str = Field(min_length=1, max_length=32)


class ReadPolicyArgs(_ToolArgs):
    intent: Literal["return", "exchange"]


def build_tool_specs(skills: SkillRegistry) -> list[dict[str, Any]]:
    """The complete read-only tool whitelist offered to Codex."""

    skill_names = list(skills.subskill_names())
    return [
        {
            "name": "get_order_context",
            "description": (
                "返回当前申请绑定的订单事实和在办申请摘要。只读；不接受 user_id 或 order_id 覆盖。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "type": "function",
        },
        {
            "name": "list_open_applications",
            "description": "列出当前登录用户的在办申请摘要，用于续办和核对。只读。",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "type": "function",
        },
        {
            "name": "load_skill",
            "description": (
                "读取一个子 Skill 的完整规则与字段定义。首次识别诉求或切换诉求前应调用，避免猜测字段。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "enum": skill_names,
                    }
                },
                "required": ["skill_name"],
                "additionalProperties": False,
            },
            "type": "function",
        },
        {
            "name": "read_policy",
            "description": (
                "按当前订单的品类和下单日期，读取指定售后诉求的适用条款原文和时限。只读；"
                "不得用它读取其他订单或编造条款。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "intent": {
                        "type": "string",
                        "enum": ["return", "exchange"],
                    }
                },
                "required": ["intent"],
                "additionalProperties": False,
            },
            "type": "function",
        },
    ]


class ToolGateway:
    """Read-only tools bound to one authenticated buyer and one application.

    Identity and the current order never come from tool arguments. Every
    handler reads only the current user's data or the public policy/Skill
    source; no handler can mutate the application.
    """

    def __init__(
        self,
        *,
        principal: Principal,
        view: ApplicationView,
        skills: SkillRegistry,
        policies: PolicyLibrary,
        orders: OrderReadService,
        applications: ApplicationService,
    ) -> None:
        self.principal = principal
        self.view = view
        self.skills = skills
        self.policies = policies
        self.orders = orders
        self.applications = applications
        self.specs = build_tool_specs(skills)
        self._allowed = {spec["name"] for spec in self.specs}

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        call_id: str,
    ) -> ToolResult:
        if name not in self._allowed:
            return ToolResult(False, error_message=f"工具不可用：{name}")
        if not isinstance(arguments, dict):
            return ToolResult(False, error_message="工具参数必须是对象")
        try:
            if name == "get_order_context":
                _EmptyArgs.model_validate(arguments)
                return await self._get_order_context()
            if name == "list_open_applications":
                _EmptyArgs.model_validate(arguments)
                return await self._list_open_applications()
            if name == "load_skill":
                args = LoadSkillArgs.model_validate(arguments)
                return self._load_skill(args.skill_name)
            if name == "read_policy":
                args = ReadPolicyArgs.model_validate(arguments)
                return self._read_policy(args.intent)
        except ValidationError:
            return ToolResult(False, error_message="工具参数不合法")
        except Exception:
            logger.exception("read-only tool failed: name=%s call_id=%s", name, call_id)
            return ToolResult(False, error_message="工具执行失败")
        return ToolResult(False, error_message=f"工具不可用：{name}")

    async def _get_order_context(self) -> ToolResult:
        order = await asyncio.to_thread(
            self.orders.get_order,
            self.principal.user_id,
            self.view.order.order_id,
        )
        return ToolResult(True, order.model_dump(mode="json"))

    async def _list_open_applications(self) -> ToolResult:
        applications = await asyncio.to_thread(
            self.applications.list_applications,
            self.principal.user_id,
            open_only=True,
        )
        items = [
            {
                "id": application.id,
                "order_id": application.order.order_id,
                "status": application.status,
                "active_skill": application.active_skill,
                "revision": application.revision,
                "missing_fields": application.missing_fields,
            }
            for application in applications
        ]
        return ToolResult(True, {"applications": items})

    def _load_skill(self, skill_name: str) -> ToolResult:
        skill = self.skills.get(skill_name)
        if skill is None or skill_name == "main":
            return ToolResult(False, error_message=f"未知子 Skill：{skill_name}")
        return ToolResult(
            True,
            {
                "name": skill.name,
                "description": skill.description,
                "triggers": list(skill.triggers),
                "required": list(skill.required),
                "fields": {
                    name: {
                        "type": spec.type,
                        "label": spec.label,
                        "values": list(spec.values),
                        "max_length": spec.max_length,
                        "question": spec.question,
                    }
                    for name, spec in skill.fields.items()
                },
                "raw": skill.raw,
            },
        )

    def _read_policy(self, intent: str) -> ToolResult:
        order = self.view.order
        policies = self.policies.lookup(order.category, intent, order.ordered_at)
        return ToolResult(
            True,
            {
                "order_id": order.order_id,
                "category": order.category,
                "order_date": order.ordered_at.isoformat(),
                "intent": intent,
                "policies": [section.as_dict() for section in policies],
            },
        )

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from app.schemas import AgentDecision


@dataclass(slots=True)
class TurnRequest:
    """Immutable-ish snapshot handed to an agent backend for one user turn."""

    user_id: str
    application_id: str
    thread_id: str
    codex_thread_id: str | None
    message: str
    order: dict[str, Any]
    existing_fields: dict[str, Any] = field(default_factory=dict)
    skill: str | None = None
    skill_catalog: str = ""
    skill_text: str | None = None
    policy_context: str = ""
    hints: dict[str, Any] = field(default_factory=dict)
    memory: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class AgentEvent:
    type: str
    data: dict[str, Any]


SYSTEM_PROMPT = """你是多用户电商售后的工单受理 Agent。你的任务是为当前已鉴权用户判断售后意图，并抽取结构化字段。

安全边界（必须遵守）：
- user_id、thread_id 与订单归属只来自服务端上下文，你不得生成、修改或猜测它们。
- 只能依据服务端已经提供的订单、当前用户、Skill 与条款原文作答。
- 不虚构订单、不承诺退款/赔偿结果、不要求用户提供站外链接。
- 如果语义不明确，返回 intent=unknown，不要猜测。

可用工具（由网关在服务端上下文执行，禁止越权）：
- query_order：读取当前用户自己的订单
- read_policy：按品类、意图与下单日期读取条款原文
- create_ticket：仅客服审核通过后由审核流程调用

只输出一个 JSON 对象，不要 Markdown、不要解释文字、不要额外字段。
JSON 结构固定为：
{"intent":"return|exchange|unknown","condition":"已拆封|未拆封|null","fault":"string|null","evidence":"string|null"}

规则：
1. 泛泛说“退货”但有质量问题描述时优先 intent=exchange；明确“无理由/不想要/买错”才是 intent=return。
2. return 场景要确认 condition（已拆封/未拆封）。
3. exchange 场景要提取 fault（故障现象）和 evidence（视频凭证编号）；不知道就填 null。
4. 缺失字段必须留 null，不能编造。已有字段可沿用时请保留。
5. 证据编号只允许字母、数字、下划线、短横线，最长 64 字符。
"""


def build_turn_prompt(req: TurnRequest) -> str:
    """Build the per-turn context.

    The catalog (frontmatter summaries) is always present.  The procedural
    Skill body is included only when the server-side router has selected one.
    """
    order = json.dumps(req.order, ensure_ascii=False)
    fields = json.dumps(req.existing_fields, ensure_ascii=False)
    parts = [
        SYSTEM_PROMPT,
        "【当前服务端上下文】",
        f"user_id={req.user_id}; application_id={req.application_id}; thread_id={req.thread_id}",
        f"订单（query_order 服务端结果）：{order}",
        f"已收集字段：{fields}",
        "【Skill 摘要（启动阶段只注入这个目录）】",
        req.skill_catalog,
    ]
    if req.skill_text:
        parts.extend(["【命中 Skill 后加载的全文】", req.skill_text])
    if req.memory:
        memory = json.dumps(req.memory, ensure_ascii=False)
        parts.extend(["【当前用户长期记忆（服务端按 user_id 读取）】", memory])
    if req.policy_context:
        parts.extend(["【read_policy 返回的条款原文】", req.policy_context])
    parts.extend(
        [
            "【本轮用户消息】",
            req.message,
            "请只返回上述固定结构的 JSON。",
        ]
    )
    return "\n\n".join(parts)


_FAULT_HINTS = (
    "没声音", "没有声音", "无声", "杂音", "噪音", "断连", "断开",
    "无法充电", "充不进", "充不上", "不充电", "不亮", "失灵", "不响",
    "没反应", "坏", "故障", "无法连接", "连不上", "重复触发",
    "冒烟", "漏电", "起火", "发烫",
)


def _condition_from_text(text: str) -> str | None:
    # Check negation first because "未拆封" contains the substring "拆封".
    if any(word in text for word in ("未拆封", "没拆", "未拆", "未开封", "没开封", "还没拆")):
        return "未拆封"
    if any(word in text for word in ("已拆封", "拆封", "已拆", "拆了", "开封")):
        return "已拆封"
    return None


_EVIDENCE_RE = re.compile(
    r"(?:视频凭证编号|视频编号|凭证编号|凭证|视频)[：:\s]*(?:是|为)?\s*([A-Za-z0-9_-]{3,64})"
)


def _evidence_from_text(text: str) -> str | None:
    match = _EVIDENCE_RE.search(text)
    if match:
        return match.group(1)
    stripped = text.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{3,64}", stripped) and any(ch.isdigit() for ch in stripped):
        # A follow-up message may consist only of the credential code.
        return stripped
    return None


def _fault_from_text(text: str, skill: str | None) -> str | None:
    if skill != "exchange":
        return None
    # Strip the credential clause and the generic request phrase before asking
    # whether a concrete fault symptom remains.
    cleaned = _EVIDENCE_RE.sub(" ", text)
    cleaned = re.sub(
        r"[，,。；;\s]*(?:我)?(?:想|要|需要|希望)?(?:申请|办理)?(?:故障换货|质量换货|换货|退货)[^。！？!?]*[。！？!?]?",
        " ",
        cleaned,
    )
    cleaned = cleaned.strip(" \t\r\n，。,.！!？?；;")
    if not cleaned or not any(word in cleaned for word in _FAULT_HINTS):
        return None
    return cleaned[:1000] or None


class RulesAgent:
    """Deterministic offline backend used by tests and demos.

    It implements the same decision contract as the Codex app-server backend
    without making any network/model calls.
    """

    name = "rules"

    async def stream(self, req: TurnRequest) -> AsyncIterator[AgentEvent]:
        decision = self.decide(req)
        yield AgentEvent("decision", {"decision": decision.model_dump(mode="json")})

    def decide(self, req: TurnRequest) -> AgentDecision:
        skill = req.skill
        fields = req.existing_fields or {}
        hints = req.hints or {}

        if skill == "return":
            condition = hints.get("condition") or _condition_from_text(req.message) or fields.get("condition")
            return AgentDecision(intent="return", condition=condition)
        if skill == "exchange":
            fault = _fault_from_text(req.message, "exchange") or fields.get("fault")
            evidence = hints.get("evidence") or _evidence_from_text(req.message) or fields.get("evidence")
            return AgentDecision(
                intent="exchange",
                fault=fault,
                evidence=evidence,
            )
        return AgentDecision(intent="unknown")


def parse_decision(text: str) -> AgentDecision:
    """Parse the strict JSON object promised by the Codex backend."""
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", candidate)
        candidate = re.sub(r"\s*```$", "", candidate)
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("agent output did not contain a JSON object")
        data = json.loads(candidate[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("agent output must be a JSON object")
    return AgentDecision.model_validate(data)

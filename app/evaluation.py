from __future__ import annotations

import json
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agent import RulesAgent, TurnRequest
from app.skills import SkillRegistry


@dataclass(slots=True)
class EvalCase:
    id: str
    message: str
    expected_skill: str | None = None
    expected_missing: list[str] = field(default_factory=list)
    condition: str | None = None
    evidence: str | None = None


def load_cases(path: str | Path) -> list[EvalCase]:
    cases: list[EvalCase] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            payload = json.loads(line)
            cases.append(
                EvalCase(
                    id=payload["id"],
                    message=payload["message"],
                    expected_skill=payload.get("expected_skill"),
                    expected_missing=list(payload.get("expected_missing", [])),
                    condition=payload.get("condition"),
                    evidence=payload.get("evidence"),
                )
            )
    return cases


def run_offline_evaluation(
    registry: SkillRegistry, cases: list[EvalCase], agent: RulesAgent | None = None
) -> dict[str, Any]:
    """Run the deterministic regression suite and return resume-friendly metrics.

    This is intentionally an offline test harness: it validates routing and
    missing-field behavior without invoking an LLM.  The Codex app-server
    backend can be evaluated by swapping the same calls for app-server runs.
    """
    agent = agent or RulesAgent()
    rows: list[dict[str, Any]] = []
    latencies_ms: list[float] = []

    for case in cases:
        started = time.perf_counter()
        skill_name = registry.match(case.message)
        skill = registry.get(skill_name)
        hints = {key: value for key, value in (("condition", case.condition), ("evidence", case.evidence)) if value}
        request = TurnRequest(
            user_id="eval-user",
            application_id="eval-app",
            thread_id="eval-thread",
            codex_thread_id=None,
            message=case.message,
            order={"order_id": "A100", "item_name": "耳机", "category": "耳机",
                   "ordered_at": "2026-12-15", "delivered_at": "2026-12-18"},
            existing_fields={},
            skill=skill_name,
            skill_catalog=registry.catalog_text(),
            skill_text=registry.load(skill_name) if skill else None,
            hints=hints,
        )
        decision = agent.decide(request)
        fields: dict[str, str] = {}
        if skill:
            for name in skill.required:
                if name == "condition":
                    value = decision.condition
                elif name == "fault":
                    value = decision.fault
                elif name == "evidence":
                    value = decision.evidence
                else:
                    value = None
                if value:
                    fields[name] = str(value).strip()
            missing = [name for name in skill.required if not fields.get(name)]
        else:
            missing = []
        latency_ms = (time.perf_counter() - started) * 1000
        latencies_ms.append(latency_ms)
        routing_ok = skill_name == case.expected_skill
        missing_ok = sorted(missing) == sorted(case.expected_missing)
        rows.append(
            {
                "id": case.id,
                "skill": skill_name,
                "expected_skill": case.expected_skill,
                "missing": missing,
                "expected_missing": case.expected_missing,
                "routing_ok": routing_ok,
                "missing_ok": missing_ok,
                "pass": routing_ok and missing_ok,
                "latency_ms": round(latency_ms, 4),
                "skill_text_chars": len(registry.load(skill_name)) if skill else 0,
                "summary_chars": skill.summary_chars if skill else 0,
            }
        )

    total = len(rows)
    passed = sum(1 for row in rows if row["pass"])
    routing_correct = sum(1 for row in rows if row["routing_ok"])
    missing_correct = sum(1 for row in rows if row["missing_ok"])
    latencies_ms.sort()
    p95 = latencies_ms[min(len(latencies_ms) - 1, int((len(latencies_ms) - 1) * 0.95))] if latencies_ms else 0.0
    return {
        "total": total,
        "passed": passed,
        "trigger_accuracy": round(routing_correct / total, 4) if total else 0.0,
        "missing_field_accuracy": round(missing_correct / total, 4) if total else 0.0,
        "ticket_info_completeness": round(
            sum(1 for row in rows if not row["expected_missing"]) / total, 4
        ) if total else 0.0,
        "p95_latency_ms": round(p95, 4),
        "cases": rows,
    }


if __name__ == "__main__":  # pragma: no cover - CLI convenience
    from app.config import Settings

    settings = Settings()
    result = run_offline_evaluation(
        SkillRegistry(settings.skills_dir), load_cases(settings.eval_cases_path)
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))

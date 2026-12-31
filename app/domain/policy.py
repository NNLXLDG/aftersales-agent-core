from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path


@dataclass(frozen=True, slots=True)
class PolicySection:
    id: str
    category: str
    intent: str
    source: str
    effective_from: date
    effective_to: date
    text: str
    window_days: int | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "category": self.category,
            "intent": self.intent,
            "source": self.source,
            "effective_from": self.effective_from.isoformat(),
            "effective_to": self.effective_to.isoformat(),
            "window_days": self.window_days,
            "text": self.text,
        }


class PolicyLibrary:
    """Exact lookup by category, intent and order date; no vector retrieval."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        documents = raw["documents"] if isinstance(raw, dict) else raw
        sections: dict[str, PolicySection] = {}
        for item in documents:
            section = PolicySection(
                id=str(item["id"]),
                category=str(item["category"]),
                intent=str(item["intent"]),
                source=str(item["source"]),
                effective_from=date.fromisoformat(str(item["effective_from"])),
                effective_to=date.fromisoformat(str(item["effective_to"])),
                text=str(item["text"]),
                window_days=(
                    int(item["window_days"]) if item.get("window_days") is not None else None
                ),
            )
            if section.id in sections:
                raise ValueError(f"重复的条款 id: {section.id}")
            if section.effective_to < section.effective_from:
                raise ValueError(f"条款生效区间非法: {section.id}")
            sections[section.id] = section
        if not sections:
            raise ValueError("条款库不能为空")
        self._sections = sections

    def lookup(self, category: str, intent: str, on_date: date) -> list[PolicySection]:
        found = [
            section
            for section in self._sections.values()
            if section.category == category
            and section.intent == intent
            and section.effective_from <= on_date <= section.effective_to
        ]
        return sorted(found, key=lambda section: section.id)

    def sections(self) -> tuple[PolicySection, ...]:
        return tuple(self._sections.values())

    @staticmethod
    def context(sections: Iterable[PolicySection]) -> str:
        items = list(sections)
        if not items:
            return "（未找到有效条款；须转人工，不得自行引用）"
        return "\n".join(f"[{section.source}] {section.text}" for section in items)

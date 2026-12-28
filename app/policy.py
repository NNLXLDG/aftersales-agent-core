from __future__ import annotations

import json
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

    def as_dict(self) -> dict[str, str]:
        return {"id": self.id, "source": self.source, "text": self.text}


class PolicyLibrary:
    """Exact, structured lookup over the after-sales policy source.

    There is intentionally no embedding index or vector database.  The
    gateway filters by category/intent/effective date and returns the
    section's original text so a recall truncation cannot silently change a
    compliance rule.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        docs = raw["documents"] if isinstance(raw, dict) else raw
        self._sections = {
            doc["id"]: PolicySection(
                id=doc["id"],
                category=doc["category"],
                intent=doc["intent"],
                source=doc["source"],
                effective_from=date.fromisoformat(doc["effective_from"]),
                effective_to=date.fromisoformat(doc["effective_to"]),
                text=doc["text"].strip(),
            )
            for doc in docs
        }

    def lookup(self, category: str, intent: str, on_date: date) -> list[PolicySection]:
        matches = [
            section
            for section in self._sections.values()
            if section.category == category
            and section.intent == intent
            and section.effective_from <= on_date <= section.effective_to
        ]
        return sorted(matches, key=lambda item: (item.effective_from, item.source))

    def get(self, source_id: str) -> PolicySection:
        return self._sections[source_id]

    def original_text(self, source_id: str) -> str:
        return self.get(source_id).text

    @property
    def sections(self) -> tuple[PolicySection, ...]:
        return tuple(self._sections.values())


def policy_context(sections: list[PolicySection]) -> str:
    if not sections:
        return "（未找到有效条款；必须转人工，不得自行引用）"
    return "\n".join(f"[{section.source}] {section.text}" for section in sections)

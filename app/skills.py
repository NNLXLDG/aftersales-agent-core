from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import yaml

_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.S)


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    triggers: tuple[str, ...]
    required: tuple[str, ...]
    questions: dict[str, str]
    body: str
    raw: str
    path: Path

    @property
    def summary(self) -> str:
        """The only part injected before a trigger matches."""
        trigger_text = "、".join(self.triggers)
        return f"- {self.name}：{self.description}（触发：{trigger_text}）"

    @property
    def summary_chars(self) -> int:
        return len(self.summary)

    @property
    def full_chars(self) -> int:
        return len(self.raw)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.raw.encode("utf-8")).hexdigest()

    def question(self, field: str) -> str:
        return self.questions.get(field, f"请补充 {field}。")


class SkillRegistry:
    """Loads skills/*/SKILL.md and enforces progressive disclosure.

    ``catalog_text`` is intentionally limited to frontmatter summaries.
    Full bodies are returned only by ``load`` after router intent matching.
    """

    def __init__(self, skills_dir: str | Path) -> None:
        self.skills_dir = Path(skills_dir)
        self._skills: dict[str, Skill] = {}
        self._load_all()

    def _load_all(self) -> None:
        for path in sorted(self.skills_dir.glob("*/SKILL.md")):
            if any(part.startswith(".") for part in path.relative_to(self.skills_dir).parts):
                continue
            raw = path.read_text(encoding="utf-8")
            match = _FRONTMATTER.match(raw)
            if not match:
                raise ValueError(f"SKILL.md missing YAML frontmatter: {path}")
            meta = yaml.safe_load(match.group(1)) or {}
            name = str(meta.get("name") or "").strip()
            description = str(meta.get("description") or "").strip()
            triggers = tuple(str(x).strip() for x in (meta.get("triggers") or []) if str(x).strip())
            required = tuple(str(x).strip() for x in (meta.get("required") or []) if str(x).strip())
            questions = {str(k): str(v) for k, v in (meta.get("questions") or {}).items()}
            if not name or not description or not triggers or not required:
                raise ValueError(f"SKILL.md frontmatter is incomplete: {path}")
            if name in self._skills:
                raise ValueError(f"duplicate skill name: {name}")
            missing_questions = [field for field in required if field not in questions]
            if missing_questions:
                raise ValueError(f"SKILL.md questions missing for {missing_questions}: {path}")
            self._skills[name] = Skill(
                name=name,
                description=description,
                triggers=triggers,
                required=required,
                questions=questions,
                body=match.group(2),
                raw=raw,
                path=path,
            )

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._skills)

    def __iter__(self) -> Iterable[Skill]:
        return iter(self._skills.values())

    def get(self, name: str | None) -> Skill | None:
        return self._skills.get(name or "")

    def require(self, name: str | None) -> Skill:
        skill = self.get(name)
        if skill is None:
            raise KeyError(name)
        return skill

    def catalog_text(self) -> str:
        """Return summaries only — never the procedural bodies."""
        items = "\n".join(skill.summary for skill in self._skills.values())
        return f"未加载正文的 Skill 摘要（按需触发后再加载全文）：\n{items}"

    def load(self, name: str) -> str:
        """Return the full SKILL.md body after a server-side trigger match."""
        return self.require(name).raw

    def match(self, text: str, current: str | None = None) -> str | None:
        """Cheap, deterministic trigger router used before the agent turn.

        If a conversation already has a skill, it stays selected (the agent
        continues collecting the missing fields for that scenario).
        """
        if current:
            return current
        best_name: str | None = None
        best_score = 0
        for skill in self._skills.values():
            score = sum(len(trigger) for trigger in skill.triggers if trigger in text)
            # A full "故障换货" is stronger than the generic "换货".
            score += 5 * sum(1 for t in skill.triggers if len(t) >= 4 and t in text)
            if score > best_score:
                best_name, best_score = skill.name, score
        return best_name

    def disclose(self, name: str | None) -> dict[str, str | int | bool | list[str] | None]:
        """Audit helper: records exactly what context was exposed."""
        skill = self.get(name)
        return {
            "skill": name,
            "summary_only": skill is None,
            "summary_chars": skill.summary_chars if skill else 0,
            "full_chars": skill.full_chars if skill else 0,
            "required": list(skill.required) if skill else [],
            "sha256": skill.sha256 if skill else None,
        }

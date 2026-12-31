from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from app.errors import unprocessable

_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
_EVIDENCE_ID = re.compile(r"^ev_[0-9a-f]{16}$")

_FIELD_KEYS = {"type", "label", "values", "max_length", "question"}
_FIELD_TYPES = {"enum", "text", "evidence"}


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    type: str
    label: str = ""
    values: tuple[str, ...] = ()
    max_length: int = 500
    question: str = ""


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    triggers: tuple[str, ...]
    required: tuple[str, ...]
    fields: dict[str, FieldSpec]
    body: str
    raw: str
    path: Path

    @property
    def selectable_fields(self) -> frozenset[str]:
        return frozenset(self.fields)

    def missing_fields(self, values: dict[str, str] | None) -> list[str]:
        data = values or {}
        return [name for name in self.required if not str(data.get(name) or "").strip()]


def _load_skill(path: Path) -> Skill:
    raw = path.read_text(encoding="utf-8")
    match = _FRONTMATTER.match(raw)
    if match is None:
        raise ValueError(f"Skill 缺少 YAML frontmatter: {path}")
    front = yaml.safe_load(match.group(1)) or {}
    if not isinstance(front, dict):
        raise TypeError(f"Skill frontmatter 必须是对象: {path}")
    name = str(front.get("name") or path.parent.name)
    required = tuple(str(item) for item in (front.get("required") or []))
    raw_fields = front.get("fields") or {}
    if not isinstance(raw_fields, dict):
        raise TypeError(f"Skill fields 必须是对象: {path}")
    fields: dict[str, FieldSpec] = {}
    for field_name, spec in raw_fields.items():
        if not isinstance(spec, dict):
            raise TypeError(f"Skill 字段配置必须是对象: {field_name}")
        unknown = set(spec) - _FIELD_KEYS
        if unknown:
            raise ValueError(f"Skill 字段 {field_name} 含未知配置: {sorted(unknown)}")
        field_type = str(spec.get("type") or "text")
        if field_type not in _FIELD_TYPES:
            raise ValueError(f"Skill 字段 {field_name} 类型不支持: {field_type}")
        fields[str(field_name)] = FieldSpec(
            name=str(field_name),
            type=field_type,
            label=str(spec.get("label") or field_name),
            values=tuple(str(item) for item in (spec.get("values") or [])),
            max_length=int(spec.get("max_length") or 500),
            question=str(spec.get("question") or f"请补充{spec.get('label') or field_name}。"),
        )
    missing = [name for name in required if name not in fields]
    if missing:
        raise ValueError(f"Skill {name} 的 required 字段未定义: {missing}")
    return Skill(
        name=name,
        description=str(front.get("description") or ""),
        triggers=tuple(str(item) for item in (front.get("triggers") or [])),
        required=required,
        fields=fields,
        body=match.group(2).strip(),
        raw=raw,
        path=path,
    )


@dataclass(frozen=True, slots=True)
class SkillRegistry:
    skills: dict[str, Skill] = field(default_factory=dict)

    @classmethod
    def from_directory(cls, root: Path) -> SkillRegistry:
        loaded: dict[str, Skill] = {}
        for skill_dir in sorted(path for path in root.iterdir() if path.is_dir()):
            path = skill_dir / "SKILL.md"
            if not path.is_file():
                continue
            skill = _load_skill(path)
            if skill.name in loaded:
                raise ValueError(f"重复的 Skill 名称: {skill.name}")
            loaded[skill.name] = skill
        if not loaded:
            raise ValueError(f"未找到任何 Skill: {root}")
        return cls(skills=loaded)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.skills))

    def get(self, name: str | None) -> Skill | None:
        return self.skills.get(name or "")

    def require(self, name: str) -> Skill:
        skill = self.get(name)
        if skill is None:
            raise unprocessable("unknown_skill", f"不支持的售后类型: {name}")
        return skill

    def validate_updates(self, skill_name: str, updates: dict[str, str]) -> dict[str, str]:
        skill = self.require(skill_name)
        normalized: dict[str, str] = {}
        for name, raw_value in updates.items():
            spec = skill.fields.get(name)
            if spec is None:
                raise unprocessable(
                    "unknown_field",
                    f"字段 {name} 不属于售后类型 {skill_name}",
                    field=name,
                )
            value = raw_value.strip()
            if not value:
                raise unprocessable(
                    "invalid_field",
                    f"字段 {spec.label} 不能为空",
                    field=name,
                )
            if spec.type == "enum" and value not in spec.values:
                raise unprocessable(
                    "invalid_field",
                    f"字段 {spec.label} 只能是：{'、'.join(spec.values)}",
                    field=name,
                )
            if spec.type == "text" and len(value) > spec.max_length:
                raise unprocessable(
                    "invalid_field",
                    f"字段 {spec.label} 超过长度上限 {spec.max_length}",
                    field=name,
                )
            if spec.type == "evidence" and not _EVIDENCE_ID.match(value):
                raise unprocessable(
                    "invalid_field",
                    f"字段 {spec.label} 的凭证编号格式不合法",
                    field=name,
                )
            normalized[name] = value
        return normalized

    def catalog_text(self) -> str:
        """Frontmatter summaries injected before a trigger matches."""

        return "\n".join(
            f"- {skill.name}: {skill.description}（触发：{'、'.join(skill.triggers) or '无'}）"
            for skill_name, skill in sorted(self.skills.items())
            if skill_name != "main"
        )

    def subskill_names(self) -> tuple[str, ...]:
        return tuple(name for name in self.names() if name != "main")

    def missing_fields(self, skill_name: str | None, values: dict[str, str]) -> list[str]:
        skill = self.get(skill_name)
        return skill.missing_fields(values) if skill else []

    def field_labels(self, skill_name: str | None) -> dict[str, str]:
        skill = self.get(skill_name)
        if skill is None:
            return {}
        return {name: spec.label for name, spec in skill.fields.items()}

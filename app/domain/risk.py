from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from app.domain.policy import PolicySection

OPENED = "opened"
OVERDUE = "overdue"
HIGH_RISK_KEYWORD = "high_risk_keyword"
NO_POLICY = "no_policy"


def find_high_risk_keywords(
    texts: Iterable[str | None],
    keywords: Iterable[str],
) -> list[str]:
    combined = "\n".join(text for text in texts if text)
    matched: list[str] = []
    for keyword in keywords:
        if keyword and keyword in combined and keyword not in matched:
            matched.append(keyword)
    return matched


def soft_risk_flags(
    skill_name: str | None,
    fields: dict[str, str],
    policies: Iterable[PolicySection],
    today: date,
    delivered_at: date,
) -> list[str]:
    flags: list[str] = []
    if skill_name == "return" and fields.get("sealed_state") == "已拆封":
        flags.append(OPENED)
    for policy in policies:
        if policy.window_days is None:
            continue
        elapsed = (today - delivered_at).days
        if elapsed > policy.window_days:
            if OVERDUE not in flags:
                flags.append(OVERDUE)
            break
    return flags

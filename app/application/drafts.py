from __future__ import annotations

from typing import Any

from app.domain.models import Order


def build_draft(
    order: Order,
    skill_name: str,
    fields: dict[str, str],
    policy_sources: list[dict[str, Any]],
    risk_flags: list[str],
) -> dict[str, Any]:
    return {
        "order": {
            "order_id": order.order_id,
            "item_name": order.item_name,
            "category": order.category,
            "ordered_at": order.ordered_at.isoformat(),
            "delivered_at": order.delivered_at.isoformat(),
        },
        "intent": skill_name,
        "fields": dict(fields),
        "policy_sources": policy_sources,
        "risk_flags": list(risk_flags),
    }

from __future__ import annotations

import json
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import MemoryEntry, Order, utcnow


def seed_demo_data(session: Session, path: str) -> None:
    """Insert the synthetic demo shop data once.  Safe to call repeatedly."""
    if session.scalar(select(Order.order_id).limit(1)) is not None:
        return

    raw = json.loads(open(path, encoding="utf-8").read())
    for item in raw.get("orders", []):
        session.add(
            Order(
                order_id=item["order_id"],
                user_id=item["user_id"],
                item_name=item["item_name"],
                category=item["category"],
                ordered_at=date.fromisoformat(item["ordered_at"]),
                delivered_at=date.fromisoformat(item["delivered_at"]),
            )
        )
    for item in raw.get("memory", []):
        session.add(
            MemoryEntry(
                user_id=item["user_id"],
                key=item["key"],
                value=item["value"],
                version=1,
                source="seed",
                confirmed_at=utcnow(),
            )
        )
    session.commit()

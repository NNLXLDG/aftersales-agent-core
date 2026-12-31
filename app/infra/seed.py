from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from app.db import Database
from app.domain.models import Order


def seed_orders(database: Database, path: str | Path) -> int:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    created = 0
    with database.session() as session:
        for item in raw.get("orders", []):
            if session.get(Order, item["order_id"]) is not None:
                continue
            session.add(
                Order(
                    order_id=str(item["order_id"]),
                    user_id=str(item["user_id"]),
                    item_name=str(item["item_name"]),
                    category=str(item["category"]),
                    ordered_at=date.fromisoformat(str(item["ordered_at"])),
                    delivered_at=date.fromisoformat(str(item["delivered_at"])),
                )
            )
            created += 1
        try:
            session.commit()
        except IntegrityError:
            # Another worker seeded the same rows while this transaction was
            # running. Its committed rows are authoritative.
            session.rollback()
            return 0
    return created

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.domain.models import AuditLog


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def add_audit(
    session: Session,
    *,
    application_id: str | None,
    actor_id: str,
    actor_role: str,
    action: str,
    revision: int | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditLog(
            application_id=application_id,
            actor_id=actor_id,
            actor_role=actor_role,
            action=action,
            revision=revision,
            detail=detail or {},
        )
    )

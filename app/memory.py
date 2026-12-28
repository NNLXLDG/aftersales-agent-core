from __future__ import annotations

from typing import Iterable

from sqlalchemy import delete as sql_delete
from sqlalchemy import select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.errors import conflict, not_found
from app.models import Application, AuditLog, MemoryEntry, utcnow
from app.schemas import MemoryCreate, MemoryUpdate, MemoryView


class MemoryService:
    """User-scoped long-term memory with explicit writes and CAS versions.

    The model never receives a memory mutation tool.  A user writes (or
    changes/deletes) a memory through an authenticated API call, which is the
    user's confirmation.  Updates and deletes use ``WHERE version = ?`` so two
    concurrent writers cannot silently overwrite each other.
    """

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.sf = session_factory

    @staticmethod
    def _view(row: MemoryEntry) -> MemoryView:
        return MemoryView(
            id=row.id,
            key=row.key,
            value=row.value,
            version=row.version,
            source=row.source,
            source_application_id=row.source_application_id,
            confirmed_at=row.confirmed_at,
            updated_at=row.updated_at,
        )

    @staticmethod
    def _verify_source_application(
        db: Session, user_id: str, application_id: str | None
    ) -> None:
        if application_id is None:
            return
        application = db.get(Application, application_id)
        if application is None or application.user_id != user_id:
            # Do not expose another tenant's application existence.
            raise not_found("application_not_found", "申请不存在")

    def list(self, principal) -> list[MemoryView]:
        with self.sf() as db:
            rows = db.scalars(
                select(MemoryEntry)
                .where(MemoryEntry.user_id == principal.user_id)
                .order_by(MemoryEntry.key)
            ).all()
            return [self._view(row) for row in rows]

    def get(self, principal, key: str) -> MemoryView:
        with self.sf() as db:
            row = db.scalar(
                select(MemoryEntry).where(
                    MemoryEntry.user_id == principal.user_id,
                    MemoryEntry.key == key,
                )
            )
            if row is None:
                raise not_found("memory_not_found", "没有这条记忆")
            return self._view(row)

    def create(self, principal, payload: MemoryCreate) -> MemoryView:
        with self.sf() as db:
            self._verify_source_application(
                db, principal.user_id, payload.source_application_id
            )
            row = MemoryEntry(
                user_id=principal.user_id,
                key=payload.key,
                value=payload.value,
                version=1,
                source="user",
                source_application_id=payload.source_application_id,
                confirmed_at=utcnow(),
            )
            db.add(row)
            db.add(
                AuditLog(
                    user_id=principal.user_id,
                    action="memory.created",
                    status="ok",
                    detail={
                        "key": payload.key,
                        "version": 1,
                        "source_application_id": payload.source_application_id,
                    },
                )
            )
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                raise conflict("memory_exists", "该记忆键已存在，请使用更新接口")
            db.refresh(row)
            return self._view(row)

    def update(self, principal, key: str, payload: MemoryUpdate) -> MemoryView:
        with self.sf() as db:
            # CAS: only the writer that still sees the expected version wins.
            # Start with the write (no preceding SELECT) to avoid a SQLite
            # read-to-write lock upgrade race between two concurrent writers.
            result = db.execute(
                sql_update(MemoryEntry)
                .where(
                    MemoryEntry.user_id == principal.user_id,
                    MemoryEntry.key == key,
                    MemoryEntry.version == payload.expected_version,
                )
                .values(
                    value=payload.value,
                    version=MemoryEntry.version + 1,
                    source="user",
                    confirmed_at=utcnow(),
                    updated_at=utcnow(),
                )
            )
            if result.rowcount != 1:
                db.rollback()
                current = db.scalar(
                    select(MemoryEntry).where(
                        MemoryEntry.user_id == principal.user_id,
                        MemoryEntry.key == key,
                    )
                )
                if current is None:
                    raise not_found("memory_not_found", "没有这条记忆")
                raise conflict("memory_version_conflict", "记忆版本已变化，请刷新后重试")

            db.add(
                AuditLog(
                    user_id=principal.user_id,
                    action="memory.updated",
                    status="ok",
                    detail={"key": key, "version": payload.expected_version + 1},
                )
            )
            db.commit()
            row = db.scalar(
                select(MemoryEntry).where(
                    MemoryEntry.user_id == principal.user_id,
                    MemoryEntry.key == key,
                )
            )
            assert row is not None
            return self._view(row)

    def delete(self, principal, key: str, expected_version: int) -> None:
        with self.sf() as db:
            result = db.execute(
                sql_delete(MemoryEntry).where(
                    MemoryEntry.user_id == principal.user_id,
                    MemoryEntry.key == key,
                    MemoryEntry.version == expected_version,
                )
            )
            if result.rowcount != 1:
                db.rollback()
                current = db.scalar(
                    select(MemoryEntry).where(
                        MemoryEntry.user_id == principal.user_id,
                        MemoryEntry.key == key,
                    )
                )
                if current is None:
                    raise not_found("memory_not_found", "没有这条记忆")
                raise conflict("memory_version_conflict", "记忆版本已变化，请刷新后重试")

            db.add(
                AuditLog(
                    user_id=principal.user_id,
                    action="memory.deleted",
                    status="ok",
                    detail={"key": key, "version": expected_version},
                )
            )
            db.commit()


def memory_dict(rows: Iterable[MemoryEntry]) -> dict[str, str]:
    """Stable, prompt-safe projection of one user's memory rows."""
    return {row.key: row.value for row in sorted(rows, key=lambda item: item.key)}

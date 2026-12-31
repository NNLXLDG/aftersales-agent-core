from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.domain.models import IdempotencyRecord, utcnow
from app.errors import conflict, unprocessable

logger = logging.getLogger(__name__)

_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@dataclass(frozen=True, slots=True)
class OperationResult:
    status_code: int
    body: dict[str, Any]


class IdempotencyService:
    """Durable Idempotency-Key handling for create, confirm and review.

    A processing row acts as the in-flight claim. Concurrent duplicates poll
    the row and return the completed response instead of executing the write
    again. A crashed claim can be taken over after the stale threshold.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        wait_timeout_seconds: float = 10.0,
        poll_interval_seconds: float = 0.05,
        stale_after_seconds: float = 60.0,
    ) -> None:
        self.sf = session_factory
        self.wait_timeout_seconds = wait_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.stale_after_seconds = stale_after_seconds

    @staticmethod
    def validate_key(key: str) -> None:
        if not _KEY_PATTERN.fullmatch(key):
            raise unprocessable(
                "invalid_idempotency_key",
                "Idempotency-Key 必须是 1–128 位字母、数字或 . _ : -",
            )

    @staticmethod
    def fingerprint(payload: Mapping[str, Any]) -> str:
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _is_stale(self, updated_at: datetime) -> bool:
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=UTC)
        return updated_at <= utcnow() - timedelta(seconds=self.stale_after_seconds)

    @staticmethod
    def _cached(record: IdempotencyRecord) -> OperationResult:
        body = record.response_body
        return OperationResult(
            status_code=record.response_status or 200,
            body=dict(body) if isinstance(body, dict) else {},
        )

    def _classify(
        self,
        session: Session,
        record: IdempotencyRecord,
        request_hash: str,
        owner_token: str,
    ) -> tuple[str, OperationResult | None]:
        if record.request_hash != request_hash:
            return "mismatch", None
        if record.status == "completed":
            return "completed", self._cached(record)
        if record.updated_at is not None and self._is_stale(record.updated_at):
            result = session.execute(
                sql_update(IdempotencyRecord)
                .where(
                    IdempotencyRecord.scope == record.scope,
                    IdempotencyRecord.idem_key == record.idem_key,
                    IdempotencyRecord.status == "processing",
                    IdempotencyRecord.owner_token == record.owner_token,
                )
                .values(
                    owner_token=owner_token,
                    request_hash=request_hash,
                    updated_at=utcnow(),
                )
                .execution_options(synchronize_session=False)
            )
            session.commit()
            if result.rowcount == 1:
                return "claimed", None
            return "in_progress", None
        return "in_progress", None

    def _claim(
        self,
        scope: str,
        key: str,
        request_hash: str,
        owner_token: str,
    ) -> tuple[str, OperationResult | None]:
        with self.sf() as session:
            session.add(
                IdempotencyRecord(
                    scope=scope,
                    idem_key=key,
                    request_hash=request_hash,
                    owner_token=owner_token,
                    status="processing",
                )
            )
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = session.scalar(
                    select(IdempotencyRecord).where(
                        IdempotencyRecord.scope == scope,
                        IdempotencyRecord.idem_key == key,
                    )
                )
                if existing is None:
                    return "retry", None
                return self._classify(session, existing, request_hash, owner_token)
            return "claimed", None

    def _poll(
        self,
        scope: str,
        key: str,
        request_hash: str,
        owner_token: str,
    ) -> tuple[str, OperationResult | None]:
        with self.sf() as session:
            existing = session.scalar(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.scope == scope,
                    IdempotencyRecord.idem_key == key,
                )
            )
            if existing is None:
                return "retry", None
            return self._classify(session, existing, request_hash, owner_token)

    def _complete(
        self,
        scope: str,
        key: str,
        owner_token: str,
        result: OperationResult,
    ) -> None:
        with self.sf() as session:
            updated = session.execute(
                sql_update(IdempotencyRecord)
                .where(
                    IdempotencyRecord.scope == scope,
                    IdempotencyRecord.idem_key == key,
                    IdempotencyRecord.owner_token == owner_token,
                    IdempotencyRecord.status == "processing",
                )
                .values(
                    status="completed",
                    response_status=result.status_code,
                    response_body=result.body,
                    updated_at=utcnow(),
                )
                .execution_options(synchronize_session=False)
            )
            session.commit()
            if updated.rowcount != 1:
                raise conflict(
                    "idempotency_claim_lost",
                    "幂等记录已被接管，请刷新后确认操作结果",
                )

    def _abort(self, scope: str, key: str, owner_token: str) -> None:
        with self.sf() as session:
            session.execute(
                delete(IdempotencyRecord).where(
                    IdempotencyRecord.scope == scope,
                    IdempotencyRecord.idem_key == key,
                    IdempotencyRecord.owner_token == owner_token,
                    IdempotencyRecord.status == "processing",
                )
            )
            session.commit()

    async def execute(
        self,
        *,
        scope: str,
        key: str | None,
        payload: Mapping[str, Any],
        operation: Callable[[], Awaitable[OperationResult]],
    ) -> OperationResult:
        if key is None:
            return await operation()
        self.validate_key(key)
        request_hash = self.fingerprint(payload)
        owner_token = uuid.uuid4().hex
        state, cached = await asyncio.to_thread(
            self._claim,
            scope,
            key,
            request_hash,
            owner_token,
        )
        deadline = time.monotonic() + self.wait_timeout_seconds
        while state != "claimed":
            if state == "completed":
                assert cached is not None
                return cached
            if state == "mismatch":
                raise conflict(
                    "idempotency_key_reused",
                    "该 Idempotency-Key 已用于不同请求，请更换后重试",
                )
            if state == "retry":
                state, cached = await asyncio.to_thread(
                    self._claim,
                    scope,
                    key,
                    request_hash,
                    owner_token,
                )
                continue
            if time.monotonic() >= deadline:
                raise conflict(
                    "idempotency_in_progress",
                    "相同 Idempotency-Key 的请求仍在处理，请稍后重试",
                    retryable=True,
                )
            await asyncio.sleep(self.poll_interval_seconds)
            state, cached = await asyncio.to_thread(
                self._poll,
                scope,
                key,
                request_hash,
                owner_token,
            )

        try:
            result = await operation()
        except BaseException:
            await asyncio.to_thread(self._abort, scope, key, owner_token)
            raise
        await asyncio.to_thread(
            self._complete,
            scope,
            key,
            owner_token,
            result,
        )
        return result

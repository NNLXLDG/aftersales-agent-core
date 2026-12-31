from __future__ import annotations

import uuid
from pathlib import Path
from typing import BinaryIO

from sqlalchemy.orm import Session, sessionmaker

from app.application.common import add_audit
from app.application.views import evidence_view
from app.auth import Principal
from app.domain.models import Application, Evidence
from app.domain.state import is_terminal
from app.errors import conflict, not_found, unprocessable
from app.infra.evidence_store import LocalEvidenceStore
from app.schemas import EvidenceView


class EvidenceService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        store: LocalEvidenceStore,
        *,
        max_bytes: int,
        allowed_extensions: frozenset[str],
    ) -> None:
        self.sf = session_factory
        self.store = store
        self.max_bytes = max_bytes
        self.allowed_extensions = allowed_extensions

    @staticmethod
    def _safe_filename(filename: str | None) -> str:
        raw = (filename or "").replace("\\", "/").split("/")[-1].strip()
        raw = "".join(ch for ch in raw if ch >= " " and ch != "\x7f")
        return raw[:255]

    def upload(
        self,
        principal: Principal,
        application_id: str,
        *,
        filename: str | None,
        content_type: str | None,
        stream: BinaryIO,
    ) -> EvidenceView:
        safe_name = self._safe_filename(filename)
        suffix = Path(safe_name).suffix.lower().lstrip(".")
        if suffix not in self.allowed_extensions:
            allowed = ", ".join(sorted(self.allowed_extensions))
            raise unprocessable(
                "invalid_evidence_type",
                f"视频凭证仅支持这些扩展名：{allowed}",
                allowed_extensions=sorted(self.allowed_extensions),
            )

        evidence_id = f"ev_{uuid.uuid4().hex[:16]}"
        storage_key = f"{principal.user_id}/{application_id}/{evidence_id}.{suffix}"

        with self.sf() as session:
            application = session.get(Application, application_id)
            if application is None or application.user_id != principal.user_id:
                raise not_found("申请不存在")
            if is_terminal(application.status):
                raise conflict(
                    "invalid_state",
                    "申请已结束，不能再上传凭证",
                    current_revision=application.current_revision,
                    current_status=application.status,
                )

            try:
                stream.seek(0)
                size, sha256 = self.store.save(storage_key, stream, self.max_bytes)
                evidence = Evidence(
                    evidence_id=evidence_id,
                    user_id=principal.user_id,
                    application_id=application_id,
                    kind="fault_video",
                    filename=safe_name,
                    content_type=content_type,
                    size=size,
                    sha256=sha256,
                    storage_key=storage_key,
                    status="uploaded",
                )
                session.add(evidence)
                add_audit(
                    session,
                    application_id=application_id,
                    actor_id=principal.user_id,
                    actor_role=principal.role,
                    action="evidence.uploaded",
                    revision=application.current_revision,
                    detail={
                        "evidence_id": evidence_id,
                        "kind": "fault_video",
                        "size": size,
                        "filename": safe_name,
                    },
                )
                session.commit()
            except Exception:
                session.rollback()
                self.store.delete(storage_key)
                raise
            session.expire_all()
            current = session.get(Evidence, evidence_id)
            if current is None:
                raise not_found("凭证不存在")
            return evidence_view(current)

    def _owned_evidence(
        self,
        session: Session,
        principal: Principal,
        evidence_id: str,
    ) -> Evidence:
        evidence = session.get(Evidence, evidence_id)
        if evidence is None:
            raise not_found("凭证不存在")
        if not principal.is_reviewer and evidence.user_id != principal.user_id:
            raise not_found("凭证不存在")
        return evidence

    def get(self, principal: Principal, evidence_id: str) -> EvidenceView:
        with self.sf() as session:
            return evidence_view(self._owned_evidence(session, principal, evidence_id))

    def download(self, principal: Principal, evidence_id: str) -> tuple[Path, EvidenceView]:
        with self.sf() as session:
            evidence = self._owned_evidence(session, principal, evidence_id)
            path = self.store.path_for(evidence.storage_key)
            if not path.is_file():
                raise not_found("凭证文件不存在")
            return path, evidence_view(evidence)

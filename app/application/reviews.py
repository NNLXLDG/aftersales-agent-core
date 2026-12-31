from __future__ import annotations

from sqlalchemy import select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.application.common import add_audit, new_id
from app.application.views import application_view, latest_revision, ticket_view
from app.auth import Principal
from app.domain.models import Application, Ticket, utcnow
from app.domain.skills import SkillRegistry
from app.domain.state import APPROVED, PENDING_REVIEW, REJECTED
from app.errors import conflict, forbidden, not_found, stale_revision
from app.schemas import ApplicationView, ReviewRequest, ReviewResult, TicketView


class ReviewService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        skills: SkillRegistry,
    ) -> None:
        self.sf = session_factory
        self.skills = skills

    @staticmethod
    def _require_reviewer(principal: Principal) -> None:
        if not principal.is_reviewer:
            raise forbidden("该接口只对客服审核角色开放")

    def queue(self, principal: Principal) -> list[ApplicationView]:
        self._require_reviewer(principal)
        with self.sf() as session:
            applications = session.scalars(
                select(Application)
                .where(Application.status == PENDING_REVIEW)
                .order_by(Application.updated_at.asc(), Application.id.asc())
            ).all()
            return [
                application_view(session, application, self.skills) for application in applications
            ]

    def review(
        self,
        principal: Principal,
        application_id: str,
        request: ReviewRequest,
    ) -> ReviewResult:
        self._require_reviewer(principal)
        with self.sf() as session:
            application = session.get(Application, application_id)
            if application is None:
                raise not_found("申请不存在")
            if (
                application.status != PENDING_REVIEW
                or application.current_revision != request.revision
                or application.confirmed_revision != request.revision
            ):
                raise stale_revision(
                    application.current_revision,
                    application.status,
                )

            revision = latest_revision(session, application)
            if request.decision == "approve" and revision.draft is None:
                raise conflict(
                    "invalid_state",
                    "当前版本没有可审核的草稿",
                    current_revision=application.current_revision,
                    current_status=application.status,
                )

            new_status = APPROVED if request.decision == "approve" else REJECTED
            result = session.execute(
                sql_update(Application)
                .where(
                    Application.id == application.id,
                    Application.status == PENDING_REVIEW,
                    Application.current_revision == request.revision,
                    Application.confirmed_revision == request.revision,
                )
                .values(
                    status=new_status,
                    reviewed_revision=request.revision,
                    updated_at=utcnow(),
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                session.rollback()
                latest = session.get(Application, application.id)
                if latest is None:
                    raise not_found("申请不存在")
                raise stale_revision(latest.current_revision, latest.status)

            ticket_id: str | None = None
            if request.decision == "approve":
                ticket_id = new_id("tk")
                snapshot = {
                    "application_id": application.id,
                    "revision": request.revision,
                    "order_id": application.order_id,
                    "active_skill": application.active_skill,
                    "fields": dict(revision.fields or {}),
                    "draft": revision.draft,
                    "policy_sources": list(revision.policy_snapshot or []),
                    "risk_flags": list(revision.risk_flags or []),
                }
                session.add(
                    Ticket(
                        id=ticket_id,
                        application_id=application.id,
                        user_id=application.user_id,
                        order_id=application.order_id,
                        status="created",
                        snapshot=snapshot,
                    )
                )
                add_audit(
                    session,
                    application_id=application.id,
                    actor_id=principal.user_id,
                    actor_role=principal.role,
                    action="ticket.created",
                    revision=request.revision,
                    detail={"ticket_id": ticket_id},
                )

            add_audit(
                session,
                application_id=application.id,
                actor_id=principal.user_id,
                actor_role=principal.role,
                action=(
                    "application.approved"
                    if request.decision == "approve"
                    else "application.rejected"
                ),
                revision=request.revision,
                detail={"note": request.note},
            )
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                latest = session.get(Application, application.id)
                raise conflict(
                    "already_processed",
                    "该申请已处理，请刷新",
                    current_revision=latest.current_revision if latest else None,
                    current_status=latest.status if latest else None,
                ) from exc

            session.expire_all()
            current = session.get(Application, application.id)
            if current is None:
                raise not_found("申请不存在")

            ticket_row = session.scalar(
                select(Ticket).where(Ticket.application_id == application.id)
            )
            ticket: TicketView | None = ticket_view(ticket_row) if ticket_row else None
            return ReviewResult(
                application=application_view(session, current, self.skills),
                ticket=ticket,
            )

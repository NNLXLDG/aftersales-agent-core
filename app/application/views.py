from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.models import Application, ApplicationRevision, Evidence, Order, Ticket
from app.domain.skills import SkillRegistry
from app.domain.state import OPEN_STATUSES, is_open
from app.schemas import (
    ApplicationView,
    EvidenceView,
    OpenApplicationRef,
    OrderSnapshot,
    OrderView,
    TicketView,
)


def latest_revision(session: Session, application: Application) -> ApplicationRevision:
    revision = session.scalar(
        select(ApplicationRevision).where(
            ApplicationRevision.application_id == application.id,
            ApplicationRevision.revision == application.current_revision,
        )
    )
    if revision is None:
        raise RuntimeError(f"申请 {application.id} 缺少当前修订快照")
    return revision


def evidence_view(row: Evidence) -> EvidenceView:
    return EvidenceView(
        evidence_id=row.evidence_id,
        user_id=row.user_id,
        application_id=row.application_id,
        kind=row.kind,
        filename=row.filename,
        content_type=row.content_type,
        size=row.size,
        sha256=row.sha256,
        status=row.status,
        created_at=row.created_at,
    )


def ticket_view(row: Ticket) -> TicketView:
    return TicketView(
        id=row.id,
        application_id=row.application_id,
        status=row.status,
        snapshot=dict(row.snapshot or {}),
        created_at=row.created_at,
    )


def order_snapshot(order: Order) -> OrderSnapshot:
    return OrderSnapshot(
        order_id=order.order_id,
        item_name=order.item_name,
        category=order.category,
        ordered_at=order.ordered_at,
        delivered_at=order.delivered_at,
    )


def order_view(session: Session, order: Order) -> OrderView:
    open_application = session.scalar(
        select(Application)
        .where(
            Application.user_id == order.user_id,
            Application.order_id == order.order_id,
            Application.status.in_(sorted(OPEN_STATUSES)),
        )
        .order_by(Application.created_at.desc())
        .limit(1)
    )
    return OrderView(
        **order_snapshot(order).model_dump(),
        open_application=(
            OpenApplicationRef(
                id=open_application.id,
                status=open_application.status,
                active_skill=open_application.active_skill,
            )
            if open_application is not None
            else None
        ),
    )


def application_view(
    session: Session,
    application: Application,
    skills: SkillRegistry,
) -> ApplicationView:
    order = session.get(Order, application.order_id)
    if order is None:
        raise RuntimeError(f"申请 {application.id} 关联的订单不存在")
    revision = latest_revision(session, application)
    fields = dict(revision.fields or {})
    evidence_rows = session.scalars(
        select(Evidence)
        .where(Evidence.application_id == application.id)
        .order_by(Evidence.created_at, Evidence.evidence_id)
    ).all()
    ticket = session.scalar(select(Ticket).where(Ticket.application_id == application.id))
    return ApplicationView(
        id=application.id,
        user_id=application.user_id,
        order=order_snapshot(order),
        status=application.status,
        active_skill=application.active_skill,
        revision=application.current_revision,
        confirmed_revision=application.confirmed_revision,
        reviewed_revision=application.reviewed_revision,
        fields=fields,
        missing_fields=skills.missing_fields(application.active_skill, fields),
        draft=revision.draft,
        policy_sources=list(revision.policy_snapshot or []),
        risk_flags=list(revision.risk_flags or []),
        evidence=[evidence_view(row) for row in evidence_rows],
        ticket_id=ticket.id if ticket is not None else None,
        in_progress=is_open(application.status),
        created_at=application.created_at,
        updated_at=application.updated_at,
    )

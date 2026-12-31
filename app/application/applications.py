from __future__ import annotations

from sqlalchemy import select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.application.clock import BusinessClock
from app.application.common import add_audit, new_id
from app.application.drafts import build_draft
from app.application.views import application_view, latest_revision
from app.auth import Principal
from app.domain.models import (
    Application,
    ApplicationRevision,
    AuditLog,
    Evidence,
    Order,
    utcnow,
)
from app.domain.policy import PolicyLibrary
from app.domain.risk import (
    HIGH_RISK_KEYWORD,
    NO_POLICY,
    find_high_risk_keywords,
    soft_risk_flags,
)
from app.domain.skills import SkillRegistry
from app.domain.state import (
    AWAITING_CONFIRMATION,
    COLLECTING,
    OPEN_STATUSES,
    PENDING_REVIEW,
    assert_proposal_transition,
    derive_status,
    is_terminal,
)
from app.errors import AppError, conflict, not_found, stale_revision, unprocessable
from app.schemas import (
    ApplicationView,
    AuditView,
    ConfirmRequest,
    ProposalRequest,
)


class ApplicationService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        skills: SkillRegistry,
        policies: PolicyLibrary,
        clock: BusinessClock,
        risk_keywords: tuple[str, ...],
    ) -> None:
        self.sf = session_factory
        self.skills = skills
        self.policies = policies
        self.clock = clock
        self.risk_keywords = risk_keywords

    @staticmethod
    def _open_for_order(session: Session, user_id: str, order_id: str) -> Application | None:
        return session.scalar(
            select(Application)
            .where(
                Application.user_id == user_id,
                Application.order_id == order_id,
                Application.status.in_(sorted(OPEN_STATUSES)),
            )
            .order_by(Application.created_at.desc())
            .limit(1)
        )

    @staticmethod
    def _require_evidence(
        session: Session,
        application_id: str,
        user_id: str,
        evidence_id: str,
    ) -> None:
        evidence = session.get(Evidence, evidence_id)
        if (
            evidence is None
            or evidence.user_id != user_id
            or evidence.application_id != application_id
            or evidence.status != "uploaded"
        ):
            raise unprocessable(
                "invalid_evidence",
                "凭证不存在或不属于当前申请",
                evidence_id=evidence_id,
            )

    @staticmethod
    def _check_owned_application(
        session: Session,
        principal: Principal,
        application_id: str,
    ) -> Application:
        application = session.get(Application, application_id)
        if application is None:
            raise not_found("申请不存在")
        if not principal.is_reviewer and application.user_id != principal.user_id:
            raise not_found("申请不存在")
        return application

    def create(self, principal: Principal, order_id: str) -> tuple[ApplicationView, bool]:
        application_id = new_id("app")
        with self.sf() as session:
            order = session.scalar(
                select(Order).where(
                    Order.order_id == order_id,
                    Order.user_id == principal.user_id,
                )
            )
            if order is None:
                raise not_found("订单不存在")
            existing = self._open_for_order(session, principal.user_id, order_id)
            if existing is not None:
                return application_view(session, existing, self.skills), False

            application = Application(
                id=application_id,
                user_id=principal.user_id,
                order_id=order_id,
                status=COLLECTING,
                active_skill=None,
                current_revision=0,
            )
            session.add(application)
            session.add(
                ApplicationRevision(
                    application_id=application_id,
                    revision=0,
                    active_skill=None,
                    fields={},
                    draft=None,
                    policy_snapshot=[],
                    risk_flags=[],
                    status=COLLECTING,
                )
            )
            add_audit(
                session,
                application_id=application_id,
                actor_id=principal.user_id,
                actor_role=principal.role,
                action="application.created",
                revision=0,
                detail={"order_id": order_id},
            )
            try:
                session.commit()
            except IntegrityError:
                # Another request opened an application for this order first.
                session.rollback()
                existing = self._open_for_order(session, principal.user_id, order_id)
                if existing is not None:
                    return application_view(session, existing, self.skills), False
                raise
            session.expire_all()
            created = session.get(Application, application_id)
            if created is None:
                raise AppError(500, "internal_error", "申请创建失败")
            return application_view(session, created, self.skills), True

    def list_applications(
        self,
        user_id: str,
        *,
        open_only: bool = False,
    ) -> list[ApplicationView]:
        with self.sf() as session:
            statement = select(Application).where(Application.user_id == user_id)
            if open_only:
                statement = statement.where(Application.status.in_(sorted(OPEN_STATUSES)))
            applications = session.scalars(
                statement.order_by(Application.updated_at.desc(), Application.id.desc())
            ).all()
            return [
                application_view(session, application, self.skills) for application in applications
            ]

    def get_application(self, principal: Principal, application_id: str) -> ApplicationView:
        with self.sf() as session:
            application = self._check_owned_application(
                session,
                principal,
                application_id,
            )
            return application_view(session, application, self.skills)

    def audit_trail(self, principal: Principal, application_id: str) -> list[AuditView]:
        with self.sf() as session:
            self._check_owned_application(
                session,
                principal,
                application_id,
            )
            rows = session.scalars(
                select(AuditLog)
                .where(AuditLog.application_id == application_id)
                .order_by(AuditLog.id)
            ).all()
            return [
                AuditView(
                    id=row.id,
                    action=row.action,
                    actor_id=row.actor_id,
                    actor_role=row.actor_role,
                    revision=row.revision,
                    detail=dict(row.detail or {}),
                    created_at=row.created_at,
                )
                for row in rows
            ]

    def apply_proposal(
        self,
        principal: Principal,
        application_id: str,
        request: ProposalRequest,
    ) -> ApplicationView:
        with self.sf() as session:
            application = session.get(Application, application_id)
            if application is None or application.user_id != principal.user_id:
                raise not_found("申请不存在")
            if is_terminal(application.status):
                raise conflict(
                    "invalid_state",
                    "申请已结束，不能继续修改",
                    current_revision=application.current_revision,
                    current_status=application.status,
                )
            if (
                request.base_revision != application.current_revision
                or request.base_status != application.status
            ):
                raise stale_revision(
                    application.current_revision,
                    application.status,
                )
            order = session.get(Order, application.order_id)
            if order is None:
                raise not_found("订单不存在")

            current_revision = latest_revision(session, application)
            current_fields = dict(current_revision.fields or {})
            current_skill = application.active_skill

            if request.intent is None:
                if current_skill is None:
                    raise unprocessable(
                        "intent_required",
                        "缺少售后诉求，请先选择无理由退货或质量故障换货",
                    )
                target_skill = current_skill
            elif request.intent == "unknown":
                target_skill = None
            else:
                self.skills.require(request.intent)
                target_skill = request.intent

            if target_skill is None and (request.field_updates or request.clear_fields):
                raise unprocessable(
                    "invalid_intent",
                    "诉求不明确时不能修改字段",
                )

            if target_skill is None:
                target_fields: dict[str, str] = {}
            else:
                skill = self.skills.require(target_skill)
                switching = target_skill != current_skill
                base_fields = current_fields if not switching else {}
                raw_updates = request.field_updates
                raw_clear = list(dict.fromkeys(request.clear_fields))
                if switching:
                    # A model may repeat old-Skill facts in its proposal when
                    # it changes intent. The backend clears old-Skill fields
                    # anyway; drop those leftovers rather than rejecting a
                    # semantically valid switch. Truly unknown fields still
                    # fail validation below.
                    old_fields = set(current_fields)
                    old_skill = self.skills.get(current_skill)
                    if old_skill is not None:
                        old_fields.update(old_skill.fields)
                    raw_updates = {
                        name: value
                        for name, value in raw_updates.items()
                        if name in skill.fields or name not in old_fields
                    }
                    raw_clear = [
                        name for name in raw_clear if name in skill.fields or name not in old_fields
                    ]
                normalized = self.skills.validate_updates(
                    target_skill,
                    raw_updates,
                )
                clear_names = raw_clear
                unknown_clear = [name for name in clear_names if name not in skill.fields]
                if unknown_clear:
                    raise unprocessable(
                        "unknown_field",
                        f"字段 {unknown_clear[0]} 不属于售后类型 {target_skill}",
                        field=unknown_clear[0],
                    )
                overlap = sorted(set(clear_names) & set(normalized))
                if overlap:
                    raise unprocessable(
                        "invalid_field",
                        f"字段 {overlap[0]} 不能同时更新和清空",
                        field=overlap[0],
                    )
                if "evidence_id" in normalized:
                    self._require_evidence(
                        session,
                        application.id,
                        application.user_id,
                        normalized["evidence_id"],
                    )
                target_fields = {**base_fields, **normalized}
                for name in clear_names:
                    target_fields.pop(name, None)

            matched_keywords = find_high_risk_keywords(
                [
                    request.buyer_message or "",
                    *[str(value) for value in target_fields.values()],
                ],
                self.risk_keywords,
            )
            policies = (
                self.policies.lookup(order.category, target_skill, order.ordered_at)
                if target_skill is not None
                else []
            )
            missing = (
                self.skills.missing_fields(target_skill, target_fields)
                if target_skill is not None
                else []
            )
            target_status = derive_status(
                target_skill,
                missing,
                policies,
                bool(matched_keywords),
            )
            policy_payload = (
                [section.as_dict() for section in policies] if target_skill is not None else []
            )

            risk_flags: list[str] = []
            if matched_keywords:
                risk_flags.append(HIGH_RISK_KEYWORD)
            if target_skill is not None and not policies:
                risk_flags.append(NO_POLICY)
            draft = None
            if target_status == AWAITING_CONFIRMATION:
                assert target_skill is not None
                risk_flags = soft_risk_flags(
                    target_skill,
                    target_fields,
                    policies,
                    self.clock.today(),
                    order.delivered_at,
                )
                draft = build_draft(
                    order,
                    target_skill,
                    target_fields,
                    policy_payload,
                    risk_flags,
                )

            same_content = (
                target_skill == current_skill
                and target_fields == current_fields
                and draft == current_revision.draft
                and risk_flags == list(current_revision.risk_flags or [])
                and policy_payload == list(current_revision.policy_snapshot or [])
            )
            if same_content and (
                target_status == application.status
                or (application.status == PENDING_REVIEW and target_status == AWAITING_CONFIRMATION)
            ):
                return application_view(session, application, self.skills)

            try:
                assert_proposal_transition(application.status, target_status)
            except ValueError as exc:
                raise conflict(
                    "invalid_state",
                    "当前状态不允许该修改",
                    current_revision=application.current_revision,
                    current_status=application.status,
                ) from exc

            new_revision = application.current_revision + 1
            result = session.execute(
                sql_update(Application)
                .where(
                    Application.id == application.id,
                    Application.user_id == principal.user_id,
                    Application.current_revision == request.base_revision,
                    Application.status == request.base_status,
                )
                .values(
                    status=target_status,
                    active_skill=target_skill,
                    current_revision=new_revision,
                    confirmed_revision=None,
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

            session.add(
                ApplicationRevision(
                    application_id=application.id,
                    revision=new_revision,
                    active_skill=target_skill,
                    fields=target_fields,
                    draft=draft,
                    policy_snapshot=policy_payload,
                    risk_flags=risk_flags,
                    status=target_status,
                )
            )
            add_audit(
                session,
                application_id=application.id,
                actor_id=principal.user_id,
                actor_role=principal.role,
                action="application.proposed",
                revision=new_revision,
                detail={
                    "intent": target_skill,
                    "status": target_status,
                    "risk_flags": risk_flags,
                    "matched_risk_keywords": matched_keywords,
                },
            )
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                latest = session.get(Application, application.id)
                if latest is None:
                    raise not_found("申请不存在") from exc
                raise stale_revision(latest.current_revision, latest.status) from exc

            session.expire_all()
            current = session.get(Application, application.id)
            if current is None:
                raise not_found("申请不存在")
            return application_view(session, current, self.skills)

    def confirm(
        self,
        principal: Principal,
        application_id: str,
        request: ConfirmRequest,
    ) -> ApplicationView:
        with self.sf() as session:
            application = session.get(Application, application_id)
            if application is None or application.user_id != principal.user_id:
                raise not_found("申请不存在")
            if is_terminal(application.status):
                raise conflict(
                    "invalid_state",
                    "申请已结束，不能确认",
                    current_revision=application.current_revision,
                    current_status=application.status,
                )
            if application.current_revision != request.revision:
                raise stale_revision(
                    application.current_revision,
                    application.status,
                )
            if application.status != AWAITING_CONFIRMATION:
                raise conflict(
                    "invalid_state",
                    "当前材料尚未齐全或已提交审核，不能确认",
                    current_revision=application.current_revision,
                    current_status=application.status,
                )
            revision = latest_revision(session, application)
            if revision.draft is None:
                raise conflict(
                    "invalid_state",
                    "当前没有可确认的草稿",
                    current_revision=application.current_revision,
                    current_status=application.status,
                )
            result = session.execute(
                sql_update(Application)
                .where(
                    Application.id == application.id,
                    Application.user_id == principal.user_id,
                    Application.status == AWAITING_CONFIRMATION,
                    Application.current_revision == request.revision,
                    Application.confirmed_revision.is_(None),
                )
                .values(
                    status=PENDING_REVIEW,
                    confirmed_revision=request.revision,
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
            add_audit(
                session,
                application_id=application.id,
                actor_id=principal.user_id,
                actor_role=principal.role,
                action="application.confirmed",
                revision=request.revision,
                detail={"status": PENDING_REVIEW},
            )
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                latest = session.get(Application, application.id)
                if latest is None:
                    raise not_found("申请不存在") from exc
                raise stale_revision(latest.current_revision, latest.status) from exc
            session.expire_all()
            current = session.get(Application, application.id)
            if current is None:
                raise not_found("申请不存在")
            return application_view(session, current, self.skills)

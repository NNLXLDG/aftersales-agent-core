from __future__ import annotations

from app.domain.policy import PolicySection

COLLECTING = "collecting"
AWAITING_CONFIRMATION = "awaiting_confirmation"
PENDING_REVIEW = "pending_review"
APPROVED = "approved"
REJECTED = "rejected"
ESCALATED = "escalated"

OPEN_STATUSES = frozenset({COLLECTING, AWAITING_CONFIRMATION, PENDING_REVIEW})
TERMINAL_STATUSES = frozenset({APPROVED, REJECTED, ESCALATED})

ALLOWED_PROPOSAL_TRANSITIONS: dict[str, frozenset[str]] = {
    COLLECTING: frozenset({COLLECTING, AWAITING_CONFIRMATION, ESCALATED}),
    AWAITING_CONFIRMATION: frozenset({COLLECTING, AWAITING_CONFIRMATION, ESCALATED}),
    PENDING_REVIEW: frozenset({COLLECTING, AWAITING_CONFIRMATION, ESCALATED}),
    APPROVED: frozenset(),
    REJECTED: frozenset(),
    ESCALATED: frozenset(),
}


def is_open(status: str) -> bool:
    return status in OPEN_STATUSES


def is_terminal(status: str) -> bool:
    return status in TERMINAL_STATUSES


def derive_status(
    skill_name: str | None,
    missing_fields: list[str],
    policies: list[PolicySection],
    high_risk: bool,
) -> str:
    if skill_name is None:
        return ESCALATED if high_risk else COLLECTING
    if high_risk or not policies:
        return ESCALATED
    if missing_fields:
        return COLLECTING
    return AWAITING_CONFIRMATION


def assert_proposal_transition(current: str, target: str) -> None:
    allowed = ALLOWED_PROPOSAL_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise ValueError(f"非法状态迁移: {current} -> {target}")

from __future__ import annotations

from dataclasses import dataclass

from app.application.applications import ApplicationService
from app.application.conversations import ConversationService
from app.application.evidence import EvidenceService
from app.application.idempotency import IdempotencyService
from app.application.model_gate import ModelConcurrencyGate
from app.application.orchestrator import AgentTurnOrchestrator
from app.application.orders import OrderReadService
from app.application.rate_limit import UserRateLimiter
from app.application.reviews import ReviewService
from app.application.turn_lock import ApplicationLockManager


@dataclass(frozen=True, slots=True)
class Services:
    orders: OrderReadService
    applications: ApplicationService
    evidence: EvidenceService
    review: ReviewService
    conversations: ConversationService
    agent: AgentTurnOrchestrator
    locks: ApplicationLockManager
    idempotency: IdempotencyService
    rate_limiter: UserRateLimiter
    model_gate: ModelConcurrencyGate

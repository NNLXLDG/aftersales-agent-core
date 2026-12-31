from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.application.common import new_id
from app.domain.models import (
    AgentThread,
    Conversation,
    Message,
    ModelRun,
    utcnow,
)
from app.schemas import MessageView


@dataclass(frozen=True, slots=True)
class ConversationThread:
    conversation_id: str
    codex_thread_id: str | None
    workspace: str | None


class ConversationService:
    """Business conversation, Codex thread mapping, messages and model runs."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.sf = session_factory

    def get_or_create(self, user_id: str, application_id: str) -> ConversationThread:
        with self.sf() as session:
            conversation = session.scalar(
                select(Conversation).where(Conversation.application_id == application_id)
            )
            if conversation is None:
                conversation = Conversation(
                    id=new_id("conv"),
                    application_id=application_id,
                    user_id=user_id,
                )
                session.add(conversation)
                try:
                    # Insert the parent conversation before the thread row;
                    # SQLite enforces the foreign key immediately.
                    session.flush()
                    session.add(AgentThread(conversation_id=conversation.id))
                    session.commit()
                except IntegrityError:
                    session.rollback()
                    conversation = session.scalar(
                        select(Conversation).where(Conversation.application_id == application_id)
                    )
                    if conversation is None:
                        raise
            thread = session.get(AgentThread, conversation.id)
            if thread is None:
                thread = AgentThread(conversation_id=conversation.id)
                session.add(thread)
                session.commit()
            return ConversationThread(
                conversation_id=conversation.id,
                codex_thread_id=thread.codex_thread_id,
                workspace=thread.workspace,
            )

    def remember_thread(
        self,
        conversation_id: str,
        codex_thread_id: str,
        workspace: str | None,
    ) -> None:
        with self.sf() as session:
            conversation = session.get(Conversation, conversation_id)
            thread = session.get(AgentThread, conversation_id)
            if thread is None:
                thread = AgentThread(conversation_id=conversation_id)
                session.add(thread)
            thread.codex_thread_id = codex_thread_id
            thread.workspace = workspace
            thread.last_used_at = utcnow()
            if conversation is not None:
                conversation.updated_at = utcnow()
            session.commit()

    def add_message(
        self,
        conversation_id: str,
        turn_id: str,
        role: str,
        content: str,
    ) -> MessageView:
        with self.sf() as session:
            message = Message(
                conversation_id=conversation_id,
                turn_id=turn_id,
                role=role,
                content=content,
            )
            session.add(message)
            conversation = session.get(Conversation, conversation_id)
            if conversation is not None:
                conversation.updated_at = utcnow()
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = session.scalar(
                    select(Message).where(
                        Message.turn_id == turn_id,
                        Message.role == role,
                    )
                )
                if existing is None:
                    raise
                return self._message_view(existing)
            session.refresh(message)
            return self._message_view(message)

    def list_messages(
        self,
        application_id: str,
        *,
        limit: int = 200,
    ) -> list[MessageView]:
        with self.sf() as session:
            conversation = session.scalar(
                select(Conversation).where(Conversation.application_id == application_id)
            )
            if conversation is None:
                return []
            rows = session.scalars(
                select(Message)
                .where(Message.conversation_id == conversation.id)
                .order_by(Message.id.desc())
                .limit(limit)
            ).all()
            return [self._message_view(row) for row in reversed(rows)]

    def start_model_run(
        self,
        *,
        turn_id: str,
        conversation_id: str,
        runtime: str,
        model: str | None,
    ) -> None:
        with self.sf() as session:
            session.add(
                ModelRun(
                    turn_id=turn_id,
                    conversation_id=conversation_id,
                    runtime=runtime,
                    model=model,
                    status="running",
                )
            )
            session.commit()

    def mark_attempt(
        self,
        turn_id: str,
        *,
        attempts: int,
        retries: int,
        codex_thread_id: str | None = None,
    ) -> None:
        with self.sf() as session:
            run = session.get(ModelRun, turn_id)
            if run is None:
                return
            run.attempts = attempts
            run.retries = retries
            if codex_thread_id is not None:
                run.codex_thread_id = codex_thread_id
            run.status = "running"
            session.commit()

    def finish_model_run(
        self,
        turn_id: str,
        *,
        status: str,
        error_code: str | None = None,
        elapsed_ms: int | None = None,
        codex_thread_id: str | None = None,
    ) -> None:
        with self.sf() as session:
            run = session.get(ModelRun, turn_id)
            if run is None:
                return
            run.status = status
            run.error_code = error_code
            run.elapsed_ms = elapsed_ms
            if codex_thread_id is not None:
                run.codex_thread_id = codex_thread_id
            run.finished_at = utcnow()
            session.commit()

    @staticmethod
    def _message_view(row: Message) -> MessageView:
        return MessageView(
            id=row.id,
            conversation_id=row.conversation_id,
            turn_id=row.turn_id,
            role=row.role,
            content=row.content,
            created_at=row.created_at,
        )

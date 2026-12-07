from datetime import datetime, timedelta, timezone
import uuid

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.ai.agent_runtime import ConversationTurnResult
from app.channels.telegram import TelegramUpdate, TelegramWebhookService
from app.models.tenant import ConversationSession, Message
from app.tenancy.context import TenantContext


class Agent:
    def invoke(self, *, tenant_id, conversation, message_text):
        return ConversationTurnResult(content="ok", code="agent_response")


def make_db(monkeypatch):
    engine = create_engine("sqlite+pysqlite:///:memory:")
    ConversationSession.__table__.create(engine)
    Message.__table__.create(engine)
    tenant = TenantContext(uuid.uuid4(), "life", "tenant_life")
    monkeypatch.setattr("app.channels.telegram.TenantResolver.resolve_by_channel", lambda self, **kw: tenant)
    return engine


def update(update_id):
    return TelegramUpdate.model_validate({
        "update_id": update_id, "message": {"message_id": update_id, "chat": {"id": 9}, "text": "Hola"},
    })


def test_recent_activity_keeps_the_same_session_and_touches_it(monkeypatch):
    engine = make_db(monkeypatch)
    with Session(engine) as session:
        service = TelegramWebhookService(session, agent_invoker=Agent())
        first = service.accept(update(1), bot_identifier="bot")
        second = service.accept(update(2), bot_identifier="bot")
        conversations = session.scalars(select(ConversationSession)).all()
    assert first.conversation_id == second.conversation_id
    assert len(conversations) == 1
    assert conversations[0].last_activity_at is not None


def test_idle_session_is_closed_and_a_fresh_one_keeps_only_the_summary(monkeypatch):
    engine = make_db(monkeypatch)
    with Session(engine) as session:
        old = ConversationSession(
            channel_type="telegram", external_user_id="9",
            last_activity_at=datetime.now(timezone.utc) - timedelta(hours=30),
            state={"version": 1, "service": None, "summary": "Pidió pediatría para su hija.",
                   "patient": {"full_name": "Laura Gómez", "document_number": None, "phone": None}},
        )
        session.add(old)
        session.commit()

        turn = TelegramWebhookService(session, agent_invoker=Agent()).accept(update(3), bot_identifier="bot")
        conversations = session.scalars(select(ConversationSession).order_by(ConversationSession.created_at)).all()

    assert len(conversations) == 2
    closed, fresh = (c for c in sorted(conversations, key=lambda c: c.closed_at is None))
    assert closed.id == old.id and closed.closed_at is not None and closed.status == "closed"
    assert fresh.id == turn.conversation_id and fresh.closed_at is None
    assert fresh.state["summary"] == "Pidió pediatría para su hija."
    assert fresh.state["patient"] is None


def test_idle_timeout_is_configurable(monkeypatch):
    engine = make_db(monkeypatch)
    with Session(engine) as session:
        session.add(ConversationSession(
            channel_type="telegram", external_user_id="9",
            last_activity_at=datetime.now(timezone.utc) - timedelta(hours=2),
        ))
        session.commit()
        service = TelegramWebhookService(session, agent_invoker=Agent(), session_idle_timeout=timedelta(hours=1))
        service.accept(update(4), bot_identifier="bot")
        assert session.query(ConversationSession).filter(ConversationSession.closed_at.is_(None)).count() == 1
        assert session.query(ConversationSession).count() == 2

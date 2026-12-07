from datetime import datetime, timedelta, timezone
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.ai.agent_runtime import ConversationTurnResult
from app.api.telegram import get_telegram_service, get_turn_answerer
from app.channels.recover_pending import find_unanswered, recover_schema
from app.channels.telegram import PendingTurn, TelegramIntakeResult, TelegramUpdate, TelegramWebhookService
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.tenant import ConversationSession, Message
from app.tenancy.context import TenantContext

NOW = datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc)


class CountingAgent:
    def __init__(self):
        self.texts = []

    def invoke(self, *, tenant_id, conversation, message_text):
        self.texts.append(message_text)
        return ConversationTurnResult(content=f"eco: {message_text}", code="agent_response")


def update(update_id, text="Hola", chat_id=777):
    return TelegramUpdate.model_validate({
        "update_id": update_id,
        "message": {"message_id": update_id, "chat": {"id": chat_id}, "text": text},
    })


def make_db(monkeypatch):
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    ConversationSession.__table__.create(engine)
    Message.__table__.create(engine)
    tenant = TenantContext(uuid.uuid4(), "queue", "tenant_queue")
    monkeypatch.setattr("app.channels.telegram.TenantResolver.resolve_by_channel", lambda self, **kw: tenant)
    return engine, tenant


def test_accept_stores_message_without_invoking_the_agent(monkeypatch):
    engine, tenant = make_db(monkeypatch)
    agent = CountingAgent()
    with Session(engine) as session:
        turn = TelegramWebhookService(session, agent_invoker=agent).accept(update(1), bot_identifier="bot")
        messages = session.scalars(select(Message)).all()
    assert isinstance(turn, PendingTurn)
    assert turn.tenant_id == tenant.tenant_id and turn.chat_id == 777 and turn.text == "Hola"
    assert [m.direction for m in messages] == ["incoming"]
    assert agent.texts == []


def test_answer_is_idempotent_per_update(monkeypatch):
    engine, _ = make_db(monkeypatch)
    agent = CountingAgent()
    with Session(engine) as session:
        service = TelegramWebhookService(session, agent_invoker=agent)
        turn = service.accept(update(2), bot_identifier="bot")
        service.answer(turn)
        service.answer(turn)
        replies = session.scalars(select(Message).where(Message.direction == "outgoing")).all()
    assert agent.texts == ["Hola"]
    assert [r.external_message_id for r in replies] == ["agent:2"]


def test_webhook_acks_before_the_turn_and_answers_in_background(monkeypatch):
    engine, _ = make_db(monkeypatch)
    answered = []
    session = Session(engine)
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(
        telegram_webhook_secret="s3cret", telegram_bot_identifier="bot", telegram_bot_token=None,
    )
    app.dependency_overrides[get_telegram_service] = lambda: TelegramWebhookService(session)
    app.dependency_overrides[get_turn_answerer] = lambda: answered.append
    response = TestClient(app).post(
        "/api/webhooks/telegram/s3cret",
        json={"update_id": 3, "message": {"message_id": 3, "chat": {"id": 5}, "text": "Hola"}},
    )
    assert response.status_code == 200
    assert len(answered) == 1 and isinstance(answered[0], PendingTurn)
    assert session.scalars(select(Message.direction)).all() == ["incoming"]
    session.close()


def test_duplicate_update_is_not_queued_again(monkeypatch):
    engine, _ = make_db(monkeypatch)
    with Session(engine) as session:
        service = TelegramWebhookService(session, agent_invoker=CountingAgent())
        first = service.accept(update(4), bot_identifier="bot")
        second = service.accept(update(4), bot_identifier="bot")
    assert isinstance(first, PendingTurn)
    assert second == TelegramIntakeResult(accepted=True, duplicate=True)


def _incoming(session, conversation, update_id, minutes_ago, text="Hola"):
    session.add(Message(
        conversation_session_id=conversation.id, channel_type="telegram",
        external_message_id=str(update_id), direction="incoming", message_type="text",
        content=text, raw_payload={"update_id": update_id, "chat_id": 777},
        created_at=NOW - timedelta(minutes=minutes_ago),
    ))


def test_recovery_answers_only_unanswered_messages_in_the_window(monkeypatch):
    engine, tenant = make_db(monkeypatch)
    agent = CountingAgent()
    with Session(engine) as session:
        conversation = ConversationSession(channel_type="telegram", external_user_id="777")
        session.add(conversation)
        session.flush()
        _incoming(session, conversation, 10, minutes_ago=30, text="perdido")
        _incoming(session, conversation, 11, minutes_ago=20, text="respondido")
        session.add(Message(
            conversation_session_id=conversation.id, channel_type="telegram",
            external_message_id="agent:11", direction="outgoing", message_type="text",
            content="ok", raw_payload={"delivery_status": "sent"}, created_at=NOW - timedelta(minutes=19),
        ))
        _incoming(session, conversation, 12, minutes_ago=0, text="en curso")
        _incoming(session, conversation, 13, minutes_ago=60 * 48, text="muy viejo")
        session.commit()

        window = dict(now=NOW, max_age=timedelta(hours=24), min_age=timedelta(seconds=90))
        assert [m.content for m in find_unanswered(session, **window)] == ["perdido"]

        def factory(s):
            return TelegramWebhookService(s, agent_invoker=agent)

        assert recover_schema(session, tenant_id=tenant.tenant_id, schema_name="tenant_queue",
                              service_factory=factory, **window) == 1
        assert recover_schema(session, tenant_id=tenant.tenant_id, schema_name="tenant_queue",
                              service_factory=factory, **window) == 0
    assert agent.texts == ["perdido"]

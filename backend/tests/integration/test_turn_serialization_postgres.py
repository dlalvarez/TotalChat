"""PostgreSQL integration: one turn at a time per conversation, no lost first messages.

    TOTALCHAT_TEST_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/postgres \\
        pytest -m postgres tests/integration -v
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import threading
import time
import uuid

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.ai.agent_runtime import ConversationTurnResult
from app.channels.telegram import PendingTurn, TelegramUpdate, TelegramWebhookService
from app.models.tenant import ConversationSession, Message
from app.tenancy import schema as tenant_schema
from app.tenancy.context import TenantContext

pytestmark = pytest.mark.postgres

SCHEMA = "tenant_turns"


@pytest.fixture(scope="module")
def database_url():
    base = os.environ.get("TOTALCHAT_TEST_DATABASE_URL")
    if not base:
        pytest.skip("TOTALCHAT_TEST_DATABASE_URL is not set")
    name = f"totalchat_turns_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    yield make_url(base).set(database=name)
    with admin.connect() as connection:
        connection.execute(text(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :name"
        ), {"name": name})
        connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
    admin.dispose()


@pytest.fixture
def engine(database_url, monkeypatch):
    engine = create_engine(database_url, pool_size=10)
    with engine.begin() as connection:
        if not connection.execute(text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")).first():
            monkeypatch.setattr(tenant_schema, "apply_semantic_documents_tenant_migration", lambda c, s: None)
        connection.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE'))
        tenant_schema.create_tenant_schema(connection, SCHEMA)
        tenant_schema.apply_base_tenant_migration(connection, SCHEMA)
        tenant_schema.apply_booking_domain_tenant_migration(connection, SCHEMA)
    tenant = TenantContext(uuid.uuid4(), "turns", SCHEMA)
    monkeypatch.setattr("app.channels.telegram.TenantResolver.resolve_by_channel", lambda self, **kw: tenant)
    yield engine
    engine.dispose()


class SlowAgent:
    """Records when each turn runs and what state it saw; appends to the state."""

    def __init__(self):
        self.lock = threading.Lock()
        self.intervals = []
        self.seen = []

    def invoke(self, *, tenant_id, conversation, message_text):
        start = time.monotonic()
        seen = list((conversation.state or {}).get("turns", []))
        time.sleep(0.2)
        conversation.state = {"turns": seen + [message_text]}
        with self.lock:
            self.intervals.append((start, time.monotonic()))
            self.seen.append(seen)
        return ConversationTurnResult(content="ok", code="agent_response")


def update(update_id, chat_id, text):
    return TelegramUpdate.model_validate({
        "update_id": update_id, "message": {"message_id": update_id, "chat": {"id": chat_id}, "text": text},
    })


def test_turns_of_one_conversation_run_one_at_a_time_and_see_each_other(engine):
    agent = SlowAgent()
    with Session(engine) as session:
        service = TelegramWebhookService(session, agent_invoker=agent)
        turns = [service.accept(update(100 + i, 42, f"m{i}"), bot_identifier="bot") for i in range(4)]
    assert all(isinstance(turn, PendingTurn) for turn in turns)

    def answer(turn):
        with Session(engine) as session:
            TelegramWebhookService(session, agent_invoker=agent).answer(turn)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(answer, turns))

    intervals = sorted(agent.intervals)
    assert all(previous[1] <= current[0] for previous, current in zip(intervals, intervals[1:])), intervals
    with Session(engine) as session:
        session.execute(text(f'SET LOCAL search_path TO "{SCHEMA}", public'))
        state = session.scalars(select(ConversationSession.state)).one()
    assert sorted(state["turns"]) == ["m0", "m1", "m2", "m3"]  # no lost update


def test_turns_of_different_conversations_run_in_parallel(engine):
    agent = SlowAgent()
    with Session(engine) as session:
        service = TelegramWebhookService(session, agent_invoker=agent)
        turns = [service.accept(update(200 + i, 1000 + i, "hola"), bot_identifier="bot") for i in range(4)]

    def answer(turn):
        with Session(engine) as session:
            TelegramWebhookService(session, agent_invoker=agent).answer(turn)

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(answer, turns))
    assert time.monotonic() - started < 0.2 * 4 * 0.75


def test_concurrent_first_messages_of_a_new_user_are_all_kept(engine):
    barrier = threading.Barrier(5)

    def accept(i):
        barrier.wait()
        with Session(engine) as session:
            return TelegramWebhookService(session).accept(update(300 + i, 555, f"hola {i}"), bot_identifier="bot")

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(accept, range(5)))
    assert all(isinstance(result, PendingTurn) for result in results)
    with Session(engine) as session:
        session.execute(text(f'SET LOCAL search_path TO "{SCHEMA}", public'))
        assert session.query(ConversationSession).filter_by(external_user_id="555").count() == 1
        assert session.query(Message).filter(Message.external_message_id.like("30%")).count() == 5

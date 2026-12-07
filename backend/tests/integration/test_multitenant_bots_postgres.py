"""PostgreSQL integration: one bot per tenant, secrets do not cross tenants."""

from __future__ import annotations

import os
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.api.telegram import get_turn_answerer
from app.channels.telegram import PendingTurn
from app.channels.telegram_bots import register_bot
from app.core.config import Settings, get_settings
from app.db.session import get_db_session
from app.main import create_app
from app.models.public import Tenant, TenantChannel
from app.tenancy import schema as tenant_schema

pytestmark = pytest.mark.postgres

SECRET_A = "a" * 40
SECRET_B = "b" * 40


@pytest.fixture
def engine(monkeypatch):
    base = os.environ.get("TOTALCHAT_TEST_DATABASE_URL")
    if not base:
        pytest.skip("TOTALCHAT_TEST_DATABASE_URL is not set")
    name = f"totalchat_bots_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(make_url(base).set(database=name))
    with engine.begin() as c:
        if not c.execute(text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")).first():
            monkeypatch.setattr(tenant_schema, "apply_semantic_documents_tenant_migration", lambda conn, s: None)
        else:
            c.execute(text("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public"))
        for table in (Tenant.__table__, TenantChannel.__table__):
            table.create(c)
        for schema_name in ("tenant_norte", "tenant_sur"):
            tenant_schema.create_tenant_schema(c, schema_name)
            tenant_schema.apply_base_tenant_migration(c, schema_name)
            tenant_schema.apply_booking_domain_tenant_migration(c, schema_name)
    with Session(engine) as s:
        s.add_all([
            Tenant(name="Norte", slug="norte", schema_name="tenant_norte", status="active"),
            Tenant(name="Sur", slug="sur", schema_name="tenant_sur", status="active"),
        ])
        s.commit()
        assert register_bot(s, tenant_slug="norte", bot_identifier="norte_bot", webhook_secret=SECRET_A) == "created"
        assert register_bot(s, tenant_slug="sur", bot_identifier="sur_bot", webhook_secret=SECRET_B) == "created"
    yield engine
    engine.dispose()
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture
def client(engine):
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    queued: list[PendingTurn] = []
    app = create_app()

    def session_override():
        with factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = session_override
    app.dependency_overrides[get_settings] = lambda: Settings(telegram_bot_token=None)
    app.dependency_overrides[get_turn_answerer] = lambda: queued.append
    return TestClient(app), queued


def post(client, bot, secret, update_id, chat_id=7):
    return client.post(
        f"/api/webhooks/telegram/bots/{bot}",
        json={"update_id": update_id, "message": {"message_id": 1, "chat": {"id": chat_id}, "text": "Hola"}},
        headers={"X-Telegram-Bot-Api-Secret-Token": secret} if secret else {},
    )


def test_each_bot_lands_in_its_own_tenant_schema(engine, client):
    http, queued = client
    assert post(http, "norte_bot", SECRET_A, 1).status_code == 200
    assert post(http, "sur_bot", SECRET_B, 2).status_code == 200
    assert [(t.schema_name, t.bot_identifier) for t in queued] == [
        ("tenant_norte", "norte_bot"), ("tenant_sur", "sur_bot"),
    ]
    with engine.connect() as c:
        assert c.execute(text('SELECT count(*) FROM tenant_norte.messages')).scalar_one() == 1
        assert c.execute(text('SELECT count(*) FROM tenant_sur.messages')).scalar_one() == 1


def test_a_secret_never_authenticates_another_tenants_bot(engine, client):
    http, queued = client
    assert post(http, "sur_bot", SECRET_A, 3).status_code == 404
    assert post(http, "norte_bot", None, 4).status_code == 404
    assert post(http, "unknown_bot", SECRET_A, 5).status_code == 404
    assert post(http, "..%2Fnorte_bot", SECRET_A, 6).status_code == 404
    assert queued == []
    with engine.connect() as c:
        assert c.execute(text('SELECT count(*) FROM tenant_sur.messages')).scalar_one() == 0


def test_secrets_are_stored_hashed_and_rotation_replaces_them(engine):
    with Session(engine) as s:
        stored = s.scalar(text("SELECT webhook_secret_hash FROM public.tenant_channels WHERE external_identifier = 'norte_bot'"))
        assert stored.startswith("sha256:") and SECRET_A not in stored
        assert register_bot(s, tenant_slug="norte", bot_identifier="norte_bot", webhook_secret="c" * 40) == "rotated"
        with pytest.raises(ValueError, match="another tenant"):
            register_bot(s, tenant_slug="sur", bot_identifier="norte_bot", webhook_secret="d" * 40)
        with pytest.raises(ValueError, match="Telegram's format"):
            register_bot(s, tenant_slug="norte", bot_identifier="norte_bot", webhook_secret="short")

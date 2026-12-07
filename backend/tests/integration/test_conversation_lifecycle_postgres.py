"""PostgreSQL integration: migration 012 swaps the unique constraint for a partial index."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.tenancy import schema as tenant_schema

pytestmark = pytest.mark.postgres

SCHEMA = "tenant_lifecycle"


@pytest.fixture
def connection(monkeypatch):
    base = os.environ.get("TOTALCHAT_TEST_DATABASE_URL")
    if not base:
        pytest.skip("TOTALCHAT_TEST_DATABASE_URL is not set")
    name = f"totalchat_life_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(make_url(base).set(database=name))
    with engine.connect() as c:
        if not c.execute(text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")).first():
            monkeypatch.setattr(tenant_schema, "apply_semantic_documents_tenant_migration", lambda conn, s: None)
        # A tenant as it existed before 012: domain tables with the full unique constraint.
        monkeypatch.setattr(tenant_schema, "apply_conversation_lifecycle_tenant_migration", lambda conn, s: None)
        tenant_schema.create_tenant_schema(c, SCHEMA)
        tenant_schema.apply_base_tenant_migration(c, SCHEMA)
        tenant_schema.apply_booking_domain_tenant_migration(c, SCHEMA)
        monkeypatch.undo()
        c.commit()
        yield c
    engine.dispose()
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def insert(connection, user, closed=False):
    connection.execute(text(
        f'INSERT INTO "{SCHEMA}".conversation_sessions (id, channel_type, external_user_id, closed_at) '
        "VALUES (:id, 'telegram', :user, CASE WHEN :closed THEN now() END)"
    ), {"id": uuid.uuid4(), "user": user, "closed": closed})


def test_migration_allows_history_but_only_one_open_session(connection):
    connection.execute(text(  # pre-012 row: the columns do not exist yet
        f'INSERT INTO "{SCHEMA}".conversation_sessions (id, channel_type, external_user_id) '
        "VALUES (:id, 'telegram', 'u1')"
    ), {"id": uuid.uuid4()})
    connection.commit()
    tenant_schema.apply_conversation_lifecycle_tenant_migration(connection, SCHEMA)
    tenant_schema.apply_conversation_lifecycle_tenant_migration(connection, SCHEMA)  # idempotent
    connection.commit()

    names = set(connection.execute(text(
        "SELECT conname FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace "
        "WHERE n.nspname = :s AND c.conrelid::regclass::text LIKE '%conversation_sessions'"
    ), {"s": SCHEMA}).scalars())
    assert "uq_conversation_sessions_channel_user" not in names
    indexdef = connection.execute(text(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = :s AND indexname = 'uq_conversation_sessions_open'"
    ), {"s": SCHEMA}).scalar_one()
    assert "WHERE (closed_at IS NULL)" in indexdef

    connection.execute(text(f'UPDATE "{SCHEMA}".conversation_sessions SET closed_at = now()'))
    insert(connection, "u1")          # new open session after closing the old one
    insert(connection, "u1", closed=True)
    connection.commit()
    with pytest.raises(IntegrityError):
        insert(connection, "u1")      # a second open session is rejected
    connection.rollback()
    assert "012_conversation_lifecycle" in set(connection.execute(text(
        f'SELECT version FROM "{SCHEMA}".tenant_schema_migrations'
    )).scalars())

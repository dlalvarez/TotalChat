"""PostgreSQL integration: migration 011 and database-enforced double-booking protection.

Run with a disposable server; each run creates and drops its own database:

    TOTALCHAT_TEST_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/postgres \\
        pytest -m postgres tests/integration -v
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import os
import threading
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.tenant import (
    Booking,
    Location,
    Organization,
    Patient,
    Payer,
    PayerPlan,
    PayerType,
    Practitioner,
    PractitionerService,
    PractitionerServicePrice,
    ServiceModality,
)
from app.services.booking import BookingService
from app.services.errors import SlotNotAvailable, is_exclusion_violation
from app.tenancy import schema as tenant_schema
from app.tenancy.context import TenantContext

pytestmark = pytest.mark.postgres

SCHEMA = "tenant_integrity"
START = datetime(2026, 7, 13, 14, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def database_url():
    base = os.environ.get("TOTALCHAT_TEST_DATABASE_URL")
    if not base:
        pytest.skip("TOTALCHAT_TEST_DATABASE_URL is not set")
    name = f"totalchat_test_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(base).set(database=name)
    yield url
    with admin.connect() as connection:
        connection.execute(text(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :name"
        ), {"name": name})
        connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
    admin.dispose()


@pytest.fixture
def engine(database_url, monkeypatch):
    engine = create_engine(database_url, connect_args={"options": f"-csearch_path={SCHEMA},public"})
    with engine.begin() as connection:
        has_vector = connection.execute(text(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'vector'"
        )).first()
        if has_vector:
            # Install it in public explicitly: the migration's unqualified CREATE
            # EXTENSION would otherwise land in the first schema of search_path.
            connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public"))
        else:
            # pgvector only backs semantic_documents, which these tests do not use.
            monkeypatch.setattr(tenant_schema, "apply_semantic_documents_tenant_migration", lambda c, s: None)
        connection.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE'))
        tenant_schema.create_tenant_schema(connection, SCHEMA)
        tenant_schema.apply_base_tenant_migration(connection, SCHEMA)
        tenant_schema.apply_booking_domain_tenant_migration(connection, SCHEMA)
    yield engine
    engine.dispose()


@pytest.fixture
def catalog(engine):
    with Session(engine) as session:
        org = Organization(name="Clínica", organization_type="clinic", status="active")
        practitioner = Practitioner(full_name="Dra. Ana Ruiz", status="active")
        location = Location(organization=org, name="Sede Norte", status="active")
        service = PractitionerService(
            organization=org, practitioner=practitioner, name="Consulta pediátrica",
            duration_minutes=30, status="active",
        )
        payer_type = PayerType(code="particular", name="Particular", status="active")
        payer = Payer(payer_type=payer_type, name="Particular", status="active")
        plan = PayerPlan(payer=payer, name="Tarifa particular", status="active")
        session.add_all([org, practitioner, location, service, payer_type, payer, plan])
        session.flush()
        session.add_all([
            ServiceModality(practitioner_service_id=service.id, modality="in_person",
                            location_id=location.id, status="active"),
            PractitionerServicePrice(practitioner_service=service, payer_plan=plan,
                                     price=Decimal("80000"), currency="COP",
                                     valid_from=date(2026, 1, 1), status="active"),
        ])
        session.commit()
        return {"service": service.id, "plan": plan.id, "location": location.id,
                "practitioner": practitioner.id, "org": org.id}


def migrate(engine):
    with engine.begin() as connection:
        tenant_schema.apply_booking_integrity_tenant_migration(connection, SCHEMA)


def book(engine, catalog, starts_at, name="Paciente Prueba"):
    tenant = TenantContext(tenant_id=uuid.uuid4(), slug="integrity", schema_name=SCHEMA)
    with Session(engine) as session:
        booking = BookingService(session, tenant).create_tentative_booking(
            practitioner_service_id=catalog["service"], payer_plan_id=catalog["plan"],
            starts_at=starts_at, modality="in_person", location_id=catalog["location"],
            patient_data={"full_name": name},
        )
        session.commit()
        return booking.id


def test_migration_creates_constraint_indexes_and_version_idempotently(engine, catalog):
    migrate(engine)
    migrate(engine)
    with engine.connect() as connection:
        constraint = connection.execute(text(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "JOIN pg_namespace n ON n.oid = c.connamespace "
            "WHERE n.nspname = :s AND c.conname = 'ex_bookings_practitioner_no_overlap'"
        ), {"s": SCHEMA}).scalar_one()
        indexes = set(connection.execute(text(
            "SELECT indexname FROM pg_indexes WHERE schemaname = :s"
        ), {"s": SCHEMA}).scalars())
        versions = set(connection.execute(text(
            f'SELECT version FROM "{SCHEMA}".tenant_schema_migrations'
        )).scalars())
    assert constraint.startswith("EXCLUDE USING gist (practitioner_id WITH =, tstzrange(starts_at, ends_at, '[)'::text) WITH &&)")
    assert "'confirmed'" in constraint and "'cancelled'" not in constraint
    assert {"ix_messages_conversation_created", "ix_bookings_practitioner_starts"} <= indexes
    assert "011_booking_integrity" in versions


def test_database_rejects_overlap_even_when_code_checks_are_bypassed(engine, catalog):
    migrate(engine)
    book(engine, catalog, START)
    with Session(engine) as session:
        first = session.query(Booking).one()
        clone = Booking(**{
            column.name: getattr(first, column.name)
            for column in Booking.__table__.columns if column.name not in {"id", "created_at", "updated_at"}
        })
        clone.starts_at = START + timedelta(minutes=15)
        clone.ends_at = START + timedelta(minutes=45)
        session.add(clone)
        with pytest.raises(IntegrityError) as raised:
            session.flush()
    assert is_exclusion_violation(raised.value)


def test_adjacent_and_cancelled_bookings_do_not_conflict(engine, catalog):
    migrate(engine)
    first = book(engine, catalog, START)
    book(engine, catalog, START + timedelta(minutes=30))  # back-to-back: '[)' ranges
    with Session(engine) as session:
        session.get(Booking, first).status = "cancelled"
        session.commit()
    book(engine, catalog, START)  # the cancelled slot is free again


def test_concurrent_bookings_for_the_same_slot_yield_exactly_one(engine, catalog):
    """B1: without the constraint, both check-then-insert transactions could succeed."""

    migrate(engine)
    barrier = threading.Barrier(8)

    def attempt(n):
        barrier.wait()
        try:
            book(engine, catalog, START, name=f"Paciente {n}")
            return "ok"
        except SlotNotAvailable:
            return "taken"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(attempt, range(8)))
    assert outcomes.count("ok") == 1
    assert outcomes.count("taken") == 7
    with Session(engine) as session:
        assert session.query(Booking).count() == 1
        assert session.query(Patient).count() == 1  # losers' patients rolled back with the savepoint


def test_migration_refuses_to_run_over_existing_overlaps(engine, catalog):
    book(engine, catalog, START)
    with Session(engine) as session:
        first = session.query(Booking).one()
        session.add(Booking(**{
            column.name: getattr(first, column.name)
            for column in Booking.__table__.columns if column.name not in {"id", "created_at", "updated_at"}
        }))
        session.commit()
    with pytest.raises(tenant_schema.BookingOverlapError, match="1 overlapping"):
        migrate(engine)
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT count(*) FROM pg_constraint WHERE conname = 'ex_bookings_practitioner_no_overlap'"
        )).scalar_one() == 0

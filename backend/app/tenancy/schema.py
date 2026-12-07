import re
import unicodedata

from sqlalchemy import Connection, MetaData, text
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db.base import Base
import app.models.tenant  # noqa: F401 - register tenant models
import app.ai.semantic_documents  # noqa: F401 - register tenant AI models

MAX_PG_IDENTIFIER_LENGTH = 63
PAYMENT_TENANT_TABLES = {"payment_settings", "payment_attempts", "payment_evidence", "payment_reviews"}
AI_TENANT_TABLES = {"semantic_documents"}
CONVERSATION_TENANT_TABLES = {"conversation_sessions", "messages"}
_SCHEMA_RE = re.compile(r"^tenant_[a-z][a-z0-9_]{0,55}$")


def generate_tenant_schema_name(slug: str) -> str:
    normalized = unicodedata.normalize("NFKD", slug).encode("ascii", "ignore").decode("ascii")
    sanitized = re.sub(r"[^a-zA-Z0-9]+", "_", normalized).strip("_").lower()
    sanitized = re.sub(r"_+", "_", sanitized)
    if not sanitized or not sanitized[0].isalpha():
        sanitized = f"t_{sanitized}" if sanitized else "tenant"
    schema_name = f"tenant_{sanitized}"[:MAX_PG_IDENTIFIER_LENGTH].rstrip("_")
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Generated tenant schema name is invalid")
    return schema_name


def is_valid_tenant_schema_name(schema_name: str) -> bool:
    return bool(_SCHEMA_RE.fullmatch(schema_name)) and len(schema_name) <= MAX_PG_IDENTIFIER_LENGTH


def create_tenant_schema(connection: Connection, schema_name: str) -> None:
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")
    connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema_name}"'))


def apply_base_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Prepare tenant schema migration tracking without booking-domain tables."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")
    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".tenant_schema_migrations (
                version VARCHAR(64) PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            '''
        )
    )
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('002_base')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


def apply_booking_domain_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Create booking-domain tables inside one validated tenant schema only."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")

    tenant_metadata = MetaData(schema=schema_name)
    tenant_tables = [
        table
        for table in Base.metadata.sorted_tables
        if table.schema is None
        and table.name not in PAYMENT_TENANT_TABLES | AI_TENANT_TABLES | CONVERSATION_TENANT_TABLES
    ]
    copied_tables = [table.to_metadata(tenant_metadata, schema=schema_name) for table in tenant_tables]

    for table in copied_tables:
        connection.execute(CreateTable(table, if_not_exists=True))
    for table in copied_tables:
        for index in table.indexes:
            connection.execute(CreateIndex(index, if_not_exists=True))

    connection.execute(
        text(
            f"""
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('003_booking_domain')
            ON CONFLICT (version) DO NOTHING
            """
        )
    )
    apply_admin_cancellation_reason_tenant_migration(connection, schema_name)
    apply_admin_reschedule_reason_tenant_migration(connection, schema_name)
    apply_patient_payer_profiles_tenant_migration(connection, schema_name)
    apply_manual_payments_tenant_migration(connection, schema_name)
    apply_organization_practitioners_tenant_migration(connection, schema_name)
    apply_booking_notes_tenant_migration(connection, schema_name)
    apply_virtual_link_columns_tenant_migration(connection, schema_name)
    apply_semantic_documents_tenant_migration(connection, schema_name)
    apply_conversation_messages_tenant_migration(connection, schema_name)
    apply_conversation_lifecycle_tenant_migration(connection, schema_name)


def apply_admin_cancellation_reason_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Add nullable admin cancellation reason to existing tenant booking tables."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")

    connection.execute(
        text(
            f'''
            ALTER TABLE "{schema_name}".bookings
            ADD COLUMN IF NOT EXISTS admin_cancellation_reason TEXT
            '''
        )
    )
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('003_admin_cancellation_reason')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


def apply_admin_reschedule_reason_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Add nullable admin reschedule reason to existing tenant booking tables."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")

    connection.execute(
        text(
            f'''
            ALTER TABLE "{schema_name}".bookings
            ADD COLUMN IF NOT EXISTS admin_reschedule_reason TEXT
            '''
        )
    )
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('004_admin_reschedule_reason')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


def apply_patient_payer_profiles_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Add patient payer profiles to existing tenant booking-domain schemas."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")

    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".patient_payer_profiles (
                id UUID NOT NULL,
                patient_id UUID NOT NULL,
                payer_plan_id UUID NOT NULL,
                member_id VARCHAR(120),
                authorization_required BOOLEAN DEFAULT false NOT NULL,
                notes TEXT,
                status VARCHAR(32) DEFAULT 'active' NOT NULL,
                PRIMARY KEY (id),
                FOREIGN KEY(patient_id) REFERENCES "{schema_name}".patients (id),
                FOREIGN KEY(payer_plan_id) REFERENCES "{schema_name}".payer_plans (id)
            )
            '''
        )
    )
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('005_patient_payer_profiles')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


def apply_manual_payments_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Add manual and simulated payment persistence tables to tenant schemas."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")

    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".payment_settings (
                id UUID NOT NULL,
                organization_id UUID NOT NULL,
                allow_transfer BOOLEAN DEFAULT true NOT NULL,
                allow_simulated_payment BOOLEAN DEFAULT true NOT NULL,
                allow_pay_on_site BOOLEAN DEFAULT false NOT NULL,
                evidence_deadline_minutes INTEGER DEFAULT 60 NOT NULL,
                manual_review_deadline_minutes INTEGER DEFAULT 1440 NOT NULL,
                release_slot_on_missing_evidence BOOLEAN DEFAULT true NOT NULL,
                release_slot_on_review_overdue BOOLEAN DEFAULT false NOT NULL,
                status VARCHAR(32) DEFAULT 'active' NOT NULL,
                created_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                PRIMARY KEY (id),
                FOREIGN KEY(organization_id) REFERENCES "{schema_name}".organizations (id)
            )
            '''
        )
    )
    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".payment_attempts (
                id UUID NOT NULL,
                booking_id UUID NOT NULL,
                method VARCHAR(32) NOT NULL,
                amount NUMERIC(12, 2) NOT NULL,
                currency VARCHAR(3) NOT NULL,
                status VARCHAR(50) DEFAULT 'pending' NOT NULL,
                expires_at TIMESTAMPTZ,
                evidence_received_at TIMESTAMPTZ,
                reviewed_at TIMESTAMPTZ,
                reviewed_by_user_id UUID,
                created_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                PRIMARY KEY (id),
                FOREIGN KEY(booking_id) REFERENCES "{schema_name}".bookings (id)
            )
            '''
        )
    )
    connection.execute(
        text(
            f'''
            CREATE INDEX IF NOT EXISTS ix_payment_attempts_booking_id
            ON "{schema_name}".payment_attempts (booking_id)
            '''
        )
    )
    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".payment_evidence (
                id UUID NOT NULL,
                payment_attempt_id UUID NOT NULL,
                storage_object_key TEXT,
                original_filename VARCHAR(255),
                content_type VARCHAR(120),
                uploaded_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                uploaded_channel VARCHAR(50),
                notes TEXT,
                created_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                PRIMARY KEY (id),
                FOREIGN KEY(payment_attempt_id) REFERENCES "{schema_name}".payment_attempts (id)
            )
            '''
        )
    )
    connection.execute(
        text(
            f'''
            CREATE INDEX IF NOT EXISTS ix_payment_evidence_payment_attempt_id
            ON "{schema_name}".payment_evidence (payment_attempt_id)
            '''
        )
    )
    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".payment_reviews (
                id UUID NOT NULL,
                payment_attempt_id UUID NOT NULL,
                decision VARCHAR(32) NOT NULL,
                reviewer_user_id UUID,
                reviewed_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                notes TEXT,
                created_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                PRIMARY KEY (id),
                FOREIGN KEY(payment_attempt_id) REFERENCES "{schema_name}".payment_attempts (id)
            )
            '''
        )
    )
    connection.execute(
        text(
            f'''
            CREATE INDEX IF NOT EXISTS ix_payment_reviews_payment_attempt_id
            ON "{schema_name}".payment_reviews (payment_attempt_id)
            '''
        )
    )
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('006_manual_simulated_payments')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


def apply_booking_notes_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Add nullable administrative notes to tenant booking/appointment records."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")
    connection.execute(
        text(
            f'''
            ALTER TABLE "{schema_name}".bookings
            ADD COLUMN IF NOT EXISTS notes TEXT
            '''
        )
    )
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('007_booking_notes')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


def apply_organization_practitioners_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Add organization-practitioner relationships to existing tenant schemas."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")

    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".organization_practitioners (
                organization_id UUID NOT NULL,
                practitioner_id UUID NOT NULL,
                role VARCHAR(32) DEFAULT 'member' NOT NULL,
                status VARCHAR(32) DEFAULT 'active' NOT NULL,
                created_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                PRIMARY KEY (organization_id, practitioner_id),
                CONSTRAINT uq_organization_practitioner UNIQUE (organization_id, practitioner_id),
                FOREIGN KEY(organization_id) REFERENCES "{schema_name}".organizations (id),
                FOREIGN KEY(practitioner_id) REFERENCES "{schema_name}".practitioners (id)
            )
            '''
        )
    )
    connection.execute(text(f'CREATE INDEX IF NOT EXISTS ix_organization_practitioners_organization_id ON "{schema_name}".organization_practitioners (organization_id)'))
    connection.execute(text(f'CREATE INDEX IF NOT EXISTS ix_organization_practitioners_practitioner_id ON "{schema_name}".organization_practitioners (practitioner_id)'))
    connection.execute(text(f'CREATE INDEX IF NOT EXISTS ix_organization_practitioners_status ON "{schema_name}".organization_practitioners (status)'))
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('007_organization_practitioners')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


def apply_virtual_link_columns_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Add MVP manual virtual appointment link columns to bookings."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")
    for statement in [
        "ADD COLUMN IF NOT EXISTS virtual_meeting_url TEXT",
        "ADD COLUMN IF NOT EXISTS virtual_meeting_id VARCHAR(255)",
        "ADD COLUMN IF NOT EXISTS virtual_access_code VARCHAR(255)",
        "ADD COLUMN IF NOT EXISTS virtual_link_status VARCHAR(32) DEFAULT 'not_applicable' NOT NULL",
        "ADD COLUMN IF NOT EXISTS virtual_link_created_mode VARCHAR(32)",
        "ADD COLUMN IF NOT EXISTS virtual_link_provider VARCHAR(32)",
        "ADD COLUMN IF NOT EXISTS virtual_link_sent_at TIMESTAMPTZ",
    ]:
        connection.execute(text(f'ALTER TABLE "{schema_name}".bookings {statement}'))
    connection.execute(
        text(
            f"""
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('008_virtual_appointment_links')
            ON CONFLICT (version) DO NOTHING
            """
        )
    )


def apply_semantic_documents_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Create tenant-scoped semantic document storage for future AI retrieval."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")

    from app.core.config import get_settings

    dimensions = get_settings().embedding_dimensions
    connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public"))
    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".semantic_documents (
                id UUID NOT NULL,
                source_type VARCHAR(80) NOT NULL,
                source_id UUID,
                title VARCHAR(255) NOT NULL,
                content TEXT NOT NULL,
                embedding VECTOR({dimensions}),
                metadata JSONB DEFAULT '{{}}' NOT NULL,
                status VARCHAR(32) DEFAULT 'active' NOT NULL,
                created_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                PRIMARY KEY (id)
            )
            '''
        )
    )
    connection.execute(
        text(f'CREATE INDEX IF NOT EXISTS ix_semantic_documents_source ON "{schema_name}".semantic_documents (source_type, source_id)')
    )
    connection.execute(text(f'CREATE INDEX IF NOT EXISTS ix_semantic_documents_status ON "{schema_name}".semantic_documents (status)'))
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('009_semantic_documents')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


def apply_conversation_messages_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Create tenant-scoped conversation persistence for channel intake."""
    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")

    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".conversation_sessions (
                id UUID NOT NULL,
                channel_type VARCHAR(50) NOT NULL,
                external_user_id VARCHAR(255) NOT NULL,
                patient_id UUID,
                booking_id UUID,
                status VARCHAR(32) DEFAULT 'active' NOT NULL,
                state JSONB DEFAULT '{{}}' NOT NULL,
                created_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                PRIMARY KEY (id),
                CONSTRAINT uq_conversation_sessions_channel_user
                    UNIQUE (channel_type, external_user_id),
                FOREIGN KEY(patient_id) REFERENCES "{schema_name}".patients (id),
                FOREIGN KEY(booking_id) REFERENCES "{schema_name}".bookings (id)
            )
            '''
        )
    )
    connection.execute(
        text(
            f'''
            CREATE TABLE IF NOT EXISTS "{schema_name}".messages (
                id UUID NOT NULL,
                conversation_session_id UUID NOT NULL,
                channel_type VARCHAR(50) NOT NULL,
                external_message_id VARCHAR(255) NOT NULL,
                direction VARCHAR(20) NOT NULL,
                message_type VARCHAR(50) NOT NULL,
                content TEXT NOT NULL,
                raw_payload JSONB DEFAULT '{{}}' NOT NULL,
                created_at TIMESTAMPTZ DEFAULT now() NOT NULL,
                PRIMARY KEY (id),
                CONSTRAINT uq_messages_channel_external_message
                    UNIQUE (channel_type, external_message_id),
                FOREIGN KEY(conversation_session_id)
                    REFERENCES "{schema_name}".conversation_sessions (id)
            )
            '''
        )
    )
    connection.execute(
        text(
            f'''
            CREATE INDEX IF NOT EXISTS ix_messages_conversation_session_id
            ON "{schema_name}".messages (conversation_session_id)
            '''
        )
    )
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('010_conversation_messages')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


BOOKING_OVERLAP_CONSTRAINT = "ex_bookings_practitioner_no_overlap"


class BookingOverlapError(RuntimeError):
    """Existing overlapping bookings prevent creating the exclusion constraint."""


def _active_booking_statuses_sql() -> str:
    # Single source of truth: the statuses the availability service treats as
    # occupying a slot. Values are internal constants, never user input.
    from app.services.availability import InternalSchedulingProvider

    statuses = sorted(InternalSchedulingProvider.ACTIVE_STATUSES)
    if not all(re.fullmatch(r"[a-z_]+", status) for status in statuses):
        raise ValueError("Unexpected booking status literal")
    return ", ".join(f"'{status}'" for status in statuses)


def apply_booking_integrity_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Make double booking impossible in the database and index the hot paths.

    PostgreSQL only. Takes ACCESS EXCLUSIVE on bookings while the GiST index
    behind the constraint is built, and SHARE on messages and bookings for the
    two B-tree indexes. Refuses to run, changing nothing, if overlapping active
    bookings already exist.
    """

    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")
    if connection.dialect.name != "postgresql":
        return
    statuses = _active_booking_statuses_sql()

    connection.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA public"))

    overlaps = connection.execute(
        text(
            f'''
            SELECT count(*)
            FROM "{schema_name}".bookings a
            JOIN "{schema_name}".bookings b
              ON a.practitioner_id = b.practitioner_id
             AND a.id < b.id
             AND tstzrange(a.starts_at, a.ends_at, '[)') && tstzrange(b.starts_at, b.ends_at, '[)')
            WHERE a.status IN ({statuses}) AND b.status IN ({statuses})
            '''
        )
    ).scalar_one()
    if overlaps:
        raise BookingOverlapError(
            f"{schema_name}: {overlaps} overlapping active booking pair(s); resolve them before migrating"
        )

    exists = connection.execute(
        text(
            '''
            SELECT 1 FROM pg_constraint c
            JOIN pg_namespace n ON n.oid = c.connamespace
            WHERE n.nspname = :schema AND c.conname = :name
            '''
        ),
        {"schema": schema_name, "name": BOOKING_OVERLAP_CONSTRAINT},
    ).first()
    if exists is None:
        connection.execute(
            text(
                f'''
                ALTER TABLE "{schema_name}".bookings
                ADD CONSTRAINT {BOOKING_OVERLAP_CONSTRAINT}
                EXCLUDE USING gist (
                    practitioner_id WITH =,
                    tstzrange(starts_at, ends_at, '[)') WITH &&
                )
                WHERE (status IN ({statuses}))
                '''
            )
        )

    # Plain CREATE INDEX: this runs inside the migration transaction. For large
    # existing tables, build them first with deployment/sql/011_booking_integrity_concurrent.sql
    # and these statements become no-ops.
    connection.execute(
        text(
            f'''
            CREATE INDEX IF NOT EXISTS ix_messages_conversation_created
            ON "{schema_name}".messages (conversation_session_id, created_at DESC, id DESC)
            '''
        )
    )
    connection.execute(
        text(
            f'''
            CREATE INDEX IF NOT EXISTS ix_bookings_practitioner_starts
            ON "{schema_name}".bookings (practitioner_id, starts_at)
            '''
        )
    )
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('011_booking_integrity')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )


def apply_conversation_lifecycle_tenant_migration(connection: Connection, schema_name: str) -> None:
    """Let a channel user have many sessions over time, only one of them open.

    Adds ``last_activity_at`` and ``closed_at`` (nullable, no default: metadata-only
    change) and swaps the full unique constraint for a partial unique index on
    open sessions. The index is created before the constraint is dropped, so
    uniqueness is never unenforced. Takes SHARE then ACCESS EXCLUSIVE locks on
    conversation_sessions for the duration of the index build (small table).
    """

    if not is_valid_tenant_schema_name(schema_name):
        raise ValueError("Invalid tenant schema name")
    table = f'"{schema_name}".conversation_sessions'
    connection.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS last_activity_at TIMESTAMPTZ"))
    connection.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ"))
    connection.execute(
        text(
            f'''
            CREATE UNIQUE INDEX IF NOT EXISTS uq_conversation_sessions_open
            ON {table} (channel_type, external_user_id)
            WHERE closed_at IS NULL
            '''
        )
    )
    connection.execute(
        text(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS uq_conversation_sessions_channel_user")
    )
    connection.execute(
        text(
            f'''
            INSERT INTO "{schema_name}".tenant_schema_migrations (version)
            VALUES ('012_conversation_lifecycle')
            ON CONFLICT (version) DO NOTHING
            '''
        )
    )

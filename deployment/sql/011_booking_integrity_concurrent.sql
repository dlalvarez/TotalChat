-- 011_booking_integrity — optional, for large tables. Run per tenant schema BEFORE
-- `python -m app.tenancy.migrate_existing_tenants`, outside any transaction.
-- Builds the two B-tree indexes without blocking writes; the migration's
-- CREATE INDEX IF NOT EXISTS then becomes a no-op.
-- The EXCLUDE constraint cannot be built concurrently: the migration adds it and
-- holds ACCESS EXCLUSIVE on bookings while its GiST index builds.
-- psql -v schema=tenant_xxx -f 011_booking_integrity_concurrent.sql
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_messages_conversation_created
    ON messages (conversation_session_id, created_at DESC, id DESC);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_bookings_practitioner_starts
    ON bookings (practitioner_id, starts_at);
-- An interrupted CONCURRENTLY build leaves an INVALID index; check and drop it:
SELECT c.relname AS invalid_index FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = :'schema' AND NOT i.indisvalid;

-- 011_booking_integrity — rollback. Run per tenant schema.
-- psql -v schema=tenant_xxx -f 011_booking_integrity_rollback.sql
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;
BEGIN;
ALTER TABLE bookings DROP CONSTRAINT IF EXISTS ex_bookings_practitioner_no_overlap;
DROP INDEX IF EXISTS ix_bookings_practitioner_starts;
DROP INDEX IF EXISTS ix_messages_conversation_created;
DELETE FROM tenant_schema_migrations WHERE version = '011_booking_integrity';
COMMIT;
-- btree_gist is left installed: other schemas may use it.

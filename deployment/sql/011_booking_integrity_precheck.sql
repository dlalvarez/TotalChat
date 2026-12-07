-- 011_booking_integrity — pre-check, read only. Run per tenant schema before migrating.
-- psql -v schema=tenant_xxx -f 011_booking_integrity_precheck.sql
\set ON_ERROR_STOP on
SET search_path TO :"schema", public;

-- 1) Overlapping active bookings per practitioner. Must return 0 rows, or the
--    migration aborts with BookingOverlapError and changes nothing.
SELECT a.id AS booking_a, b.id AS booking_b, a.practitioner_id,
       a.starts_at AS a_starts, a.ends_at AS a_ends, a.status AS a_status,
       b.starts_at AS b_starts, b.ends_at AS b_ends, b.status AS b_status
FROM bookings a
JOIN bookings b
  ON a.practitioner_id = b.practitioner_id
 AND a.id < b.id
 AND tstzrange(a.starts_at, a.ends_at, '[)') && tstzrange(b.starts_at, b.ends_at, '[)')
WHERE a.status IN ('confirmed','confirmed_without_payment','pending_manual_payment_review',
                   'pending_payment','pending_payment_evidence','rescheduled','review_overdue','tentative')
  AND b.status IN ('confirmed','confirmed_without_payment','pending_manual_payment_review',
                   'pending_payment','pending_payment_evidence','rescheduled','review_overdue','tentative')
ORDER BY a.practitioner_id, a.starts_at;

-- 2) Size, to decide whether to pre-build the indexes concurrently.
SELECT relname, n_live_tup, pg_size_pretty(pg_total_relation_size(relid)) AS total_size
FROM pg_stat_user_tables
WHERE schemaname = :'schema' AND relname IN ('bookings', 'messages');

-- 3) Extension availability (CREATE EXTENSION needs CREATE privilege on the database).
SELECT name, default_version, installed_version FROM pg_available_extensions WHERE name = 'btree_gist';

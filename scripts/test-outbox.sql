\set ON_ERROR_STOP 1
CREATE TEMP TABLE memory_agent(id serial primary key, document text, lifecycle_status text);
CREATE TEMP TABLE memory_emails(
    id serial primary key,
    document text,
    created_at text,
    updated_at text,
    embedding_status text,
    embedding_attempts integer DEFAULT 0
);
SET search_path TO pg_temp;
\ir outbox.sql
DO $$
DECLARE
    idx_def text;
    rel_opts text[];
    opt_key text;
BEGIN
    SELECT indexdef INTO idx_def
    FROM pg_indexes
    WHERE schemaname = current_schema()
      AND tablename = 'hub_pending'
      AND indexname = 'hub_historical_cat_rev';
    IF idx_def IS NULL THEN
        RAISE EXCEPTION 'Missing partial index hub_historical_cat_rev on hub_pending';
    END IF;
    IF idx_def NOT LIKE '%(category, revision)%' OR idx_def !~* 'WHERE \(?historical\)?$' THEN
        RAISE EXCEPTION 'Unexpected definition for hub_historical_cat_rev: %', idx_def;
    END IF;
    SELECT indexdef INTO idx_def
    FROM pg_indexes
    WHERE schemaname = current_schema()
      AND tablename = 'hub_pending'
      AND indexname = 'hub_historical_ready_cat_rev';
    IF idx_def IS NULL THEN
        RAISE EXCEPTION 'Missing partial index hub_historical_ready_cat_rev on hub_pending';
    END IF;
    IF idx_def NOT LIKE '%(category, due, revision)%' OR idx_def !~* 'historical' OR idx_def !~* 'attempts\s*=\s*0' THEN
        RAISE EXCEPTION 'Unexpected definition for hub_historical_ready_cat_rev: %', idx_def;
    END IF;
    SELECT indexdef INTO idx_def
    FROM pg_indexes
    WHERE schemaname = current_schema()
      AND tablename = 'hub_pending'
      AND indexname = 'hub_live_pending_due';
    IF idx_def IS NULL THEN
        RAISE EXCEPTION 'Missing partial index hub_live_pending_due on hub_pending';
    END IF;
    IF idx_def NOT LIKE '%(due, attempts)%' OR idx_def !~* 'NOT\s+historical' THEN
        RAISE EXCEPTION 'Unexpected definition for hub_live_pending_due: %', idx_def;
    END IF;
    SELECT c.reloptions INTO rel_opts
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema()
      AND c.relname = 'hub_pending'
      AND c.relkind IN ('r', 'p');
    FOREACH opt_key IN ARRAY ARRAY[
        'autovacuum_vacuum_threshold',
        'autovacuum_vacuum_scale_factor',
        'autovacuum_analyze_threshold',
        'autovacuum_analyze_scale_factor'
    ] LOOP
        IF rel_opts IS NULL OR NOT EXISTS (
            SELECT 1
            FROM unnest(rel_opts) AS opt
            WHERE split_part(opt, '=', 1) = opt_key
        ) THEN
            RAISE EXCEPTION 'Missing autovacuum setting % on hub_pending (reloptions=%)', opt_key, rel_opts;
        END IF;
    END LOOP;
END $$;
INSERT INTO memory_agent(document) VALUES ('one');
BEGIN;
DELETE FROM memory_agent;
ROLLBACK;
UPDATE memory_agent SET lifecycle_status='archived';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 1 OR (SELECT revision FROM hub_pending) <> 3
 THEN RAISE EXCEPTION 'Incorrect coalescing or rollback'; END IF;
END $$;
DELETE FROM memory_agent;
DO $$ BEGIN
 IF (SELECT revision FROM hub_pending) <> 4 THEN RAISE EXCEPTION 'Missing deletion'; END IF;
END $$;

-- Partial table (only memory_agent and memory_emails exist) and ignored control updates.
DELETE FROM hub_pending;
INSERT INTO memory_emails(document, created_at, updated_at, embedding_status)
VALUES ('hello', '1700000000', '1700000000', 'pending');
DELETE FROM hub_pending;
UPDATE memory_emails SET embedding_status='done', embedding_attempts=1, updated_at='1700000001';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 0
 THEN RAISE EXCEPTION 'Control column update should not enqueue'; END IF;
END $$;

-- Lazily added columns via ALTER TABLE after trigger install are watched dynamically.
ALTER TABLE memory_emails ADD COLUMN lifecycle_status text;
ALTER TABLE memory_emails ADD COLUMN enrichment_project text;
ALTER TABLE memory_emails ADD COLUMN date text;

UPDATE memory_emails SET lifecycle_status='archived';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='emails') <> 1
 THEN RAISE EXCEPTION 'Lazy lifecycle_status update was missed'; END IF;
END $$;

-- Subsequent control-only update must not advance revision.
UPDATE memory_emails SET embedding_status='reindexed', updated_at='1700000002';
DO $$ DECLARE rev bigint; BEGIN
 SELECT revision INTO rev FROM hub_pending WHERE category='emails';
 IF rev <> 6 THEN RAISE EXCEPTION 'Control column update advanced revision to %', rev; END IF;
END $$;

UPDATE memory_emails SET enrichment_project='apollo';
DO $$ DECLARE rev bigint; BEGIN
 SELECT revision INTO rev FROM hub_pending WHERE category='emails';
 IF rev <> 7 THEN RAISE EXCEPTION 'Lazy enrichment_project update was missed (rev=%)', rev; END IF;
END $$;

UPDATE memory_emails SET date='2026-04-03 14:30:00';
DO $$ DECLARE rev bigint; BEGIN
 SELECT revision INTO rev FROM hub_pending WHERE category='emails';
 IF rev <> 8 THEN RAISE EXCEPTION 'Lazy date update was missed (rev=%)', rev; END IF;
END $$;

-- Late-created category table (memorex-api _ensure_table path): attach triggers before first insert.
CREATE TEMP TABLE memory_documents(id serial primary key, document text, lifecycle_status text);
DO $$
DECLARE
    notify_schema text;
BEGIN
    SELECT n.nspname INTO notify_schema
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE p.proname IN ('hub_notify', 'hub_notify_update')
      AND p.pronargs = 0
      AND n.nspname = current_schema()
    GROUP BY n.nspname
    HAVING count(DISTINCT p.proname) = 2
    LIMIT 1;
    IF notify_schema IS NULL THEN
        RAISE EXCEPTION 'Expected hub_notify() and hub_notify_update() in active schema';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgrelid = to_regclass('memory_documents')
          AND tgname IN ('hub_change_event', 'hub_change_event_update')
          AND NOT tgisinternal
    ) THEN
        RAISE EXCEPTION 'Unexpected pre-existing trigger on late memory_documents';
    END IF;
    EXECUTE format(
        'CREATE OR REPLACE TRIGGER hub_change_event AFTER INSERT OR DELETE ON %I.%I FOR EACH ROW EXECUTE FUNCTION %I.hub_notify(%L)',
        notify_schema, 'memory_documents', notify_schema, 'documents'
    );
    EXECUTE format(
        'CREATE OR REPLACE TRIGGER hub_change_event_update AFTER UPDATE ON %I.%I REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION %I.hub_notify_update(%L)',
        notify_schema, 'memory_documents', notify_schema, 'documents'
    );
END $$;
INSERT INTO memory_documents(document, lifecycle_status) VALUES ('late doc', 'active');
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='documents' AND historical=false) <> 1
 THEN RAISE EXCEPTION 'Late memory_documents insert was not queued as live event'; END IF;
END $$;

-- Externally created category table (hub-pump reconciliation path): detect missing triggers and backfill active rows.
CREATE TEMP TABLE memory_code(id serial primary key, document text, lifecycle_status text);
INSERT INTO memory_code(document, lifecycle_status) VALUES ('active snippet', 'active');
INSERT INTO memory_code(document, lifecycle_status) VALUES ('archived snippet', 'archived');
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='code') <> 0
 THEN RAISE EXCEPTION 'Unattached memory_code should not have queued events yet'; END IF;
END $$;
DO $$
DECLARE
    missing_cat text;
BEGIN
    SELECT cat INTO missing_cat
    FROM unnest(ARRAY['agent','emails','documents','obsidian','code']) AS cat
    WHERE EXISTS (
        SELECT 1
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE p.proname IN ('hub_notify', 'hub_notify_update')
          AND p.pronargs = 0
          AND n.nspname = current_schema()
        HAVING count(DISTINCT p.proname) = 2
    )
      AND to_regclass('memory_' || cat) IS NOT NULL
      AND (
        SELECT count(DISTINCT tgname)
        FROM pg_trigger
        WHERE tgrelid = to_regclass('memory_' || cat)
          AND tgname IN ('hub_change_event', 'hub_change_event_update')
          AND NOT tgisinternal
      ) < 2;
    IF missing_cat IS DISTINCT FROM 'code' THEN
        RAISE EXCEPTION 'Expected reconciliation query to detect code, got %', missing_cat;
    END IF;
    EXECUTE format(
        'CREATE OR REPLACE TRIGGER hub_change_event AFTER INSERT OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION %I.hub_notify(%L)',
        'memory_code', current_schema(), 'code'
    );
    EXECUTE format(
        'CREATE OR REPLACE TRIGGER hub_change_event_update AFTER UPDATE ON %I REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION %I.hub_notify_update(%L)',
        'memory_code', current_schema(), 'code'
    );
END $$;
INSERT INTO hub_pending(category, source_id, historical)
SELECT 'code', id, true FROM memory_code
WHERE lifecycle_status IS NULL OR lifecycle_status = 'active'
ON CONFLICT DO NOTHING;
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='code' AND historical=true) <> 1
 THEN RAISE EXCEPTION 'Reconciliation should backfill only active rows as historical=true'; END IF;
END $$;
INSERT INTO memory_code(document, lifecycle_status) VALUES ('live snippet', 'active');
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='code' AND historical=false) <> 1
 THEN RAISE EXCEPTION 'Post-reconciliation insert was not queued as live event'; END IF;
END $$;
INSERT INTO hub_pending(category, source_id, historical)
SELECT 'code', id, true FROM memory_code
WHERE lifecycle_status IS NULL OR lifecycle_status = 'active'
ON CONFLICT DO NOTHING;
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='code' AND historical=false) <> 1
 THEN RAISE EXCEPTION 'ON CONFLICT DO NOTHING must not overwrite live event with historical=true'; END IF;
END $$;

-- Regression test: hub_notify() must not use pg_attribute/EXECUTE/to_jsonb/row_to_json,
-- hub_notify_update() must not use to_jsonb/row_to_json, and updating a large unwatched column must not enqueue.
DO $$
DECLARE
    fn_def text;
    upd_fn_def text;
BEGIN
    SELECT pg_get_functiondef(format('%I.hub_notify', current_schema())::regproc) INTO fn_def;
    IF fn_def ~* '\b(to_jsonb|row_to_json)\b' THEN
        RAISE EXCEPTION 'hub_notify() must not call to_jsonb or row_to_json';
    END IF;
    IF fn_def ~* '\b(pg_attribute|EXECUTE)\b' THEN
        RAISE EXCEPTION 'hub_notify() must not query pg_attribute or run dynamic EXECUTE';
    END IF;
    SELECT pg_get_functiondef(format('%I.hub_notify_update', current_schema())::regproc) INTO upd_fn_def;
    IF upd_fn_def ~* '\b(to_jsonb|row_to_json)\b' THEN
        RAISE EXCEPTION 'hub_notify_update() must not call to_jsonb or row_to_json';
    END IF;
END $$;

DELETE FROM hub_pending;
ALTER TABLE memory_emails ADD COLUMN large_unwatched_payload text;
UPDATE memory_emails SET large_unwatched_payload = repeat('x', 200000);
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='emails') <> 0
 THEN RAISE EXCEPTION 'Large unwatched column update should not enqueue'; END IF;
END $$;

-- Empty UPDATE (0 rows matched) must return cleanly without enqueueing.
UPDATE memory_emails SET document = 'never' WHERE id = -1;
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='emails') <> 0
 THEN RAISE EXCEPTION 'Empty UPDATE should not enqueue'; END IF;
END $$;

-- Bulk 1,000-row unwatched UPDATE leaves hub_pending and revision unchanged,
-- while a multi-row mixed UPDATE enqueues only the rows whose watched columns changed.
INSERT INTO memory_emails(document, embedding_status)
SELECT 'bulk-' || g, 'pending' FROM generate_series(1, 999) g;
DELETE FROM hub_pending;
DO $$
DECLARE
    rev_before bigint;
    rev_after bigint;
BEGIN
    SELECT last_value INTO rev_before FROM hub_change;
    UPDATE memory_emails SET embedding_status = 'done', embedding_attempts = embedding_attempts + 1;
    SELECT last_value INTO rev_after FROM hub_change;
    IF (SELECT count(*) FROM hub_pending WHERE category='emails') <> 0 THEN
        RAISE EXCEPTION 'Bulk 1,000-row unwatched UPDATE should not enqueue';
    END IF;
    IF rev_after <> rev_before THEN
        RAISE EXCEPTION 'Bulk 1,000-row unwatched UPDATE advanced revision from % to %', rev_before, rev_after;
    END IF;
END $$;

UPDATE memory_emails
SET document = CASE WHEN id <= 3 THEN document || '-edited' ELSE document END,
    embedding_status = 'reembedded';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='emails') <> 3
 THEN RAISE EXCEPTION 'Multi-row mixed UPDATE should enqueue exactly 3 changed rows'; END IF;
END $$;

-- Table with no watched columns should return NULL cleanly on UPDATE without error.
CREATE TEMP TABLE memory_obsidian(id serial primary key, unwatched_col text);
DO $$ BEGIN
    EXECUTE format(
        'CREATE OR REPLACE TRIGGER hub_change_event AFTER INSERT OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION %I.hub_notify(%L)',
        'memory_obsidian', current_schema(), 'obsidian'
    );
    EXECUTE format(
        'CREATE OR REPLACE TRIGGER hub_change_event_update AFTER UPDATE ON %I REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION %I.hub_notify_update(%L)',
        'memory_obsidian', current_schema(), 'obsidian'
    );
END $$;
INSERT INTO memory_obsidian(unwatched_col) VALUES ('initial');
DELETE FROM hub_pending WHERE category='obsidian';
UPDATE memory_obsidian SET unwatched_col = repeat('y', 50000);
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending WHERE category='obsidian') <> 0
 THEN RAISE EXCEPTION 'Unwatched-only table update should not enqueue'; END IF;
END $$;



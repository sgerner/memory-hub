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

\set ON_ERROR_STOP 1
CREATE TEMP TABLE memory_agent(id serial primary key, document text);
SET search_path TO pg_temp;
\ir outbox.sql
DO $$ BEGIN
 IF (SELECT count(*) FROM pg_attribute WHERE attrelid = to_regclass('memory_agent') AND attnum > 0 AND NOT attisdropped) <> 2
 THEN RAISE EXCEPTION 'outbox.sql must not add columns to memory tables'; END IF;
END $$;
INSERT INTO memory_agent(document) VALUES ('one');
BEGIN;
DELETE FROM memory_agent;
ROLLBACK;
ALTER TABLE memory_agent ADD COLUMN embedding_status text, ADD COLUMN updated_at text;
UPDATE memory_agent SET embedding_status='done', updated_at='2026-01-01';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 1 OR (SELECT revision FROM hub_pending) <> 1
 THEN RAISE EXCEPTION 'Unwatched update should not enqueue'; END IF;
END $$;
DELETE FROM hub_pending;
UPDATE memory_agent SET embedding_status='reindexed', updated_at='2026-01-02';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 0
 THEN RAISE EXCEPTION 'Unwatched update on empty queue should not enqueue'; END IF;
END $$;
UPDATE memory_agent SET document='two';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 1 OR (SELECT revision FROM hub_pending) <> 3
 THEN RAISE EXCEPTION 'Document update did not enqueue'; END IF;
END $$;
UPDATE memory_agent SET document='two';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 1 OR (SELECT revision FROM hub_pending) <> 3
 THEN RAISE EXCEPTION 'No-op document update should not enqueue'; END IF;
END $$;
ALTER TABLE memory_agent ADD COLUMN lifecycle_status text, ADD COLUMN enrichment_project text;
UPDATE memory_agent SET lifecycle_status='archived';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 1 OR (SELECT revision FROM hub_pending) <> 4
 THEN RAISE EXCEPTION 'Late-added lifecycle_status update did not enqueue'; END IF;
END $$;
UPDATE memory_agent SET enrichment_project='apollo';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 1 OR (SELECT revision FROM hub_pending) <> 5
 THEN RAISE EXCEPTION 'Late-added enrichment_project update did not enqueue'; END IF;
END $$;
UPDATE memory_agent SET embedding_status='embedded', updated_at='2026-01-03';
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 1 OR (SELECT revision FROM hub_pending) <> 5
 THEN RAISE EXCEPTION 'Unwatched update after ALTER TABLE should not enqueue'; END IF;
END $$;
DELETE FROM memory_agent;
DO $$ BEGIN
 IF (SELECT count(*) FROM hub_pending) <> 1 OR (SELECT revision FROM hub_pending) <> 6
 THEN RAISE EXCEPTION 'Missing deletion'; END IF;
END $$;

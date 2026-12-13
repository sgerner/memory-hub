\set ON_ERROR_STOP 1
CREATE TEMP TABLE memory_agent(id serial primary key, document text, lifecycle_status text);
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

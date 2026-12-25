-- Run with psql -v ON_ERROR_STOP=1. Only references are queued.
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE SEQUENCE IF NOT EXISTS hub_change;
CREATE TABLE IF NOT EXISTS hub_pending (
    category text NOT NULL, source_id integer NOT NULL,
    revision bigint NOT NULL DEFAULT nextval('hub_change'),
    historical boolean NOT NULL DEFAULT false, attempts integer NOT NULL DEFAULT 0, due timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (category,source_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS hub_revision ON hub_pending(revision);
CREATE INDEX IF NOT EXISTS hub_due ON hub_pending(due,revision);
CREATE INDEX IF NOT EXISTS hub_historical_cat_rev ON hub_pending(category, revision) WHERE historical;
CREATE INDEX IF NOT EXISTS hub_historical_ready_cat_rev ON hub_pending(category, due, revision) WHERE historical AND attempts = 0;
CREATE INDEX IF NOT EXISTS hub_live_pending_due ON hub_pending(due, attempts) WHERE NOT historical;
ALTER TABLE hub_pending SET (
    autovacuum_vacuum_threshold = 50,
    autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_analyze_threshold = 50,
    autovacuum_analyze_scale_factor = 0.01
);
CREATE OR REPLACE FUNCTION hub_notify() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO hub_pending(category,source_id) VALUES (TG_ARGV[0],COALESCE(NEW.id, OLD.id))
    ON CONFLICT(category,source_id) DO UPDATE SET
      revision=excluded.revision, historical=false, attempts=0, due=now();
    RETURN NULL;
END $$;
CREATE OR REPLACE FUNCTION hub_notify_update() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    expr text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM new_rows) THEN
        RETURN NULL;
    END IF;
    SELECT string_agg(
        format('(o.%I IS DISTINCT FROM n.%I)', attname, attname),
        ' OR '
        ORDER BY attnum
    )
    INTO expr
    FROM pg_catalog.pg_attribute
    WHERE attrelid = TG_RELID
      AND attnum > 0
      AND NOT attisdropped
      AND attname = ANY (ARRAY[
          'document','lifecycle_status','date','title','subject',
          'project','sender','enrichment_project','enrichment_people'
      ]);
    IF expr IS NULL THEN
        RETURN NULL;
    END IF;
    EXECUTE format(
        'INSERT INTO hub_pending(category,source_id) '
        'SELECT $1, n.id FROM new_rows n JOIN old_rows o ON o.id = n.id WHERE %s '
        'ORDER BY n.id '
        'ON CONFLICT(category,source_id) DO UPDATE SET '
        'revision=excluded.revision, historical=false, attempts=0, due=now()',
        expr
    ) USING TG_ARGV[0];
    RETURN NULL;
END $$;
DO $$
DECLARE
    cat text;
    tbl text;
    installed text[] := ARRAY[]::text[];
    skipped text[] := ARRAY[]::text[];
BEGIN
    FOREACH cat IN ARRAY ARRAY['agent','emails','documents','obsidian','code'] LOOP
        tbl := 'memory_' || cat;
        IF to_regclass(tbl) IS NULL THEN
            skipped := array_append(skipped, tbl);
            RAISE NOTICE 'outbox: skipped absent table %', tbl;
            CONTINUE;
        END IF;
        EXECUTE format('CREATE OR REPLACE TRIGGER hub_change_event AFTER INSERT OR DELETE ON %I
            FOR EACH ROW EXECUTE FUNCTION %I.hub_notify(%L)',tbl,current_schema(),cat);
        EXECUTE format('CREATE OR REPLACE TRIGGER hub_change_event_update AFTER UPDATE ON %I
            REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
            FOR EACH STATEMENT EXECUTE FUNCTION %I.hub_notify_update(%L)',tbl,current_schema(),cat);
        installed := array_append(installed, tbl);
    END LOOP;
    RAISE NOTICE 'outbox: installed=[%] skipped=[%]',
        array_to_string(installed, ', '),
        array_to_string(skipped, ', ');
END $$;
COMMIT;

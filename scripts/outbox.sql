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
CREATE OR REPLACE FUNCTION hub_notify() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    cond text;
    changed boolean;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.document IS NOT DISTINCT FROM NEW.document THEN
            SELECT string_agg(format('($1).%I IS DISTINCT FROM ($2).%I', attname, attname), ' OR ' ORDER BY attnum)
            INTO cond
            FROM pg_attribute
            WHERE attrelid = TG_RELID AND attnum > 0 AND NOT attisdropped AND attname IN
              ('lifecycle_status','title','subject','project','sender','enrichment_project','enrichment_people');
            IF cond IS NULL THEN
                RETURN NULL;
            END IF;
            EXECUTE 'SELECT ' || cond INTO changed USING OLD, NEW;
            IF NOT COALESCE(changed, false) THEN
                RETURN NULL;
            END IF;
        END IF;
    END IF;
    INSERT INTO hub_pending(category,source_id) VALUES (TG_ARGV[0],COALESCE(NEW.id, OLD.id))
    ON CONFLICT(category,source_id) DO UPDATE SET
      revision=excluded.revision, historical=false, attempts=0, due=now();
    RETURN NULL;
END $$;
DO $$
DECLARE cat text; tbl text;
BEGIN
    FOREACH cat IN ARRAY ARRAY['agent','emails','documents','obsidian','code'] LOOP
        tbl := 'memory_' || cat;
        IF to_regclass(tbl) IS NULL THEN CONTINUE; END IF;
        EXECUTE format('CREATE OR REPLACE TRIGGER hub_change_event AFTER INSERT OR DELETE OR UPDATE ON %I
            FOR EACH ROW EXECUTE FUNCTION %I.hub_notify(%L)',tbl,current_schema(),cat);
    END LOOP;
END $$;
COMMIT;

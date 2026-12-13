-- psql -X -f scripts/legacy-copies.sql previews. Use -v apply=1 to archive.
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL lock_timeout = '3s';
CREATE TEMP TABLE pairs ON COMMIT DROP AS
WITH candidates AS (
    SELECT legacy.id AS original, live.id AS retained, legacy.lifecycle_status AS previous,
           count(*) over (partition by legacy.id) AS matches,
           count(*) over (partition by live.id) AS copies
    FROM memory_emails legacy JOIN memory_emails live
      USING(account,folder,uid,sender,subject,date)
    WHERE nullif(legacy.message_id,'') IS NULL AND nullif(legacy.uidvalidity,'') IS NULL
      AND nullif(live.message_id,'') IS NOT NULL AND nullif(live.uidvalidity,'') IS NOT NULL
      AND coalesce(legacy.lifecycle_status,'active')='active'
      AND coalesce(live.lifecycle_status,'active')='active'
      AND legacy.document=live.document AND legacy.id<live.id
      AND legacy.uid<>'' AND legacy.sender<>'' AND legacy.date<>''
) SELECT original, retained, previous FROM candidates WHERE matches=1 AND copies=1;
SELECT count(*) AS unambiguous_exact_copies FROM pairs;
\if :{?apply}
\if :apply
CREATE TABLE IF NOT EXISTS hub_legacy_copies(
    original integer PRIMARY KEY, retained integer NOT NULL, previous text,
    archived_at timestamptz NOT NULL DEFAULT now());
WITH saved AS (
    INSERT INTO hub_legacy_copies(original,retained,previous)
    SELECT original, retained, previous FROM pairs ON CONFLICT DO NOTHING
    RETURNING *
)
UPDATE memory_emails legacy SET lifecycle_status='archived'
FROM saved s JOIN memory_emails live ON live.id=s.retained
WHERE legacy.id=s.original AND legacy.lifecycle_status IS NOT DISTINCT FROM s.previous
  AND coalesce(live.lifecycle_status,'active')='active'
  AND nullif(legacy.message_id,'') IS NULL AND nullif(legacy.uidvalidity,'') IS NULL
  AND legacy.document=live.document
  AND (legacy.account,legacy.folder,legacy.uid,legacy.sender,legacy.subject,legacy.date)
    = (live.account,live.folder,live.uid,live.sender,live.subject,live.date);
COMMIT;
\else
ROLLBACK;
\endif
\else
ROLLBACK;
\endif

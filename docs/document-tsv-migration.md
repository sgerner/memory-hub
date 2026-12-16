# `document_tsv` Lexical Index Migration Runbook

## Overview & Rollout Safety

`memorex-api` supports a stored generated `document_tsv` column with a column GIN index (`{table}_document_tsv_gin_idx`) to avoid per-row `to_tsvector(...)` recomputation during `ts_rank_cd(...)` lexical ranking.

- **New tables** created via `_ensure_table` include `document_tsv tsvector GENERATED ALWAYS AS (...) STORED` at creation time (no table rewrite).
- **Existing tables** are **never** altered automatically during `memorex-api` startup (`ensure_vector_indexes`). In PostgreSQL, `ALTER TABLE ... ADD COLUMN ... GENERATED ALWAYS AS (...) STORED` rewrites the entire table while holding an `ACCESS EXCLUSIVE` lock, which blocks all reads and writes on that table for the duration of the rewrite.
- By default, existing tables remain on the legacy expression GIN index (`{table}_document_50k_simple_tsv_idx`) and inline `to_tsvector(...)` search path with zero downtime or locking until an operator explicitly runs the opt-in maintenance migration (`memorex-api/migrate_document_tsv.py`).

## Pre-Flight Checks

Before migrating an existing production table:

1. **Take a backup or snapshot** (see [`docs/personal.md`](personal.md) / [`docs/maintenance.md`](maintenance.md)).
2. **Check table size and free disk space**: a full table rewrite temporarily requires ~2x the table's heap size plus space for the new GIN index.
   ```sql
   SELECT relname, pg_size_pretty(pg_total_relation_size(oid)) AS total_size
   FROM pg_class
   WHERE relname IN ('memory_agent', 'memory_emails', 'memory_obsidian', 'memory_documents', 'memory_code');
   ```
3. **Plan per-category maintenance windows**: migrate one category at a time (`--categories agent`, `--categories code`, etc.) rather than all tables at once.

## Staged Rollout Procedure

### 1. Deploy `memorex-api`

Deploy the updated `memorex-api` image first. Normal startup will:
- Leave existing tables untouched (no `ALTER TABLE`, no table rewrite).
- Continue serving lexical searches through `{table}_document_50k_simple_tsv_idx`.
- Include `document_tsv` on any newly created lexical tables.

### 2. Preview the Migration Plan (Dry-Run Default)

Running `migrate_document_tsv.py` without `--apply` inspects the database and prints a JSON plan without mutating anything:

```sh
docker compose exec agentmemory python3 /app/migrate_document_tsv.py --categories agent
```

### 3. Apply the Migration (One Category at a Time)

Use `--lock-timeout` (default `5s`) so `ALTER TABLE` fails fast instead of queuing behind long-running queries and blocking subsequent readers/writers. Pass `--keep-legacy-index` during staged rollouts to keep the old expression index until you verify search health:

```sh
docker compose exec agentmemory python3 /app/migrate_document_tsv.py \
  --categories agent \
  --lock-timeout 5s \
  --keep-legacy-index \
  --apply
```

What `--apply` executes per table:
1. `BEGIN; SET LOCAL lock_timeout = '5s'; ALTER TABLE ... ADD COLUMN IF NOT EXISTS document_tsv tsvector GENERATED ALWAYS AS (...) STORED; COMMIT;` (skipped if `document_tsv` already exists).
2. `DROP INDEX CONCURRENTLY IF EXISTS {table}_document_tsv_gin_idx` (only if an invalid index exists from a prior interrupted run).
3. `CREATE INDEX CONCURRENTLY {table}_document_tsv_gin_idx ON {table} USING gin (document_tsv)` (online, non-blocking).
4. Verifies `pg_index.indisvalid AND pg_index.indisready` is `true` for `{table}_document_tsv_gin_idx`.
5. Unless `--keep-legacy-index` is set, runs `DROP INDEX CONCURRENTLY IF EXISTS {table}_document_50k_simple_tsv_idx` **only after** step 4 succeeds.

### 4. Refresh `memorex-api` Schema Cache & Verify

`memorex-api` caches table column sets in memory (`schema_cache`). After migrating an existing table out-of-band, restart `memorex-api` (or wait for cache invalidation) so it detects the new `document_tsv` column and switches to `t.document_tsv` queries.

Verify the column index is valid and used:
```sql
SELECT c.relname, i.indisvalid, i.indisready
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
WHERE c.relname LIKE 'memory_agent_document%idx';
```

### 5. Drop the Legacy Expression Index (If `--keep-legacy-index` Was Used)

Once verified, drop the redundant legacy expression index online:

```sh
docker compose exec agentmemory python3 /app/migrate_document_tsv.py \
  --categories agent \
  --drop-legacy-only \
  --apply
```

`--drop-legacy-only` refuses to drop the legacy index unless `document_tsv` exists and `{table}_document_tsv_gin_idx` is verified `indisvalid AND indisready`.

## Interrupted / Partial Migration Behavior & Recovery

Every step in `migrate_document_tsv.py` is idempotent and safe to resume:

| Failure / Interruption Point | Database State | Runtime Search Behavior | Recovery |
|---|---|---|---|
| `lock_timeout` exceeded or cancelled during `ALTER TABLE` | Transaction rolled back; no `document_tsv` column; legacy index intact. | Unchanged (legacy expression index). | Re-run `--apply` during a quieter window or with a larger `--lock-timeout`. |
| Interrupted after `ALTER TABLE`, before/during `CREATE INDEX CONCURRENTLY` | `document_tsv` exists; `{table}_document_tsv_gin_idx` is missing or `INVALID`; legacy index is still valid. | `table_search_metadata` detects `{table}_document_tsv_gin_idx` is not ready and **falls back to the valid legacy expression index** so lexical search stays online without a sequential scan. | Re-run `migrate_document_tsv.py --categories <cat> --apply` (or restart `memorex-api`, whose `ensure_vector_indexes` drops any invalid GIN index and rebuilds it `CONCURRENTLY`). |
| Interrupted after `CREATE INDEX CONCURRENTLY`, before dropping legacy index | `document_tsv` exists; `{table}_document_tsv_gin_idx` is valid; legacy index still exists. | Already uses `t.document_tsv` + `{table}_document_tsv_gin_idx`. | Re-run with `--drop-legacy-only --apply` to remove the redundant expression index online. |

## Rollback

If you need to revert a migrated table back to the legacy expression-index path:

1. If `{table}_document_50k_simple_tsv_idx` was already dropped, recreate it online first:
   ```sql
   CREATE INDEX CONCURRENTLY memory_agent_document_50k_simple_tsv_idx
   ON memory_agent USING gin (to_tsvector('simple', left(coalesce(document, ''), 50000)));
   ```
2. Drop the generated column (metadata-only operation; brief `ACCESS EXCLUSIVE` lock, no table rewrite):
   ```sql
   SET lock_timeout = '5s';
   ALTER TABLE memory_agent DROP COLUMN IF EXISTS document_tsv;
   ```
3. Restart `memorex-api` so `schema_cache` refreshes and resumes using the legacy expression index.

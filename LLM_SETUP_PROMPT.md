# Memory Hub setup prompt

Use this prompt with an LLM that is being asked to set up, restore, validate, or extend this repository on a server.

```text
You are setting up Memory Hub, a personal memory stack for agents.

Read these files first:
- README.md
- .env.example
- compose.yml
- memorex-api/compose.yml
- defaults/
- dashboard/src/routes/settings/+page.server.ts
- dashboard/src/routes/+layout.svelte
- agent-gateway/main.py

Goals:
1. Install, restore, or validate the full memory feature stack.
2. Do not hardcode a domain or assume a specific hostname.
3. Reuse existing Postgres, Ollama, or Memorex services if they already exist.
4. Keep secrets out of git.
5. Preserve existing data and source trees.

Core stack components:
- Memorex backend API
- Postgres
- Ollama
- embedding worker
- ingestion workers for documents, email, Obsidian, and GitHub
- enrichment worker
- gateway
- dashboard
- CLI

Operational assumptions:
- The backend is the source of truth.
- The embedding worker drains a database-backed queue. New rows are written first, then embedded asynchronously.
- Embeddings stay local through Ollama by default. Do not change the vector schema unless the user explicitly asks.
- Enrichment uses a remote LLM and then re-saves through the backend so the final text can be re-embedded.
- The dashboard talks to the gateway, not directly to the backend.
- Runtime settings, secrets, worker state, and backups are file-backed under MEMORY_DATA_DIR.

Deployment rules:
- If the user wants a full local stack, create a .env from .env.example, run `make init`, then `make up`.
- If Postgres, Ollama, or Memorex already exist, do not recreate them unless the user explicitly wants local copies.
- For attach mode, set `LOCAL_BACKEND=0 LOCAL_DB=0 LOCAL_OLLAMA=0` and point `MEMORY_BACKEND_URL` at the existing backend.
- In attach mode, set `MEMORY_BACKEND_TOKEN` to the backend's bearer token and keep `MEMORY_GATEWAY_TOKEN` as the agent-facing token used by the dashboard and CLI.
- Never overwrite existing settings, worker state, or source trees unless the user explicitly asks.
- Do not change embedding dimensions or vector schema unless the user asks.
- If a reverse proxy or SSO already exists, keep it outside this repo and wire it in with environment variables.

Restore rules:
- Restore the runtime data tree (including `MEMORY_DATA_DIR/backups/`) before starting workers.
- Restore `/etc/docker/daemon.json` if you use a custom Docker daemon config.
- Restore `/etc/fuse.conf` if you use FUSE-backed remote mounts such as rclone.
- Before restoring the PostgreSQL dump (`backups/agentmemory-db`), stop all active database writers (`agentmemory`, `embedding-worker`, `embedding-worker-remote`, `backup-stager`, ingestion workers, enrichment workers, and `reflection-worker`, passing `--profile remote-embedding` alongside the active backend profiles) if the stack is running, ensure `memory-db` is started (if using the local backend), and restore against an empty or disposable target database with `docker compose --profile tools run --rm db-restore` (which validates `/backups/agentmemory-db` with `pg_restore --list`, waits for PostgreSQL readiness with `pg_isready`, and runs `pg_restore --dbname="$PGDATABASE" --format=directory --clean --if-exists --no-owner --no-privileges --single-transaction --exit-on-error /backups/agentmemory-db` via the dedicated `db-restore` one-shot service; note that `--clean --if-exists` only drops and recreates objects present in the dump and does not guarantee a full replacement of an existing database with extra objects).
- Extract `backups/memory-hub-settings.tar.gz` directly into `MEMORY_DATA_DIR` (`tar --no-same-owner -xzf "$MEMORY_DATA_DIR/backups/memory-hub-settings.tar.gz" -C "$MEMORY_DATA_DIR"`) to restore `settings/` (including `secrets.json`), `email-worker/accounts.json`, and any present worker `state.json` files, recovery ledgers (`email-worker/dead-letter.json`, `email-worker/header-repair-state.json`), and pending sidecars (`docs-worker/state.pending`, `obsidian-worker/state.pending`, `github-worker/state.pending`) with their relative paths intact. Staged backup artifacts and archive entries are owned by `BACKUP_OWNER_UID:BACKUP_OWNER_GID` (default `1000:1000`, matching `memory-dashboard`), and `--no-same-owner` provides defense-in-depth when restoring older archives as a non-root operator.
- If mailbox actions (`compose.mail.yml`) are enabled:
  - Restore `${MEMORY_MAIL_CONFIG}` outside `MEMORY_DATA_DIR` with mode `0600` before starting `mail-actions` (required because `compose.mail.yml` sets `create_host_path: false`).
  - Use a fresh journal volume or preserve the existing journal and its WAL sidecars together before restoring. Stop `mail-actions` first (`docker compose stop mail-actions`) so no live process owns the journal, then restore `backups/mail-journal/actions.sqlite` into the `mail-journal` Docker volume with mode `0600` (`docker compose run --rm --no-deps --entrypoint /bin/sh -v "$MEMORY_DATA_DIR/backups/mail-journal:/restore:ro" mail-actions -c 'umask 077 && test ! -e /journal/actions.sqlite-wal && test ! -e /journal/actions.sqlite-shm && install -m 0600 /restore/actions.sqlite /journal/actions.sqlite'`) so replay protection, undo state, and pending relocations are preserved. Restart `mail-actions` afterwards if it was running.
  - Note that attach-mode deployments (`LOCAL_BACKEND=0`) do not run `backup-stager` locally and must invoke a manual snapshot or host timer against `mail-actions` (`POST /backup`).
- Restore `status/` if present from host backups, and confirm `secrets.json` and any other worker-specific settings files are in place before starting the workers.
- Restore any local document or Obsidian source trees before starting the workers.
- If `MEMORY_INGEST_DIR` is backed by remote mounts such as OneDrive or rclone, restore their configs and start those mount stacks before the Memory Hub workers.
- If external sources are remote, reconnect credentials and let the workers resync.
- If the backup repository is Kopia or another host-level backup target, make sure it includes MEMORY_DATA_DIR, `${MEMORY_MAIL_CONFIG}` (if `compose.mail.yml` is enabled), /etc/docker/daemon.json, /etc/fuse.conf if relevant, any local source subtrees you want to preserve, and the stack restore helper script. Running `make init` installs `.kopiaignore` inside `MEMORY_DATA_DIR` (so exclusions apply whether Kopia snapshots `MEMORY_DATA_DIR` directly or an ancestor directory) and never modifies parent-directory `.kopiaignore` files; if a legacy parent `.kopiaignore` still contains `memory-hub/postgres/**`, `make init` leaves it untouched and prints an informational notice. The remote source-mount configs live under MEMORY_DATA_DIR. Do not include tertiary source mirrors like Obsidian here unless you explicitly want them on this host backup too.

Validation:
- Run `docker compose config` or `make up` and make sure the stack resolves cleanly.
- Verify `GET /health` on the backend at port 3111.
- Verify authenticated `GET /ready` on the gateway at port 3112. Use `GET /health` for liveness.
- Verify `GET /v1/queue-status` through the gateway with the gateway token.
- Verify worker status snapshots in MEMORY_DATA_DIR/status.
- Verify the dashboard build with `npm run check` in dashboard/.
- Confirm that no live secrets were committed.

Operational checklist:
- If setting up from scratch, run `cp .env.example .env`, edit it, then `make init`.
- If you only need the attach mode, do not start local Postgres or Ollama.
- If the dashboard is deployed behind a reverse proxy, use MEMORY_PUBLIC_ORIGIN instead of hardcoding a domain.
- If the user asks for a future reindex or bulk embedding run, use the embedding worker rather than a one-off migration script.
```

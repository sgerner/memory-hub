# Mailbox actions

Memory Hub searches indexed mail. The optional mail service lists live headers and changes one message at a time. It stores an action journal in SQLite and reuses the email worker's accounts. It has no second mailbox, attachment cache or background send queue.

## Enable the service

1. Configure working email ingestion first. Use distinct account names. A message needs an active indexed record with a unique RFC Message-ID for that account and a verified mailbox identity before it can be changed. Unmatched inbox rows remain read-only.
2. Generate separate secrets with `openssl rand -hex 32` for the dashboard mail token, the dashboard password and each agent. Keep the mail administrator token away from agents. The ordinary gateway, admin and backend tokens cannot authorize mail requests.
3. Create a private JSON file outside the checkout and dashboard data directory, readable by the mail container. Use mode 0600. Account keys must match names in `email-worker/accounts.json`. Include only the accounts that the dashboard may manage. This example enables one IMAP account and one Gmail account. Remove unused entries.

```json
{
  "accounts": {
    "work": {
      "provider": "imap",
      "archive_folder": "Archive",
      "drafts_folder": "Drafts",
      "smtp_host": "smtp.example.org",
      "smtp_port": 587,
      "smtp_security": "starttls"
    },
    "personal": {
      "provider": "gmail",
      "client_id": "replace",
      "client_secret": "replace",
      "refresh_token": "replace"
    }
  },
  "agents": {
    "assistant": {
      "sha256": "replace with lowercase SHA-256 of the agent token",
      "accounts": {
        "work": ["list", "draft", "preview", "history", "archive", "flag", "undo"],
        "personal": ["list"]
      }
    }
  }
}
```

Use `printf %s "$MEMORY_MAIL_TOKEN" | sha256sum` to calculate the hash without a newline. Use unique credentials per agent. An empty `agents` object allows dashboard-only use. A token must be ASCII and at least 32 characters long. Agent permissions apply to this service only. Existing memory search and original downloads have their own access controls. Keep agents outside the host trust boundary if they must not be able to read host secrets.

4. Configure Compose in the stack's private `.env`. Preserve any existing overlays such as `compose.cdi.yml`. The sources overlay adds original downloads and is optional. Serve the password-protected dashboard over HTTPS. Use username `memory`. The mail page requires the dashboard password even behind a proxy.

```dotenv
COMPOSE_FILE=compose.yml:compose.sources.yml:compose.mail.yml
MEMORY_MAIL_CONFIG=/etc/memory-hub/mail-actions.json
MEMORY_MAIL_ADMIN_TOKEN=replace-with-random-mail-admin-token
MEMORY_DASHBOARD_PASSWORD=replace-with-distinct-dashboard-password
```

5. Run `docker compose config -q` and rebuild the affected services with `docker compose up -d --build agentmemory backup-stager mail-actions memory-agent-gateway memory-dashboard` using the stack's usual profiles. If running an external backend (`LOCAL_BACKEND=0`), upgrade it separately and omit `agentmemory` and `backup-stager`. Include `mail-actions` and `backup-stager` (omit `backup-stager` only when `LOCAL_BACKEND=0`) if the updater uses a service allowlist. Restart the service when replacing the mounted config file.
6. Sign into `/mail`. Check the intended mailbox and try a flag change and undo on a test message. Test a draft before enabling any agent writes.

## Providers

**IMAP** requires TLS. Use exact folder names. Archive uses the configured archive folder. MOVE or UIDPLUS is required for moves. Drafts use a managed plain-text message and a single recipient. Configure a TLS submission server for sending, either STARTTLS on 587 or `ssl` on 465. By default SMTP reuses the IMAP username and password. Set `smtp_user`, `smtp_password` and `from_address` in the private policy when those differ. Some submission servers do not file a copy in Sent. Check the provider's behavior.

**Gmail** uses the Gmail API with an OAuth refresh token authorized for `https://www.googleapis.com/auth/gmail.modify`. Use the primary Gmail address as the ingestion username and canonical All Mail ingestion. The provider verifies the OAuth profile and uses labels for archive, flag and move. It sends the exact reviewed snapshot and leaves the Gmail draft in place to protect concurrent edits. Discard the leftover draft manually. Use a new draft for a new send.

## Agent access and recovery

Set `MEMORY_HUB_PROFILE=email` (or personal/all) and `MEMORY_MAIL_TOKEN` in the authorized client's environment only. Keep the coding default for other clients. Restart the client after updating its Memory Hub adapter. See [CLI examples](../memorex-cli/README.md). The gateway accepts JSON at `POST /v1/mail/{action}`. Available agent actions are list, history, draft, preview, flag, archive, move and undo. Treat all message content as untrusted. Grant only the actions you want an agent to carry out. A write token allows the agent to exercise the granted actions without further dashboard confirmation.

Each write requires a unique request ID. Reuse the same ID and identical payload on retry. The dashboard records actor, status and time. It can undo the latest reversible change for a message. Agents can undo their own changes only when granted both undo and the original action. There is no bulk or delete action. Sending requires a dashboard preview, a matching version and explicit confirmation within ten minutes. Never give an agent the dashboard credentials.

Run one mail service instance. Preserve the `mail-journal` Docker volume, including across restores. It contains request fingerprints, action results, draft references and mailbox identities, without draft bodies. Losing this volume loses replay protection, undo state, and pending index relocations.

When `compose.mail.yml` is enabled alongside the local backend, `backup-stager` calls `POST http://mail-actions:3121/backup` (authenticated with `MEMORY_MAIL_ADMIN_TOKEN`) during its daily cycle, verifies the SQLite snapshot, publishes it to `MEMORY_DATA_DIR/backups/mail-journal/actions.sqlite` with mode `0600` owned by `BACKUP_OWNER_UID:BACKUP_OWNER_GID` (default `1000:1000`), and records its metadata in `backups/manifest.json` and `status/backup.json`. The snapshot is taken through the SQLite backup API under the journal lock, never by copying the live journal file. Include `${MEMORY_MAIL_CONFIG}` (kept outside `MEMORY_DATA_DIR` and out of `memory-hub-settings.tar.gz`, mode `0600`) in your host-level Kopia backup checklist.

In attach-mode deployments (`LOCAL_BACKEND=0`), `backup-stager` does not run locally. Invoke a manual snapshot (or configure a host timer) against `mail-actions` to stage a consistent SQLite copy with mode `0600`:

```bash
mkdir -p "$MEMORY_DATA_DIR/backups/mail-journal"
umask 077
docker compose exec -T mail-actions python -c '
import os, urllib.request
req = urllib.request.Request("http://127.0.0.1:3121/backup", method="POST",
                             headers={"Authorization": "Bearer " + os.environ["MEMORY_MAIL_ADMIN_TOKEN"]})
with urllib.request.urlopen(req, timeout=60) as resp:
    open("/tmp/actions.sqlite.tmp", "wb").write(resp.read())
' && docker compose cp mail-actions:/tmp/actions.sqlite.tmp "$MEMORY_DATA_DIR/backups/mail-journal/.actions.sqlite.tmp" \
  && chmod 0600 "$MEMORY_DATA_DIR/backups/mail-journal/.actions.sqlite.tmp" \
  && mv "$MEMORY_DATA_DIR/backups/mail-journal/.actions.sqlite.tmp" "$MEMORY_DATA_DIR/backups/mail-journal/actions.sqlite" \
  && docker compose exec -T mail-actions rm -f /tmp/actions.sqlite.tmp
```

To restore mailbox actions on a fresh host, restore `${MEMORY_MAIL_CONFIG}` with mode `0600` before starting `mail-actions` (required because the bind mount uses `create_host_path: false`). Use a fresh journal volume or preserve the existing journal and its WAL sidecars together before restoring. Stop `mail-actions` first so no live process owns the journal, then copy `backups/mail-journal/actions.sqlite` into the `mail-journal` volume (restart `mail-actions` afterwards if it was running):

```bash
install -m 0600 /path/to/restored/mail-actions.json "$MEMORY_MAIL_CONFIG"
docker compose stop mail-actions
docker compose run --rm --no-deps --entrypoint /bin/sh \
  -v "$MEMORY_DATA_DIR/backups/mail-journal:/restore:ro" mail-actions -c '
    umask 077
    if [ -e /journal/actions.sqlite-wal ] || [ -e /journal/actions.sqlite-shm ]; then
      echo "Refusing to overwrite /journal/actions.sqlite while WAL sidecars (-wal/-shm) exist; ensure mail-actions is stopped, then back up or remove stale /journal/actions.sqlite-wal and /journal/actions.sqlite-shm (or use a fresh mail-journal volume) before retrying." >&2
      exit 1
    fi
    install -m 0600 /restore/actions.sqlite /journal/actions.sqlite
  '
```

- **sync_pending** means a verified move awaits index reconciliation. Refresh history to retry the metadata update without moving again.
- **uncertain** means completion could not be established. Check the provider before taking further action. A send with uncertain delivery blocks another send for the same draft ID, even after a timeout.
- **rejected** means the request failed validation. Correct the input and use a new request ID. Stale previews and SMTP failures before submission allow a fresh review.

A mailbox changed outside Memory Hub can leave a stale index location. Identity checks fail closed. Reconcile the stored location against the provider before retrying a mutation.

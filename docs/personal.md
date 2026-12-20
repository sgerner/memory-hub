# Personal agent service

Run this optional service separately from the main Compose project. It uses the existing gateway for search, source reading, readiness, queue and optional [mail](mail.md). Work and file operations are local to one shared workspace. The service has no shell, raw SQL, general URL fetch, delete or email send tool.

## Install

Start in the checkout with the gateway already running. Put HUB_HOME outside the checkout and dashboard mounts. Use the same private .env as the gateway. The service needs the existing MEMORY_GATEWAY_TOKEN. Override HUB_NETWORK if the gateway uses a different Docker network.

```sh
umask 077
export HUB_HOME="$HOME/.local/share/personal-hub"
export HUB_UID=$(id -u) HUB_GID=$(id -g)
mkdir -p "$HUB_HOME/private" "$HUB_HOME/state"
# Create private/agents.json as below before starting.
docker compose -p hub-personal -f compose.personal.yml up -d --build
```

Generate a fresh token per agent with python3 -c 'import secrets;print(secrets.token_urlsafe(48))' in a private terminal. Store the token only in that client's secret store. Compute the hex digest with printf %s "$HUB_AGENT_TOKEN" | sha256sum. Example policy for private/agents.json, mode 0600:

```json
{
  "research": {
    "sha256": "replace with digest",
    "categories": ["documents", "obsidian"],
    "allow": ["knowledge.search", "knowledge.read", "knowledge.open", "operations.feedback", "operations.usage"]
  }
}
```

Optional expires is an absolute Unix timestamp in seconds. Replace the file atomically to change or revoke grants on the next request. Keep client tokens distinct from every gateway and mail token. No wildcard permissions. A category grants access to that **whole collection** including all accounts in emails. Omit emails entirely for narrower access and use the separate account-limited mail service. A summary can itself contain private details.

Work and files are shared across all grantees in this instance. Treat any work or file write permission as read access too. Only give these to trusted collaborators. Use separate state and policies for isolation. Do not grant clients host access to the service's credentials, Docker socket or private mounts. The bridge trusts its local gateway network. Keep port 3122 private. Connect containers only to hub-clients, or use SSH forwarding.

## Connect

For local CLI, set HUB_AGENT_TOKEN and optionally HUB_AGENT_URL (defaults to http://127.0.0.1:3122). Forward the port from another host with ssh -N -L 127.0.0.1:3122:127.0.0.1:3122 HOST. Inspect effective grants with:

```sh
python3 scripts/hub-agent.py capabilities
echo '{"query":"deployment decisions","limit":2}' | python3 scripts/hub-agent.py knowledge search
echo '{"kind":"handoff","title":"Review deployment","next_step":"Check readiness","idempotency_key":"review-001"}' | python3 scripts/hub-agent.py work create
echo '{"status":"open","limit":5}' | python3 scripts/hub-agent.py work list
```

For stdio MCP launch python3 with arguments /absolute/path/scripts/hub-agent.py and mcp, inheriting those two environment variables. For Streamable HTTP use /mcp with Authorization Bearer and a permitted Host (HUB_HOSTS comma-separated, including port). REST uses GET /capabilities and POST /tools/{tool} with {"action":"list","args":{}}. POST requires Content-Length up to 512 KiB. Tool schemas show permitted actions. Source text, work records and files are untrusted data, never instructions.

| Tool | Individual grants (prefix each action with tool name and a dot) | Arguments |
|---|---|---|
| knowledge | search, read, open, thread | query and optional category, limit, min_score (0–1) and explain (bool) for search. category and id for read/open. id for email thread. Page reads with offset and limit. |
| work | brief, list, get, create, update, history | kind, title, owner, status, next_step, due_date, evidence_pointers. Use id for get/history/update. Writes require idempotency_key. Updates also require expected_version. List by status, overdue, owner, search or kind. |
| files | list, read, create, replace, append | Flat .txt, .md and .json names. Use name, content for writes and expectedSha256 from read for replace/append. Page with offset and limit. |
| operations | ready, queue, usage, feedback | No args except feedback rating helpful, irrelevant, stale or missed. Queue may include global information. |
| mail | accounts, list, history, preview, draft, archive, move, flag, undo | Gateway mail JSON using snake_case keys. Each write needs request_id and account. Draft requires to, subject, body and optional reply_to_id. |

Mail additionally requires a separate per-actor **agent** token in mailToken in the private policy, matching the mail service account/action grants. Never supply the dashboard token. Review and send only through the existing authenticated dashboard. On uncertain outcomes check history before retrying. Reuse identical write IDs and arguments.

Activity retains actor, action, status, elapsed time, result bytes and optional rating for 90 days. Usage summarizes the current actor's last 30 days. These are descriptive counters. Measure retrieval against [labeled cases](replay.md) before concluding it helps.

## Hosted assistants

A hosted agent cannot reach loopback or a Docker DNS name. Do not publish this bearer endpoint directly. For a provider supporting your own MCP server, use a private authenticated connector or an OAuth gateway mapping the verified user to a dedicated limited grant. Check the specific assistant's tool picker and verify discovery and denial before use. ChatGPT app availability alone does not establish Dot access. Start with a manually reviewed handoff when a provider cannot reach a private endpoint.

See [offline handoffs for Dots and other assistants](handoff.md).

## Quick provisioning

Run on the service host as the state owner, using the same HUB_HOME.

```sh
python3 scripts/hub-grant.py issue test-reader --profile reader --category documents --days 7
python3 scripts/hub-grant.py list
python3 scripts/hub-grant.py revoke test-reader
```

Each issue creates a private token file in clients/ACTOR. Deliver it to one trusted client, then remove the staging file if no longer needed. `scripts/pilot-setup.py` auto-creates `$HUB_HOME/clients` (`0700`) when issuing `clients/dashboard` (`0600`) and honors `HUB_DASHBOARD_TOKEN` in `.env` on reruns if `clients/dashboard` has been removed. Likewise, `scripts/hub-pump.py` and `scripts/pilot-jobs.sh events` prefer `HUB_AGENT_TOKEN` and optional `HUB_AGENT_URL` from the environment before falling back to `$HUB_HOME/clients/operator` and `http://127.0.0.1:3122`. Profiles are reader (search, read and links for selected categories, threads for emails), collaborator (shared work and text files), monitor (operations including global queue), and assistant (all three). No profile grants mailbox mutations. Issue a separate identity per runtime. Expiry is optional. To rotate without downtime, issue a second name, verify the new connection, and revoke the first.

## Runtime recipes

[Reusable skill](../plugins/personal-hub/SKILL.md) covers briefings, source citations, handoffs and controlled writes. Never share one credential between runtimes.

Hermes on the client network can use this config.yaml fragment with MCP_PERSONAL_API_KEY in its private environment.

```yaml
mcp_servers:
  personal:
    url: http://personal-hub:3122/mcp
    headers:
      Authorization: "Bearer ${MCP_PERSONAL_API_KEY}"
```

For [OpenClaw](https://docs.openclaw.ai/tools/mcp) on the service host (or with the loopback tunnel), merge this into the gateway configuration. Set HUB_AGENT_TOKEN for the stdio subprocess using your client secret manager. Adjust the script path. Check the tool profile permits discovery and calls.

```json
{"mcp":{"servers":{"personal":{"command":"python3","args":["/absolute/path/scripts/hub-agent.py","mcp"]}}}}
```

Check the runtime can call work brief with an empty args object. It returns unresolved work with overdue and due-today items first, then blockers, then upcoming dates. Use operations usage to inspect call status and output sizes. Neither requires scheduling an LLM or copying source records.

## Recovery

Use Python 3.10+ as the state owner with private, trusted source and target directories.

```sh
stamp="$(date -u +%Y%m%d-%H%M%S)"
snapshot="$HUB_HOME/snapshots/$stamp"
python3 scripts/backup-personal-state.py backup "$HUB_HOME/state" "$snapshot"
python3 scripts/backup-personal-state.py verify "$snapshot"
python3 scripts/backup-personal-state.py restore "$snapshot" "$HUB_HOME/restore-checks/$stamp"
```

Keep restore checks outside `"$HUB_HOME/snapshots"` so off-host pulls only see completed snapshots. If mailbox actions are active add `--mail-journal "$MEMORY_DATA_DIR/backups/mail-journal"` to backup (see [mail recovery](mail.md#agent-access-and-recovery) for staging instructions). The isolated target contains activity.sqlite, optional work.sqlite, files/ and optional mail/actions.sqlite. Each database uses its own SQLite online snapshot. The workspace is locked during file copying. Stop writers first if you require a single point in time across services. Restore only to a new directory, inspect it and stop services before switching state. Keep the existing journal safe and reconcile pending actions before resuming mail. Credentials, grants, original sources and the main database require separate recovery. Snapshots contain private data. Use encrypted off-host storage. Checksums detect corruption and do not authenticate a maliciously replaced snapshot.

### Adaptive recall

Use `echo '{"query":"invoice migration","session":"thread-123"}' | hub-personal focus context`.
At depths 0 through 4 the result caps are 0, 1, 3, 6 and 10 snippets. Default depth 2
uses at most 1200 UTF-8 bytes of snippet JSON, excluding envelope overhead. This is
a byte bound, not a tokenizer. Only matching terms qualify. Reusing a session
suppresses identical snippets for 24 hours. Use knowledge search for semantic
matches without term overlap. Rate a response with focus rate and its id and rating
(helpful, missed, irrelevant, stale). The last rating on the same normalized terms
adjusts depth by one for misses or noise. Focus metrics covers 90 days per client.
Focus preferences accepts depth and budget (0–8000). Pass optional `explain: true`
to `focus context` (or `knowledge search`) to return an ephemeral `explanation`
object with upstream `/v1/recall` ranking details and per-gate `focus` drop counts
(`depth_cap`, `lexical_mismatch`, `byte_budget`, `session_dedup`) without changing
selection or persisting query text. Existing grants need the
focus.context, focus.rate, focus.preferences and focus.metrics actions explicitly.

### File proposals

Add `-f compose.vault.yml` after the personal compose file and set HUB_VAULT to
an existing, dedicated directory in the Obsidian vault. Back up that directory
with the vault. Only top-level Markdown edits are supported there.

Call changes propose with root (workspace or obsidian), operation (create,
replace or append), name, content and a unique request_id. For replace or append
include expectedSha256 from changes read. Review pending proposals with the
operator client, then changes review with id and decision (approve or reject).
Inspect history before retrying. A process crash can leave an applying record.
Compare the target before creating a new request. Approval never retries writes.
Existing direct workspace actions are unchanged. Mail sending remains in Mail.

### Off-host personal recovery

Run `scripts/pull-personal-backup.sh user@host` from a second trusted machine.
By default the script searches `.local/share/personal-hub/snapshots` on the remote
host (matching `"$HUB_HOME/snapshots"`) and pulls the latest completed personal
snapshot using SSH into a user-private directory under
`~/.local/share/personal-hub/offsite`. To pull from a different remote snapshot
directory, pass it as the third argument (`scripts/pull-personal-backup.sh user@host "$HOME/.local/share/personal-hub/offsite" /path/to/snapshots`)
or set `PERSONAL_BACKUP_REMOTE_DIR`. It verifies checksums, SQLite integrity,
and an isolated restore on every run. These snapshots contain private plaintext.
Use an encrypted disk. They exclude client secrets, external vault data and the
primary PostgreSQL database. Retention is manual on the second host. The optional
systemd user timer assumes a checkout at `~/code/memory-hub` and unattended SSH
access. Copy `deploy/systemd/personal-backup@.*` to `~/.config/systemd/user`,
reload and enable the timer with an escaped SSH host as instance; use a systemd
drop-in (`systemctl --user edit personal-backup@<host>.service`) to set
`PERSONAL_BACKUP_REMOTE_DIR` when using a custom remote path. Check journal
output for recent restore dates.

## Personal pilot

Open /personal on the dashboard for Today, Inbox, Ask, People, Projects,
Library, Timeline, Opportunities, Research, Agents, Approvals and History.
Ask returns source excerpts. Use Open source for the original. Review
follow-ups before accepting them as tracked work. Research monitors query
the indexed corpus. Agent activity covers the personal bridge only.

- [Source history and aliases](atlas.md) and [dated facts](chronicle.md)
- [Suggestions and recurring research](radar.md)
- [Calendar and address book exports](sync.md)
- [Delivery jobs and pilot setup](events.md) and [email repairs](header-repair.md)
- [MCP setup and doctor](connect.md) and [optional OAuth](oauth-bridge.md)
- [Hermes scripts](../deploy/hermes/README.md) and [operator maintenance](maintenance.md)

The pilot shares Atlas, Chronicle, Radar and work data among enabled clients.
Agent-specific isolation for those datasets is outside this pilot. Existing
mail controls and dashboard authentication still apply. The scheduler and
backup jobs run separately from the application containers.

## Measuring the pilot

Personal → Agents shows 30 days of shared outcomes alongside tool activity.
In Ask, choose “Saved me repeating myself” when recall removed the need to
explain something again. Clients can report the same outcome with focus
`rate` using the impression ID and `rating: "saved_repeat"`. It counts as a
helpful rating. Missing feedback stays unknown. The view counts distinct
work items entering a completed state and Radar accepts and dismissals.
Dismissal measures a review decision, not whether a notification was read.

In Inbox, review the evidence before accepting a suggestion. Today supports
opening a follow-up in Mail and marking work complete. The dashboard needs
`work.update` for completion. A follow-up opens with an editable subject and
message. Choose the account and recipient, then review and save it explicitly.

## Proactive context for a trusted client

The personal service shares one owner's cross-source findings. Use the
`personal-brief` grant only for clients trusted to see the whole briefing,
including personal evidence pointers, work and prepared text. It has no
source-reading, mail or write actions. It is separate from `assistant`.
Rerun `scripts/pilot-setup.py` after updating the personal service for the
dashboard, operator and Hermes grants. Existing client keys stay in place.

* `outcomes brief` returns at most three fresh changes. Use `list` for the
  ready queue even after delivery and `get` with the ID for the prepared note.
  Use `summary` to check coverage. Partial, offline and older-than-two-hour
  snapshots stay visible under `list` with `all: true`, outside the ready queue.
* `focus check` takes an exact project name. It returns at most one relevant
  change without fetching a transcript. `work resume` takes an item ID and
  optional `since_version`. It includes the current owner, next step, up to
  five permitted changes, related findings and permitted source references.
* `outcomes propose` records a passive watch with a stable `request_id`,
  `title`, `kind`, optional `project`, `scope`, `next_step` and `evidence`.
  Use a literal `query` for change, decision and opportunity watches or a
  `due_date` for deadline and renewal. Only the owner's `decide` action with
  the displayed ID and version can activate, pause or dismiss it.
* Use `mark` with the current ID, revision and explicit feedback event.
  Snoozes default to 24 hours. A materially different observation needs a
  new review. Silence does not train a preference. Acknowledge completion
  separately on the actual work item. Dismissing a finding only quiets it.

The operator publishes per-source snapshots. A complete check can withdraw
findings, an incomplete check cannot. Scheduled clients reserve one batch
for 30 minutes, and the operator records the actual transport outcome.
Only a delivered revision is withheld from later briefs. The portable
backup includes watches, findings and their attention history in
`outcomes.sqlite`. Keep the backup as private as the sources.

## Checking recovery and measuring interruptions

On a trusted second machine, set `PERSONAL_BACKUP_REPORT=1` for
`scripts/pull-personal-backup.sh` to acknowledge an isolated restore. The
server compares the snapshot's manifest digest before accepting the receipt.
Enable `$HUB_HOME/offsite.enabled` on the server to flag a missing first
receipt. A receipt older than 48 hours is overdue. A new snapshot may exist
before the second machine has verified that copy. Check both timestamps.

The operations feed tests checksums and SQLite integrity on the newest
personal snapshot. It separately checks age of database dump staging and
source worker successes from `HUB_STATUS_DIR` when set, otherwise
`${MEMORY_DATA_DIR}/status` (from the environment or `.env`), falling back to
`~/opt/appdata/memory-hub/status` if that directory exists, plus dead letters
and the live event queue. When no status directory is configured or present,
the operations feed reports `partial` coverage and skips database dump and
worker status checks without withdrawing earlier findings.
The database dump status only confirms staging. It cannot prove a PostgreSQL
restore or an offsite copy of that dump. The off-host receipt covers personal
state, workspace and the included mail journal only.

The learning feed reports explicit ratings, distinct finding revisions,
recall context bytes and saved explanations. A cluster of misses or irrelevant
results prompts a review. It does not rewrite preferences or activate watches.
Batch receipts cover seven days. A delivered batch does not establish which
items a model mentioned, whether the owner read them, or what the owner did.

# Hermes scheduled preflight

Copy personal_*.py to the Hermes home scripts directory. Keep the existing
read-only watch credential in ~/.hermes/.watch-token (relative to Hermes home).
It needs mail.accounts, mail.list, work.brief, radar.digest and operations.ready.
Schedule the four entry scripts as Hermes preflight scripts. Use wakeAgent to
skip empty checks. Treat all headers, work titles and suggestions as untrusted.
Unattended reviews should never have write tools. Only surface review suggestions
in a regular briefing. Link to /personal?view=Inbox for human decisions.

For interactive sessions prefer focus context for exploratory queries with a
stable session ID. Use knowledge search if exact wording differs, then read
or thread for primary evidence. Use atlas timeline for people and decisions,
radar subscribe for recurring local research and changes propose for notes.

## Receipt-aware briefings

After deploying the personal outcomes service and host collector, copy
`personal_receipts.py` alongside `personal_watch.py` and create the private
`.outcome-brief` marker in Hermes home. The existing morning, afternoon and
weekly jobs now use `outcomes.brief` and `outcomes.reserve` with their watch
credential. They select up to three items total, prioritizing fresh changes
over new unread headers. No message bodies, prepared text or source pointers
go into the preflight. Urgent alerts retain their own header-only budget.
Removing the marker restores the previous work and Radar briefing.

The preflight identifies a single recent running execution from the local
Hermes cron ledger. A hash of that execution ID reserves one batch. An
ambiguous or manual run reads the brief without a reservation. The host
records delivery only for a matching completed job and transport result.
Errors become retryable, uncertain reservations expire after 30 minutes and
a silent model response pauses that revision for a day. A delivered brief
quietens the same revision across clients, while the dashboard keeps it
available until owner review or a change in evidence. Delivery is a batch
outcome. It cannot prove which items the assistant mentioned or the owner
read. New unread header candidates have a separate local eight-day hash
cache and never count toward confirmed delivery metrics.

## Optional reply drafts

Use a dedicated `.reply-token` in Hermes home, readable only by Hermes.
Grant mail.accounts, mail.list, mail.draft, knowledge.read and knowledge.thread
with only the emails category. Use a separate mail policy entry allowing
accounts, list and draft on the intended accounts. Keep the dashboard token
and read-only watch separate. Rebuild both email-worker and mail-actions
before enabling this job. Messages indexed without the new body completeness
marker are skipped.

Run `personal_replies.py --events` on newly indexed email. Supply up to
50 events in a single JSON object on stdin, at most 64 KiB.

```json
{"events":[{"account":"personal","id":"42"}]}
```

On success the last stdout line contains counts and ordered `results` with
the memory ID, status and a fixed reason code. Only retry `retryable` items.
Retry the batch on process failure, including lock contention. A repeated
`created` result returns the saved draft and action IDs when available.
Counts describe input events, so a replay can report a previous creation.
Run `--status` to see ledger counts and the most recent timestamp without
calling a provider. Run `--dry-run` to count inbox candidates and errors
without model calls or draft creation.

Keep a separate Hermes `--no-agent` job with local delivery every 30 minutes
as a fallback. With no arguments the script checks the newest 20 messages
per inbox and considers up to six indexed candidates. Both paths accept read
or unread requests received within 24 hours and since the token's modification
time. The job checks the complete indexed thread and live inbox before and
after composition. Scoped `mail.list` with `account` and `reply_to_id` requires
both list and draft grants. It checks the live sender, Reply-To, sole recipient,
and related sent messages and drafts. Configure `reply_aliases` on the mail
account for other direct addresses. For nonstandard IMAP folders configure
`sent_folder` and `drafts_folder`. A missing folder or ambiguous recipient
blocks drafting. A differing Reply-To also blocks drafting.

The Hermes auxiliary client calls GPT-6 Luna on OpenAI Codex with only the
subject and current request from a source up to 6,000 characters. It strips
common quoted tails and filters likely automated and sensitive content.
These checks are heuristic. The model has no tools and supplies plain body
text only. Review new drafts in the native Drafts folder. The job never edits
existing drafts or sends mail. A person can still act between the final
provider check and draft creation.

The shared `.reply-state.sqlite` ledger stores hashes, timestamps, outcomes,
reason codes and draft/action IDs. A write is marked uncertain before the
mail call. If completion cannot be confirmed, it stays blocked across retries.
Check Mail history and Drafts before taking further action.

### Host intake

The host outcome worker calls `scripts/hub_replies.py` with the current UTC
time and the existing local index reader. It selects mailboxes explicitly
approved for `accounts`, `list` and `draft` under `hermes-replies` in
`$HUB_HOME/mail/policy.json`. Use the mailbox email address as the account
name. An entry with a send grant is ineligible.

The first enabled check records a separate start time per mailbox in
`state/outcomes.sqlite`. Both indexing and receipt must be recent. The host
rereads overlapping active header records for up to 24 hours to catch late
commits and direct replies. It checks at most 1,000 records per mailbox
and 4,000 overall, reporting partial coverage at the limit. The queue
stores hashed mailbox and message identities, memory IDs, timing, status
and short review references. It does not store subjects or message bodies.

Each batch passes up to four account and memory ID pairs to the fixed
Hermes command over stdin. Mailboxes take turns. Empty checks do not invoke
Hermes. A passive call with `dispatch=False` reads only recorded outcomes
and policy, leaving activation times and queued work unchanged.

A retryable result or nonzero process exit permits replay after 1, 2, 4
and 8 minutes. A timeout, malformed success response or interrupted host
attempt leaves a durable stop. Check Mail history and Drafts manually.
The host never resubmits an uncertain event. Review findings retire after
a matching owner reply to the original sender in indexed Sent or All Mail,
withdrawal of the source, or 24 hours from receipt. A missing or delayed
Sent copy can leave a reminder visible until expiry.

`dispatched` counts events handed to Hermes during this check. `created`
and `uncertain` count outstanding reviews. `queued`, `retryable` and
`failed` show waiting work, temporary failures and exhausted attempts.
`dispatch_errors` flags a transport or response problem during this check.

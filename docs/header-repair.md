# Legacy email header repair

`email-worker/backfill_thread_headers.py` adds the RFC threading fields and
`sent_at_epoch` to existing email memories. It only reads IMAP headers; it
never downloads bodies or attachments. Backend writes contain metadata only,
so they do not re-embed message content.

Start with a dry run:

```sh
python email-worker/backfill_thread_headers.py --account ACCOUNT
```

Apply a bounded batch and keep a checkpoint for later batches:

```sh
python email-worker/backfill_thread_headers.py --apply --resume --account ACCOUNT --limit 200
```

Repeat the apply command to continue through older memory IDs. The checkpoint
is stored at `/app/config/header-repair-state.json` in the worker container
(override it with `--state-file` or `HEADER_REPAIR_STATE_PATH`). It is scoped
to the account filter; use the same scope when resuming. If a backend or IMAP
error occurs, the checkpoint does not move, so the unfinished page is retried.
Already repaired rows are skipped on retry. Use `--memory-id ID` for a single
record; this mode does not use a checkpoint.

For each legacy row, the worker selects its recorded mailbox and checks the
UIDVALIDITY epoch before trusting the stored UID. If the epoch is missing or
changed, it searches that folder for the recorded Message-ID and verifies the
header. It repairs the UID and UIDVALIDITY only when exactly one live message
matches. Missing or ambiguous matches are skipped. Before writing, it fetches
the backend row again and confirms the row is still active and its original
account, folder, UID, epoch, and Message-ID have not changed.

Some older rows have no Message-ID. Those rows can be repaired only when the
stored subject, sender, and internal date are all present and exactly match a
single live message. With the same UIDVALIDITY, those three fields are checked
at the stored UID. When the epoch is missing or changed, they are used to
search the folder and every result is checked again from its fetched headers.
UID alone is never accepted for this fallback, and a multiple match is skipped.

Normal ingestion also handles mailbox resets safely: when the backend
deduplicates a new message by account and Message-ID, the worker checks the
existing row and refreshes its IMAP identity and threading metadata in a
metadata-only update. This keeps future mail actions from using an obsolete
UIDVALIDITY/UID pair without creating another memory.

Useful result fields are `scanned`, `eligible`, `would_update`, `updated`,
`skipped`, and `errors`. A dry run reports `would_update`; an apply run reports
both `would_update` and `updated`. A row is skipped when its live Message-ID
cannot be verified or the result would be ambiguous.

On a fresh IMAP epoch the API checks for one active legacy row with no
Message-ID or UIDVALIDITY after ordinary deduplication misses. Account,
folder, UID, sender, subject, internal date and the entire stored document
must match exactly. It adopts the verified identifiers in place without
replacing the body or requesting an embedding. Differing bodies remain
separate for review. Incoming replays take a transaction-scoped identity lock.

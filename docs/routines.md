# Discovering recurring mail handoffs

The host module `scripts/hub_routines.py` proposes routines for review. It reads
mail headers and optionally checks intake. It cannot forward mail, post
transactions, enable a routine or change the source database.

## Inputs and privacy

Call `discover(sql, key=key, mailboxes=mailboxes, routes=routes, lookup=lookup)`
with the JSON-lines SQL reader from `scripts/hub-pump.py`. Offline tests call
`analyze(rows, ...)` with the same options and synthetic header dictionaries.
The clock defaults to `datetime.now(timezone.utc)`. Pass a timezone-aware
`now` to reproduce a run. Dates without an offset are interpreted as UTC.

* `mailboxes` maps explicitly approved account names to the user's bare address
  in each account. An empty mapping reads nothing. The query selects active
  header fields only, with a day of padding for timezone offsets. The host
  applies the exact 90-day window. It treats the mail date as the event time
  and the later of that date and `created_at` as the first observation.
* Keep a persistent, random secret in `key` as bytes. IDs are 128-bit
  HMAC-SHA256 pseudonyms. Rotating the key changes them. Match a proposal
  locally by comparing `mailbox_id(key, account)` and
  `destination_id(key, recipient)` to its two ID fields. Use a bare recipient
  address. Destinations can be compared across mailboxes. Senders, originals,
  forwards and routines are scoped to the mailbox.
* `routes` maps exact `(account, lowercase_destination)` pairs to company IDs.
  Only recurring Farin routes with explicit mappings can reach
  `lookup(company_id, sent_message_ids)`. Keep that callback on the trusted
  host. It receives normalized bare Message-IDs from the sent copies and
  returns a dictionary keyed by those IDs. Neither originals' Message-IDs
  nor mail content are sent to it.
* The result omits addresses, subjects, company IDs and raw Message-IDs.
  Integer source IDs point into `memory_emails`. Treat the report as private
  because those pointers, dates and stable pseudonyms can link records.

## Evidence and review

The matcher recognizes the user's own outgoing mail in Sent folders and
Gmail's canonical `[Gmail]/All Mail`, which also contains incoming messages.
It deduplicates Message-IDs within an account. A forward needs a single
destination and an `Fw:` or `Fwd:` subject. An explicit parent takes priority,
using In-Reply-To or the last References ID. Without a parent, the stripped
subject must identify exactly one previously observed original in that
account. Repeated subjects, missing headers, aliases and localized folder
or subject names can leave forwards unmatched.

Two distinct UTC original dates with matched forwards from the same sender,
mailbox and destination qualify that sender. A proposal groups qualifying
senders for a mailbox and destination. An exact `*-accounting@farin.app`
destination gets `farin_accounting`. A document term in an original subject
selects `document_handoff` for other destinations, with `mail_handoff` as the
fallback. Template labels never authorize lookups.

Reviews cover the latest 30 days. Matched forwards are `observed` until a
lookup supplies a state. `posted`, `pending`, `intake` and `failed` take
precedence in that order across repeat attempts. `missing` requires an
explicit missing result for every attempt. Unavailable, partial or invalid
lookup responses leave intake unknown unless there is affirmative evidence.

An unmatched original requires two prior days of evidence to enter review.
The grace period defaults to 24 hours after first observation. After grace,
`unforwarded` means the scan found no matching forward. It does **not**
establish a missing accounting entry. A truncated input, invalid rows,
ambiguous matching subject or lack of later outgoing mail in that account
leaves the result `unknown`. Even later outbound activity cannot prove full
mailbox synchronization.

## Replay denominators

Replay evaluates every eligible original in the last 30 days, including
cold starts and senders without proposals. For each original, a prediction
uses the preceding 60 days of original dates. Both original and forward
must already have been observed strictly before the evaluated mail date.
Thresholds 1, 2 and 3 count distinct UTC original dates per sender and
destination. Current intake results never train predictions.

Each counter counts originals once, even with multiple destinations.

| Counter | Meaning |
| --- | --- |
| `originals` | Eligible incoming messages |
| `forwarded` | Originals with at least one linked forward |
| `predicted` | Originals with at least one predicted destination |
| `hits` | A predicted destination matched an observed destination |
| `misses` | Forwarded originals without a hit |
| `grace`, `unknowns`, `unconfirmed` | Predictions without a hit, split by observation window and coverage |

Use `hits / forwarded` for observed recall and `hits / predicted` for the
fraction of predictions confirmed so far. Empty denominators are undefined.
Inspect `coverage` before interpreting either number. The host analyzes up
to 25,000 rows, fetching one extra to detect truncation. Reviews also cap at
25,000. A cap sets `truncated`. Counts include skipped rows, ambiguous
forwards and the number of mailboxes with visible outgoing activity.

Run `python3 -m pytest -q scripts/tests/test_hub_routines.py` offline.

## Verify Farin intake without sharing a tenant key

The optional bridge runs on the workstation already logged in to Farin.
`python3 scripts/hub_farin.py --check` reads the local tenant CLI configuration
from `~/.config/wazi/config.json` and issues only a projected GET for the most
recent 31 days of expense documents, up to 1,000 rows. It refuses redirects,
other hosts and oversized or incomplete responses. Use
`python3 scripts/hub_farin.py --push <ssh-host>` for a single refresh after
installing the scripts at `~/opt/stacks/memory-hub` on the personal host.

The payload contains freshly salted keyed digests of the destination and
forwarded Message-ID, coarse states, a timestamp, a collision count and
the matching salt. These pseudonyms can be matched by someone who knows
the originals. Treat the projection as private. The API key, addresses,
company IDs, subjects, files, amounts and raw message IDs stay on the
workstation. The host atomically replaces its private `farin-intake.json`.
A route mapped to different companies is excluded. Only approved mailboxes
with matching routes can be checked. Stale projections expire after 36 hours.

The personal collector groups mailboxes by recurring destination and
proposes one passive watch with example links. The coverage panel reports
the replay and positive match counts before activation. After approval,
the watch groups possible gaps for review. A classification confirms
intake only. Only a posted status confirms posting. An absent reference
is inconclusive, including when the workstation is offline. No forwarding,
submission, payment or retry is performed.

To refresh alongside an existing personal backup, add this optional drop-in
to that host's `personal-backup@` service instance. A failed intake refresh
does not fail or roll back a backup.

```ini
[Service]
ExecStartPost=-/usr/bin/python3 -B %h/code/memory-hub/scripts/hub_farin.py --push %I
```

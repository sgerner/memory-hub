# Change monitors

The host collector in `scripts/hub_signals.py` prepares three review feeds.
It reads the existing Atlas database in SQLite read-only mode. A host can
supply the pump’s SQL reader for indexed Obsidian and GitHub evidence.
The collector never updates the source, runs a suggestion, contacts GitHub
or sends a message.

## Choosing a watch

Only active watches participate. A phrase is literal and case-insensitive.
It is never executed as a query or regular expression. Scope restricts the
source category and an optional project matches an attached project name
or repository. The collector uses events after the latest activation and
within 14 days of the check. Paused watches do not accumulate matches.

| Watch kind | Evidence | Review material |
| --- | --- | --- |
| Change | A fresh phrase match | Source excerpt and a plan check |
| Decision | A change cue, indexed file match or linked Chronicle transition | A decision brief, with old and new values when available |
| Opportunity | The watched dependency becomes available | A small experiment with a success and failure path |
| Deadline or renewal | An owner-approved date within 30 days | A submission or renewal checklist |

For example, an active opportunity watch for “Acme Export API” matches
“Acme Export API is now available.” A more recent statement that it is
unavailable blocks the earlier suggestion. The collector keeps the watch
ID and version on each finding so the publisher can reject stale results.

## Evidence without a watch

- A current Chronicle decision can surface a change when it supersedes
  a different value and both versions link to existing sources.
- A note from the past 180 days can identify a parked plan. The collector
  looks for an explicit dependency such as “blocked by Acme Export API”
  and a separate, more recent source reporting that same multiword
  dependency as available. Explicitly different project tags prevent a match.
- An unambiguous ISO date next to a renewal, expiry, payment or deadline
  cue can surface a date review. The collector skips closed items and
  ambiguous dates. Date reviews expire after the listed UTC day.

These rules use English cues. A source excerpt can omit a later correction.
Verify the referenced originals before changing a plan or making a payment.
Routine discovery is separate.

## Coverage and replay

Call `collect(home, watches, now=aware_utc_time, sql=reader)` with the hub
home directory. Each returned snapshot contains a feed, coverage state,
reason, integer metrics and at most 500 findings. A failed or incomplete
read marks affected coverage offline or partial, preserving prior findings.
A repeated observation uses a stable key and a content revision. Refresh
time and duplicate evidence IDs alone do not change the revision.

The collector reads up to 20,000 recent Atlas entries per category and
1,000 indexed rows per requested worker. It uses source dates, Obsidian
file modification times, GitHub discussion timestamps or file creation
times. A database maintenance timestamp cannot establish a new change.
An older file edited in place without a reliable change timestamp may be
missed. File matches require the GitHub worker’s repository and path
metadata and an exact Git blob ID match against the indexed content.
The worker indexes the default branch. This check verifies the indexed
copy only. Truncated files, tests, fixtures and examples are skipped.
Mail matching uses current body lines and skips common quote boundaries.
Calendar and contacts participate when they exist in Atlas.

Run the synthetic replay from the repository root with
`python -m pytest scripts/tests/test_hub_signals.py`.

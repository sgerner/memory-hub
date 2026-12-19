# Reviewing commitments in Today

The host collector in `scripts/hub_commitments.py` returns two snapshots for
the Outcomes publisher. Call `collect(home, now=clock)` with a timezone-aware
datetime and the hub home directory. The host runner provides
`agent-gateway` on the Python import path. No network connection is needed.

The collector opens `state/work.sqlite` and `state/radar.sqlite` in read-only
transactions. A missing store stays missing. Each snapshot is consistent
within its own database. The two stores can advance independently. The next
scan reconciles changes made between reads.

## Tracked work

The work feed uses the tracked work ID as its key and links to the source
records. It omits terminal items and routine status updates. Accepted Radar
cards are compared with the revision stored when the person accepted them.
A new copy of the same evidence does not warrant a review by itself.

| Priority | Reason to review |
| --- | --- |
| 5 | A possible cancellation, overdue work or blocked work due today |
| 4 | A possible completion, a proposed date different from the tracked date or work due today |
| 3 | Blocked work without a nearer deadline |

A linked amendment takes precedence over the ordinary date reminder.
The displayed due date remains the one on the trusted work item. Check the
source before changing work. Agreeing with a corrected date in the work
register clears the discrepancy. Marking an update done in Outcomes only
acknowledges that update.

Dates use the work register's calendar date and the current UTC day.
A transition from due today to overdue can resurface a reminder. Another
day overdue, an unrelated edit or a repeated copy does not change its
revision.

## Pending Radar suggestions

Priority 2 suggestions are limited to recent, scoped email evidence for
an explicit promise or a direct request with a date. The source event must
be within the last seven days. A newly imported old message does not qualify.
New scans record whether the source supplied a date. Older records with
identical scan and source times lack that distinction and stay in Inbox.
Code, fixtures, bare TODOs, subscription research and undated imports are
excluded from this feed. The full Radar Inbox is unchanged.

Each review uses the Radar card ID as its key and includes a Radar reference
and source links. Acceptance and dismissal remain explicit Inbox decisions.
A suggestion expires seven days after the source event.

## Coverage

Each feed checks up to 5,000 candidate records and returns up to 500 items.
Truncation or missing linked evidence coverage produces a partial snapshot.
An unreadable source reports offline. The publisher can withdraw unseen
updates only after a complete scan.

Run the offline tests from the repository root with
`python3 -m pytest -q scripts/tests/test_hub_commitments.py agent-gateway/tests/test_radar.py agent-gateway/tests/test_work_items.py agent-gateway/tests/test_outcomes.py`.

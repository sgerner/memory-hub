# Radar

Radar is a shared pilot for finding possible commitments and follow-ups in
memory text, collecting evidence for human review, and scheduling recurring
research queries. Every actor using the same SQLite file sees the same
candidates and monitors.

## Actions

- **scan** accepts items containing category, id, title, text, and optional URL,
  plus an optional subscription ID. It extracts candidate sentences and records
  source pointers. It accepts at most 100 sources per call, with source text
  limited to 50,000 characters. The response includes scanned, extracted,
  added, and duplicates counts.
- **inbox** returns pending review cards in items, each with an id, kind, title,
  status, and evidence array containing source category, id, title, URL, and
  matching excerpt. review_required tells a client to present the review
  interface; review_action describes the review action and its accept and
  dismiss decisions.
- **review** accepts or dismisses one pending candidate by id. Reviews are
  shared across actors. An accepted candidate can trigger an optional
  application callback before the review commits. A candidate cannot be
  reviewed twice.
- **rules** describes the current extraction rules. Radar recognizes explicit
  first-person plans using common action verbs, follow-up phrases such as
  “circle back” or “touch base,” directed requests such as “Could you review the plan?” and TODO, to-do, or action item labels. These
  are review candidates, not trusted work records.
- **subscribe** creates a recurring research monitor from a query. The default
  interval is seven days; valid intervals are 1–365 days. A new monitor is due
  immediately. A normalized duplicate query returns the existing monitor.
- **subscriptions** lists shared monitors and their ten most recent results.
  Each result is deduplicated by subscription and source, including sources
  that contain no extracted commitments. **unsubscribe** removes a monitor.
- **research** returns due monitors under due, with each monitor's id and query.
  Retrieving due work does not move its schedule. After a successful scan for
  that monitor, pass its subscription ID; that advances the due date. An empty
  items list is a successful check and also advances it. If scanning fails, the
  transaction rolls back and the monitor remains due.
- **digest** summarizes pending review cards and due monitors. It returns items,
  due, and their total counts; it does not consume or reschedule either queue.
- **forget** removes evidence and monitor results from a deleted upstream
  source. Candidates with other evidence remain; candidates with no remaining
  evidence are deleted.

An optional now argument accepts an ISO timestamp or Unix timestamp for
scheduling tests. All returned times are UTC. The database stores extracted
sentences and source pointers rather than the full scanned text. Monitor scan
results retain a bounded excerpt of at most 1,000 characters.

## Priorities and review

Digest returns up to three suggestions, prioritizing corroborating sources,
commitments, time cues, urgency and recency. Similar pending suggestions
share evidence. A suggestion leaves the active list after 30 days. Use
`inbox` with `include_expired: true` and `consolidate: false` to inspect
older and individually stored suggestions. Review by ID remains available.

Hermes preflight remembers a hash of the suggestion ID and evidence count
for seven days. Additional evidence can surface it earlier. This records
preflight selection, not confirmed delivery. Unattended checks never accept
suggestions or create work.

## Live sources and review cards

The pump keeps raw code searchable in Atlas. Only code with
`source_type: github_discussion` (issues and pull requests) enters radar.
The first read or write upgrades the SQLite schema transactionally. It
quarantines unreviewed cards whose only evidence is raw code or recognizable
examples. Issue and pull request titles identify older discussions. The
migration retains evidence and human decisions. It cannot reconstruct
missing sender or quote boundaries from legacy excerpts.

The pump skips historical events, even when a failed batch retries one row
at a time. It skips mail older than 14 days or without a usable date.
Research summaries use `historical: true` to refresh monitor results without
creating suggestions. Mail extraction ignores quoted lines, common reply,
signature and forward delimiters, fenced code, placeholders, examples,
and common automated senders. These are English-language heuristics.

Live scan items include an increasing integer `source_revision` per source.
Repeated and older versions are ignored. Optional `occurred_at` anchors
relative dates in UTC, falling back to scan time. Supported dates include
ISO dates, US month/day/year, today, tomorrow, EOD and weekdays. A bare
weekday includes today and “next Friday” means Friday of the next week.
Unresolved dates stay null.

Matching is scoped by account and thread. The pump passes `account`,
`thread_id`, `references_ids`, `in_reply_to`, `message_id`, `sender`,
`receiver` and `folder` when available. The first available thread identifier
wins in that order, using the first reference as the root. Without a thread,
live events match within one source. Legacy bare scans retain text-based
corroboration. Incoming requests and outgoing promises are mine. Incoming
promises and outgoing requests are waiting on the other person. Sent folders
and a sender matching an email-shaped account identify outgoing mail.

Inbox, digest and review cards carry `direction`, `owner`, `next_step`,
`due_date`, `account`, `thread_id`, `amendment` and an opaque `revision`.
Pass `exclude` to digest as an object mapping IDs to revisions. Matching
cards are skipped before the three-card limit. Counts cover the whole queue.
Changed evidence or an amended action can surface the card again.

A later date for the same action or a matching correction updates the
card. A clear cancellation or completion takes it out of pending review.
An ambiguous “done” leaves multiple open actions unchanged. Replacing a
source can retire pending actions supported only by that source. Human
decisions and review timestamps survive amendments. Local callers use
`radar.accepted_updates(path, ids)` to read current accepted cards by ID.
The amendment is `updated`, `cancelled`, `completed`, or null. The helper
does not run the acceptance callback. Scanning never creates trusted work.

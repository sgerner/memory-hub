# Personal source delivery

On the Compose host, after enabling atlas and radar for operator, run
`python3 scripts/hub-pump.py --install --seed 100 --limit 100`. Installation
reports which category tables had `hub_change_event` and
`hub_change_event_update` installed and which absent tables were skipped. During
upgrades and after restoring a database backup, run
`python3 scripts/hub-pump.py --install --limit 0` to keep `hub_notify()`,
`hub_notify_update()`, the `hub_historical_cat_rev`,
`hub_historical_ready_cat_rev`, and `hub_live_pending_due` indexes, and
`hub_pending` autovacuum settings current without
draining events during maintenance. Once `hub_notify()` and
`hub_notify_update()` are installed, `memorex-api` automatically attaches
`hub_change_event` and `hub_change_event_update` when creating a late
`memory_<category>` table so its first insert enters `hub_pending` as a live
event. If `memorex-api` encounters a partial outbox schema where `hub_notify()`
and `hub_notify_update()` are mismatched, the write still completes and
`memorex-api` logs a warning naming the affected table, missing function, and
`python3 scripts/hub-pump.py --install`. Before draining `hub_pending`,
scheduled `hub-pump.py` (including `scripts/pilot-jobs.sh events`) runs also
reconcile any existing category tables created outside `memorex-api` by
attaching `hub_change_event` and `hub_change_event_update` and queuing existing
active rows as historical entries. Scheduled runs never apply
`scripts/outbox.sql` automatically: if a partial or legacy outbox schema is
detected (for example, `hub_pending` or `hub_notify()` exists while
`hub_notify_update()`, `hub_historical_cat_rev`,
`hub_historical_ready_cat_rev`, `hub_live_pending_due`, or `hub_pending`
autovacuum settings are missing), `hub-pump.py`
prints an error to stderr listing the missing objects and
`python3 scripts/hub-pump.py --install` and exits non-zero so
`scripts/pilot-jobs.sh events` quarantines proactive dispatch via
`hub-proactive.py --pump-failed --no-drafts`. Run
`python3 scripts/hub-pump.py --install --limit 0` to recover; the next
scheduled pump pass reconciles late tables, backfills active rows, and resumes
delivery. Standalone deployments with no outbox objects remain quiet no-ops.
Custom categories in `MEMORY_CATEGORIES` are delivered like the built-in ones.
`hub-pump.py` reads that setting from its environment, then from the project
`.env`, so set it where both Compose and the pump can see it. When either side
attaches triggers to a table that already has rows, those rows are queued as
historical entries. Schedule `python3 scripts/hub-pump.py --limit 100`
each minute under the same account. For non-zero `--limit` runs, `hub-pump.py`
uses `HUB_AGENT_TOKEN` from the environment when set and falls back to
`$HUB_HOME/clients/operator` otherwise; it preserves a non-empty `HUB_AGENT_URL`
override and defaults to `http://127.0.0.1:3122`. Installation requires
PostgreSQL 14+, the memory-db container and the private bridge (defaulting to
loopback).
The seed count is per table, newest first, skipping source tables that do not
exist yet. Seed records populate history without generating follow-ups. An
ordinary edit supersedes a pending seed. Metadata columns added later via
`ALTER TABLE` are watched automatically without reinstalling triggers.

The trigger commits a reference alongside each change. The queue coalesces
edits per source. Acknowledgements match the delivered revision, so a
concurrent write cannot be lost. Delivery is at least once, latest state only.
A local lock serializes workers. Failures retry with exponential delay up to
1024 minutes. Check counts with
`SELECT attempts,count(*),min(due) FROM hub_pending GROUP BY attempts;`.
The pump reads up to 6000 characters per source. Inactive or missing rows
remove derived data on the next successful delivery. Monitor queries run
against indexed personal sources only. Partial results do not advance them.

Run `psql -X -f scripts/test-outbox.sql` to verify triggers in a temporary
schema. Stop cron before disabling the integration. Drop triggers
`hub_change_event` and `hub_change_event_update` on each memory table before
removing the queue.

Run `python3 scripts/pilot-setup.py` from the Compose project before starting
the pilot. It updates the existing operator, Hermes and watch entries without
rotating their clients. When issuing the dashboard client, it creates
`$HUB_HOME/clients` (`0700`) if missing, writes `clients/dashboard` (`0600`),
adds `HUB_DASHBOARD_TOKEN` to `.env` and preserves existing settings. Recreate
the dashboard to load it. `clients/ACTOR` files remain removable staging files:
if `clients/dashboard` is removed (or after restoring `private/agents.json` and
`.env`), rerunning `pilot-setup.py` validates `HUB_DASHBOARD_TOKEN` from `.env`
against the digest in `private/agents.json`. If neither `clients/dashboard` nor
a matching `HUB_DASHBOARD_TOKEN` in `.env` is available, restore the matching
token or run `python3 scripts/hub-grant.py revoke dashboard` before rerunning.
The dashboard, operator and Hermes use the shared personal dataset. Keep
restricted agents on the original knowledge tools. The registry stores just
the first 420 characters of each indexed body with the link to its original.

For large histories, add `--history-batches 10`. Each round handles up to
1,000 active records per category in one local transaction per category
under the same pump lock. Run on the personal bridge host with HUB_HOME
set to its state parent. The ordinary path handles any remaining deletions.
Repeat without --seed to resume. No history scan creates reminders.

For ongoing service, schedule `scripts/pilot-jobs.sh events` each minute and
`scripts/pilot-jobs.sh headers` every two minutes. They use independent locks.
`scripts/pilot-jobs.sh events` passes `HUB_AGENT_TOKEN` and optional
`HUB_AGENT_URL` from the scheduler environment through to `scripts/hub-pump.py`
(falling back to `$HUB_HOME/clients/operator` and `http://127.0.0.1:3122` when
unset).
Header repair ends after the final eligible page and leaves a headers.done
marker under HUB_HOME. Review header-errors.log if a batch fails. Remove the
marker to resume, or additionally reset the worker checkpoint for a fresh pass.

Mail timelines use IMAP internal dates, treating naive worker timestamps as
UTC. Ordinary delivery skips automatic suggestions for undated mail and mail
over 14 days old. Explicit research monitors may still find historical sources.
Run `python3 scripts/hub-pump.py --repair-dates --limit 0` once after upgrading
an earlier import. This updates registry dates and drops only unreviewed,
non-monitor evidence from older email. Reviewed work stays intact.

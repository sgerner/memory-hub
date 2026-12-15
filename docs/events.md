# Personal source delivery

On the Compose host, after enabling atlas and radar for operator, run
`python3 scripts/hub-pump.py --install --seed 100 --limit 100`. Repeat installation
when adding source tables. Schedule `python3 scripts/hub-pump.py --limit 100`
each minute under the same account. Installation requires PostgreSQL 14+,
the memory-db container and the default private bridge on loopback.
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
schema. Stop cron before disabling the integration. Drop trigger
hub_change_event on each memory table before removing the queue.

Run `python3 scripts/pilot-setup.py` from the Compose project before starting
the pilot. It updates the existing operator, Hermes and watch entries without
rotating their clients. It creates the dashboard client, adds its credential
to .env and preserves existing settings. Recreate the dashboard to load it.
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
Header repair ends after the final eligible page and leaves a headers.done
marker under HUB_HOME. Review header-errors.log if a batch fails. Remove the
marker to resume, or additionally reset the worker checkpoint for a fresh pass.

Mail timelines use IMAP internal dates, treating naive worker timestamps as
UTC. Ordinary delivery skips automatic suggestions for undated mail and mail
over 14 days old. Explicit research monitors may still find historical sources.
Run `python3 scripts/hub-pump.py --repair-dates --limit 0` once after upgrading
an earlier import. This updates registry dates and drops only unreviewed,
non-monitor evidence from older email. Reviewed work stays intact.

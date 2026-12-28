# Personal outcomes and proactive reviews

The Hub checks evidence on the personal host. The dashboard provides a place
to decide. A trusted assistant can request a compact briefing, open a source
or resume the same work. Hermes is an optional delivery client.

## What to do first

1. Open **Personal → Today**. Up to three current findings appear first.
   Tracked work is still available when a source is down.
2. Open **Outcomes → Watches** to review recurring handoffs or propose a
   dated deadline, decision to revisit, change to watch for or parked idea.
   Review the examples before activating a proposal. Pause or dismiss a watch
   to withdraw its current findings immediately.
3. Open a finding and compare the evidence with the original record. Snooze
   or dismiss an interruption without modifying its sources. Mark the work
   itself complete only when the obligation is finished.
4. In **Outcomes → Coverage**, check the age and scope of each observation.
   A missing calendar or stale intake export cannot establish a clear day or
   a missing receipt. Counts distinguish confirmed matches and unknowns.
5. Ask a second trusted client for `work resume` with the work ID or
   `focus check` with an exact project. The [client contract](personal.md)
   keeps source reads on demand. Never grant a general coding client
   access to the owner's shared briefing by default.

## Checks and limits

| Evidence | What gets prepared | Typical interval |
| --- | --- | --- |
| [Commitments](commitment-reviews.md) | Due or blocked work, changed dates, possible completions and recent requests for review | 1 minute |
| [Mail](../deploy/hermes/README.md) | Optional review-only drafts for eligible new messages, with duplicate and uncertainty guards | 1 minute |
| [Calendar](sync.md) | A 48-hour agenda and preparation, with unconfirmed invitations labeled separately | 5 minutes |
| [Mindwtr](task-bridge.md) | Dated or waiting tasks from a single local store | 5 minutes |
| [Changes](change-monitors.md) | Decisions, opportunities, explicit dates and relevant source changes | 10 minutes |
| [Routines](routines.md) | Historical replay, proposed handoffs and read-only Farin intake matching | 15 minutes |
| [Operations](personal.md) | Backup integrity, off-host receipt, ingestion freshness and queue delays | 15 minutes |
| Feedback | Repeated explicit misses or noise and a suggested adjustment | 30 minutes |

Newly activated watches refresh on the next successful pass. The owner can
attach a project to a goal. Active goals surface within three days of the
deadline or after a week without a recorded update. Lack of a record does
not establish lack of progress. No external action follows a review, and a
change to the evidence can make the same finding relevant again.

## Deployment on an existing pilot

Run from the repository root on the host. Rebuild the personal service,
dashboard, mail actions and email worker. Run `python3 scripts/pilot-setup.py`
to refresh client grants and migrate an existing `state/radar.sqlite` store
to schema v2 in place. A missing store is left untouched. Run
`python3 scripts/hub-pump.py --install --limit 0` during upgrades and after
restoring a database backup so `hub_notify()`, `hub_notify_update()`, the
`hub_historical_cat_rev`, `hub_historical_ready_cat_rev`, and
`hub_live_pending_due` indexes, and `hub_pending` autovacuum settings are
current. Keep the Hub home private to the
service owner. The host requires Python 3.11 or later, Docker access to the
existing services and the pilot databases.

```sh
export HUB_HOME="${HUB_HOME:-$HOME/.local/share/personal-hub}"
umask 077
python3 scripts/hub-pump.py --install --limit 0
python3 -B scripts/hub-proactive.py --force --no-drafts
touch "$HUB_HOME/proactive.enabled"
```

If you restore a pre-v2 `state/radar.sqlite` backup, migrate it before running
proactive checks by rerunning `python3 scripts/pilot-setup.py` or calling
`radar.migrate` directly:

```sh
PYTHONPATH=agent-gateway python3 -B -c \
  'import os, pathlib, radar; radar.migrate(pathlib.Path(os.environ.get("HUB_HOME", "~/.local/share/personal-hub")).expanduser() / "state/radar.sqlite")'
```

If a read-only proactive check runs before migration, tracked `work` still
evaluates accepted Radar cards while the `radar` feed reports `partial` with a
schema v1 migration notice.

This uses the existing `scripts/pilot-jobs.sh events` invocation. No additional
scheduler, database server or always-on model is needed. The manual check
publishes local observations and passive proposals. It does not advance mail
intake. Logs contain feed status, counts and error types only. If an upgrade or
restore skips `--install` and leaves a partial or legacy outbox schema (for
example, `hub_pending` or `hub_notify()` exists while `hub_notify_update()`,
`hub_historical_cat_rev`, `hub_historical_ready_cat_rev`,
`hub_live_pending_due`, or `hub_pending` autovacuum settings are missing),
scheduled `scripts/hub-pump.py` runs
print an error to stderr listing the missing objects and
`python3 scripts/hub-pump.py --install` and exit non-zero without running DDL
automatically. `scripts/pilot-jobs.sh events` then invokes
`hub-proactive.py --pump-failed --no-drafts` to quarantine proactive dispatch
until you run `python3 scripts/hub-pump.py --install --limit 0`; the next
scheduled pump pass reconciles any late category tables and resumes normal
delivery.

* Enable the optional Mindwtr reader with `$HUB_HOME/mindwtr.enabled`.
* To enable review-only drafts, first deploy and verify the
  [Hermes scripts and separate credentials](../deploy/hermes/README.md).
  Then create `$HUB_HOME/drafts.enabled`. Each mailbox starts at activation,
  with no historical catch-up. The existing periodic fallback remains
  independent and shares the same private Hermes idempotency ledger.
* To use actual delivery receipts, set `HUB_HERMES_HOME` if the Hermes
  directory differs from `~/opt/appdata/hermes/home`. In that directory
  enable `.outcome-brief` only after checking both service and worker.
* Follow [routines](routines.md) to configure Farin on a workstation.
  Enable off-host recovery receipts separately as described in
  [personal recovery](personal.md). Neither requires copying a tenant key.
* Set `HUB_CALENDAR_TZ` to change the default America/Phoenix calendar
  display and task time zone. Trusted work uses UTC calendar dates.

## Failure and rollback

A lock prevents overlapping reconciliation. The original event pump is
independent. A reported pump error quarantines affected feeds and stops
dispatch on that pass. Failed checks preserve prior evidence for inspection.
The ready list only uses complete checks from the last two hours. Review
`outcomes summary` and the operator log for coverage. A verified backup
includes the private SQLite store, routine identity key and reply queue.
Keep provider credentials separate.

Remove the corresponding enable marker to disable an optional reader.
Remove `.outcome-brief` to restore the original Hermes preflight and
`proactive.enabled` to return the event job to pump only. Removing
`drafts.enabled` stops event intake only. To stop all draft preparation,
also pause the existing periodic Hermes reply job. Retain both reply
ledgers while checking any uncertain attempt in the provider's Drafts
folder and the dashboard's Mail history. Never resend based on a timeout.

## Custom categories

Custom names in `MEMORY_CATEGORIES` are reviewed like `agent` notes: 180 days of
lookback, with dates and blockers detected. They can also be used as a watch
scope and in `scripts/hub-grant.py issue --category`. Existing grants do not gain
a new category automatically.

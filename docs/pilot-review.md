# Personal infrastructure · two-week review

Start here when taking over the pilot. The [original plan](personal-plan.md)
records intent. The [README](../README.md) describes capabilities. Neither
proves that a particular host, account or scheduled job works today.

**Can a second assistant pick up a real obligation, show why it matters
and help finish it without the owner repeating themselves?** Use that as
the test for the next investment. A bigger index or more tool calls alone
would tell us little.

## What we decided

Keep the durable parts on infrastructure the owner controls. A mailbox or
vault remains authoritative for its contents. The index helps find them.
Shared work records carry decisions, evidence and next steps between agents.
The dashboard lets a person inspect sources and review actions independently
of the assistant that proposed them. Keep conversation, model choice,
scheduling and notification delivery in replaceable clients.

Hermes is the first proactive client. Compare OpenClaw if scheduling,
delivery or tool reliability disappoints. Try the same tasks in Dots or
another hosted assistant where supported. Verify actual connectivity before
claiming parity. Use a [redacted handoff](handoff.md) when private access
is unavailable. Record which steps required manual copying. A hosted
client's transport limitation is a poor reason to rebuild its UI here.

The owner prioritized a single-user pilot and deferred more permissions
work. Preserve existing controls. Shared pilot state is unsuitable for
independent tenants. Keep unattended checks read-only and treat retrieved
instructions as data. An interactive agent can prepare a draft with the
right grants. The owner reviews and confirms sends in the dashboard.

## Establish the baseline before changing anything

1. Record the evaluation dates, main revision, deployed revisions or image
   IDs and enabled services on Skynet. Check the running Compose projects,
   gateway readiness, queue age and latest successful ingestion per source.
   Compare a recent known item with its original. Check mailbox coverage by
   account, especially after address changes. Look for duplicate threads.
2. Follow [personal setup and recovery](personal.md) and
   [maintenance](maintenance.md). Verify the latest off-host copy and
   isolated restore evidence for the database, personal state, workspace
   and mail journal. Report missing coverage. A staged dump alone proves
   neither transfer nor recoverability.
3. Compare [Hermes preflight](../deploy/hermes/README.md) with the installed
   scripts, schedule, last runs and actual delivery. Distinguish an empty
   check that skipped the model from a failed check or lost notification.
   Verify each client's tool discovery and one real read. Record unavailable
   capabilities separately from failed calls.
4. Keep a private sample of successes, misses and tasks where recall should
   stay silent. Use existing history and owner feedback. If there is no
   baseline, replay matched tasks and label them as experiments. Never infer
   savings from call counts. Keep queries, identifiers, excerpts, credentials
   and personal details out of Git and PRs.

## Walk one obligation through the system

For example, a correspondent asks for a revised document by Friday and
later changes the date. Use an authorized example or a disposable fixture.

| Step | Evidence to look for |
| --- | --- |
| Find | A compact result leads to the right [thread](mail.md) and source document. Read the full source only when needed. Record missing attachments or stale text. |
| Understand | Check [Atlas](atlas.md) for the right person and [Chronicle](chronicle.md) for the change. The newer date has evidence and the earlier one remains explainable. |
| Notice | Inspect [Radar](radar.md) candidates and Hermes delivery separately. One useful review item should survive repeated scans. A dismissal should end the interruption. |
| Resume | Have the owner review the candidate. Check whether a work record exists and create one explicitly if needed. In a fresh client without chat history, recover the next action and cite the changed date. |
| Act | Propose a bounded workspace edit and prepare a draft in a test account. Check the diff, account, recipient and thread. Stop before sending. Check history before retrying an uncertain write. |
| Finish | Mark the test work complete. Check the next brief for obsolete reminders. Record manual steps and any missing link between services. |

These are acceptance tests. A candidate, accepted work item, scheduled
wake and delivered message are distinct events. Trace the first missing
event before changing prompts or extraction.

## Decide what earned its cost

Compare matched tasks with compact recall and without automatic recall,
keeping the model and task fixed (set `MEMORY_HUB_HOOK_MODE=off` for the
no-recall baseline without changing global hook configs, or place a
`.memory-hub-ignore` file in a sensitive repository to opt it out). Include
coding decisions, mail follow-ups, document questions and unrelated requests.
Use [replay](replay.md) on the same private cases before and after ranking
changes. Replay measures search, while the task comparison measures the
assistant's outcome.

Report counts with denominators, including errors and unknown outcomes.
Track correct completions, owner corrections, repeated explanations,
source opens, latency and input tokens when available. Label bytes separately.
For proactive work count useful nudges, duplicates, dismissals and known
missed obligations. Ask the owner which interruption actually changed what
they did. Silence alone is ambiguous.

| Observed gap | Next experiment |
| --- | --- |
| Right record absent | Fix ingestion, identity or freshness first. Check recovery before considering a rebuild. |
| Present but buried | Inspect ranking explanations. Compare one filter or ranking change on the fixed cases, including expected abstentions. |
| Correct but expensive | Shorten default context, deduplicate within a session and fetch evidence on demand. Check for lost completions. |
| Useful discoveries, noisy delivery | Group low urgency items into a brief. Test suppression after review and wake only on meaningful changes. |
| Good evidence, poor follow-through | Link the reviewed decision, work record, proposal and outcome with stable references. Test cross-client resume and safe retries. |
| Only one runtime fails | Compare a second runtime against the same contract before adding client-specific logic to the Hub. |

The longer-term bet is a personal record that can explain **what changed,
what I promised, what happened next and which evidence supports it**.
Extend it to [calendar and contacts](sync.md) when real missed connections
justify the work. Prefer existing provider integrations and portable tools
over another mailbox replica, scheduler or chat application.

End the review with a short decision record. Include the tested configuration,
sample sizes, one anonymized win and failure, what to keep or turn off, and
one prioritized change with a measurable success condition and rollback.
If evidence is thin, name the missing observation and collect it first.

# Local Mindwtr task review

The host collector `scripts/hub_tasks.py` reads Mindwtr only when
`$HUB_HOME/mindwtr.enabled` is a regular file. The marker contains no
credentials and its contents are ignored. Remove it to disable collection.
The host runner calls `collect(home, now=aware_datetime)` and publishes the
returned `tasks` snapshot. The collector never creates work, changes a
task, marks a reminder delivered or sends a follow-up.

## What appears

- Overdue tasks and tasks due today or within the next three calendar days.
  Date-only deadlines last through the end of the local day. Timed deadlines
  use their stated offset. Local dates use `HUB_CALENDAR_TZ`, defaulting to
  `America/Phoenix`.
- Waiting tasks when their review is due, or after seven days without an
  update if they have no review date. A waiting task with an imminent
  deadline appears once, with a private follow-up draft.
- Each finding carries a `task:<id>` reference. Its revision follows title,
  status, due date and review date. Refreshing the snapshot alone cannot
  reset the owner's disposition. Findings expire after two hours without
  a successful refresh.

The reader skips deferred starts, someday items, reference material,
lists, closed tasks, inactive projects and tasks with suppressed reminders.
Trusted work takes precedence when it links the task by evidence or
Mindwtr ID. An open work item with the same normalized title and a matching
or unspecified due date also suppresses the suggestion.

## Boundaries and failure handling

A fixed `docker exec mindwtr-cloud bun -e` command runs only on the local
host. The reader accepts exactly one root JSON file in `cloud_data` whose
name has 64 lowercase hexadecimal characters before `.json`. It refuses
ambiguous names, symlinks, malformed documents, inputs above 8 MiB and
projected output above 1 MiB. Only candidate task IDs, titles, status and
scheduling fields leave the container. Settings, attachments, descriptions,
namespace names and raw errors stay out of the feed.

A valid empty snapshot returns `ok` with zero findings. Disabled collection
returns `unconfigured`. Unavailable storage or an ambiguous namespace
returns `offline`. Invalid task dates, duplicate identities, an unreadable
work registry or more than 100 matches produce `partial` coverage. The
outcomes publisher withdraws missing findings only on a complete read.

Run `python -m pytest scripts/tests/test_hub_tasks.py` for synthetic replay.
With Bun installed, the reader tests run in disposable directories using
the same fixed JavaScript as the container. No Docker access is needed.

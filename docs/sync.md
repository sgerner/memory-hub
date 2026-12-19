# Contacts and calendars

Run the following with an operator client configured via HUB_AGENT_TOKEN and
HUB_AGENT_URL on the same machine as your local exports. The executable uses
uv to isolate the vobject dependency. Only imports occur. No provider changes
or outbound notifications are made.

```sh
scripts/hub-sync.py personal-calendar /path/calendar.ics
scripts/hub-sync.py personal-contacts /path/address-book.vcf
```

Schedule after your export or DAV sync. Keep a unique source name per export
and target hub. UID and recurrence identifiers keep edits on the same source.
Contacts without a UID use the first email address. Changing that fallback
identity creates a new source. Cancelled events remove their source. Use
`--prune` only for complete nonempty exports to remove missing records.
Repeat runs skip unchanged content. Remove the local exports.sqlite cache
under HUB_HOME to rebuild after restoring an older hub. Calendar series
are stored with their recurrence rules and explicit exceptions. Future
instances are not expanded. Floating times are interpreted as UTC.
Use atlas sources with category calendar or contacts to find imported items.

## Read-only agenda and meeting preparation

The host outcome worker can call `scripts/hub_calendar.py` to prepare a
48-hour agenda from local Atlas calendar sources. Use the ICS import above
or a manual Atlas calendar entry with a title and `occurred_at`. To include
a time range on a manual entry, start its text with these two lines.

```text
dtstart: 2026-11-02T15:30:00Z
dtend: 2026-11-02T16:00:00Z
```

Refresh the export after edits and cancellations. Re-import older exports
to include time zones, organizer revisions and exceptions. The collector
uses the latest local snapshot and has no provider connection. It displays
times in `America/Phoenix` unless `HUB_CALENDAR_TZ` names another IANA zone.
Date-only entries use local calendar days.

The agenda expands daily and Monday-based weekly series, including weekly
`BYDAY`, `INTERVAL`, `COUNT`, `UNTIL`, exclusions and moved instances in a
complete export. Unsupported rules, recurring durations over one day, bad
entries or limits produce partial coverage. The collector checks up to 4,000
calendar sources and publishes up to 100 events. All-day, transparent and
untimed entries do not create conflicts. Back-to-back meetings can touch
without overlapping.

Only the private preparation text includes event names, locations, prior
events with the same title and explicitly linked decisions or work. Link
work using a `calendar:<id>` evidence pointer. The collector never changes
calendar entries, sends mail, accepts invitations or follows meeting links.

### When no calendar is connected

Without Atlas calendar entries the collector can check the latest 500 active
indexed invitation records. Rebuild email-worker to enable this for new mail.
It recognizes small UTF-8 `text/calendar` requests and cancellations with
one event, up to 64 KiB. It stores at most 2 KiB of selected fields including
a hashed UID, a short summary, schedule and revision. It omits organizer and
attendee fields, descriptions and locations. Unsupported invitations are
skipped. Automated draft preflight excludes indexed invitations.

A complete invitation scan can surface unconfirmed invitations in the brief.
The coverage reason identifies the email-only source. These hints expire
within an hour unless refreshed. Attendance and conflicts remain unknown.
An incomplete scan reports partial coverage. With neither source the feed
is unconfigured. A failed lookup reports offline coverage.

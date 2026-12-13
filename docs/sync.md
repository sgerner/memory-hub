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

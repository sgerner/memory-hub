# Atlas source and history registry

Atlas keeps shared pilot data in one SQLite file. Every actor using that file sees the same sources, entity names, facts, and decisions. Source rows retain the actor that first ingested them as provenance. Replaying an existing `(category, id)` updates its supplied source content and links without creating a second row; its original ingest actor and occurrence time remain intact when `occurred_at` is omitted.

Call the Python API as `run(path, actor, action, args)`. List operations return `{ "items": [...] }`. List results are bounded to 50 entries by default, accept `limit` up to 100, and clip source and record text to 1,200 characters. Timestamps accept ISO strings or Unix epoch seconds and are stored in UTC.

## Register and find sources

```json
{
  "action": "ingest",
  "args": {
    "category": "emails",
    "id": "msg-123",
    "title": "Atlas rollout",
    "text": "Riley owns the migration plan.",
    "url": "https://example.test/message/123",
    "occurred_at": "2026-03-02T12:00:00Z",
    "people": ["Riley Smith"],
    "projects": ["Atlas"]
  }
}
```

`sources` supports indexed `category` and `id` lookups, a title/text `query`, `since` and `until` time bounds, or an exact resolved `person` or `project` filter. `people` and `projects` list canonical names with aliases and source counts.

## Resolve an entity and record history

Merge a spelling into its canonical person or project using names or IDs:

```json
{"action":"merge","args":{"type":"person","from":"R. Smith","into":"Riley Smith"}}
```

Add a dated fact, decision, or explicit opportunity. A source can be linked by category and source ID; people and projects resolve through the same alias graph:

```json
{
  "action": "record",
  "args": {
    "kind": "decision",
    "title": "Staff the migration",
    "text": "Riley will own delivery.",
    "occurred_at": 1770000000,
    "source": {"category": "emails", "id": "msg-123"},
    "people": ["R. Smith"],
    "projects": ["Atlas"]
  }
}
```

The `facts` action lists recorded facts, decisions, and opportunities; pass `kind` to filter. `timeline` combines dated sources and records in chronological order and accepts `person`, `project`, `since`, and `limit`. `opportunities` ranks historical source and record entries against a text `query`; explicitly recorded opportunities receive a ranking boost.

## Remove forgotten source data

```json
{"action":"forget","args":{"category":"emails","id":"msg-123"}}
```

Forgetting removes the source and its source-linked history, associations, and orphan entities. Other sources and records that share an entity remain available.

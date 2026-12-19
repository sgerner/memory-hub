# Chronicle temporal facts

Chronicle adds temporal supersession and as-of history on top of the Atlas source and entity registry in [Atlas source and history registry](atlas.md). It uses the same SQLite database file and the same Atlas records: every assertion is stored as an Atlas record (`kind` `fact` by default) created through the Atlas `record` action, plus one row in Chronicle's own `chronicle_assertions` table in the same file. Sources, people, projects, and existing Atlas actions therefore keep working unchanged, and every actor using that database file sees the same fact chains.

Call the Python API as `run(path, actor, action, args)` with actions `assert`, `asof`, and `history`. Timestamps accept ISO strings or Unix epoch seconds and are stored in UTC, exactly as in Atlas. A fact slot is the pair of a subject and a predicate (for example subject `Atlas`, predicate `owner`). Each slot holds one linear chain of versions ordered by valid time. Version intervals are half-open: a version is valid from its `valid_from` up to, but not including, its `valid_to`.

## Assert a fact with evidence

Evidence is required for every assertion. Supply at least one of:

- `source`: an existing Atlas source as `{"category": "...", "id": "..."}`, or `category` plus `source_id` — the referenced source must already be ingested, otherwise the call fails with `source not found`.
- `evidence`: a source reference in the same shape, a `"category:id"` string, or free text such as `"Email from Riley on 2026-02-01"`.
- `evidence_text`: free evidence text.

A source dictionary that also carries `title` and `text` is ingested first when the source does not exist yet. An assertion without any evidence fails with `evidence is required`.

```json
{
  "action": "assert",
  "args": {
    "subject": "Atlas",
    "predicate": "owner",
    "value": "Riley",
    "valid_from": "2026-03-01",
    "source": {"category": "emails", "id": "msg-123"}
  }
}
```

Identity arguments: `predicate` (or Atlas-style `title`) and `value` (or `text`) are required. The subject comes from `subject` (a string, or `{"type": "person", "name": "..."}`), then `person` or `project`, then the first entry of `people` or `projects`. `fact_id` names a slot explicitly and overrides the derived subject-plus-predicate identity; `supersedes` (or `previous_id`) names the previous assertion or slot and joins its chain, inheriting any omitted subject or predicate. `valid_from` (or `occurred_at`, `effective_at`) defaults to now; `valid_to` optionally closes the version explicitly. `kind` may be `fact`, `decision`, or `opportunity` as in Atlas. Values may be strings, numbers, booleans, objects, or lists; strings are also stored as the Atlas record text.

## Supersession and conflicts

Asserting a different value for a slot supersedes the current version instead of leaving two live values. The previous interval closes at the new `valid_from`, and the new version traces it: the response and the stored version carry `supersedes` and `previous_id` with the previous assertion ID, a `previous` (also `replaced`) copy of that version, and `conflict: true` when the new value replaces a still-open different value. Asserting at the same `valid_from` as the current version is a correction: the earlier version gets an empty interval, so as-of queries at that instant return the correction. Assertions may arrive out of order; the chain is re-spliced in valid-time order, so an earlier `valid_from` inserts into history rather than replacing the head.

Replaying an assertion is idempotent: the same slot, value, and `valid_from` (or the same value with no `valid_from` while it is still current) returns the existing version with `created: false` and adds no new version. Supplying an `id` that already exists with different content fails. The response includes `item` (also `assertion` and `fact`) with `id`, `fact_id`, `fact_key`, `subject`, `predicate`, `value`, `text`, `valid_from`, `valid_to`, `recorded_at`, `recorded_by`, `supersedes`, `superseded_by`, `current`, `conflict`, `source`, `evidence`, `people`, and `projects`, plus top-level `created`, `conflict`, `supersedes`, and `previous`.

## Read as of a time

`asof` returns the version valid at `at` (also `as_of` or `occurred_at`); without a time it returns the current head of each matching slot. Identify the fact by `fact_id`, by assertion `id`, or by `subject` plus `predicate` (singular `person` and `project` also work). With no identity, it returns every slot's version at that time. The result is `{"items": [...], "item": <version or null>, "value": ..., "at": ...}`; `item` is null when no version was valid yet. An optional `known_at` additionally limits versions to those recorded by that time (transaction time).

```json
{"action":"asof","args":{"subject":"Atlas","predicate":"owner","at":"2026-04-01"}}
```

### Reproduce what was known

Set `at` to the effective time and `known_at` to the recording cutoff.
A correction recorded on April 2 with a February 1 effective date changes
the current view of March. A March query with a March 31 recording cutoff
still returns the original value.

```json
{"action":"asof","args":{"subject":"Atlas","predicate":"owner","at":"2026-03-15","known_at":"2026-03-31T23:59:59Z"}}
```

The cutoff includes assertions recorded at that instant. It applies before
choosing versions, constructing intervals and links, and limiting the page.
A later recording cannot shorten the visible interval, add a conflict or
reveal a predecessor or successor. An explicit end date remains binding.
Once a visible successor expires, the older version stays closed.

With `known_at` alone, slot queries return the latest effective version
recorded by the cutoff. An assertion ID selects that individual version
if it was known. The aliases `recorded_before` and `transaction_at` accept
the same inclusive cutoff. This view uses retained assertions. It cannot
restore forgotten evidence.

## Trace history

`history` returns the full chain for one slot in valid-time order, each version with its `valid_to`, `supersedes`, and `superseded_by` links, plus `current` for the head version. Identify the slot as for `asof`; unfiltered and multi-slot filtered queries are capped by `limit` (default 50, maximum 100, as in Atlas). A single-slot chain is returned in full unless `limit` is given.

```json
{"action":"history","args":{"subject":"Atlas","predicate":"owner"}}
```

Forgetting an Atlas source with the Atlas `forget` action deletes its source-linked records and therefore removes the Chronicle versions built from that evidence; remaining chain links are repaired on the next Chronicle call.

# Hub replay evaluation

`scripts/hub-replay.py` measures real retrieval quality of the hub agent by
replaying labelled queries against `POST /tools/knowledge` and scoring the
returned references against the IDs recorded in a local JSONL case file.
It uses only Python's standard library, makes no calls other than that one
endpoint, and needs no external service beyond the hub agent itself.

## Request contract

For every case, one request is sent:

```json
POST /tools/knowledge
{"action":"search","args":{"query":"...","limit":3}}
```

Expected response:

```json
{"results":[{"category":"agent","id":123}]}
```

The harness checks coverage and failure indicators before scoring references.
Only complete searches contribute to quality scores. A response with
`partial: true`, failed or timed-out categories, an explicitly empty
`searched_categories` list, or HTTP 206 is classified as `unknown` with
`error_kind` set to `partial_search`. An explicit failure in a successful
HTTP response produces `unknown` with `failed_search`. The report discards
partial results, category failure details, summaries and error bodies.
Responses containing only a valid `results` list remain supported.

## Configuration

| Setting | Default | Notes |
|---|---|---|
| `HUB_AGENT_URL` | `http://127.0.0.1:3122` | Base URL of the hub agent. `--url`/`--base-url` overrides it. A trailing `/tools/knowledge` is accepted and not duplicated. |
| `HUB_AGENT_TOKEN` | *(unset)* | Sent as `Authorization: Bearer …` when set. Environment only — there is intentionally no `--token` flag, so it cannot leak via process lists or shell history files. |
| `--limit` | `3` | Results requested per search, 1–50. Reported metrics are `@limit`. |
| `--timeout` | `30` | Per-request timeout in seconds (max 300). |
| `--concurrency` | `1` | Concurrent in-flight requests, 1–32. Requests reuse persistent HTTP/1.1 keep-alive connections pooled up to this limit while preserving input case order in the report. |

URL safety rules, enforced before any request:

- `https` is allowed for any host.
- Plain `http` is allowed only for loopback hosts (`127.0.0.0/8`, `::1`,
  `localhost`, `*.localhost`). Anything else is rejected.
- URLs with embedded credentials, a query string, or a fragment are rejected.
- Redirects are never followed: a 3xx response fails that case with
  `error_kind: "redirect_refused"` instead of being chased.
- Proxy environment variables (`http_proxy`, …) are ignored, so queries and
  the token cannot be sent to an ambient proxy.

## Case file format

One JSON object per line, kept local (it necessarily contains queries):

```jsonl
{"case_id":"c01","query":"where did we decide the deploy window?","expected_ids":[{"category":"agent","id":123}]}
{"case_id":"c02","query":"whatsapp number for the plumber?","expected_ids":[456]}
{"case_id":"a01","query":"the meaning of life, the universe and everything","abstain":true}
```

Fields:

- `query` (required, non-empty string; alias `q`).
- `case_id` (optional opaque ID, aliases `id`, `task_id`). Missing IDs are
  generated from the line number (`case-004`, …). Duplicates are rejected.
- `expected_ids` (required unless `abstain`): a non-empty list of expected
  memories. Each entry may be:
  - an object `{"category":"agent","id":123}` — matches only that category+id;
  - a bare id `123` or `"456"` — matches that id in any category;
  - a string `"emails:789"` — category and id.

  Single-value aliases `expected_id` / `expected` are also accepted.
  IDs are compared as text, so `123` and `"123"` are equal.
- `abstain: true` (aliases `expect_abstain`, `should_abstain`): the correct
  answer is *no results*. Listing expected IDs on an abstain case is an error.

Unknown fields are ignored and never copied into the report. Blank lines are
skipped. Structural problems (bad JSON, empty query, conflicting abstain
flags, duplicate case IDs, …) abort with exit code 2 and a `line N:` message
that never echoes the offending line.

Choose honest abstain cases: queries for topics that genuinely have nothing
stored, near-misses that share vocabulary with real memories, and nonsense.
Too few abstains will hide false-positive retrieval; too many (or only easy
ones) will flatter the accuracy number. Report `abstain_accuracy` alongside
the hit metrics, never instead of them.

## Running

```sh
export HUB_AGENT_URL=http://127.0.0.1:3122   # optional; this is the default
export HUB_AGENT_TOKEN=...                  # if the agent requires auth

python3 scripts/hub-replay.py cases.jsonl
python3 scripts/hub-replay.py cases.jsonl --format json --output report.json
cat cases.jsonl | python3 scripts/hub-replay.py --format json      # stdin
python3 scripts/hub-replay.py --cases cases.jsonl --limit 3 --timeout 60
```

Exit codes:

| Code | Meaning |
|---|---|
| `0` | All cases returned a hit or a correct abstention. |
| `1` | At least one case was a miss, a false-positive abstention, unknown or an error. |
| `2` | No report: invalid case file, unsafe URL, unreadable input/output, or bad flags. |

Add `--no-fail` to always exit `0` when a report was produced, if you want an
exploratory run that does not fail CI. Per-case transport/HTTP/malformed
responses do not abort the run: the case is recorded as `error` with a
report-safe `error_kind` (`http_503`, `timeout`, `transport`,
`invalid_response`, `redirect_refused`) and the remaining cases continue.

## Metrics

### Complete searches with expected references

- **hit / miss** — at least one expected reference was retrieved.
- **recall@limit** — `matched / expected`. With a single expected ID this is
  simply 1 or 0.
- **precision@limit** — `matched / retrieved` (0 when nothing was retrieved).
  Retrieved references are de-duplicated before scoring; rank is the first
  occurrence.
- **reciprocal rank** — `1 / rank` of the first retrieved expected reference,
  or 0 on a miss.

### Coverage and aggregate scores

The report counts `unknowns` separately from transport, HTTP and malformed
response `errors`. Both groups are excluded from hit rate, recall,
precision, mean reciprocal rank (MRR), abstention accuracy and context
bytes. Unknown cases have null retrieved and matched counts. When every
case is unknown, quality rates are null. Read the counts alongside the
rates so coverage loss stays visible.

Only complete abstention cases contribute to `abstain_accuracy`. They
are excluded from the expected-reference metrics.

- **Latency** is wall-clock time of the HTTP request including reading the
  response body, in milliseconds. All measured requests contribute,
  including errors and unknown cases.
- **Context bytes** is the size of the retrieved context payload: the UTF-8
  length of the compact-JSON `results` array exactly as returned. It measures
  what a caller would inject downstream, not the HTTP envelope. Responses
  over 2 MB are rejected as `invalid_response`.

## Privacy

The report (stdout, `--output` file, and stderr on failure) contains only:
the limit, case counts, opaque case IDs, expected/retrieved `category:id`
references, counts, scores, latency, and context-byte numbers.

It never contains:

- query text (from the case file or the request),
- result summaries/documents or any other response field,
- HTTP error bodies (only the status code, as `http_503` etc.),
- the `HUB_AGENT_TOKEN` value or an `Authorization` header,
- unknown case-file fields.

Two cautions remain. First, the *case file itself* contains queries — keep
it local, out of git, or redact it before sharing; the *report* is the part
that is safe to attach to a bug report. Second, case IDs and memory IDs are
identifiers: if those are sensitive in your deployment, review the report
before sharing it more widely.

## Interpreting results

- A **miss** with a neighbouring hit (same category, adjacent rank) usually
  means ranking, not indexing, is the problem. Compare `reciprocal_rank`:
  hits at rank 2–3 show the right memory exists but is buried.
- Low **precision** with good recall means retrieval is returning too much
  irrelevant context — check mean context bytes before tuning for recall.
- **Abstain false positives** on near-miss queries are often more damaging
  than misses: the caller trusts a confident, irrelevant memory. Weight
  `abstain_accuracy` accordingly when choosing thresholds or limits.
- Re-run the same case file after changes and diff the JSON reports; the
  per-case `case_id` rows make regressions easy to spot without exposing
  any query or content.

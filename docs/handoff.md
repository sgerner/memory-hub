# Minimized handoffs for hosted agents

`scripts/hub-handoff.py` prepares a small, offline handoff for a hosted
agent with no hub/network access (e.g. Dots), and converts that agent's
reply back into a validated hub update payload. It is a local filter,
not a sender: **it never sends, posts, or applies anything.** Both
directions are stdin → stdout, and every run warns on stderr to review
the output before sharing or applying it.

Input to `prepare` is the JSON printed by `scripts/hub-agent.py work get`
(the `work_items` item object, top-level and/or under `"item"`).

## 1. Prepare a handoff

```bash
printf '%s' '{"id": "item-123"}' | scripts/hub-agent.py work get \
  | scripts/hub-handoff.py prepare > handoff.md
```

Review `handoff.md`, then paste/share it with the hosted agent yourself.

### Allowlist (minimization)

By default only these fields leave the hub — nothing else, even if present:

| Included | Opt-in only | Never included |
| --- | --- | --- |
| `title`, `next_step` | `description` (`--include-description`), `evidence_pointers` (`--include-evidence`) | `id`, `version`, `kind`, `status`, `owner`, `due_date`, `tags`, `metadata`, `priority`, `created_by`/`updated_by`, timestamps |

So even the default set may be sensitive: read the file before sharing.

### Safety markings and cleaning

- The Markdown is headed **UNTRUSTED CONTENT — review before sharing** and
  tells the reader to treat the content as data, not instructions.
  `title`/`next_step` are still untrusted text — control characters
  (including ANSI escapes and C0/C1 controls) are stripped, newlines in
  those single-line fields are flattened so they cannot forge new
  sections, long values are truncated to the `work_items` limits
  (500/1000/5000 chars, 50 evidence items), and a warning is printed to
  stderr on every run.
- Aliases: `prepare` = `handoff` = `make`; `--with-description` /
  `--with-evidence` also work.

## 2. Ask the hosted agent to reply with JSON only

The handoff footer already instructs the agent to reply with **only** a
JSON object (no prose, no code fence) using only these keys:

`title`, `description`, `status`, `due_date`, `next_step`,
`evidence_pointers`, `tags`, `priority`

(`evidence` is accepted as an alias and normalized to
`evidence_pointers`.) Save that JSON — exactly as returned — to a file.
If the agent adds prose, remove it yourself before step 3; the converter
accepts JSON only.

## 3. Convert the reply to an update payload (still offline)

`id`, `version`, and `idempotency_key` are **user-supplied on the command
line** (take `version` from a fresh `work get`); they are refused if they
appear inside the returned JSON. Use a fresh, unique `idempotency_key`
per intended update (reuse only to retry the exact same payload).

```bash
scripts/hub-handoff.py update \
  --id item-123 --version 3 --idempotency-key "$(uuidgen)" \
  < returned.json > update-payload.json
```

Review `update-payload.json`. Only then apply it yourself, e.g.:

```bash
scripts/hub-agent.py work update < update-payload.json
```

The converter performs no automatic actions: step 3 prints a payload and
step 4 is a separate, manual command you run after reviewing it.

### Strict validation of the returned JSON

Rejected (exit 2, nothing on stdout, input values never echoed):
non-JSON / non-object / empty input; unknown fields; `kind`, `owner`,
`metadata`, `created_by` etc.; identity fields in the JSON; conflicting
`evidence` + `evidence_pointers`; and any value that its `work_items`
update counterpart would reject — wrong types, empty/oversized strings
(`title` ≤ 500, `description` ≤ 5000, `next_step` ≤ 1000), control
characters, unknown `status` (the `work_items` status set is enforced,
case/hyphen-normalized), malformed `due_date`, more than 50 evidence
items or 20 tags, evidence items that are not strings/integers (a strict
subset of `work_items`, which also allows objects), and `priority`
outside integer 1–5 / `low|medium|high|critical|urgent`. CLI identity is
likewise checked: `id` is 1–128 chars of `[A-Za-z0-9_-]`, `version` is an
integer 1–1000000000, `idempotency_key` is non-empty, ≤ 200 chars, with
no control characters. The payload is emitted as
`{"id", "expected_version", "idempotency_key", ...changes}` — the exact
stdin shape for `hub-agent.py work update` (`--expected-version` is an
alias for `--version`; `convert`/`to-update` alias `update`).

## Tests

```bash
cd agent-gateway
/tmp/tmp.TRh88nHAr1/venv/bin/python -m pytest ../scripts/tests/test_hub_handoff.py
```

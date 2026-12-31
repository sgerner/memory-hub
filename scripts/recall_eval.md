# Offline recall comparison

`recall_eval.py` summarizes manually collected, paired task runs for three conditions including `none` (no recalled memory), `selective` (compact relevant memory), and `broad` (the broader recall result). It performs no network calls and uses only Python's standard library.

## Collection protocol

1. Choose a small set of representative tasks and assign each an opaque ID such as `t01`. Reuse that ID for all three runs. Never put prompts, answers, memory text, names, email addresses, or other identifying details in this file.
2. Run each task once under every condition. Keep model, prompt, tool access, temperature, output limit, and grading method fixed. For the `none` condition, start the agent with `MEMORY_HUB_HOOK_MODE=off` so automatic hooks skip recall and auto-save without modifying global hook settings (or use `.memory-hub-ignore` to exclude an entire repository). Randomize condition order if practical to reduce order effects.
3. Record one JSON object per run. `input_tokens` and `output_tokens` should use the same provider usage field or tokenizer estimate in every condition. Use `null` when unavailable. `elapsed_ms` is end-to-end wall time for the run, including recall overhead when present.
4. Grade quality from 0 (incorrect or unusable) to 4 (fully correct and useful) using the same rubric across conditions. Set `actionable_memory_use` true only when recalled information materially changed a useful decision or action. Count observable errors and count repeated mistakes only when the task repeats a previously observed error. Store counts, never descriptions.
5. Keep the JSONL local, review it for accidental free text, then summarize it. The strict schema rejects extra keys to reduce the chance of logging raw content.

## Record format

The required fields are `task_id`, `condition`, `model`, `quality`, `input_tokens`, `output_tokens`, `elapsed_ms`, `actionable_memory_use`, `errors`, and `repeated_mistakes`. Counts are non-negative integers. Token counts may be `null`. `quality` is 0–4. `model` is a short identifier. Duplicate task/condition records are rejected.

The following synthetic example shows one complete task triplet.

```jsonl
{"task_id":"t01","condition":"none","model":"model-v1","quality":2,"input_tokens":510,"output_tokens":120,"elapsed_ms":1800,"actionable_memory_use":false,"errors":1,"repeated_mistakes":0}
{"task_id":"t01","condition":"selective","model":"model-v1","quality":4,"input_tokens":575,"output_tokens":115,"elapsed_ms":1940,"actionable_memory_use":true,"errors":0,"repeated_mistakes":0}
{"task_id":"t01","condition":"broad","model":"model-v1","quality":3,"input_tokens":840,"output_tokens":130,"elapsed_ms":2300,"actionable_memory_use":true,"errors":1,"repeated_mistakes":0}
```

## Run the report

```sh
python3 scripts/recall_eval.py results.jsonl
python3 scripts/recall_eval.py results.jsonl --format json
cat results.jsonl | python3 scripts/recall_eval.py
```

The report gives per-condition quality, token usage, time, actionable memory-use rate, errors, and repeated mistakes. Paired deltas compare conditions against `none` only for matching task IDs and model IDs. Complete triplets count only tasks with all three conditions under one model. Token deltas include only pairs with usage for both runs. `n/a` means there were no usable observations.

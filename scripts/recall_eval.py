#!/usr/bin/env python3
"""Summarize privacy-safe, paired recall-condition evaluations."""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, TextIO


CONDITIONS = ("none", "selective", "broad")
FIELDS = {
    "task_id",
    "condition",
    "model",
    "quality",
    "input_tokens",
    "output_tokens",
    "elapsed_ms",
    "actionable_memory_use",
    "errors",
    "repeated_mistakes",
}
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")


class EvaluationError(ValueError):
    """Invalid or unsafe evaluation input."""


def _integer(value: Any, field: str, line: int, *, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EvaluationError(f"line {line}: {field} must be a non-negative integer")
    if maximum is not None and value > maximum:
        raise EvaluationError(f"line {line}: {field} must be at most {maximum}")
    return value


def load_records(stream: TextIO) -> list[dict[str, Any]]:
    """Load strict JSONL records; reject unknown fields to avoid storing free text."""
    records: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for line_number, raw_line in enumerate(stream, 1):
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise EvaluationError(f"line {line_number}: invalid JSON ({exc.msg})") from exc
        if not isinstance(row, dict):
            raise EvaluationError(f"line {line_number}: each JSONL value must be an object")
        unknown = set(row) - FIELDS
        missing = FIELDS - set(row)
        if unknown:
            raise EvaluationError(
                f"line {line_number}: unsupported fields"
            )
        if missing:
            raise EvaluationError(
                f"line {line_number}: missing fields: {', '.join(sorted(missing))}"
            )

        task_id = row["task_id"]
        if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
            raise EvaluationError(
                f"line {line_number}: task_id must be an opaque 1-64 character ID"
            )
        condition = row["condition"]
        if condition not in CONDITIONS:
            raise EvaluationError(
                f"line {line_number}: condition must be one of {', '.join(CONDITIONS)}"
            )
        model = row["model"]
        if not isinstance(model, str) or not MODEL_RE.fullmatch(model):
            raise EvaluationError(f"line {line_number}: model must be a short model identifier")
        row["quality"] = _integer(row["quality"], "quality", line_number, maximum=4)
        for field in ("input_tokens", "output_tokens"):
            if row[field] is not None:
                _integer(row[field], field, line_number)
        for field in ("elapsed_ms", "errors", "repeated_mistakes"):
            _integer(row[field], field, line_number)
        if not isinstance(row["actionable_memory_use"], bool):
            raise EvaluationError(f"line {line_number}: actionable_memory_use must be boolean")

        key = (task_id, condition)
        if key in seen:
            raise EvaluationError(
                f"line {line_number}: duplicate record for task and condition"
            )
        seen.add(key)
        records.append(row)

    if not records:
        raise EvaluationError("input contains no evaluation records")
    return records


def _mean(values: Iterable[int | float]) -> float | None:
    values = list(values)
    return round(statistics.fmean(values), 3) if values else None


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Return per-condition metrics and paired comparisons against no recall."""
    by_condition: dict[str, list[dict[str, Any]]] = {condition: [] for condition in CONDITIONS}
    by_task: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for row in records:
        by_condition[row["condition"]].append(row)
        by_task[row["task_id"]][row["condition"]] = row

    condition_stats: dict[str, dict[str, Any]] = {}
    for condition, rows in by_condition.items():
        known_tokens = [
            row["input_tokens"] + row["output_tokens"]
            for row in rows
            if row["input_tokens"] is not None and row["output_tokens"] is not None
        ]
        condition_stats[condition] = {
            "runs": len(rows),
            "mean_quality": _mean(row["quality"] for row in rows),
            "mean_input_tokens": _mean(
                row["input_tokens"] for row in rows if row["input_tokens"] is not None
            ),
            "mean_output_tokens": _mean(
                row["output_tokens"] for row in rows if row["output_tokens"] is not None
            ),
            "mean_total_tokens": _mean(known_tokens),
            "known_token_runs": len(known_tokens),
            "mean_elapsed_ms": _mean(row["elapsed_ms"] for row in rows),
            "actionable_memory_runs": sum(row["actionable_memory_use"] for row in rows),
            "actionable_memory_rate": round(
                sum(row["actionable_memory_use"] for row in rows) / len(rows), 3
            ) if rows else None,
            "errors": sum(row["errors"] for row in rows),
            "mean_errors": _mean(row["errors"] for row in rows),
            "repeated_mistakes": sum(row["repeated_mistakes"] for row in rows),
            "mean_repeated_mistakes": _mean(row["repeated_mistakes"] for row in rows),
        }

    complete_tasks = [
        variants
        for variants in by_task.values()
        if all(condition in variants for condition in CONDITIONS)
        and len({variants[condition]["model"] for condition in CONDITIONS}) == 1
    ]
    mismatched_model_tasks = sum(
        all(condition in variants for condition in CONDITIONS)
        and len({variants[condition]["model"] for condition in CONDITIONS}) != 1
        for variants in by_task.values()
    )

    paired: dict[str, dict[str, Any]] = {}
    for condition in CONDITIONS[1:]:
        pairs = [
            (variants["none"], variants[condition])
            for variants in by_task.values()
            if "none" in variants
            and condition in variants
            and variants["none"]["model"] == variants[condition]["model"]
        ]
        token_deltas = [
            (other["input_tokens"] + other["output_tokens"])
            - (baseline["input_tokens"] + baseline["output_tokens"])
            for baseline, other in pairs
            if baseline["input_tokens"] is not None
            and baseline["output_tokens"] is not None
            and other["input_tokens"] is not None
            and other["output_tokens"] is not None
        ]
        paired[condition] = {
            "tasks": len(pairs),
            "mean_quality_delta": _mean(other["quality"] - baseline["quality"] for baseline, other in pairs),
            "mean_total_token_delta": _mean(token_deltas),
            "token_delta_tasks": len(token_deltas),
            "mean_elapsed_ms_delta": _mean(
                other["elapsed_ms"] - baseline["elapsed_ms"] for baseline, other in pairs
            ),
            "mean_error_delta": _mean(other["errors"] - baseline["errors"] for baseline, other in pairs),
            "mean_repeated_mistake_delta": _mean(
                other["repeated_mistakes"] - baseline["repeated_mistakes"]
                for baseline, other in pairs
            ),
        }

    return {
        "records": len(records),
        "tasks": len(by_task),
        "complete_triplets": len(complete_tasks),
        "complete_triplet_model_mismatches": mismatched_model_tasks,
        "conditions": condition_stats,
        "paired_vs_none": paired,
    }


def _fmt(value: Any, suffix: str = "") -> str:
    return "n/a" if value is None else f"{value:g}{suffix}"


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Recall evaluation",
        "",
        f"{report['records']} runs across {report['tasks']} task IDs. "
        f"{report['complete_triplets']} complete same-model triplets.",
        "",
        "| Condition | Runs | Quality / 4 | Input tokens | Output tokens | Total tokens* | Time (ms) | Actionable memory | Errors | Repeated mistakes |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for condition in CONDITIONS:
        stats = report["conditions"][condition]
        actionable = "n/a" if not stats["runs"] else f"{stats['actionable_memory_runs']}/{stats['runs']} ({stats['actionable_memory_rate']:.0%})"
        lines.append(
            f"| {condition} | {stats['runs']} | {_fmt(stats['mean_quality'])} | "
            f"{_fmt(stats['mean_input_tokens'])} | {_fmt(stats['mean_output_tokens'])} | "
            f"{_fmt(stats['mean_total_tokens'])} | {_fmt(stats['mean_elapsed_ms'])} | "
            f"{actionable} | {stats['errors']} ({_fmt(stats['mean_errors'])}/run) | "
            f"{stats['repeated_mistakes']} ({_fmt(stats['mean_repeated_mistakes'])}/run) |"
        )
    lines.extend([
        "",
        "## Paired change versus no recall",
        "",
        "Positive quality is better. Positive cost or error deltas are higher. Pairs use the same task ID and model.",
        "",
        "| Condition | Paired tasks | Quality Δ | Total tokens Δ* | Time Δ (ms) | Errors Δ | Repeated mistakes Δ |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ])
    for condition in CONDITIONS[1:]:
        stats = report["paired_vs_none"][condition]
        lines.append(
            f"| {condition} | {stats['tasks']} | {_fmt(stats['mean_quality_delta'])} | "
            f"{_fmt(stats['mean_total_token_delta'])} ({stats['token_delta_tasks']} tasks) | "
            f"{_fmt(stats['mean_elapsed_ms_delta'])} | {_fmt(stats['mean_error_delta'])} | "
            f"{_fmt(stats['mean_repeated_mistake_delta'])} |"
        )
    lines.extend([
        "",
        "* Total token means and deltas require both input and output usage.",
        f"Complete triplets with different model IDs were excluded: {report['complete_triplet_model_mismatches']}.",
        "",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jsonl", nargs="?", default="-", help="JSONL file (default: stdin)")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args(argv)

    try:
        if args.jsonl == "-":
            records = load_records(sys.stdin)
        else:
            with Path(args.jsonl).open(encoding="utf-8") as stream:
                records = load_records(stream)
        report = summarize(records)
    except (OSError, EvaluationError) as exc:
        print(f"recall_eval: {exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

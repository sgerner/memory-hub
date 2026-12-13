import io
import unittest

from recall_eval import EvaluationError, load_records, render_markdown, summarize


def row(task_id, condition, *, model="model-v1", quality=3, input_tokens=10,
        output_tokens=5, elapsed_ms=100, actionable=False, errors=0, repeated=0):
    return {
        "task_id": task_id,
        "condition": condition,
        "model": model,
        "quality": quality,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "elapsed_ms": elapsed_ms,
        "actionable_memory_use": actionable,
        "errors": errors,
        "repeated_mistakes": repeated,
    }


class RecallEvalTests(unittest.TestCase):
    def test_one_arm_only(self):
        report = summarize([row("t1", "none")])
        self.assertIsNone(report["conditions"]["broad"]["actionable_memory_rate"])
        self.assertIn("n/a", render_markdown(report))

    def test_paired_metrics_and_incomplete_triples(self):
        records = [
            row("t1", "none", quality=2, elapsed_ms=100, errors=1, repeated=1),
            row("t1", "selective", quality=4, input_tokens=20, elapsed_ms=130,
                actionable=True),
            row("t1", "broad", quality=3, input_tokens=30, elapsed_ms=180,
                actionable=True, errors=1),
            row("t2", "none", quality=3, input_tokens=None, output_tokens=None),
            row("t2", "selective", quality=3, input_tokens=None, output_tokens=None,
                elapsed_ms=120),
        ]
        report = summarize(records)
        self.assertEqual(report["complete_triplets"], 1)
        self.assertEqual(report["paired_vs_none"]["selective"]["tasks"], 2)
        self.assertEqual(report["paired_vs_none"]["selective"]["mean_quality_delta"], 1.0)
        self.assertEqual(report["paired_vs_none"]["selective"]["mean_total_token_delta"], 10.0)
        self.assertEqual(report["paired_vs_none"]["selective"]["token_delta_tasks"], 1)
        self.assertEqual(report["conditions"]["selective"]["actionable_memory_runs"], 1)
        self.assertIn("Paired change versus no recall", render_markdown(report))

    def test_requires_safe_schema_and_unique_condition_per_task(self):
        import json

        base = row("task-1", "none")
        with self.assertRaisesRegex(EvaluationError, "unsupported fields"):
            load_records(io.StringIO(json.dumps({**base, "prompt": "private text"}) + "\n"))
        with self.assertRaisesRegex(EvaluationError, "duplicate record"):
            load_records(io.StringIO("\n".join(json.dumps(base) for _ in range(2))))

    def test_model_mismatch_is_not_paired(self):
        report = summarize([
            row("t1", "none", model="model-a"),
            row("t1", "selective", model="model-b"),
            row("t1", "broad", model="model-a"),
        ])
        self.assertEqual(report["complete_triplets"], 0)
        self.assertEqual(report["complete_triplet_model_mismatches"], 1)
        self.assertEqual(report["paired_vs_none"]["selective"]["tasks"], 0)


if __name__ == "__main__":
    unittest.main()

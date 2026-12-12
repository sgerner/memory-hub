import importlib.util
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import ValidationError


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class SearchPipelineTests(unittest.TestCase):
    def test_candidate_identity_includes_category(self):
        rows = [
            {"id": 7, "category": "agent", "distance": 0.1, "lexical_rank": 0, "created_at": None},
            {"id": 7, "category": "code", "distance": 0.2, "lexical_rank": 0, "created_at": None},
        ]
        results = main.combine_candidates("multi", rows, 10)
        self.assertEqual({row["category"] for row in results}, {"agent", "code"})

    def test_candidate_ranking_does_not_need_document_payload(self):
        rows = [{"id": 1, "distance": 0.2, "lexical_rank": 0, "created_at": None}]
        result = main.combine_candidates("code", rows, 1)[0]
        self.assertNotIn("document", result)
        self.assertNotIn("metadata", result)

    def test_metadata_projection_excludes_large_columns(self):
        projection = main.metadata_projection_for_columns(
            {"id", "document", "embedding", "embedding_status", "project", "source"}
        )
        self.assertIn("project", projection)
        self.assertIn("source", projection)
        self.assertNotIn("embedding'", projection)
        self.assertNotIn("document'", projection)

    def test_filter_criteria_accepts_and_normalizes_supported_operators(self):
        for raw_op, expected_op in [
            ("=", "="),
            (">", ">"),
            (">=", ">="),
            ("<", "<"),
            ("<=", "<="),
            ("!=", "!="),
            ("in", "in"),
            ("IN", "in"),
            ("contains", "contains"),
            ("CONTAINS", "contains"),
        ]:
            with self.subTest(op=raw_op):
                criteria = main.FilterCriteria(key="project", op=raw_op, value="alpha")
                self.assertEqual(criteria.op, expected_op)

    def test_filter_criteria_rejects_unsupported_operators(self):
        for bad_op in ["INVALID_OP", "like", "==", ""]:
            with self.subTest(op=bad_op), self.assertRaises(ValidationError):
                main.FilterCriteria(key="project", op=bad_op, value="alpha")

    def test_build_metadata_where_supports_all_ops_and_rejects_unknown(self):
        filters = [
            main.FilterCriteria(key="project", op="=", value="alpha"),
            main.FilterCriteria(key="priority", op=">=", value=2),
            main.FilterCriteria(key="summary", op="CONTAINS", value="deploy"),
        ]
        where_sql, where_vals = main.build_metadata_where(
            None, filters, {"project", "priority", "summary"}
        )
        self.assertEqual(
            where_sql,
            "WHERE t.project = %s AND t.priority >= %s AND t.summary ILIKE %s",
        )
        self.assertEqual(where_vals, ["alpha", "2", "%deploy%"])

        with self.assertRaises(ValueError):
            main.build_metadata_where(
                None,
                [SimpleNamespace(key="project", op="INVALID_OP", value="alpha")],
                {"project"},
            )

    def test_search_and_search_multi_reject_unsupported_filter_operator_with_422(self):
        client = TestClient(main.app)
        headers = {"Authorization": f"Bearer {main.AUTH_TOKEN}"}

        search_resp = client.post(
            "/search",
            headers=headers,
            json={
                "query": "deploy",
                "category": "agent",
                "filters": [{"key": "project", "op": "INVALID_OP", "value": "alpha"}],
            },
        )
        self.assertEqual(search_resp.status_code, 422)

        multi_resp = client.post(
            "/search-multi",
            headers=headers,
            json={
                "query": "deploy",
                "categories": ["agent", "code"],
                "filters": [{"key": "project", "op": "INVALID_OP", "value": "alpha"}],
            },
        )
        self.assertEqual(multi_resp.status_code, 422)


if __name__ == "__main__":
    unittest.main()

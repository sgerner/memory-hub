import importlib.util
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class FakeCursor:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = []

    def execute(self, query, params=None):
        self.executed.append((query, params))

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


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

    def test_build_metadata_where_fails_closed_for_missing_columns_on_positive_filters(self):
        existing = {"id", "document", "embedding", "source"}
        self.assertEqual(
            main.build_metadata_where({"sender": "alice@example.com"}, None, existing),
            ("WHERE FALSE", []),
        )
        for op, value in [
            ("=", "alice@example.com"),
            (">", "2026-01-01"),
            (">=", "2026-01-01"),
            ("<", "2026-12-31"),
            ("<=", "2026-12-31"),
            ("in", ["prod", "staging"]),
            ("contains", "alice"),
        ]:
            criteria = [main.FilterCriteria(key="sender", op=op, value=value)]
            self.assertEqual(
                main.build_metadata_where(None, criteria, existing),
                ("WHERE FALSE", []),
                f"Expected WHERE FALSE for missing column with op={op}",
            )

    def test_build_metadata_where_not_equal_is_null_safe_and_handles_missing_column(self):
        existing = {"id", "document", "embedding", "lifecycle_status"}
        where_sql, where_vals = main.build_metadata_where(
            None,
            [main.FilterCriteria(key="lifecycle_status", op="!=", value="archived")],
            existing,
        )
        self.assertEqual(where_sql, "WHERE t.lifecycle_status IS DISTINCT FROM %s")
        self.assertEqual(where_vals, ["archived"])

        where_sql, where_vals = main.build_metadata_where(
            None,
            [main.FilterCriteria(key="lifecycle_status", op="!=", value=None)],
            existing,
        )
        self.assertEqual(where_sql, "WHERE t.lifecycle_status IS DISTINCT FROM %s")
        self.assertEqual(where_vals, [None])

        # Missing column: every row is treated as NULL
        absent = {"id", "document", "embedding"}
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="lifecycle_status", op="!=", value="archived")],
                absent,
            ),
            ("", []),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="lifecycle_status", op="!=", value=None)],
                absent,
            ),
            ("WHERE FALSE", []),
        )

    def test_build_metadata_where_in_uses_exact_any_set_matching_for_list_and_csv(self):
        existing = {"id", "document", "embedding", "tag"}
        where_sql, where_vals = main.build_metadata_where(
            None,
            [main.FilterCriteria(key="tag", op="in", value=["prod", "staging"])],
            existing,
        )
        self.assertEqual(where_sql, "WHERE t.tag = ANY(%s)")
        self.assertEqual(where_vals, [["prod", "staging"]])

        where_sql_csv, where_vals_csv = main.build_metadata_where(
            None,
            [main.FilterCriteria(key="tag", op="in", value="ai, ml")],
            existing,
        )
        self.assertEqual(where_sql_csv, "WHERE t.tag = ANY(%s)")
        self.assertEqual(where_vals_csv, [["ai", "ml"]])

        # contains stays ILIKE substring matching
        where_sql_contains, where_vals_contains = main.build_metadata_where(
            None,
            [main.FilterCriteria(key="tag", op="contains", value="ai")],
            existing,
        )
        self.assertEqual(where_sql_contains, "WHERE t.tag ILIKE %s")
        self.assertEqual(where_vals_contains, ["%ai%"])

    def test_build_metadata_where_rejects_disallowed_keys_unknown_ops_and_empty_in(self):
        existing = {"id", "document", "embedding", "embedding_status", "tag"}
        for bad_key in ("", " ", "id", "document", "embedding", "embedding_status", "tag; DROP TABLE"):
            with self.assertRaises(ValueError):
                main.build_metadata_where({bad_key: "x"}, None, existing)
            with self.assertRaises(ValueError):
                main.build_metadata_where(None, [SimpleNamespace(key=bad_key, op="=", value="x")], existing)

        for bad_op in ("eq", "not_in", "like", "ilike", ""):
            with self.assertRaises(ValueError):
                main.build_metadata_where(None, [SimpleNamespace(key="tag", op=bad_op, value="x")], existing)

        for empty_in in ([], "", " , , ", [""]):
            with self.assertRaises(ValueError):
                main.build_metadata_where(None, [SimpleNamespace(key="tag", op="in", value=empty_in)], existing)

        # Validation still fails even when an earlier filter references an absent column
        with self.assertRaises(ValueError):
            main.build_metadata_where(
                None,
                [
                    SimpleNamespace(key="sender", op="=", value="alice@example.com"),
                    SimpleNamespace(key="tag", op="eq", value="prod"),
                ],
                existing,
            )

    def test_search_category_skips_queries_when_filter_column_absent(self):
        cur = FakeCursor(rows=[{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}])
        with patch.object(
            main,
            "table_search_metadata",
            return_value=({"id", "document", "embedding", "source"}, True),
        ):
            results = main.search_category(
                cur,
                "agent",
                "quarterly report",
                "[0.1,0.2]",
                10,
                None,
                [main.FilterCriteria(key="sender", op="=", value="alice@example.com")],
            )
        self.assertEqual(results, [])
        self.assertEqual(cur.executed, [])

    def test_search_category_executes_query_when_column_exists_and_raises_422_on_invalid_filter(self):
        cur = FakeCursor(rows=[{"id": 42, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}])
        with patch.object(
            main,
            "table_search_metadata",
            return_value=({"id", "document", "embedding", "sender"}, False),
        ):
            results = main.search_category(
                cur,
                "emails",
                "quarterly report",
                "[0.1,0.2]",
                10,
                None,
                [main.FilterCriteria(key="sender", op="=", value="alice@example.com")],
            )
        self.assertEqual([r["id"] for r in results], [42])
        self.assertEqual(len(cur.executed), 1)
        self.assertIn("WHERE t.sender = %s", cur.executed[0][0])

        with patch.object(
            main,
            "table_search_metadata",
            return_value=({"id", "document", "embedding", "sender"}, False),
        ):
            with self.assertRaises(HTTPException) as ctx:
                main.search_category(
                    cur,
                    "emails",
                    "quarterly report",
                    "[0.1,0.2]",
                    10,
                    None,
                    [SimpleNamespace(key="sender", op="eq", value="alice@example.com")],
                )
        self.assertEqual(ctx.exception.status_code, 422)

    def test_search_and_search_multi_preserve_422_validation_errors(self):
        client = TestClient(main.app)
        headers = {"Authorization": "Bearer test"}

        for endpoint, base_payload in [
            ("/search", {"query": "hello", "category": "agent"}),
            ("/search-multi", {"query": "hello", "categories": ["agent", "emails"]}),
        ]:
            # Unknown operator -> 422
            resp = client.post(
                endpoint,
                headers=headers,
                json={**base_payload, "filters": [{"key": "tag", "op": "eq", "value": "prod"}]},
            )
            self.assertEqual(resp.status_code, 422)

            # Disallowed internal key -> 422
            resp = client.post(
                endpoint,
                headers=headers,
                json={**base_payload, "filters": [{"key": "embedding_status", "op": "=", "value": "ready"}]},
            )
            self.assertEqual(resp.status_code, 422)

            # Disallowed metadata key -> 422
            resp = client.post(
                endpoint,
                headers=headers,
                json={**base_payload, "metadata": {"document": "secret"}},
            )
            self.assertEqual(resp.status_code, 422)

            # Empty `in` value set -> 422
            resp = client.post(
                endpoint,
                headers=headers,
                json={**base_payload, "filters": [{"key": "tag", "op": "in", "value": []}]},
            )
            self.assertEqual(resp.status_code, 422)

        # Invalid category in /search-multi must remain 422 (not 500)
        resp = client.post(
            "/search-multi",
            headers=headers,
            json={"query": "hello", "categories": ["not_a_category"]},
        )
        self.assertEqual(resp.status_code, 422)


if __name__ == "__main__":
    unittest.main()

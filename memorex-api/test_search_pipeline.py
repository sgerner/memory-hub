import importlib.util
import os
import sys
import unittest
from pathlib import Path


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

    def test_combine_candidates_applies_retention_soft_decay(self):
        from datetime import datetime, timedelta, timezone

        old_ts = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
        rows = [
            {"id": 1, "distance": 0.3, "lexical_rank": 0.5, "created_at": old_ts, "retention": "ephemeral"},
            {"id": 2, "distance": 0.3, "lexical_rank": 0.5, "created_at": old_ts, "retention": "normal"},
            {"id": 3, "distance": 0.3, "lexical_rank": 0.5, "created_at": old_ts, "retention": None},
            {"id": 4, "distance": 0.3, "lexical_rank": 0.5, "created_at": old_ts, "retention": "durable"},
        ]

        results = main.combine_candidates("agent", rows, 10, recency_decay=365.0)
        by_id = {row["id"]: row for row in results}

        self.assertEqual(results[0]["id"], 4)
        self.assertEqual(results[-1]["id"], 1)
        self.assertGreater(by_id[4]["score"], by_id[2]["score"])
        self.assertAlmostEqual(by_id[2]["score"], by_id[3]["score"], places=6)
        self.assertGreater(by_id[2]["score"], by_id[1]["score"])

        # Durable keeps full score (multiplier 1.0); normal decays to ~0.5; ephemeral decays faster (~0.5^4)
        base_score = main.combine_candidates("agent", [rows[3]], 1, recency_decay=None)[0]["score"]
        self.assertAlmostEqual(by_id[4]["score"], base_score, places=6)
        self.assertAlmostEqual(by_id[2]["score"], base_score * 0.5, places=3)
        self.assertAlmostEqual(
            by_id[1]["score"],
            base_score * (0.5 ** (1.0 / main.SEARCH_EPHEMERAL_DECAY_RATIO)),
            places=3,
        )

    def test_combine_candidates_disabling_decay_keeps_ephemeral_equal(self):
        from datetime import datetime, timedelta, timezone

        old_ts = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
        rows = [
            {"id": 1, "distance": 0.3, "lexical_rank": 0.5, "created_at": old_ts, "retention": "ephemeral"},
            {"id": 2, "distance": 0.3, "lexical_rank": 0.5, "created_at": old_ts, "retention": "durable"},
        ]
        results = main.combine_candidates("agent", rows, 10, recency_decay=None)
        self.assertAlmostEqual(results[0]["score"], results[1]["score"], places=6)

    def test_combine_candidates_preserves_retention_for_search_multi_parity(self):
        from datetime import datetime, timedelta, timezone

        old_ts = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
        rows = [
            {"id": 10, "category": "agent", "distance": 0.25, "lexical_rank": 0.4, "created_at": old_ts, "retention": "durable"},
            {"id": 11, "category": "agent", "distance": 0.25, "lexical_rank": 0.4, "created_at": old_ts, "retention": "normal"},
            {"id": 12, "category": "agent", "distance": 0.25, "lexical_rank": 0.4, "created_at": old_ts, "retention": "ephemeral"},
        ]
        single_pass = main.combine_candidates("agent", rows, 10, recency_decay=180.0)
        self.assertEqual([r["retention"] for r in single_pass], ["durable", "normal", "ephemeral"])

        # Simulate /search-multi second combine_candidates call
        multi_pass = main.combine_candidates("multi", single_pass, 10, recency_decay=180.0)
        self.assertEqual([r["id"] for r in single_pass], [r["id"] for r in multi_pass])
        for first, second in zip(single_pass, multi_pass):
            self.assertAlmostEqual(first["score"], second["score"], places=4)

    def test_search_category_handles_present_and_missing_retention_column(self):
        from unittest.mock import patch

        class FakeCursor:
            def __init__(self, rows):
                self.queries = []
                self._rows = rows

            def execute(self, sql, params=None):
                self.queries.append(sql)

            def fetchall(self):
                return self._rows

        sample_rows = [
            {"id": 1, "created_at": None, "retention": "durable", "distance": 0.2, "lexical_rank": 0.0}
        ]

        cur_with_col = FakeCursor(sample_rows)
        with patch.object(main, "table_search_metadata", return_value=({"id", "created_at", "retention", "document"}, True)):
            main.search_category(cur_with_col, "agent", "project architecture", "[0.1]", 5, None, None, 365.0)
        select_queries = [q for q in cur_with_col.queries if "SELECT id, created_at" in q]
        self.assertEqual(len(select_queries), 2)
        for q in select_queries:
            self.assertIn("SELECT id, created_at, retention,", q)

        cur_without_col = FakeCursor([{"id": 1, "created_at": None, "retention": None, "distance": 0.2, "lexical_rank": 0.0}])
        with patch.object(main, "table_search_metadata", return_value=({"id", "created_at", "document"}, True)):
            main.search_category(cur_without_col, "agent", "project architecture", "[0.1]", 5, None, None, 365.0)
        select_queries_missing = [q for q in cur_without_col.queries if "SELECT id, created_at" in q]
        self.assertEqual(len(select_queries_missing), 2)
        for q in select_queries_missing:
            self.assertIn("SELECT id, created_at, NULL::text AS retention,", q)

    def test_hydrate_candidates_strips_temporary_created_at_and_retention(self):
        from contextlib import contextmanager
        from unittest.mock import patch

        class FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                pass

            def fetchall(self):
                return [{"id": 1, "document": "durable note", "metadata": {"retention": "durable"}}]

        class FakeConn:
            def cursor(self):
                return FakeCursor()

        @contextmanager
        def fake_db():
            yield FakeConn()

        candidates = [
            {"id": 1, "category": "agent", "distance": 0.1, "lexical_rank": 0.0, "created_at": "1700000000", "retention": "durable", "score": 0.9}
        ]
        with patch.object(main, "get_db_connection", fake_db), patch.object(
            main, "table_search_metadata", return_value=({"id", "document", "retention"}, False)
        ):
            hydrated = main.hydrate_candidates(candidates)

        self.assertEqual(len(hydrated), 1)
        self.assertNotIn("created_at", hydrated[0])
        self.assertNotIn("retention", hydrated[0])
        self.assertEqual(hydrated[0]["metadata"], {"retention": "durable"})
        self.assertEqual(hydrated[0]["document"], "durable note")


if __name__ == "__main__":
    unittest.main()

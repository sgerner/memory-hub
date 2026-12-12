import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class _StubCursor:
    def __init__(self, rows=None):
        self.rows = rows if rows is not None else []
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return list(self.rows)


class _StubConnection:
    def __init__(self, rows=None):
        self.autocommit = False
        self.rows = rows if rows is not None else []
        self.committed = 0
        self.rolled_back = 0

    def cursor(self):
        return _StubCursor(self.rows)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1


class _TrackingPool:
    def __init__(self, rows=None):
        self.rows = rows if rows is not None else []
        self.active = 0
        self.peak = 0
        self.checkouts = 0

    def getconn(self):
        self.active += 1
        self.checkouts += 1
        if self.active > self.peak:
            self.peak = self.active
        return _StubConnection(self.rows)

    def putconn(self, conn):
        self.active -= 1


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

    def test_search_holds_single_db_connection_only_during_sql(self):
        pool = _TrackingPool(
            rows=[{"id": 42, "document": "hydrated doc", "metadata": {"source": "unit"}}]
        )
        observed_active = {}

        def fake_embedding(query):
            observed_active["embedding"] = pool.active
            return [0.1, 0.2, 0.3]

        def fake_search_category(cur, category, query_text, emb_str, limit, metadata, filters, recency_decay):
            observed_active["search_category"] = pool.active
            return [{"id": 42, "category": category, "score": 0.95, "created_at": "2026-01-01"}]

        def fake_rerank(query_text, candidates, limit):
            observed_active["rerank"] = pool.active
            return candidates[:limit]

        req = main.SearchQuery(query="find memory", category="code", limit=5)
        with (
            patch.object(main, "db_pool", pool),
            patch.object(main, "get_cached_embedding", side_effect=fake_embedding),
            patch.object(main, "search_category", side_effect=fake_search_category),
            patch.object(main, "table_search_metadata", return_value=({"id", "document", "source"}, False)),
            patch.object(main, "rerank_candidates", side_effect=fake_rerank),
        ):
            response = main.search(req, token="test")

        self.assertTrue(response["success"])
        self.assertEqual(len(response["results"]), 1)
        self.assertEqual(response["results"][0]["document"], "hydrated doc")
        self.assertEqual(response["results"][0]["metadata"], {"source": "unit"})
        self.assertEqual(observed_active["embedding"], 0)
        self.assertEqual(observed_active["search_category"], 1)
        self.assertEqual(observed_active["rerank"], 0)
        self.assertEqual(pool.peak, 1)
        self.assertEqual(pool.checkouts, 1)
        self.assertEqual(pool.active, 0)

    def test_search_embedding_failure_does_not_touch_db_pool(self):
        pool = _TrackingPool()
        req = main.SearchQuery(query="empty embedding", category="code", limit=5)
        with (
            patch.object(main, "db_pool", pool),
            patch.object(main, "get_cached_embedding", return_value=[]),
        ):
            with self.assertRaises(main.HTTPException) as ctx:
                main.search(req, token="test")
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(pool.checkouts, 0)
        self.assertEqual(pool.peak, 0)

    def test_hydrate_candidates_empty_checks_out_zero_connections(self):
        pool = _TrackingPool()
        with patch.object(main, "db_pool", pool):
            results = main.hydrate_candidates([])
        self.assertEqual(results, [])
        self.assertEqual(pool.checkouts, 0)
        self.assertEqual(pool.peak, 0)

    def test_hydrate_candidates_without_cur_opens_pool_connection(self):
        pool = _TrackingPool(
            rows=[{"id": 9, "document": "standalone doc", "metadata": {"project": "hub"}}]
        )
        items = [{"id": 9, "category": "code", "score": 0.8, "created_at": "2026-01-01"}]
        with (
            patch.object(main, "db_pool", pool),
            patch.object(main, "table_search_metadata", return_value=({"id", "document", "project"}, False)),
        ):
            results = main.hydrate_candidates(items)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["document"], "standalone doc")
        self.assertEqual(results[0]["metadata"], {"project": "hub"})
        self.assertNotIn("created_at", results[0])
        self.assertEqual(pool.checkouts, 1)
        self.assertEqual(pool.peak, 1)
        self.assertEqual(pool.active, 0)

    def test_hydrate_candidates_with_cur_reuses_cursor_without_pool_checkout(self):
        pool = _TrackingPool()
        cur = _StubCursor(
            rows=[{"id": 11, "document": "shared cur doc", "metadata": {"source": "shared"}}]
        )
        items = [{"id": 11, "category": "code", "score": 0.7}]
        with (
            patch.object(main, "db_pool", pool),
            patch.object(main, "table_search_metadata", return_value=({"id", "document", "source"}, False)),
        ):
            results = main.hydrate_candidates(items, cur=cur)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["document"], "shared cur doc")
        self.assertEqual(pool.checkouts, 0)
        self.assertEqual(len(cur.executed), 1)


if __name__ == "__main__":
    unittest.main()

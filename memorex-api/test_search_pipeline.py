import importlib.util
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class _RecordingCursor:
    def __init__(self, executed: list[tuple[str, list]]):
        self.executed = executed
        self._rows: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        sql_norm = " ".join(sql.split())
        self.executed.append((sql_norm, list(params) if params is not None else []))
        if "FROM memory_" in sql_norm and "LIMIT %s" in sql_norm:
            if "NULL::double precision AS distance" in sql_norm:
                self._rows = [{"id": 2, "created_at": None, "distance": None, "lexical_rank": 0.9}]
            else:
                self._rows = [{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}]
        elif "WHERE id = ANY(%s)" in sql_norm:
            ids = params[1]
            self._rows = [{"id": row_id, "document": f"doc-{row_id}", "metadata": {}} for row_id in ids]
        else:
            self._rows = []

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


def _extract_search_limits(executed: list[tuple[str, list]]) -> tuple[list[int], list[int]]:
    vector_limits: list[int] = []
    lexical_limits: list[int] = []
    for sql_norm, params in executed:
        if "FROM memory_" not in sql_norm or "LIMIT %s" not in sql_norm:
            continue
        if "NULL::double precision AS distance" in sql_norm:
            lexical_limits.append(int(params[-1]))
        else:
            vector_limits.append(int(params[-1]))
    return vector_limits, lexical_limits


class SearchPipelineTests(unittest.TestCase):
    def tearDown(self):
        main.search_cache.clear()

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

    def test_search_category_sql_limits(self):
        cases = [
            # (limit, base_limit, lexical_multiplier, expected_vector, expected_lexical)
            (10, 5, 4, 20, 20),
            (2, 1, 4, 20, 20),
            (6, 3, 4, 20, 20),
            (100, 50, 4, 100, 200),
            (30, None, 4, 60, 120),
            (100, 50, 1, 100, 100),
        ]
        for limit, base_limit, lex_mult, expected_vec, expected_lex in cases:
            executed: list[tuple[str, list]] = []
            cur = _RecordingCursor(executed)
            with (
                mock.patch.object(main, "SEARCH_LEXICAL_MULTIPLIER", lex_mult),
                mock.patch.object(main, "table_search_metadata", return_value=({"id", "document", "created_at"}, True)),
            ):
                main.search_category(
                    cur,
                    "agent",
                    "deployment architecture notes",
                    "[0.1,0.2]",
                    limit,
                    None,
                    base_limit=base_limit,
                )
            vector_limits, lexical_limits = _extract_search_limits(executed)
            self.assertEqual(vector_limits, [expected_vec], f"vector_limit mismatch for case {(limit, base_limit, lex_mult)}")
            self.assertEqual(lexical_limits, [expected_lex], f"lexical_limit mismatch for case {(limit, base_limit, lex_mult)}")

    def test_search_multi_sql_limits_and_reuses_shared_executor(self):
        executed: list[tuple[str, list]] = []

        class _FakeConn:
            def cursor(self):
                return _RecordingCursor(executed)

        @contextmanager
        def _fake_db():
            yield _FakeConn()

        categories = ["agent", "code", "documents"]
        with (
            mock.patch.object(main, "get_db_connection", _fake_db),
            mock.patch.object(main, "table_search_metadata", return_value=({"id", "document", "created_at"}, True)),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "SEARCH_LEXICAL_MULTIPLIER", 4),
        ):
            main.search_cache.clear()
            first = main.search_multi(
                main.MultiSearchQuery(query="deployment architecture", categories=categories, limit=5),
                token="test",
            )
            self.assertTrue(first["success"])
            first_executor = main.search_executor
            self.assertIsNotNone(first_executor)
            self.assertFalse(first_executor._shutdown)
            vec_limits_5, lex_limits_5 = _extract_search_limits(executed)
            self.assertEqual(vec_limits_5, [20, 20, 20])
            self.assertEqual(lex_limits_5, [20, 20, 20])

            executed.clear()
            main.search_cache.clear()
            second = main.search_multi(
                main.MultiSearchQuery(query="deployment architecture", categories=categories, limit=50),
                token="test",
            )
            self.assertTrue(second["success"])
            second_executor = main.search_executor
            self.assertIs(first_executor, second_executor)
            self.assertFalse(second_executor._shutdown)
            vec_limits_50, lex_limits_50 = _extract_search_limits(executed)
            self.assertEqual(vec_limits_50, [100, 100, 100])
            self.assertEqual(lex_limits_50, [200, 200, 200])

    def test_search_multi_timeout_preserves_shared_executor(self):
        executor = main.get_search_executor()

        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", return_value=[]),
            mock.patch.object(main, "hydrate_candidates", return_value=[]),
            mock.patch.object(main, "as_completed", side_effect=main.FuturesTimeoutError()),
        ):
            main.search_cache.clear()
            response = main.search_multi(
                main.MultiSearchQuery(query="slow query", categories=["agent", "code"], limit=5),
                token="test",
            )
            self.assertTrue(response["success"])
            self.assertIs(main.search_executor, executor)
            self.assertFalse(executor._shutdown)


if __name__ == "__main__":
    unittest.main()

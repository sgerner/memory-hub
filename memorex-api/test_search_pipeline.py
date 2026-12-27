import contextlib
import importlib.util
import math
import os
import sys
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from unittest.mock import patch

import psycopg2
from fastapi.testclient import TestClient


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class _FakeCursor:
    def __init__(self, columns: set[str], rows: list[dict]):
        self.columns = columns
        self.rows = rows
        self.executed: list[tuple[str, object]] = []
        self._last_result: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query: str, params=None):
        self.executed.append((query, params))
        normalized = " ".join(query.split())
        if normalized.startswith("SELECT to_regclass"):
            self._last_result = [{"to_regclass": params[0]}]
        elif "FROM information_schema.columns" in normalized:
            if "column_name='needs_enrichment'" in normalized:
                self._last_result = (
                    [{"column_name": "needs_enrichment"}]
                    if "needs_enrichment" in self.columns
                    else []
                )
            else:
                self._last_result = [{"column_name": col} for col in sorted(self.columns)]
        else:
            self._last_result = list(self.rows)

    def fetchone(self):
        return self._last_result[0] if self._last_result else None

    def fetchall(self):
        return list(self._last_result)


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


class FakeCursor:
    def __init__(self, responses=None):
        self.executed = []
        self._responses = list(responses or [])

    def execute(self, query, params=None):
        self.executed.append((query, list(params) if params is not None else None))

    def fetchone(self):
        return self._responses.pop(0) if self._responses else None

    def fetchall(self):
        return self._responses.pop(0) if self._responses else []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class ExplainFakeCursor:
    def __init__(self, vector_rows, lexical_rows=None, lexical_timeout=False):
        self.vector_rows = vector_rows
        self.lexical_rows = lexical_rows or []
        self.lexical_timeout = lexical_timeout
        self.executed = []
        self._last_rows = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if "ts_rank_cd" in sql:
            if self.lexical_timeout:
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
            self._last_rows = list(self.lexical_rows)
        elif "ORDER BY embedding" in sql:
            self._last_rows = list(self.vector_rows)
        else:
            self._last_rows = []

    def fetchall(self):
        return list(self._last_rows)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class SearchPipelineTests(unittest.TestCase):
    def test_search_holds_single_db_connection_only_during_sql(self):
        pool = _TrackingPool(
            rows=[{"id": 42, "document": "hydrated doc", "metadata": {"source": "unit"}}]
        )
        observed_active = {}

        def fake_embedding(query):
            observed_active["embedding"] = pool.active
            return [0.1, 0.2, 0.3]

        def fake_search_category(cur, category, query_text, emb_str, limit, metadata, filters, recency_decay, include_inactive=True, project=None, base_limit=None):
            observed_active["search_category"] = pool.active
            return [{"id": 42, "category": category, "score": 0.95, "created_at": "2026-01-01"}]

        def fake_rerank(query_text, candidates, limit, **kwargs):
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

    def test_search_embedding_failure_uses_lexical_and_releases_pool(self):
        pool = _TrackingPool()
        req = main.SearchQuery(query="empty embedding", category="code", limit=5)
        with (
            patch.object(main, "db_pool", pool),
            patch.object(main, "get_cached_embedding", return_value=[]),
            patch.object(main, "table_search_metadata", return_value=({"id","document","created_at"}, True)),
        ):
            result = main.search(req, token="test")
        self.assertTrue(result["embedding_fallback"])
        self.assertGreater(pool.checkouts, 0)
        self.assertEqual(pool.active, 0)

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

    def test_build_metadata_where_equality_treats_missing_column_as_null(self):
        existing = {"id", "document", "embedding", "source", "lifecycle_status"}
        absent = {"id", "document", "embedding", "source"}

        # Existing column: null equality emits IS NULL
        self.assertEqual(
            main.build_metadata_where({"lifecycle_status": None}, None, existing),
            ("WHERE t.lifecycle_status IS NULL", []),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="lifecycle_status", op="=", value=None)],
                existing,
            ),
            ("WHERE t.lifecycle_status IS NULL", []),
        )

        # Missing column: every row is treated as NULL
        self.assertEqual(
            main.build_metadata_where({"lifecycle_status": None}, None, absent),
            ("", []),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="lifecycle_status", op="=", value=None)],
                absent,
            ),
            ("", []),
        )

        # Missing column with non-null equality still fails closed
        self.assertEqual(
            main.build_metadata_where({"lifecycle_status": "active"}, None, absent),
            ("WHERE FALSE", []),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="lifecycle_status", op="=", value="active")],
                absent,
            ),
            ("WHERE FALSE", []),
        )

        # Combined with present-column filter: other clauses are preserved
        self.assertEqual(
            main.build_metadata_where({"lifecycle_status": None, "source": "docs"}, None, absent),
            ("WHERE t.source = %s", ["docs"]),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [
                    main.FilterCriteria(key="lifecycle_status", op="=", value=None),
                    main.FilterCriteria(key="source", op="=", value="docs"),
                ],
                absent,
            ),
            ("WHERE t.source = %s", ["docs"]),
        )

        # Combined with include_inactive=False: active lifecycle clause is still emitted
        expected_lifecycle = main.active_lifecycle_clause(existing, False, alias="t")
        self.assertTrue(expected_lifecycle)
        self.assertEqual(
            main.build_metadata_where(
                {"sender": None},
                None,
                existing,
                include_inactive=False,
            ),
            (f"WHERE {expected_lifecycle}", []),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="sender", op="=", value=None)],
                existing,
                include_inactive=False,
            ),
            (f"WHERE {expected_lifecycle}", []),
        )

        # Combined with an unsatisfiable filter: still returns WHERE FALSE
        self.assertEqual(
            main.build_metadata_where(
                {"sender": None},
                [main.FilterCriteria(key="recipient", op="=", value="bob@example.com")],
                absent,
            ),
            ("WHERE FALSE", []),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [
                    main.FilterCriteria(key="sender", op="=", value=None),
                    main.FilterCriteria(key="sender", op="!=", value=None),
                ],
                absent,
            ),
            ("WHERE FALSE", []),
        )

        # Invalid keys still raise ValueError even when value is None and column is absent
        for bad_key in ("id", "embedding", "sender; DROP TABLE"):
            with self.assertRaises(ValueError):
                main.build_metadata_where({bad_key: None}, None, absent)
            with self.assertRaises(ValueError):
                main.build_metadata_where(
                    None,
                    [SimpleNamespace(key=bad_key, op="=", value=None)],
                    absent,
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

        # contains stays ILIKE substring matching with LIKE wildcard escaping
        where_sql_contains, where_vals_contains = main.build_metadata_where(
            None,
            [main.FilterCriteria(key="tag", op="contains", value="ai")],
            existing,
        )
        self.assertEqual(where_sql_contains, "WHERE t.tag ILIKE %s ESCAPE '\\'")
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

    def test_build_metadata_where_numeric_equality_ranges_and_in(self):
        existing = {"id", "document", "embedding", "importance", "score", "delta"}
        regex = main.NUMERIC_METADATA_REGEX

        # metadata equality with int, float, trimmed numeric string, trailing zeros
        for raw, expected in [(1, "1"), (1.0, "1.0"), ("1", "1"), (" 1.50 ", "1.50"), (-0.5, "-0.5")]:
            where_sql, where_vals = main.build_metadata_where({"importance": raw}, None, existing)
            self.assertEqual(
                where_sql,
                f"WHERE (CASE WHEN btrim(t.importance) ~ '{regex}' "
                "THEN btrim(t.importance)::numeric = %s::numeric ELSE FALSE END)",
            )
            self.assertEqual(where_vals, [expected])

        # filters '=' and range operators with positive, decimal, and negative numbers
        for op, raw, expected in [
            ("=", 1, "1"),
            ("=", "1.0", "1.0"),
            (">", 2, "2"),
            (">=", "0.80", "0.80"),
            ("<", -2, "-2"),
            ("<=", "-10.25", "-10.25"),
        ]:
            where_sql, where_vals = main.build_metadata_where(
                None,
                [main.FilterCriteria(key="score", op=op, value=raw)],
                existing,
            )
            self.assertEqual(
                where_sql,
                f"WHERE (CASE WHEN btrim(t.score) ~ '{regex}' "
                f"THEN btrim(t.score)::numeric {op} %s::numeric ELSE FALSE END)",
            )
            self.assertEqual(where_vals, [expected])

        # filters '!=' uses IS DISTINCT FROM ::numeric and returns TRUE for NULL / non-numeric rows
        where_sql, where_vals = main.build_metadata_where(
            None,
            [main.FilterCriteria(key="importance", op="!=", value=1)],
            existing,
        )
        self.assertEqual(
            where_sql,
            f"WHERE (CASE WHEN btrim(t.importance) ~ '{regex}' "
            "THEN btrim(t.importance)::numeric IS DISTINCT FROM %s::numeric ELSE TRUE END)",
        )
        self.assertEqual(where_vals, ["1"])

        # Missing column with numeric '!=' still treats all rows as NULL (distinct from 1)
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="missing_num", op="!=", value=1)],
                existing,
            ),
            ("", []),
        )

        # filters 'in' with all-numeric list or CSV uses ANY(%s::numeric[])
        for raw, expected in [([1, 2.5, -3], ["1", "2.5", "-3"]), ("1, 1.50, -2", ["1", "1.50", "-2"])]:
            where_sql, where_vals = main.build_metadata_where(
                None,
                [main.FilterCriteria(key="delta", op="in", value=raw)],
                existing,
            )
            self.assertEqual(
                where_sql,
                f"WHERE (CASE WHEN btrim(t.delta) ~ '{regex}' "
                "THEN btrim(t.delta)::numeric = ANY(%s::numeric[]) ELSE FALSE END)",
            )
            self.assertEqual(where_vals, [expected])

        # Mixed numeric + non-numeric 'in' falls back to text ANY(%s)
        for mixed, expected in (
            ([1, "high"], ["1", "high"]),
            (["007", "7"], ["007", "7"]),
            ([True, 1], ["true", "True", "1"]),
        ):
            where_sql, where_vals = main.build_metadata_where(
                None,
                [main.FilterCriteria(key="delta", op="in", value=mixed)],
                existing,
            )
            self.assertEqual(where_sql, "WHERE t.delta = ANY(%s)")
            self.assertEqual(where_vals, [expected])

    def test_build_metadata_where_preserves_text_for_non_numeric_edge_cases(self):
        existing = {"id", "document", "embedding", "flag", "code", "date", "score"}

        self.assertEqual(
            main.build_metadata_where({"project": "1.0"}, None, {"project"}),
            ("WHERE t.project = %s", ["1.0"]),
        )

        # Booleans must never be treated as numeric (isinstance(True, int) is True)
        for flag, expected in ((True, "true"), (False, "false")):
            self.assertEqual(
                main.build_metadata_where({"flag": flag}, None, existing),
                ("WHERE LOWER(t.flag) = %s", [expected]),
            )
            self.assertEqual(
                main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="flag", op="!=", value=flag)],
                    existing,
                ),
                ("WHERE LOWER(t.flag) IS DISTINCT FROM %s", [expected]),
            )

        # Non-finite floats stay text predicates
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            self.assertEqual(
                main.build_metadata_where({"score": bad_float}, None, existing),
                ("WHERE t.score = %s", [str(bad_float)]),
            )

        # Leading-zero strings and ISO dates stay text predicates
        for text_val in ("007", "00", "-01", "01.5", "2026-01-01", "1.2.3"):
            self.assertEqual(
                main.build_metadata_where({"code": text_val}, None, existing),
                ("WHERE t.code = %s", [text_val]),
            )
            self.assertEqual(
                main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="date", op=">=", value=text_val)],
                    existing,
                ),
                ("WHERE t.date >= %s", [text_val]),
            )

        # contains stays ILIKE even for numeric values
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="score", op="contains", value=10)],
                existing,
            ),
            ("WHERE t.score ILIKE %s ESCAPE '\\'", ["%10%"]),
        )

    def test_build_metadata_where_custom_and_builtin_numeric_string_ranges(self):
        existing = {"id", "document", "embedding", "attempt", "temp_c", "latency_ms", "created_at", "project", "code"}
        regex = main.NUMERIC_METADATA_REGEX

        # Ordered range operators parse canonical numeric strings on any metadata key
        cases = [
            ("attempt", ">", "9", "9"),
            ("attempt", ">", "10", "10"),
            ("attempt", ">=", " 10 ", "10"),
            ("temp_c", "<", "-5", "-5"),
            ("temp_c", "<=", " -5.25 ", "-5.25"),
            ("latency_ms", ">=", "0.75", "0.75"),
            ("latency_ms", "<", "0", "0"),
            ("created_at", ">=", "1700000000", "1700000000"),
            ("created_at", "<=", "1700000100.5", "1700000100.5"),
        ]
        for key, op, raw, expected in cases:
            with self.subTest(key=key, op=op, raw=raw):
                where_sql, where_vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key=key, op=op, value=raw)],
                    existing,
                )
                self.assertEqual(
                    where_sql,
                    f"WHERE (CASE WHEN btrim(t.{key}) ~ '{regex}' "
                    f"THEN btrim(t.{key})::numeric {op} %s::numeric ELSE FALSE END)",
                )
                self.assertEqual(where_vals, [expected])

        # String-encoded range filter matches numeric-typed filter SQL & params
        str_sql, str_vals = main.build_metadata_where(
            None,
            [main.FilterCriteria(key="attempt", op=">", value="9")],
            existing,
        )
        int_sql, int_vals = main.build_metadata_where(
            None,
            [main.FilterCriteria(key="attempt", op=">", value=9)],
            existing,
        )
        self.assertEqual((str_sql, str_vals), (int_sql, int_vals))

        # Non-allowlisted equality / inequality / in still stay exact TEXT predicates
        self.assertEqual(
            main.build_metadata_where({"project": "1.0"}, None, existing),
            ("WHERE t.project = %s", ["1.0"]),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="attempt", op="=", value="9")],
                existing,
            ),
            ("WHERE t.attempt = %s", ["9"]),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="attempt", op="!=", value="9")],
                existing,
            ),
            ("WHERE t.attempt IS DISTINCT FROM %s", ["9"]),
        )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="attempt", op="in", value=["9", "10"])],
                existing,
            ),
            ("WHERE t.attempt = ANY(%s)", [["9", "10"]]),
        )

        # Non-canonical strings stay raw TEXT predicates even for ordered range operators
        for text_val in ("007", "00", "-01", "01.5", "2026-01-01", "1.2.3", "  ", "NaN", "1e5"):
            for op in (">", ">=", "<", "<="):
                with self.subTest(op=op, text_val=text_val):
                    where_sql, where_vals = main.build_metadata_where(
                        None,
                        [main.FilterCriteria(key="code", op=op, value=text_val)],
                        existing,
                    )
                    self.assertEqual(where_sql, f"WHERE t.code {op} %s")
                    self.assertEqual(where_vals, [text_val])

    def test_custom_key_numeric_string_range_evaluation_on_synthetic_rows(self):
        from decimal import Decimal

        def eval_range(rows, key, op, filter_val):
            where_sql, where_vals = main.build_metadata_where(
                None,
                [main.FilterCriteria(key=key, op=op, value=filter_val)],
                {key},
            )
            self.assertIn("::numeric", where_sql)
            self.assertEqual(len(where_vals), 1)
            rhs = Decimal(where_vals[0])
            matched = []
            for row_id, raw_val in rows:
                if raw_val is None:
                    continue
                trimmed = raw_val.strip()
                if not main.NUMERIC_METADATA_PATTERN.fullmatch(trimmed):
                    continue
                lhs = Decimal(trimmed)
                if (
                    (op == ">" and lhs > rhs)
                    or (op == ">=" and lhs >= rhs)
                    or (op == "<" and lhs < rhs)
                    or (op == "<=" and lhs <= rhs)
                ):
                    matched.append(row_id)
            return matched

        attempt_rows = [(1, "2"), (2, "9"), (3, "10"), (4, "100"), (5, "invalid"), (6, None)]
        self.assertEqual(eval_range(attempt_rows, "attempt", ">", "9"), [3, 4])
        self.assertEqual(eval_range(attempt_rows, "attempt", ">", 9), [3, 4])
        self.assertEqual(eval_range(attempt_rows, "attempt", ">", "10"), [4])
        self.assertEqual(eval_range(attempt_rows, "attempt", ">=", "10"), [3, 4])
        self.assertEqual(eval_range(attempt_rows, "attempt", "<=", "9"), [1, 2])

        temp_rows = [(1, "-2"), (2, "-5"), (3, "-10"), (4, "-20"), (5, "n/a"), (6, None)]
        self.assertEqual(eval_range(temp_rows, "temp_c", "<", "-5"), [3, 4])
        self.assertEqual(eval_range(temp_rows, "temp_c", "<", -5), [3, 4])
        self.assertEqual(eval_range(temp_rows, "temp_c", ">=", "-5"), [1, 2])

    def test_build_metadata_where_custom_key_numeric_in_preserves_scalar_types(self):
        existing = {"id", "document", "embedding", "rating", "project_id", "flag"}
        regex = main.NUMERIC_METADATA_REGEX

        # FilterCriteria preserves native scalar types for `in` lists and strips strings
        numeric_filter = main.FilterCriteria(key="rating", op="in", value=[10, 20.0])
        self.assertEqual(numeric_filter.value, [10, 20.0])
        self.assertEqual([type(v) for v in numeric_filter.value], [int, float])

        mixed_filter = main.FilterCriteria(key="rating", op="in", value=[10, " 20 ", True, False])
        self.assertEqual(mixed_filter.value, [10, "20", True, False])
        self.assertEqual([type(v) for v in mixed_filter.value], [int, str, bool, bool])

        # Empty lists, null elements, and whitespace-only strings still raise ValueError
        for invalid in ([], [None], [1, None], [" "], ["", "  "], " , "):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    main.FilterCriteria(key="rating", op="in", value=invalid)

        # Custom metadata key with numeric `in` list compiles to numeric ANY(%s::numeric[])
        where_sql, where_vals = main.build_metadata_where(None, [numeric_filter], existing)
        self.assertEqual(
            where_sql,
            f"WHERE (CASE WHEN btrim(t.rating) ~ '{regex}' "
            "THEN btrim(t.rating)::numeric = ANY(%s::numeric[]) ELSE FALSE END)",
        )
        self.assertEqual(where_vals, [["10", "20.0"]])

        # Raw tuple and set numeric sequences also compile to numeric ANY(%s::numeric[])
        tuple_sql, tuple_vals = main.build_metadata_where(
            None,
            [SimpleNamespace(key="rating", op="in", value=(10, 20.0))],
            existing,
        )
        self.assertEqual(tuple_sql, where_sql)
        self.assertEqual(tuple_vals, [["10", "20.0"]])

        set_sql, set_vals = main.build_metadata_where(
            None,
            [SimpleNamespace(key="rating", op="in", value={10, 20})],
            existing,
        )
        self.assertEqual(set_sql, where_sql)
        self.assertEqual(len(set_vals), 1)
        self.assertEqual(sorted(set_vals[0]), ["10", "20"])

        # String IDs and CSV strings on custom keys stay text ANY(%s)
        for text_in, expected in (
            (["007", "20"], ["007", "20"]),
            ("10, 20.0", ["10", "20.0"]),
        ):
            with self.subTest(text_in=text_in):
                sql, vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="project_id", op="in", value=text_in)],
                    existing,
                )
                self.assertEqual(sql, "WHERE t.project_id = ANY(%s)")
                self.assertEqual(vals, [expected])

        # Mixed lists, booleans, and non-finite floats on custom keys fall back to text ANY(%s)
        for fallback_vals, expected_vals in (
            ([10, "20"], ["10", "20"]),
            ([True, 1], ["true", "True", "1"]),
            ([False, 0], ["false", "False", "0"]),
            ([1, float("nan")], ["1", "nan"]),
            ([1, float("inf")], ["1", "inf"]),
            ([1, float("-inf")], ["1", "-inf"]),
        ):
            with self.subTest(fallback_vals=fallback_vals):
                sql, vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="rating", op="in", value=fallback_vals)],
                    existing,
                )
                self.assertEqual(sql, "WHERE t.rating = ANY(%s)")
                self.assertEqual(vals, [expected_vals])

    def test_build_metadata_where_scientific_notation_filters(self):
        from decimal import Decimal

        existing = {"id", "document", "embedding", "delta", "score", "code", "metric"}
        regex = main.NUMERIC_METADATA_REGEX

        # Verify normalize_metadata_value produces scientific notation for small/large floats
        self.assertEqual(main.normalize_metadata_value(0.00001), "1e-05")
        self.assertEqual(main.normalize_metadata_value(1e16), "1e+16")
        self.assertIsNotNone(main.NUMERIC_METADATA_PATTERN.fullmatch("1e-05"))
        self.assertIsNotNone(main.NUMERIC_METADATA_PATTERN.fullmatch("1e+16"))
        self.assertIsNotNone(main.NUMERIC_METADATA_PATTERN.fullmatch("-2.5E-04"))
        self.assertIsNotNone(main.NUMERIC_METADATA_PATTERN.fullmatch("1e5"))

        # Oversized exponents and malformed scientific strings fail the regex guard
        for bad_sci in ("1e99999", "1e999999", "1e-10000", "1e+99999", "01e-05", "1e", "1e+", "1e-"):
            with self.subTest(bad_sci=bad_sci):
                self.assertIsNone(main.NUMERIC_METADATA_PATTERN.fullmatch(bad_sci))
                self.assertEqual(
                    main.build_metadata_where({"delta": bad_sci}, None, existing),
                    ("WHERE t.delta = %s", [bad_sci]),
                )
                self.assertEqual(
                    main.build_metadata_where(
                        None,
                        [main.FilterCriteria(key="delta", op=">=", value=bad_sci)],
                        existing,
                    ),
                    ("WHERE t.delta >= %s", [bad_sci]),
                )

        # Allowlisted keys: '=', '!=', 'in', and range operators with float and scientific strings
        for raw, expected in [
            (0.00001, "1e-05"),
            (1e16, "1e+16"),
            ("1e-05", "1e-05"),
            (" 1e+16 ", "1e+16"),
            ("-2.5E-04", "-2.5E-04"),
            ("1e5", "1e5"),
        ]:
            with self.subTest(eq_raw=raw):
                where_sql, where_vals = main.build_metadata_where({"delta": raw}, None, existing)
                self.assertEqual(
                    where_sql,
                    f"WHERE (CASE WHEN btrim(t.delta) ~ '{regex}' "
                    "THEN btrim(t.delta)::numeric = %s::numeric ELSE FALSE END)",
                )
                self.assertEqual(where_vals, [expected])

                neq_sql, neq_vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="delta", op="!=", value=raw)],
                    existing,
                )
                self.assertEqual(
                    neq_sql,
                    f"WHERE (CASE WHEN btrim(t.delta) ~ '{regex}' "
                    "THEN btrim(t.delta)::numeric IS DISTINCT FROM %s::numeric ELSE TRUE END)",
                )
                self.assertEqual(neq_vals, [expected])

                for op in (">", ">=", "<", "<="):
                    range_sql, range_vals = main.build_metadata_where(
                        None,
                        [main.FilterCriteria(key="delta", op=op, value=raw)],
                        existing,
                    )
                    self.assertEqual(
                        range_sql,
                        f"WHERE (CASE WHEN btrim(t.delta) ~ '{regex}' "
                        f"THEN btrim(t.delta)::numeric {op} %s::numeric ELSE FALSE END)",
                    )
                    self.assertEqual(range_vals, [expected])

        # 'in' operator with floats and scientific-notation strings on allowlisted key
        for raw, expected in [
            ([0.00001, 0.5], ["1e-05", "0.5"]),
            ([0.00001, 1e16], ["1e-05", "1e+16"]),
            (["1e-05", "1e+16"], ["1e-05", "1e+16"]),
            ("1e-05, 1e+16", ["1e-05", "1e+16"]),
        ]:
            with self.subTest(in_raw=raw):
                where_sql, where_vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="delta", op="in", value=raw)],
                    existing,
                )
                self.assertEqual(
                    where_sql,
                    f"WHERE (CASE WHEN btrim(t.delta) ~ '{regex}' "
                    "THEN btrim(t.delta)::numeric = ANY(%s::numeric[]) ELSE FALSE END)",
                )
                self.assertEqual(where_vals, [expected])

        # Custom keys: signed scientific-notation strings parse numerically for range operators,
        # while unsigned exponent codes like '1e5' and '1E5' stay text predicates
        for raw, expected in [("1e-05", "1e-05"), ("1e+16", "1e+16"), (" -2.5E-04 ", "-2.5E-04")]:
            for op in (">", ">=", "<", "<="):
                with self.subTest(custom_signed=raw, op=op):
                    where_sql, where_vals = main.build_metadata_where(
                        None,
                        [main.FilterCriteria(key="metric", op=op, value=raw)],
                        existing,
                    )
                    self.assertEqual(
                        where_sql,
                        f"WHERE (CASE WHEN btrim(t.metric) ~ '{regex}' "
                        f"THEN btrim(t.metric)::numeric {op} %s::numeric ELSE FALSE END)",
                    )
                    self.assertEqual(where_vals, [expected])

        for unsigned_code in ("1e5", "1E5", "2e10"):
            for op in (">", ">=", "<", "<="):
                with self.subTest(custom_unsigned=unsigned_code, op=op):
                    where_sql, where_vals = main.build_metadata_where(
                        None,
                        [main.FilterCriteria(key="code", op=op, value=unsigned_code)],
                        existing,
                    )
                    self.assertEqual(where_sql, f"WHERE t.code {op} %s")
                    self.assertEqual(where_vals, [unsigned_code])

        # Custom keys with equality stay text for signed scientific strings, numeric for floats
        self.assertEqual(
            main.build_metadata_where({"metric": "1e-05"}, None, existing),
            ("WHERE t.metric = %s", ["1e-05"]),
        )
        float_eq_sql, float_eq_vals = main.build_metadata_where({"metric": 0.00001}, None, existing)
        self.assertEqual(
            float_eq_sql,
            f"WHERE (CASE WHEN btrim(t.metric) ~ '{regex}' "
            "THEN btrim(t.metric)::numeric = %s::numeric ELSE FALSE END)",
        )
        self.assertEqual(float_eq_vals, ["1e-05"])

        # Synthetic evaluation mirroring SQL guard semantics on stored scientific-notation rows
        rows = [
            (1, main.normalize_metadata_value(0.00001)),  # '1e-05'
            (2, main.normalize_metadata_value(0.5)),      # '0.5'
            (3, main.normalize_metadata_value(1e16)),     # '1e+16'
            (4, "1e999999"),                              # oversized exponent -> non-numeric
            (5, "n/a"),
            (6, None),
        ]

        def eval_rows(op, filter_val):
            where_sql, where_vals = main.build_metadata_where(
                None,
                [main.FilterCriteria(key="delta", op=op, value=filter_val)],
                {"delta"},
            )
            self.assertIn("::numeric", where_sql)
            matched = []
            for row_id, raw_val in rows:
                if raw_val is None or not main.NUMERIC_METADATA_PATTERN.fullmatch(raw_val.strip()):
                    if op == "!=":
                        matched.append(row_id)
                    continue
                lhs = Decimal(raw_val.strip())
                if op == "in":
                    rhs_set = {Decimal(v) for v in where_vals[0]}
                    ok = lhs in rhs_set
                else:
                    rhs = Decimal(where_vals[0])
                    ok = {
                        "=": lhs == rhs,
                        "!=": lhs != rhs,
                        ">": lhs > rhs,
                        ">=": lhs >= rhs,
                        "<": lhs < rhs,
                        "<=": lhs <= rhs,
                    }[op]
                if ok:
                    matched.append(row_id)
            return matched

        self.assertEqual(eval_rows("=", 0.00001), [1])
        self.assertEqual(eval_rows("=", "0.00001"), [1])
        self.assertEqual(eval_rows("=", 1e16), [3])
        self.assertEqual(eval_rows("!=", 0.00001), [2, 3, 4, 5, 6])
        self.assertEqual(eval_rows("in", [0.00001, 0.5]), [1, 2])
        self.assertEqual(eval_rows(">=", 0), [1, 2, 3])
        self.assertEqual(eval_rows(">=", "1e-05"), [1, 2, 3])
        self.assertEqual(eval_rows(">", "1e-05"), [2, 3])
        self.assertEqual(eval_rows("<=", 0.5), [1, 2])
        self.assertEqual(eval_rows(">=", 1e16), [3])

    def test_build_metadata_where_contains_escapes_like_wildcards(self):
        existing = {"id", "document", "embedding", "tag", "score"}
        cases = [
            ("user_id", "%user\\_id%"),
            ("100%", "%100\\%%"),
            ("a\\b", "%a\\\\b%"),
            ("\\%", "%\\\\\\%%"),
            ("\\_", "%\\\\\\_%"),
            ("a\\%_b", "%a\\\\\\%\\_b%"),
            ("", "%%"),
            (10, "%10%"),
            (3.14, "%3.14%"),
            (True, "%True%"),
            (False, "%False%"),
        ]
        for raw_value, expected_pattern in cases:
            with self.subTest(value=raw_value):
                where_sql, where_vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="tag", op="contains", value=raw_value)],
                    existing,
                )
                self.assertEqual(where_sql, "WHERE t.tag ILIKE %s ESCAPE '\\'")
                self.assertEqual(where_vals, [expected_pattern])

        # Non-null scalar validation and missing-column fail-closed remain intact
        for invalid in (None, ["a"], {"a": 1}):
            with self.assertRaises(ValueError):
                main.build_metadata_where(
                    None,
                    [SimpleNamespace(key="tag", op="contains", value=invalid)],
                    existing,
                )
        self.assertEqual(
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="missing_col", op="contains", value="user_id")],
                existing,
            ),
            ("WHERE FALSE", []),
        )

    def test_contains_escaped_like_pattern_literal_matching_semantics(self):
        import sqlite3

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE items (val TEXT)")
            rows = [
                "user_id",
                "USER_ID_123",
                "userXid",
                "100%",
                "100% done",
                "1000",
                "path/a\\b/file",
                "path/ab/file",
                "literal \\% and \\_ here",
                "literal % and _ here",
            ]
            conn.executemany("INSERT INTO items (val) VALUES (?)", [(r,) for r in rows])

            def query_contains(needle):
                where_sql, where_vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="val", op="contains", value=needle)],
                    {"val"},
                    alias="items",
                )
                # Translate PostgreSQL ILIKE %s to SQLite case-insensitive LIKE ?
                sqlite_sql = where_sql.replace("ILIKE %s", "LIKE ?")
                cur = conn.execute(f"SELECT val FROM items {sqlite_sql}", where_vals)
                return {r[0] for r in cur.fetchall()}

            self.assertEqual(query_contains("user_id"), {"user_id", "USER_ID_123"})
            self.assertEqual(query_contains("100%"), {"100%", "100% done"})
            self.assertEqual(query_contains("a\\b"), {"path/a\\b/file"})
            self.assertEqual(query_contains("\\%"), {"literal \\% and \\_ here"})
            self.assertEqual(query_contains("\\_"), {"literal \\% and \\_ here"})
        finally:
            conn.close()

    def test_build_metadata_where_boolean_case_insensitive_sql(self):
        existing = {"id", "document", "embedding", "needs_enrichment", "enrichment_reply_needed", "tag"}

        # Helper identifies native bools and trimmed case-insensitive boolean strings only
        for raw, expected in (
            (True, "true"),
            (False, "false"),
            ("true", "true"),
            ("True", "true"),
            ("TRUE", "true"),
            ("  true  ", "true"),
            ("false", "false"),
            ("False", "false"),
            ("FALSE", "false"),
            (" False ", "false"),
        ):
            self.assertEqual(main.parse_boolean_filter_value(raw), expected)

        for non_bool in (None, 1, 0, 1.0, "1", "0", "yes", "no", "", " ", "trueish"):
            self.assertIsNone(main.parse_boolean_filter_value(non_bool))

        # metadata equality and '=' emit LOWER(t.<key>) = %s (index-compatible with needs_enrichment)
        for raw, expected in ((True, "true"), ("true", "true"), ("True", "true"), (" TRUE ", "true"),
                              (False, "false"), ("false", "false"), ("False", "false"), (" false ", "false")):
            with self.subTest(op="metadata", value=raw):
                sql, vals = main.build_metadata_where({"needs_enrichment": raw}, None, existing)
                self.assertEqual(sql, "WHERE LOWER(t.needs_enrichment) = %s")
                self.assertEqual(vals, [expected])

            with self.subTest(op="=", value=raw):
                sql, vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="enrichment_reply_needed", op="=", value=raw)],
                    existing,
                )
                self.assertEqual(sql, "WHERE LOWER(t.enrichment_reply_needed) = %s")
                self.assertEqual(vals, [expected])

            with self.subTest(op="!=", value=raw):
                sql, vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="enrichment_reply_needed", op="!=", value=raw)],
                    existing,
                )
                self.assertEqual(sql, "WHERE LOWER(t.enrichment_reply_needed) IS DISTINCT FROM %s")
                self.assertEqual(vals, [expected])

        # All-boolean 'in' emits LOWER(t.<key>) = ANY(%s) with deduplicated lowercase values
        for raw_in, expected_in in (
            ([True], ["true"]),
            ([False], ["false"]),
            ([True, False], ["true", "false"]),
            (["True", "false"], ["true", "false"]),
            (["TRUE", "true", " True "], ["true"]),
            ("true, False", ["true", "false"]),
        ):
            with self.subTest(op="in-all-bool", value=raw_in):
                sql, vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="enrichment_reply_needed", op="in", value=raw_in)],
                    existing,
                )
                self.assertEqual(sql, "WHERE LOWER(t.enrichment_reply_needed) = ANY(%s)")
                self.assertEqual(vals, [expected_in])

        # Mixed boolean + non-boolean 'in' expands booleans to lowercase + title-case and preserves exact text matching
        for raw_in, expected_in in (
            ([True, "pending"], ["true", "True", "pending"]),
            (["false", "Unknown"], ["false", "False", "Unknown"]),
            (["True", "true", "Pending", False], ["true", "True", "Pending", "false", "False"]),
            ("true, Pending", ["true", "True", "Pending"]),
        ):
            with self.subTest(op="in-mixed", value=raw_in):
                sql, vals = main.build_metadata_where(
                    None,
                    [main.FilterCriteria(key="tag", op="in", value=raw_in)],
                    existing,
                )
                self.assertEqual(sql, "WHERE t.tag = ANY(%s)")
                self.assertEqual(vals, [expected_in])

        # Non-boolean text filters stay exact case-sensitive SQL
        self.assertEqual(
            main.build_metadata_where({"tag": "Active"}, None, existing),
            ("WHERE t.tag = %s", ["Active"]),
        )
        self.assertEqual(
            main.build_metadata_where(None, [main.FilterCriteria(key="tag", op="=", value="Active")], existing),
            ("WHERE t.tag = %s", ["Active"]),
        )
        self.assertEqual(
            main.build_metadata_where(None, [main.FilterCriteria(key="tag", op="!=", value="Active")], existing),
            ("WHERE t.tag IS DISTINCT FROM %s", ["Active"]),
        )
        self.assertEqual(
            main.build_metadata_where(None, [main.FilterCriteria(key="tag", op="in", value=["Active", "Pending"])], existing),
            ("WHERE t.tag = ANY(%s)", [["Active", "Pending"]]),
        )

    def test_boolean_filter_sql_execution_on_mixed_case_rows(self):
        import sqlite3

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, flag TEXT)")
            rows = [
                (1, "True"),
                (2, "true"),
                (3, "False"),
                (4, "false"),
                (5, "Pending"),
                (6, None),
            ]
            conn.executemany("INSERT INTO items (id, flag) VALUES (?, ?)", rows)

            def execute_where(metadata=None, filters=None):
                where_sql, where_vals = main.build_metadata_where(
                    metadata,
                    filters,
                    {"flag"},
                    alias="items",
                )
                sqlite_sql = where_sql.replace("IS DISTINCT FROM %s", "IS NOT ?")
                sqlite_sql = sqlite_sql.replace("ILIKE %s", "LIKE ?")
                params = []
                for val in where_vals:
                    if isinstance(val, list):
                        placeholders = ", ".join("?" for _ in val)
                        sqlite_sql = sqlite_sql.replace("= ANY(%s)", f"IN ({placeholders})", 1)
                        params.extend(val)
                    else:
                        sqlite_sql = sqlite_sql.replace("%s", "?", 1)
                        params.append(val)
                cur = conn.execute(f"SELECT id FROM items {sqlite_sql} ORDER BY id", params)
                return [r[0] for r in cur.fetchall()]

            # metadata equality: matches both "True" and "true" (or "False" and "false")
            for val in (True, "true", "True", " TRUE "):
                self.assertEqual(execute_where(metadata={"flag": val}), [1, 2])
            for val in (False, "false", "False", " false "):
                self.assertEqual(execute_where(metadata={"flag": val}), [3, 4])

            # '=' filter
            for val in (True, "true", "True"):
                self.assertEqual(
                    execute_where(filters=[main.FilterCriteria(key="flag", op="=", value=val)]),
                    [1, 2],
                )
            for val in (False, "false", "False"):
                self.assertEqual(
                    execute_where(filters=[main.FilterCriteria(key="flag", op="=", value=val)]),
                    [3, 4],
                )

            # '!=' filter excludes both casings and preserves NULL and other values
            for val in (True, "true", "True"):
                self.assertEqual(
                    execute_where(filters=[main.FilterCriteria(key="flag", op="!=", value=val)]),
                    [3, 4, 5, 6],
                )
            for val in (False, "false", "False"):
                self.assertEqual(
                    execute_where(filters=[main.FilterCriteria(key="flag", op="!=", value=val)]),
                    [1, 2, 5, 6],
                )

            # All-boolean 'in' filter
            self.assertEqual(
                execute_where(filters=[main.FilterCriteria(key="flag", op="in", value=[True])]),
                [1, 2],
            )
            self.assertEqual(
                execute_where(filters=[main.FilterCriteria(key="flag", op="in", value=["false"])]),
                [3, 4],
            )
            self.assertEqual(
                execute_where(filters=[main.FilterCriteria(key="flag", op="in", value="true, False")]),
                [1, 2, 3, 4],
            )

            # Mixed boolean + non-boolean 'in' filter matches both casings of boolean and exact case of non-boolean
            self.assertEqual(
                execute_where(filters=[main.FilterCriteria(key="flag", op="in", value=[True, "Pending"])]),
                [1, 2, 5],
            )
            self.assertEqual(
                execute_where(filters=[main.FilterCriteria(key="flag", op="in", value=[True, "pending"])]),
                [1, 2],
            )

            # 'contains' remains case-insensitive across both casings
            for val in (True, "true", "True"):
                self.assertEqual(
                    execute_where(filters=[main.FilterCriteria(key="flag", op="contains", value=val)]),
                    [1, 2],
                )
            for val in (False, "false", "False"):
                self.assertEqual(
                    execute_where(filters=[main.FilterCriteria(key="flag", op="contains", value=val)]),
                    [3, 4],
                )
        finally:
            conn.close()

    def test_numeric_metadata_guard_semantics_on_mixed_rows(self):
        from decimal import Decimal

        def eval_numeric_predicate(row_val, op, filter_val):
            parsed = main.parse_numeric_filter_value(filter_val, "score")
            self.assertIsNotNone(parsed)
            if row_val is None:
                return op == "!="
            trimmed = row_val.strip()
            if not main.NUMERIC_METADATA_PATTERN.fullmatch(trimmed):
                return op == "!="
            lhs = Decimal(trimmed)
            if op == "in":
                rhs_set = {Decimal(v) for v in filter_val}
                return lhs in rhs_set
            rhs = Decimal(parsed)
            if op == "=":
                return lhs == rhs
            if op == "!=":
                return lhs != rhs
            if op == ">":
                return lhs > rhs
            if op == ">=":
                return lhs >= rhs
            if op == "<":
                return lhs < rhs
            if op == "<=":
                return lhs <= rhs
            raise AssertionError(op)

        rows = ["1.0", "1", "1.50", "2", "10", "-2", "-10", " 1.0 ", "high", "007", "2026-01-01", None]
        self.assertEqual(
            [r for r in rows if eval_numeric_predicate(r, "=", 1)],
            ["1.0", "1", " 1.0 "],
        )
        self.assertEqual(
            [r for r in rows if eval_numeric_predicate(r, "=", "1.5")],
            ["1.50"],
        )
        self.assertEqual(
            [r for r in rows if eval_numeric_predicate(r, ">", 2)],
            ["10"],
        )
        self.assertEqual(
            [r for r in rows if eval_numeric_predicate(r, "<=", 1)],
            ["1.0", "1", "-2", "-10", " 1.0 "],
        )
        self.assertEqual(
            [r for r in rows if eval_numeric_predicate(r, "<", -2)],
            ["-10"],
        )
        self.assertEqual(
            [r for r in rows if eval_numeric_predicate(r, "!=", 1)],
            ["1.50", "2", "10", "-2", "-10", "high", "007", "2026-01-01", None],
        )

    def test_search_category_skips_queries_when_filter_column_absent(self):
        cur = FakeCursor([[{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}]])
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
        cur = FakeCursor([[{"id": 42, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}]])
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

    def setUp(self):
        main.invalidate_search_cache()
        with main.schema_cache_lock:
            main.schema_cache.clear()
        with main.search_cache_lock:
            main.search_cache.clear()

    def tearDown(self):
        with main.schema_cache_lock:
            main.schema_cache.clear()
        with main.search_cache_lock:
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

    def test_metadata_projection_helper_removed(self):
        self.assertFalse(hasattr(main, "metadata_projection"))

    def test_get_memories_endpoint_uses_explicit_column_projection(self):
        columns = {
            "id",
            "document",
            "embedding",
            "embedding_status",
            "project",
            "source",
            "needs_enrichment",
        }
        rows = [
            {
                "id": 42,
                "document": "hello",
                "metadata": {"project": "alpha", "source": "cli", "needs_enrichment": "true"},
            }
        ]
        cursor = _FakeCursor(columns, rows)

        @contextmanager
        def fake_get_db_connection():
            yield _FakeConnection(cursor)

        with mock.patch.object(main, "get_db_connection", fake_get_db_connection):
            response = main.get_memories_endpoint(
                category="agent",
                limit=50,
                offset=0,
                needs_enrichment="true",
                token="test",
            )

        self.assertTrue(response["success"])
        self.assertEqual(response["memories"], rows)

        expected_projection = main.metadata_projection_for_columns(columns, "t")
        select_queries = [q for q, _ in cursor.executed if q.strip().startswith("SELECT t.id, t.document,")]
        self.assertEqual(len(select_queries), 1)
        sql = select_queries[0]
        self.assertIn(expected_projection, sql)
        self.assertNotIn("to_jsonb(t)", sql)
        self.assertNotIn("t.embedding", sql)
        self.assertIn("WHERE LOWER(COALESCE(t.needs_enrichment, 'false')) IN ('true', '1', 'yes')", sql)

        info_schema_queries = [q for q, _ in cursor.executed if "information_schema.columns" in q]
        self.assertEqual(len(info_schema_queries), 1)
        self.assertNotIn("needs_enrichment", info_schema_queries[0])

    def test_get_memory_endpoint_uses_explicit_column_projection(self):
        columns = {
            "id",
            "document",
            "embedding",
            "embedding_status",
            "project",
            "source",
        }
        rows = [
            {
                "id": 7,
                "document": "single memory",
                "metadata": {"project": "beta", "source": "api"},
            }
        ]
        cursor = _FakeCursor(columns, rows)

        @contextmanager
        def fake_get_db_connection():
            yield _FakeConnection(cursor)

        with mock.patch.object(main, "get_db_connection", fake_get_db_connection):
            response = main.get_memory_endpoint(
                category="agent",
                memory_id="7",
                token="test",
            )

        self.assertTrue(response["success"])
        self.assertEqual(response["memory"], rows[0])

        expected_projection = main.metadata_projection_for_columns(columns, "t")
        select_queries = [q for q, _ in cursor.executed if q.strip().startswith("SELECT id, document,")]
        self.assertEqual(len(select_queries), 1)
        sql = select_queries[0]
        self.assertIn(expected_projection, sql)
        self.assertNotIn("to_jsonb(t)", sql)
        self.assertNotIn("t.embedding", sql)

    def test_get_memory_endpoint_omits_document_when_include_document_false(self):
        columns = {
            "id",
            "document",
            "embedding",
            "embedding_status",
            "lifecycle_status",
            "source",
        }
        rows = [
            {
                "id": 7,
                "metadata": {"lifecycle_status": "active", "source": "api"},
            }
        ]
        cursor = _FakeCursor(columns, rows)

        @contextmanager
        def fake_get_db_connection():
            yield _FakeConnection(cursor)

        main.schema_cache.clear()
        with mock.patch.object(main, "get_db_connection", fake_get_db_connection):
            response = main.get_memory_endpoint(
                category="agent",
                memory_id="7",
                include_document=False,
                token="test",
            )

        self.assertTrue(response["success"])
        self.assertEqual(response["memory"], {"id": 7, "metadata": {"lifecycle_status": "active", "source": "api"}})
        self.assertNotIn("document", response["memory"])
        self.assertNotIn("document_length", response["memory"])

        expected_projection = main.metadata_projection_for_columns(columns, "t")
        select_queries = [
            (q, p) for q, p in cursor.executed
            if q.strip().startswith("SELECT id,") and "FROM " in q
        ]
        self.assertEqual(len(select_queries), 1)
        sql, params = select_queries[0]
        self.assertEqual(params, ("7",))
        self.assertIn(expected_projection, sql)
        self.assertNotIn("document", sql)

    def test_get_memory_endpoint_slices_document_with_substring_and_char_length(self):
        columns = {
            "id",
            "document",
            "embedding",
            "lifecycle_status",
        }
        rows = [
            {
                "id": 7,
                "document": "hello",
                "document_length": 42,
                "metadata": {"lifecycle_status": "active"},
            }
        ]
        cursor = _FakeCursor(columns, rows)

        @contextmanager
        def fake_get_db_connection():
            yield _FakeConnection(cursor)

        main.schema_cache.clear()
        with mock.patch.object(main, "get_db_connection", fake_get_db_connection):
            response = main.get_memory_endpoint(
                category="agent",
                memory_id="7",
                document_offset=10,
                document_limit=25,
                token="test",
            )

        self.assertTrue(response["success"])
        self.assertEqual(
            response["memory"],
            {
                "id": 7,
                "document": "hello",
                "document_length": 42,
                "metadata": {"lifecycle_status": "active"},
            },
        )

        expected_projection = main.metadata_projection_for_columns(columns, "t")
        select_queries = [
            (q, p) for q, p in cursor.executed
            if "SUBSTRING(" in q and "CHAR_LENGTH(" in q
        ]
        self.assertEqual(len(select_queries), 1)
        sql, params = select_queries[0]
        self.assertIn("SUBSTRING(COALESCE(document, '') FROM %s FOR %s) AS document", sql)
        self.assertIn("CHAR_LENGTH(COALESCE(document, '')) AS document_length", sql)
        self.assertIn(expected_projection, sql)
        self.assertEqual(params, (11, 25, "7"))

    def test_get_memory_endpoint_rejects_invalid_projection_and_slicing_params(self):
        invalid_queries = [
            "?include_document=false&document_offset=0",
            "?include_document=false&document_limit=100",
            "?include_document=false&document_offset=0&document_limit=100",
            "?document_offset=0",
            "?document_limit=100",
            "?document_offset=-1&document_limit=100",
            "?document_offset=0&document_limit=0",
            "?document_offset=0&document_limit=-5",
            "?document_offset=0&document_limit=16001",
        ]
        db_called = False

        @contextmanager
        def fail_if_db_called():
            nonlocal db_called
            db_called = True
            raise AssertionError("DB should not be called on invalid query params")
            yield

        client = TestClient(main.app)
        headers = {"Authorization": "Bearer test"}
        with mock.patch.object(main, "get_db_connection", fail_if_db_called):
            for qs in invalid_queries:
                resp = client.get(f"/memories/agent/7{qs}", headers=headers)
                self.assertEqual(resp.status_code, 422, f"Expected 422 for {qs}, got {resp.status_code}")
        self.assertFalse(db_called)

    def test_combine_candidates_explain_and_default_ordering_parity(self):
        old_ts = str(time.time() - (7 * 86400))
        rows = [
            {"id": 1, "category": "agent", "distance": 0.3, "lexical_rank": 0.0, "created_at": old_ts},
            {"id": 1, "category": "agent", "distance": None, "lexical_rank": 0.5, "created_at": old_ts},
            {"id": 2, "category": "agent", "distance": 0.15, "lexical_rank": 0.0, "created_at": None},
            {"id": 3, "category": "agent", "distance": None, "lexical_rank": 1.0, "created_at": None},
        ]
        default_results = main.combine_candidates("agent", rows, 10, recency_decay=7.0, explain=False)
        explained_results = main.combine_candidates("agent", rows, 10, recency_decay=7.0, explain=True)

        self.assertEqual([r["id"] for r in default_results], [r["id"] for r in explained_results])
        for item in default_results:
            self.assertNotIn("explanation", item)

        by_id = {item["id"]: item for item in explained_results}
        self.assertEqual(by_id[1]["explanation"]["matched_via"], "hybrid")
        self.assertAlmostEqual(by_id[1]["explanation"]["recency_multiplier"], 0.5, places=3)
        self.assertAlmostEqual(by_id[1]["explanation"]["hybrid_score"], by_id[1]["score"], places=6)
        self.assertIsNone(by_id[1]["explanation"]["cross_encoder_score"])
        self.assertEqual(by_id[1]["explanation"]["ranked_by"], "hybrid")

        self.assertEqual(by_id[2]["explanation"]["matched_via"], "vector")
        self.assertEqual(by_id[2]["explanation"]["recency_multiplier"], 1.0)
        self.assertEqual(by_id[2]["explanation"]["text_score"], 0.0)

        self.assertEqual(by_id[3]["explanation"]["matched_via"], "lexical")
        self.assertEqual(by_id[3]["explanation"]["vector_score"], 0.0)
        self.assertEqual(by_id[3]["explanation"]["text_score"], 1.0)

    def test_vector_score_and_text_score_guard_non_finite_values(self):
        for bad in (float("nan"), float("-inf"), float("inf"), "nan", "-inf", "inf", None, "bad"):
            self.assertEqual(main.vector_score(bad), 0.0, f"vector_score({bad!r}) should be 0.0")

        self.assertAlmostEqual(main.vector_score(0.0), 1.0)
        self.assertAlmostEqual(main.vector_score(0.75), 0.5)
        self.assertAlmostEqual(main.vector_score(2.0), 0.0)

        for bad_rank in (float("nan"), float("-inf"), float("inf"), "nan", None, "bad"):
            self.assertEqual(main.text_score(bad_rank, 1.0), 0.0, f"text_score({bad_rank!r}, 1.0) should be 0.0")

        for bad_max in (float("nan"), float("-inf"), float("inf"), 0.0, -1.0, None, "bad"):
            self.assertEqual(main.text_score(0.25, bad_max), 0.0, f"text_score(0.25, {bad_max!r}) should be 0.0")

        self.assertAlmostEqual(main.text_score(0.25, 0.5), 0.5)
        self.assertAlmostEqual(main.text_score(1.0, 0.5), 1.0)

    def test_combine_candidates_non_finite_distance_does_not_invert_ranking_or_evict(self):
        rows = [
            {"id": 1, "category": "agent", "distance": float("nan"), "lexical_rank": 0.0},
            {"id": 2, "category": "agent", "distance": float("-inf"), "lexical_rank": 0.0},
            {"id": 3, "category": "agent", "distance": float("inf"), "lexical_rank": 0.0},
            {"id": 4, "category": "agent", "distance": 0.25, "lexical_rank": 0.0},
        ]
        top_one = main.combine_candidates("agent", rows, limit=1, explain=True)
        self.assertEqual(len(top_one), 1)
        self.assertEqual(top_one[0]["id"], 4)
        self.assertAlmostEqual(top_one[0]["score"], main.SEARCH_VECTOR_WEIGHT * main.vector_score(0.25), places=6)

        all_results = main.combine_candidates("agent", rows, limit=10, explain=True)
        self.assertEqual(all_results[0]["id"], 4)
        for item in all_results[1:]:
            self.assertIsNone(item["distance"])
            self.assertEqual(item["score"], 0.0)
            self.assertEqual(item["explanation"]["vector_score"], 0.0)
            self.assertEqual(item["explanation"]["matched_via"], "lexical")

    def test_combine_candidates_non_finite_lexical_rank_does_not_poison_max_rank(self):
        rows = [
            {"id": 1, "category": "agent", "distance": None, "lexical_rank": float("nan")},
            {"id": 2, "category": "agent", "distance": None, "lexical_rank": float("inf")},
            {"id": 3, "category": "agent", "distance": None, "lexical_rank": float("-inf")},
            {"id": 4, "category": "agent", "distance": None, "lexical_rank": 0.25},
            {"id": 5, "category": "agent", "distance": None, "lexical_rank": 0.5},
        ]
        results = main.combine_candidates("agent", rows, limit=10, explain=True)
        by_id = {item["id"]: item for item in results}
        self.assertEqual([item["id"] for item in results[:2]], [5, 4])
        self.assertAlmostEqual(by_id[5]["explanation"]["text_score"], 1.0)
        self.assertAlmostEqual(by_id[4]["explanation"]["text_score"], 0.5)
        for bad_id in (1, 2, 3):
            self.assertEqual(by_id[bad_id]["lexical_rank"], 0.0)
            self.assertEqual(by_id[bad_id]["explanation"]["text_score"], 0.0)
            self.assertEqual(by_id[bad_id]["score"], 0.0)

    def test_combine_candidates_dedup_prefers_finite_values_regardless_of_order(self):
        for rows in (
            [
                {"id": 10, "category": "agent", "distance": float("nan"), "lexical_rank": float("nan")},
                {"id": 10, "category": "agent", "distance": 0.3, "lexical_rank": 0.4},
            ],
            [
                {"id": 10, "category": "agent", "distance": 0.3, "lexical_rank": 0.4},
                {"id": 10, "category": "agent", "distance": float("nan"), "lexical_rank": float("nan")},
            ],
            [
                {"id": 10, "category": "agent", "distance": float("-inf"), "lexical_rank": float("inf")},
                {"id": 10, "category": "agent", "distance": 0.3, "lexical_rank": 0.4},
            ],
        ):
            results = main.combine_candidates("agent", rows, limit=5, explain=True)
            self.assertEqual(len(results), 1)
            item = results[0]
            self.assertEqual(item["distance"], 0.3)
            self.assertEqual(item["lexical_rank"], 0.4)
            self.assertEqual(item["explanation"]["matched_via"], "hybrid")
            self.assertAlmostEqual(item["explanation"]["vector_score"], main.vector_score(0.3))
            self.assertAlmostEqual(item["explanation"]["text_score"], 1.0)

    def test_combine_candidates_sort_tie_breaker_handles_non_finite_distances(self):
        rows = [
            {"id": 1, "category": "agent", "distance": float("nan"), "lexical_rank": 0.0},
            {"id": 2, "category": "agent", "distance": 1.5, "lexical_rank": 0.0},
            {"id": 3, "category": "agent", "distance": 2.0, "lexical_rank": 0.0},
        ]
        results = main.combine_candidates("agent", rows, limit=10)
        # All three have score == 0.0; finite distances sort before sanitized None (math.inf).
        self.assertEqual([item["id"] for item in results], [2, 3, 1])

    def test_average_embeddings_rejects_zero_norm_and_non_finite(self):
        self.assertEqual(main.average_embeddings([]), [])
        self.assertEqual(main.average_embeddings([[]]), [])
        self.assertEqual(main.average_embeddings([[0.0, 0.0, 0.0]]), [])
        self.assertEqual(main.average_embeddings([[1.0, 0.0], [-1.0, 0.0]]), [])
        self.assertEqual(main.average_embeddings([[float("nan"), 1.0]]), [])
        self.assertEqual(main.average_embeddings([[float("inf"), 1.0]]), [])
        self.assertEqual(main.average_embeddings([[float("-inf"), 1.0]]), [])
        self.assertEqual(main.average_embeddings([[1.0, 0.0], [float("nan"), 0.0]]), [])
        self.assertEqual(main.average_embeddings([[1e200, 1e200]]), [])
        self.assertEqual(main.average_embeddings([[1e308, 0.0], [1e308, 0.0]]), [])

        # Valid single-chunk and multi-chunk embeddings still work.
        self.assertEqual(main.average_embeddings([[3.0, 4.0]]), [3.0, 4.0])
        avg = main.average_embeddings([[1.0, 0.0], [0.0, 1.0]])
        self.assertEqual(len(avg), 2)
        self.assertAlmostEqual(avg[0], math.sqrt(0.5), places=6)
        self.assertAlmostEqual(avg[1], math.sqrt(0.5), places=6)

    def test_rerank_candidates_explain_applied_and_fallback(self):
        class FakeReranker:
            def predict(self, pairs):
                return [0.2, 0.9]

        candidates = [
            {
                "id": 1,
                "document": "first",
                "explanation": {
                    "matched_via": "vector",
                    "vector_score": 0.8,
                    "text_score": 0.0,
                    "recency_multiplier": 1.0,
                    "hybrid_score": 0.576,
                    "cross_encoder_score": None,
                    "ranked_by": "hybrid",
                },
            },
            {
                "id": 2,
                "document": "second",
                "explanation": {
                    "matched_via": "hybrid",
                    "vector_score": 0.7,
                    "text_score": 1.0,
                    "recency_multiplier": 1.0,
                    "hybrid_score": 0.784,
                    "cross_encoder_score": None,
                    "ranked_by": "hybrid",
                },
            },
        ]
        diag = {}
        with mock.patch.object(main, "reranker_model", FakeReranker()):
            reranked = main.rerank_candidates("auth", candidates, 2, explain=True, diagnostics=diag)
        self.assertTrue(diag["reranker_applied"])
        self.assertEqual([c["id"] for c in reranked], [2, 1])
        self.assertEqual(reranked[0]["explanation"]["cross_encoder_score"], 0.9)
        self.assertEqual(reranked[0]["explanation"]["ranked_by"], "cross_encoder")

        fallback_candidates = [
            {
                "id": 1,
                "document": "first",
                "explanation": {
                    "matched_via": "vector",
                    "vector_score": 0.8,
                    "text_score": 0.0,
                    "recency_multiplier": 1.0,
                    "hybrid_score": 0.576,
                    "cross_encoder_score": None,
                    "ranked_by": "hybrid",
                },
            }
        ]
        diag_none = {}
        with mock.patch.object(main, "reranker_model", None):
            unranked = main.rerank_candidates("auth", fallback_candidates, 1, explain=True, diagnostics=diag_none)
        self.assertFalse(diag_none["reranker_applied"])
        self.assertIsNone(unranked[0]["explanation"]["cross_encoder_score"])
        self.assertIsNone(unranked[0]["explanation"]["rerank_score"])
        self.assertEqual(unranked[0]["explanation"]["ranked_by"], "hybrid")

    def test_sigmoid_numeric_stability_and_monotonicity(self):
        self.assertAlmostEqual(main._sigmoid(0.0), 0.5, places=12)
        self.assertGreater(main._sigmoid(5.0), main._sigmoid(1.0))
        self.assertGreater(main._sigmoid(-1.0), main._sigmoid(-5.0))
        self.assertEqual(main._sigmoid(1000.0), 1.0)
        self.assertEqual(main._sigmoid(-1000.0), 0.0)

    def test_rerank_candidates_recency_decay_negative_logits_and_explain_modes(self):
        now = time.time()
        fresh_ts = str(now - 3600)          # 1 hour old
        stale_ts = str(now - (365 * 86400)) # 365 days old

        class NegativeLogitReranker:
            def predict(self, pairs):
                # Stale memory has a higher (less negative) raw logit than fresh memory.
                return [-1.5 if "stale" in doc else -2.0 for _, doc in pairs]

        for explain in (False, True):
            rows = [
                {"id": 1, "category": "agent", "distance": 0.2, "lexical_rank": 0.0, "created_at": stale_ts},
                {"id": 2, "category": "agent", "distance": 0.2, "lexical_rank": 0.0, "created_at": fresh_ts},
            ]
            combined = main.combine_candidates("agent", rows, 10, recency_decay=7.0, explain=explain)
            for item in combined:
                item.pop("created_at", None)
                item["document"] = "stale doc" if item["id"] == 1 else "fresh doc"

            diag = {}
            with mock.patch.object(main, "reranker_model", NegativeLogitReranker()):
                reranked = main.rerank_candidates(
                    "recent context",
                    combined,
                    2,
                    explain=explain,
                    diagnostics=diag,
                    recency_decay=7.0,
                )

            self.assertTrue(diag["reranker_applied"])
            # Fresh memory must outrank stale memory even with negative logits.
            self.assertEqual([c["id"] for c in reranked], [2, 1])
            self.assertGreater(reranked[0]["rerank_score"], reranked[1]["rerank_score"])
            for cand in reranked:
                self.assertNotIn("_recency_multiplier", cand)
                self.assertNotIn("created_at", cand)

            if explain:
                self.assertEqual(reranked[0]["explanation"]["cross_encoder_score"], -2.0)
                self.assertAlmostEqual(
                    reranked[0]["explanation"]["rerank_score"],
                    reranked[0]["rerank_score"],
                    places=9,
                )
                self.assertEqual(reranked[0]["explanation"]["ranked_by"], "cross_encoder_recency")
                self.assertEqual(reranked[1]["explanation"]["cross_encoder_score"], -1.5)
                self.assertEqual(reranked[1]["explanation"]["ranked_by"], "cross_encoder_recency")
            else:
                self.assertNotIn("explanation", reranked[0])

    def test_rerank_candidates_non_decayed_order_and_error_fallback(self):
        class HighContrastReranker:
            def predict(self, pairs):
                return [60.0 if "higher" in doc else 50.0 for _, doc in pairs]

        for decay in (None, 0.0, -7.0):
            candidates = [
                {"id": 1, "document": "lower", "_recency_multiplier": 1.0, "explanation": {"recency_multiplier": 1.0}},
                {"id": 2, "document": "higher", "_recency_multiplier": 1.0, "explanation": {"recency_multiplier": 1.0}},
            ]
            with mock.patch.object(main, "reranker_model", HighContrastReranker()):
                reranked = main.rerank_candidates("query", candidates, 2, explain=True, recency_decay=decay)
            self.assertEqual([c["id"] for c in reranked], [2, 1])
            self.assertEqual(reranked[0]["explanation"]["ranked_by"], "cross_encoder")
            self.assertNotIn("_recency_multiplier", reranked[0])

        class BrokenReranker:
            def predict(self, pairs):
                raise RuntimeError("inference error")

        now = time.time()
        rows = [
            {"id": 1, "category": "agent", "distance": 0.1, "lexical_rank": 0.0, "created_at": str(now - 90 * 86400)},
            {"id": 2, "category": "agent", "distance": 0.2, "lexical_rank": 0.0, "created_at": str(now - 3600)},
        ]
        combined = main.combine_candidates("agent", rows, 10, recency_decay=7.0, explain=True)
        for item in combined:
            item.pop("created_at", None)
            item["document"] = f"doc-{item['id']}"

        diag = {}
        with mock.patch.object(main, "reranker_model", BrokenReranker()):
            fallback = main.rerank_candidates("query", combined, 2, explain=True, diagnostics=diag, recency_decay=7.0)
        self.assertFalse(diag["reranker_applied"])
        self.assertEqual([c["id"] for c in fallback], [2, 1])
        self.assertIsNone(fallback[0]["explanation"]["cross_encoder_score"])
        self.assertIsNone(fallback[0]["explanation"]["rerank_score"])
        self.assertEqual(fallback[0]["explanation"]["ranked_by"], "hybrid")
        self.assertNotIn("_recency_multiplier", fallback[0])

    def test_search_endpoint_recency_decay_with_active_reranker(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        now = time.time()
        fresh_ts = str(now - 3600)          # 1 hour old
        stale_ts = str(now - (365 * 86400)) # 365 days old

        class FakeReranker:
            def predict(self, pairs):
                # Stale memory has a slightly higher raw logit than the 1-hour-old memory.
                return [5.0 if "stale" in doc else 4.2 for _, doc in pairs]

        def make_conn():
            cur = ExplainFakeCursor(
                vector_rows=[
                    {"id": 1, "created_at": stale_ts, "distance": 0.2, "lexical_rank": 0.0},
                    {"id": 2, "created_at": fresh_ts, "distance": 0.25, "lexical_rank": 0.0},
                ],
                lexical_rows=[],
            )
            return contextlib.nullcontext(FakeConnection(cur))

        def fake_hydrate(candidates, cur=None):
            for c in candidates:
                c.pop("created_at", None)
                c["document"] = "stale memory" if c["id"] == 1 else "fresh memory"
                c["metadata"] = {}
            return candidates

        with (
            mock.patch.object(main, "get_db_connection", side_effect=make_conn),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "table_search_metadata", return_value=({"id", "document", "created_at"}, False)),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", FakeReranker()),
        ):
            default_resp = client.post(
                "/search",
                headers=headers,
                json={"query": "project status", "category": "agent", "limit": 2, "recency_decay": 7.0},
            ).json()
            self.assertEqual([r["id"] for r in default_resp["results"]], [2, 1])
            self.assertNotIn("explanation", default_resp)
            for item in default_resp["results"]:
                self.assertNotIn("explanation", item)
                self.assertNotIn("_recency_multiplier", item)
                self.assertNotIn("created_at", item)

            explained_resp = client.post(
                "/search",
                headers=headers,
                json={
                    "query": "project status",
                    "category": "agent",
                    "limit": 2,
                    "recency_decay": 7.0,
                    "explain": True,
                },
            ).json()
            self.assertTrue(explained_resp["explanation"]["reranker_applied"])
            self.assertEqual([r["id"] for r in explained_resp["results"]], [2, 1])
            top_exp = explained_resp["results"][0]["explanation"]
            self.assertEqual(top_exp["cross_encoder_score"], 4.2)
            self.assertEqual(top_exp["ranked_by"], "cross_encoder_recency")
            self.assertAlmostEqual(
                top_exp["rerank_score"],
                main._sigmoid(4.2) * top_exp["recency_multiplier"],
                places=9,
            )

            no_decay_resp = client.post(
                "/search",
                headers=headers,
                json={"query": "project status", "category": "agent", "limit": 2, "explain": True},
            ).json()
            self.assertEqual([r["id"] for r in no_decay_resp["results"]], [1, 2])
            self.assertEqual(no_decay_resp["results"][0]["explanation"]["ranked_by"], "cross_encoder")

    def test_search_multi_recency_decay_applies_once_with_active_reranker(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        now = time.time()
        fresh_ts = str(now - (2 * 3600))   # 2 hours old
        stale_ts = str(now - (90 * 86400)) # 90 days old

        class FakeReranker:
            def predict(self, pairs):
                return [4.8 if "stale" in doc else 4.0 for _, doc in pairs]

        def fake_parallel(
            category,
            query_text,
            emb_str,
            limit,
            metadata,
            filters=None,
            recency_decay=None,
            ef_search=None,
            include_inactive=True,
            project=None,
            base_limit=None,
            explain=False,
            diagnostics=None,
            deadline=None,
        ):
            if category == "agent":
                rows = [{"id": 10, "category": "agent", "distance": 0.2, "lexical_rank": 0.0, "created_at": fresh_ts}]
            else:
                rows = [{"id": 20, "category": "code", "distance": 0.15, "lexical_rank": 0.0, "created_at": stale_ts}]
            return main.combine_candidates(category, rows, limit, recency_decay, explain=explain)

        def fake_hydrate(candidates, cur=None):
            for c in candidates:
                c.pop("created_at", None)
                c["document"] = "fresh multi" if c["id"] == 10 else "stale multi"
                c["metadata"] = {}
            return candidates

        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", FakeReranker()),
        ):
            main.search_cache.clear()
            resp = client.post(
                "/search-multi",
                headers=headers,
                json={
                    "query": "deployment notes",
                    "categories": ["agent", "code"],
                    "limit": 2,
                    "recency_decay": 7.0,
                    "explain": True,
                },
            ).json()

        self.assertTrue(resp["explanation"]["reranker_applied"])
        self.assertEqual([r["id"] for r in resp["results"]], [10, 20])
        stale_exp = resp["results"][1]["explanation"]
        expected_stale_mult = 0.5 ** (90.0 / 7.0)
        # Verify decay was applied once (not squared across category + multi combine passes).
        self.assertAlmostEqual(stale_exp["recency_multiplier"], expected_stale_mult, places=6)
        self.assertAlmostEqual(
            stale_exp["rerank_score"],
            main._sigmoid(4.8) * stale_exp["recency_multiplier"],
            places=9,
        )
        self.assertEqual(stale_exp["ranked_by"], "cross_encoder_recency")
        for item in resp["results"]:
            self.assertNotIn("_recency_multiplier", item)
            self.assertNotIn("created_at", item)

    def test_search_category_lexical_timeout_sets_diagnostic(self):
        cur = ExplainFakeCursor(
            vector_rows=[{"id": 10, "created_at": None, "distance": 0.2, "lexical_rank": 0.0}],
            lexical_timeout=True,
        )
        diag = {}
        with mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)):
            results = main.search_category(
                cur,
                "agent",
                "authentication decisions",
                "[0.1,0.2]",
                5,
                None,
                explain=True,
                diagnostics=diag,
            )
        self.assertTrue(diag["lexical_timed_out"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["explanation"]["matched_via"], "vector")
        self.assertTrue(any("ROLLBACK TO SAVEPOINT lexical_search" in sql for sql, _ in cur.executed))

    def test_search_endpoint_explain_and_default(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)

        def make_conn():
            cur = ExplainFakeCursor(
                vector_rows=[{"id": 1, "created_at": None, "distance": 0.25, "lexical_rank": 0.0}],
                lexical_rows=[{"id": 1, "created_at": None, "distance": None, "lexical_rank": 0.8}],
            )
            return contextlib.nullcontext(FakeConnection(cur))

        def fake_hydrate(candidates, cur=None):
            for c in candidates:
                c["document"] = f"doc-{c['id']}"
                c["metadata"] = {}
            return candidates

        with (
            mock.patch.object(main, "get_db_connection", side_effect=make_conn),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            default_resp = client.post(
                "/search",
                headers=headers,
                json={"query": "authentication", "category": "agent", "limit": 5},
            ).json()
            self.assertTrue(default_resp["success"])
            self.assertNotIn("explanation", default_resp)
            self.assertNotIn("explanation", default_resp["results"][0])

            explained_resp = client.post(
                "/search",
                headers=headers,
                json={"query": "authentication", "category": "agent", "limit": 5, "explain": True},
            ).json()
            self.assertTrue(explained_resp["success"])
            self.assertIn("explanation", explained_resp)
            self.assertEqual(explained_resp["explanation"]["reranker_applied"], False)
            self.assertEqual(explained_resp["explanation"]["lexical_timed_out"], False)
            self.assertEqual(explained_resp["explanation"]["budget_timed_out"], False)
            self.assertEqual(explained_resp["explanation"]["cache_hit"], False)
            self.assertIsInstance(explained_resp["explanation"]["latency_ms"], float)
            self.assertEqual(explained_resp["results"][0]["explanation"]["matched_via"], "hybrid")

    def test_search_multi_cache_isolation_and_hit_updates_explanation(self):
        q_default = main.MultiSearchQuery(query="auth", categories=["agent", "code"], limit=5, explain=False)
        q_explain = main.MultiSearchQuery(query="auth", categories=["agent", "code"], limit=5, explain=True)
        self.assertNotEqual(
            main.search_cache_key(q_default, ["agent", "code"], 5),
            main.search_cache_key(q_explain, ["agent", "code"], 5),
        )

        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)

        def fake_parallel(category, *args, **kwargs):
            diagnostics = kwargs.get("diagnostics")
            if diagnostics is not None:
                diagnostics["lexical_timed_out"] = False
            return [{"id": 1, "category": category, "distance": 0.2, "lexical_rank": 0.0, "created_at": None}]

        def fake_hydrate(candidates):
            for c in candidates:
                c["document"] = f"doc-{c['category']}-{c['id']}"
                c["metadata"] = {}
            return candidates

        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel) as parallel_mock,
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            r_default = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5},
            ).json()
            self.assertFalse(r_default["partial"])
            self.assertNotIn("explanation", r_default)
            self.assertNotIn("explanation", r_default["results"][0])

            r_explain_miss = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5, "explain": True},
            ).json()
            self.assertFalse(r_explain_miss["partial"])
            self.assertIn("explanation", r_explain_miss)
            self.assertFalse(r_explain_miss["explanation"]["cache_hit"])
            self.assertFalse(r_explain_miss["explanation"]["lexical_timed_out"])
            self.assertFalse(r_explain_miss["explanation"]["budget_timed_out"])
            self.assertIn("explanation", r_explain_miss["results"][0])

            calls_before_hit = parallel_mock.call_count
            r_explain_hit = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5, "explain": True},
            ).json()
            self.assertEqual(parallel_mock.call_count, calls_before_hit)
            self.assertFalse(r_explain_hit["partial"])
            self.assertTrue(r_explain_hit["cache_hit"])
            self.assertTrue(r_explain_hit["explanation"]["cache_hit"])
            self.assertEqual(r_explain_hit["explanation"]["latency_ms"], r_explain_hit["latency_ms"])
            self.assertFalse(r_explain_miss["explanation"]["cache_hit"])

    def test_search_multi_lexical_timeout_marks_partial_and_skips_cache(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        state = {"lexical_timeout": True}

        def fake_parallel(category, *args, **kwargs):
            diagnostics = kwargs.get("diagnostics")
            timed_out = state["lexical_timeout"] and category == "code"
            if diagnostics is not None:
                diagnostics["lexical_timed_out"] = timed_out
            rows = [{"id": 101, "category": category, "distance": 0.2, "lexical_rank": 0.0, "created_at": None}]
            if category == "code" and not timed_out:
                rows.append({"id": 202, "category": "code", "distance": None, "lexical_rank": 0.9, "created_at": None})
            return rows

        def fake_hydrate(candidates):
            for c in candidates:
                c["document"] = f"doc-{c['category']}-{c['id']}"
                c["metadata"] = {}
            return candidates

        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel) as parallel_mock,
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            # Lexical timeout with explain=False still marks partial=True and skips caching
            first_no_explain = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5, "explain": False},
            ).json()
            self.assertTrue(first_no_explain["success"])
            self.assertTrue(first_no_explain["partial"])
            self.assertFalse(first_no_explain["cache_hit"])
            self.assertEqual(first_no_explain["failed_categories"], [])
            self.assertEqual(first_no_explain["timed_out_categories"], [])
            self.assertNotIn("explanation", first_no_explain)
            self.assertEqual(len(main.search_cache), 0)

            # Lexical timeout with explain=True also marks partial=True and skips caching
            first_explain = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5, "explain": True},
            ).json()
            self.assertTrue(first_explain["partial"])
            self.assertFalse(first_explain["cache_hit"])
            self.assertTrue(first_explain["explanation"]["lexical_timed_out"])
            self.assertEqual(len(main.search_cache), 0)
            self.assertNotIn(202, [row["id"] for row in first_explain["results"]])

            # Immediate retry after lexical search recovers returns lexical-only row and populates cache
            state["lexical_timeout"] = False
            retry_resp = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5, "explain": False},
            ).json()
            self.assertFalse(retry_resp["partial"])
            self.assertFalse(retry_resp["cache_hit"])
            self.assertIn(202, [row["id"] for row in retry_resp["results"]])
            self.assertEqual(len(main.search_cache), 1)

            # Subsequent identical request is served from cache
            calls_before_cached = parallel_mock.call_count
            cached_resp = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "auth", "categories": ["agent", "code"], "limit": 5, "explain": False},
            ).json()
            self.assertEqual(parallel_mock.call_count, calls_before_cached)
            self.assertFalse(cached_resp["partial"])
            self.assertTrue(cached_resp["cache_hit"])
            self.assertIn(202, [row["id"] for row in cached_resp["results"]])

    def test_search_multi_budget_timeout_sets_explanation_flag(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)

        def slow_parallel(category, *args, **kwargs):
            time.sleep(0.2)
            return []

        with (
            mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 10),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=slow_parallel),
            mock.patch.object(main, "hydrate_candidates", side_effect=lambda c: c),
            mock.patch.object(main, "reranker_model", None),
        ):
            resp = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "slow query", "categories": ["agent", "code"], "limit": 5, "explain": True},
            ).json()
            self.assertTrue(resp["success"])
            self.assertTrue(resp["explanation"]["budget_timed_out"])

    def test_search_models_default_include_inactive_true(self):
        self.assertTrue(main.SearchQuery(query="hello", category="agent").include_inactive)
        self.assertTrue(main.MultiSearchQuery(query="hello").include_inactive)
        self.assertFalse(
            main.SearchQuery(query="hello", category="agent", include_inactive=False).include_inactive
        )
        self.assertFalse(
            main.MultiSearchQuery(query="hello", include_inactive=False).include_inactive
        )

    def test_build_metadata_where_active_lifecycle_pushdown(self):
        cols = {"id", "document", "project", "priority", "lifecycle_status"}
        where_sql, where_vals = main.build_metadata_where(
            {"project": "hub"},
            [main.FilterCriteria(key="priority", op=">=", value="2")],
            cols,
            include_inactive=False,
        )
        self.assertEqual(
            where_sql,
            "WHERE t.project = %s AND "
            f"(CASE WHEN btrim(t.priority) ~ '{main.NUMERIC_METADATA_REGEX}' "
            "THEN btrim(t.priority)::numeric >= %s::numeric ELSE FALSE END) "
            "AND (t.lifecycle_status IS NULL OR t.lifecycle_status = 'active')",
        )
        self.assertEqual(where_vals, ["hub", "2"])

        unfiltered_sql, unfiltered_vals = main.build_metadata_where(
            None, None, cols, include_inactive=True
        )
        self.assertEqual(unfiltered_sql, "")
        self.assertEqual(unfiltered_vals, [])

    def test_build_metadata_where_skips_lifecycle_when_column_missing(self):
        cols = {"id", "document", "source"}
        where_sql, where_vals = main.build_metadata_where(
            None, None, cols, include_inactive=False
        )
        self.assertEqual(where_sql, "")
        self.assertEqual(where_vals, [])

    def test_active_lifecycle_clause_and_build_metadata_where_exclude_superseded_rows(self):
        both_cols = {"id", "document", "lifecycle_status", "superseded_by_id"}
        clause = main.active_lifecycle_clause(both_cols, include_inactive=False, alias="e")
        self.assertEqual(
            clause,
            "(e.lifecycle_status IS NULL OR e.lifecycle_status = 'active') "
            "AND (e.superseded_by_id IS NULL OR btrim(e.superseded_by_id) = '')",
        )
        self.assertIsNone(main.active_lifecycle_clause(both_cols, include_inactive=True, alias="e"))

        where_sql, where_vals = main.build_metadata_where(
            None, None, both_cols, include_inactive=False
        )
        self.assertEqual(
            where_sql,
            "WHERE (t.lifecycle_status IS NULL OR t.lifecycle_status = 'active') "
            "AND (t.superseded_by_id IS NULL OR btrim(t.superseded_by_id) = '')",
        )
        self.assertEqual(where_vals, [])

        inactive_sql, inactive_vals = main.build_metadata_where(
            None, None, both_cols, include_inactive=True
        )
        self.assertEqual(inactive_sql, "")
        self.assertEqual(inactive_vals, [])

        # Table with superseded_by_id only (no lifecycle_status column) still excludes superseded rows.
        superseded_only_cols = {"id", "document", "superseded_by_id"}
        self.assertEqual(
            main.active_lifecycle_clause(superseded_only_cols, include_inactive=False),
            "(t.superseded_by_id IS NULL OR btrim(t.superseded_by_id) = '')",
        )
        where_superseded_only, vals_superseded_only = main.build_metadata_where(
            None, None, superseded_only_cols, include_inactive=False
        )
        self.assertEqual(
            where_superseded_only,
            "WHERE (t.superseded_by_id IS NULL OR btrim(t.superseded_by_id) = '')",
        )
        self.assertEqual(vals_superseded_only, [])

        # Evaluate the generated SQL predicates against concrete rows.
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.create_function("btrim", 1, lambda s: None if s is None else s.strip(" "))
        conn.execute(
            "CREATE TABLE mem (id INTEGER, document TEXT, lifecycle_status TEXT, superseded_by_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO mem (id, document, lifecycle_status, superseded_by_id) VALUES (?, ?, ?, ?)",
            [
                (1, "active current", "active", None),
                (2, "null status empty superseded", None, ""),
                (3, "active whitespace superseded", "active", "   "),
                (4, "active superseded", "active", "99"),
                (5, "null status superseded", None, "99"),
                (6, "archived unsuperseded", "archived", None),
                (7, "archived superseded", "archived", "99"),
            ],
        )
        active_ids = [
            row[0] for row in conn.execute(f"SELECT t.id FROM mem t {where_sql} ORDER BY t.id").fetchall()
        ]
        self.assertEqual(active_ids, [1, 2, 3])
        all_ids = [
            row[0] for row in conn.execute(f"SELECT t.id FROM mem t {inactive_sql} ORDER BY t.id").fetchall()
        ]
        self.assertEqual(all_ids, [1, 2, 3, 4, 5, 6, 7])
        superseded_only_ids = [
            row[0]
            for row in conn.execute(
                f"SELECT t.id FROM mem t {where_superseded_only} ORDER BY t.id"
            ).fetchall()
        ]
        self.assertEqual(superseded_only_ids, [1, 2, 3, 6])
        conn.close()

    def test_search_cache_key_isolates_include_inactive(self):
        active_only = main.MultiSearchQuery(query="release notes", categories=["agent"], include_inactive=False)
        with_inactive = main.MultiSearchQuery(query="release notes", categories=["agent"], include_inactive=True)
        default_query = main.MultiSearchQuery(query="release notes", categories=["agent"])

        key_active = main.search_cache_key(active_only, ["agent"], 10)
        key_inactive = main.search_cache_key(with_inactive, ["agent"], 10)
        key_default = main.search_cache_key(default_query, ["agent"], 10)

        self.assertNotEqual(key_active, key_inactive)
        self.assertEqual(key_inactive, key_default)

    def test_search_category_pushes_lifecycle_filter_into_vector_and_lexical_queries(self):
        cur = FakeCursor(
            responses=[
                [{"id": 10, "created_at": None, "distance": 0.25, "lexical_rank": 0.0}],
                [{"id": 11, "created_at": None, "distance": None, "lexical_rank": 0.8}],
            ]
        )
        with patch.object(
            main,
            "table_search_metadata",
            return_value=({"id", "document", "lifecycle_status"}, True),
        ):
            results = main.search_category(
                cur,
                "agent",
                "deployment pipeline",
                "[0.1,0.2]",
                5,
                None,
                include_inactive=False,
            )

        self.assertEqual({row["id"] for row in results}, {10, 11})
        vector_sql = cur.executed[0][0]
        lexical_sql = next(sql for sql, _ in cur.executed if "ts_rank_cd" in sql)

        clause = "(t.lifecycle_status IS NULL OR t.lifecycle_status = 'active')"
        self.assertIn(f"WHERE {clause}", vector_sql)
        self.assertLess(vector_sql.index(clause), vector_sql.index("LIMIT %s"))
        self.assertIn(f"WHERE {clause}", lexical_sql)
        self.assertIn("AND to_tsquery('simple', %s)", lexical_sql)
        self.assertLess(lexical_sql.index(clause), lexical_sql.index("LIMIT %s"))

    def test_search_category_omits_lifecycle_filter_when_include_inactive_true(self):
        cur = FakeCursor(
            responses=[
                [{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}],
            ]
        )
        with patch.object(
            main,
            "table_search_metadata",
            return_value=({"id", "document", "lifecycle_status"}, False),
        ):
            main.search_category(
                cur,
                "agent",
                "deployment",
                "[0.1,0.2]",
                5,
                None,
                include_inactive=True,
            )

        self.assertNotIn("lifecycle_status", cur.executed[0][0])

    def test_search_endpoint_passes_include_inactive_before_hydration_and_reranking(self):
        cur = FakeCursor()
        seen = {}

        def fake_search_category(
            _cur,
            category,
            query_text,
            emb_str,
            limit,
            metadata,
            filters=None,
            recency_decay=None,
            include_inactive=True,
            project=None, base_limit=None,
        ):
            seen["include_inactive"] = include_inactive
            return [{"id": 42, "category": category, "distance": 0.1, "lexical_rank": 0.0, "score": 0.9}]

        @contextmanager
        def fake_db():
            yield FakeConnection(cur)

        with patch.object(main, "get_db_connection", fake_db), \
             patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]), \
             patch.object(main, "search_category", side_effect=fake_search_category), \
             patch.object(
                 main,
                 "hydrate_candidates",
                 side_effect=lambda items, cur=None: [{**item, "document": "active doc", "metadata": {}} for item in items],
             ):
            response = main.search(
                main.SearchQuery(query="alpha", category="agent", limit=5, include_inactive=False),
                token="test",
            )

        self.assertFalse(seen["include_inactive"])
        self.assertEqual([row["id"] for row in response["results"]], [42])

    def test_get_memories_endpoint_active_filter_and_needs_enrichment(self):
        cur = FakeCursor(
            responses=[
                {"to_regclass": "memory_agent"},
                [{"column_name": "id"}, {"column_name": "needs_enrichment"}, {"column_name": "lifecycle_status"}],
                [{"id": 5, "document": "worker row", "metadata": {"lifecycle_status": None}}],
            ]
        )

        @contextmanager
        def fake_db():
            yield FakeConnection(cur)

        with patch.object(main, "get_db_connection", fake_db):
            response = main.get_memories_endpoint(
                category="agent",
                limit=10,
                offset=20,
                needs_enrichment="true",
                include_inactive=False,
                token="test",
            )

        self.assertEqual(len(response["memories"]), 1)
        self.assertEqual(response["memories"][0]["id"], 5)
        select_sql, select_params = cur.executed[-1]
        self.assertIn(
            "WHERE LOWER(COALESCE(t.needs_enrichment, 'false')) IN ('true', '1', 'yes') AND (t.lifecycle_status IS NULL OR t.lifecycle_status = 'active')",
            select_sql,
        )
        self.assertLess(select_sql.index("lifecycle_status"), select_sql.index("ORDER BY id DESC LIMIT %s OFFSET %s"))
        self.assertEqual(select_params, [10, 20])

    def test_get_memories_endpoint_handles_missing_lifecycle_column_and_default_unfiltered(self):
        cur_missing_col = FakeCursor(
            responses=[
                {"to_regclass": "memory_docs"},
                [{"column_name": "id"}, {"column_name": "document"}],
                [{"id": 9, "document": "legacy doc", "metadata": {}}],
            ]
        )

        @contextmanager
        def fake_db_missing():
            yield FakeConnection(cur_missing_col)

        with patch.object(main, "get_db_connection", fake_db_missing):
            response = main.get_memories_endpoint(
                category="documents",
                limit=5,
                offset=0,
                include_inactive=False,
                token="test",
            )

        self.assertEqual([m["id"] for m in response["memories"]], [9])
        self.assertNotIn("lifecycle_status", cur_missing_col.executed[-1][0])

        cur_default = FakeCursor(
            responses=[
                {"to_regclass": "memory_agent"},
                [{"column_name": "id"}, {"column_name": "document"}, {"column_name": "lifecycle_status"}],
                [{"id": 1, "document": "archived doc", "metadata": {"lifecycle_status": "archived"}}],
            ]
        )

        @contextmanager
        def fake_db_default():
            yield FakeConnection(cur_default)

        with patch.object(main, "get_db_connection", fake_db_default):
            response_default = main.get_memories_endpoint(category="agent", token="test")

        self.assertEqual([m["id"] for m in response_default["memories"]], [1])
        outer_sql = cur_default.executed[-1][0].split("FROM memory_agent t", 1)[1]
        self.assertNotIn("WHERE", outer_sql)


import time
from unittest import mock
class SearchMultiPartialCacheTests(unittest.TestCase):
    def setUp(self):
        main.invalidate_search_cache()

    @staticmethod
    def _fake_hydrate(candidates):
        hydrated = []
        for candidate in candidates:
            item = dict(candidate)
            item.pop("created_at", None)
            item["document"] = f"doc-{item['category']}-{item['id']}"
            item["metadata"] = {}
            hydrated.append(item)
        return hydrated

    def test_timeout_skips_cache_and_immediate_retry_recovers(self):
        slow_categories = {"emails", "code"}
        calls = []

        def fake_search(category, *args, **kwargs):
            calls.append(category)
            if category in slow_categories:
                time.sleep(0.25)
            return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0, "created_at": None}]

        query = main.MultiSearchQuery(query="timeout recovery", categories=["agent", "emails", "code"], limit=5)
        with (
            mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 50),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "hydrate_candidates", side_effect=self._fake_hydrate),
        ):
            first = main.search_multi(query, token="test")
            self.assertTrue(first["success"])
            self.assertTrue(first["partial"])
            self.assertFalse(first["cache_hit"])
            self.assertEqual(first["failed_categories"], [])
            self.assertEqual(first["timed_out_categories"], ["emails", "code"])
            self.assertEqual([r["category"] for r in first["results"]], ["agent"])
            self.assertEqual(len(main.search_cache), 0)

            slow_categories.clear()
            second = main.search_multi(query, token="test")
            self.assertTrue(second["success"])
            self.assertFalse(second["partial"])
            self.assertFalse(second["cache_hit"])
            self.assertEqual(second["failed_categories"], [])
            self.assertEqual(second["timed_out_categories"], [])
            self.assertEqual({r["category"] for r in second["results"]}, {"agent", "emails", "code"})
            self.assertEqual(len(main.search_cache), 1)

            calls_before_third = len(calls)
            third = main.search_multi(query, token="test")
            self.assertTrue(third["cache_hit"])
            self.assertFalse(third["partial"])
            self.assertEqual(third["failed_categories"], [])
            self.assertEqual(third["timed_out_categories"], [])
            self.assertEqual(len(calls), calls_before_third)

    def test_category_exception_skips_cache_and_immediate_retry_recovers(self):
        failing_categories = {"emails"}

        def fake_search(category, *args, **kwargs):
            if category in failing_categories:
                raise RuntimeError("transient db error")
            return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0, "created_at": None}]

        query = main.MultiSearchQuery(query="exception recovery", categories=["agent", "emails", "code"], limit=5)
        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "hydrate_candidates", side_effect=self._fake_hydrate),
        ):
            first = main.search_multi(query, token="test")
            self.assertTrue(first["success"])
            self.assertTrue(first["partial"])
            self.assertFalse(first["cache_hit"])
            self.assertEqual(first["failed_categories"], ["emails"])
            self.assertEqual(first["timed_out_categories"], [])
            self.assertEqual({r["category"] for r in first["results"]}, {"agent", "code"})
            self.assertEqual(len(main.search_cache), 0)

            failing_categories.clear()
            second = main.search_multi(query, token="test")
            self.assertTrue(second["success"])
            self.assertFalse(second["partial"])
            self.assertFalse(second["cache_hit"])
            self.assertEqual(second["failed_categories"], [])
            self.assertEqual(second["timed_out_categories"], [])
            self.assertEqual({r["category"] for r in second["results"]}, {"agent", "emails", "code"})
            self.assertEqual(len(main.search_cache), 1)

    def test_all_categories_fail_returns_empty_partial_without_db_or_cache(self):
        def fake_search(category, *args, **kwargs):
            raise RuntimeError(f"{category} unavailable")

        query = main.MultiSearchQuery(query="all fail", categories=["agent", "emails"], limit=5)
        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "get_db_connection", side_effect=AssertionError("DB should not be queried")),
        ):
            response = main.search_multi(query, token="test")
            self.assertTrue(response["success"])
            self.assertEqual(response["results"], [])
            self.assertTrue(response["partial"])
            self.assertEqual(response["failed_categories"], ["agent", "emails"])
            self.assertEqual(response["timed_out_categories"], [])
            self.assertFalse(response["cache_hit"])
            self.assertEqual(len(main.search_cache), 0)

    def test_duplicate_categories_are_deduplicated(self):
        seen_categories = []

        def fake_search(category, *args, **kwargs):
            seen_categories.append(category)
            if category == "emails":
                raise RuntimeError("emails failed")
            return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0, "created_at": None}]

        query = main.MultiSearchQuery(query="dup cats", categories=["agent", "emails", "agent"], limit=5)
        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "hydrate_candidates", side_effect=self._fake_hydrate),
        ):
            response = main.search_multi(query, token="test")
            self.assertEqual(sorted(seen_categories), ["agent", "emails"])
            self.assertTrue(response["partial"])
            self.assertEqual(response["failed_categories"], ["emails"])
            self.assertEqual(response["timed_out_categories"], [])
            self.assertEqual([r["category"] for r in response["results"]], ["agent"])

    def test_complete_response_is_cached(self):
        calls = []

        def fake_search(category, *args, **kwargs):
            calls.append(category)
            return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0, "created_at": None}]

        query = main.MultiSearchQuery(query="complete query", categories=["agent", "code"], limit=5)
        with (
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_search),
            mock.patch.object(main, "hydrate_candidates", side_effect=self._fake_hydrate),
        ):
            first = main.search_multi(query, token="test")
            self.assertFalse(first["partial"])
            self.assertFalse(first["cache_hit"])
            self.assertEqual(first["failed_categories"], [])
            self.assertEqual(first["timed_out_categories"], [])
            self.assertEqual(len(calls), 2)

            second = main.search_multi(query, token="test")
            self.assertFalse(second["partial"])
            self.assertTrue(second["cache_hit"])
            self.assertEqual(second["failed_categories"], [])
            self.assertEqual(second["timed_out_categories"], [])
            self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()


def test_ready_probes_embedding_even_with_warm_cache():
    with mock.patch.object(main, "get_db_connection"), mock.patch.object(main, "get_embedding") as embed:
        embed.return_value = [0.1] * main.EMBEDDING_DIMS
        assert main.readiness("test") == {"status": "ready"}
        embed.return_value = []
        with unittest.TestCase().assertRaises(main.HTTPException) as error:
            main.readiness("test")
        assert error.exception.status_code == 503


def test_project_filter_is_bound_before_both_candidate_limits():
    cur = FakeCursor([[], []])
    with patch.object(main, "table_search_metadata", return_value=({"project", "repo"}, True)):
        main.search_category(cur, "agent", "recipe", "[0]", 3, None, project="Demo")
    queries = [(sql, params) for sql, params in cur.executed if "ORDER BY" in sql]
    assert len(queries) == 2
    for sql, params in queries:
        assert sql.index("regexp_replace") < sql.index("ORDER BY")
        assert "Demo" in params and "Demo" not in sql
    assert main.build_metadata_where(None, None, set(), project="demo") == ("WHERE FALSE", [])
    sql, args = main.build_metadata_where(None, None, {"repo"}, project="owner/demo")
    assert "regexp_replace" not in sql and args == ["owner/demo"]
    # Both sides fold separators, so "Feed Me Maybe" matches "feed-me-maybe".
    folded = f"md5({main._project_key_sql('lower(%s)')})"
    assert sql.endswith(f"= {folded}") and "translate(" in sql.split(" = ")[0]
    assert sql.startswith("WHERE md5(")
    basename_expr, full_expr = main.project_key_expressions_sql({"project", "repo", "enrichment_project"}, alias="t")
    assert main.build_metadata_where(
        None, None, {"project", "repo", "enrichment_project"}, project="  Feed & Me_Maybe  "
    ) == (f"WHERE {basename_expr} = {folded}", ["  Feed & Me_Maybe  "])
    assert main.build_metadata_where(
        None, None, {"project", "repo", "enrichment_project"}, project="Owner/Feed-Me.Maybe"
    ) == (f"WHERE {full_expr} = {folded}", ["Owner/Feed-Me.Maybe"])
    fallback_base, _ = main.project_key_expressions_sql({"enrichment_project"}, alias="t")
    assert main.build_metadata_where(None, None, {"enrichment_project"}, project="Fallback") == (
        f"WHERE {fallback_base} = {folded}",
        ["Fallback"],
    )
    keys = [main.search_cache_key(main.MultiSearchQuery(query="same", project=name), ["code"], 3)
            for name in (None, "demo", "other")]
    assert len(set(keys)) == 3


def test_expiry_is_reversible_and_applies_only_to_ephemeral():
    cols = {"retention", "created_at"}
    with patch.object(main, "EPHEMERAL_RECALL_DAYS", 3):
        sql, args = main.build_metadata_where(None, None, cols, include_inactive=False)
        assert "IS DISTINCT FROM 'ephemeral'" in sql and args == [259200]
        assert main.build_metadata_where(None, None, cols, include_inactive=True) == ("", [])
    with patch.object(main, "EPHEMERAL_RECALL_DAYS", 0):
        assert main.build_metadata_where(None, None, cols, include_inactive=False) == ("", [])


from types import SimpleNamespace

from fastapi import HTTPException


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


def test_parallel_search_settings_end_with_the_transaction():
    with patch.object(main, "get_db_connection") as db, patch.object(main, "search_category", return_value=[]):
        cursor = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        main.search_category_parallel("agent", "query", "[0]", 3, None, ef_search=42)
        assert cursor.execute.call_args_list == [
            mock.call(f"SET LOCAL statement_timeout = {main.SEARCH_TOTAL_BUDGET_MS}; SET LOCAL hnsw.ef_search = 42"),
        ]


def test_parse_positive_int_env():
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("TEST_POS_INT_ENV", None)
        assert main._parse_positive_int_env("TEST_POS_INT_ENV", 50) == 50
        assert main._parse_positive_int_env("TEST_POS_INT_ENV", None) is None

    for bad_value in ("", "   ", "0", "-7", "abc", "3.14"):
        with mock.patch.dict(os.environ, {"TEST_POS_INT_ENV": bad_value}, clear=False):
            assert main._parse_positive_int_env("TEST_POS_INT_ENV", 50) == 50
            assert main._parse_positive_int_env("TEST_POS_INT_ENV", None) is None

    with mock.patch.dict(os.environ, {"TEST_POS_INT_ENV": " 24 "}, clear=False):
        assert main._parse_positive_int_env("TEST_POS_INT_ENV", 50) == 24


def test_search_executor_workers_default_ignores_low_cpu_count():
    with (
        mock.patch.object(os, "cpu_count", return_value=4),
        mock.patch.object(main, "ALLOWED_CATEGORIES", {"agent", "emails", "obsidian", "documents", "code"}),
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 50),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
    ):
        assert main._search_executor_workers() == 30


def test_search_executor_workers_override_clamping_and_headroom():
    categories = {"agent", "emails", "obsidian", "documents", "code"}
    with (
        mock.patch.object(os, "cpu_count", return_value=2),
        mock.patch.object(main, "ALLOWED_CATEGORIES", categories),
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 50),
    ):
        # Upper clamp: 50 - max(5, 50 // 5) = 40
        with mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 100):
            assert main._search_executor_workers() == 40
        # Lower clamp: len(ALLOWED_CATEGORIES) = 5
        with mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 2):
            assert main._search_executor_workers() == 5
        # In-range override honored directly
        with mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 18):
            assert main._search_executor_workers() == 18
        # Non-positive override falls back to default (30)
        with mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 0):
            assert main._search_executor_workers() == 30

    # Small DB pool still preserves headroom so search workers never exhaust db_pool
    with (
        mock.patch.object(main, "ALLOWED_CATEGORIES", categories),
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 8),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 20),
    ):
        # 8 - max(5, 8 // 5) = 3
        assert main._search_executor_workers() == 3


def test_search_executor_workers_default_clamps_to_small_pool_capacity():
    categories = {"agent", "emails", "obsidian", "documents", "code"}
    expected_by_pool_size = {
        1: 1,
        2: 1,
        3: 1,
        4: 1,
        5: 1,
        6: 1,
        7: 2,
        8: 3,
        10: 5,
    }
    for pool_size, expected_workers in expected_by_pool_size.items():
        with (
            mock.patch.object(main, "ALLOWED_CATEGORIES", categories),
            mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", pool_size),
            mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
        ):
            workers = main._search_executor_workers()
            assert workers == expected_workers
            assert workers <= pool_size

        with (
            mock.patch.object(main, "ALLOWED_CATEGORIES", categories),
            mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", pool_size),
            mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 25),
        ):
            override_workers = main._search_executor_workers()
            assert override_workers == expected_workers
            assert override_workers <= pool_size


def test_search_multi_small_pool_does_not_exhaust_connections():
    import threading

    categories = ["agent", "emails", "obsidian", "documents", "code"]

    class _DummyCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            return None

    class _DummyConn:
        def __init__(self):
            self.autocommit = False

        def cursor(self):
            return _DummyCursor()

        def commit(self):
            return None

        def rollback(self):
            return None

    class _BoundedFakePool:
        def __init__(self, maxconn: int):
            self.maxconn = maxconn
            self._lock = threading.Lock()
            self.in_use = 0
            self.peak_in_use = 0

        def getconn(self):
            with self._lock:
                if self.in_use >= self.maxconn:
                    raise psycopg2.pool.PoolError("connection pool exhausted")
                self.in_use += 1
                self.peak_in_use = max(self.peak_in_use, self.in_use)
            return _DummyConn()

        def putconn(self, conn):
            with self._lock:
                self.in_use -= 1

    def _fake_category(cur, category, *args, **kwargs):
        time.sleep(0.02)
        return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0.0, "created_at": None}]

    def _fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    for pool_size, expected_workers in ((1, 1), (2, 1), (8, 3)):
        bounded_pool = _BoundedFakePool(maxconn=pool_size)
        with main.search_executor_lock:
            previous_executor = main.search_executor
            main.search_executor = None

        try:
            main.search_cache.clear()
            with (
                mock.patch.object(main, "ALLOWED_CATEGORIES", set(categories)),
                mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", pool_size),
                mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
                mock.patch.object(main, "db_pool", bounded_pool),
                mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
                mock.patch.object(main, "search_category", side_effect=_fake_category),
                mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
                mock.patch.object(main, "reranker_model", None),
            ):
                resp = main.search_multi(
                    main.MultiSearchQuery(
                        query=f"small-pool-{pool_size}",
                        categories=categories,
                        limit=5,
                    ),
                    token="test",
                )
                assert main.search_executor is not None
                assert main.search_executor._max_workers == expected_workers
                assert 1 <= bounded_pool.peak_in_use <= expected_workers
                assert bounded_pool.peak_in_use <= pool_size
                assert bounded_pool.in_use == 0
                assert resp["success"] is True
                assert resp["partial"] is False
                assert resp["failed_categories"] == []
                assert resp["timed_out_categories"] == []
                assert len(resp["results"]) == 5
                assert len(main.search_cache) == 1
        finally:
            with main.search_executor_lock:
                created_executor = main.search_executor
                main.search_executor = previous_executor
            if created_executor is not None:
                created_executor.shutdown(wait=True)


def test_search_multi_handles_db_pool_exhaustion_gracefully():
    categories = ["agent", "code"]

    class _ExhaustedPool:
        def getconn(self):
            raise psycopg2.pool.PoolError("connection pool exhausted")

        def putconn(self, conn):
            return None

    def _fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    # Full pool exhaustion: all categories fail cleanly with PoolError, partial=True, uncached
    main.search_cache.clear()
    with (
        mock.patch.object(main, "db_pool", _ExhaustedPool()),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(query="exhausted-pool", categories=categories, limit=5, explain=True),
            token="test",
        )
    assert resp["success"] is True
    assert resp["partial"] is True
    assert resp["failed_categories"] == categories
    assert resp["timed_out_categories"] == []
    assert resp["results"] == []
    assert resp["explanation"]["budget_timed_out"] is False
    assert len(main.search_cache) == 0

    # Partial pool exhaustion: one category hits PoolError while the other succeeds
    call_count = 0

    class _DummyCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            return None

    class _DummyConn:
        def __init__(self):
            self.autocommit = False

        def cursor(self):
            return _DummyCursor()

        def commit(self):
            return None

        def rollback(self):
            return None

    class _PartiallyExhaustedPool:
        def getconn(self):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise psycopg2.pool.PoolError("connection pool exhausted")
            return _DummyConn()

        def putconn(self, conn):
            return None

    def _fake_category(cur, category, *args, **kwargs):
        return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0.0, "created_at": None}]

    with main.search_executor_lock:
        previous_executor = main.search_executor
        main.search_executor = None

    try:
        main.search_cache.clear()
        with (
            mock.patch.object(main, "ALLOWED_CATEGORIES", {"agent", "emails", "obsidian", "documents", "code"}),
            mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 2),
            mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
            mock.patch.object(main, "db_pool", _PartiallyExhaustedPool()),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category", side_effect=_fake_category),
            mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            resp = main.search_multi(
                main.MultiSearchQuery(query="partial-exhausted-pool", categories=categories, limit=5, explain=True),
                token="test",
            )
        assert resp["success"] is True
        assert resp["partial"] is True
        assert resp["failed_categories"] == ["code"]
        assert resp["timed_out_categories"] == []
        assert [row["category"] for row in resp["results"]] == ["agent"]
        assert resp["explanation"]["budget_timed_out"] is False
        assert len(main.search_cache) == 0
    finally:
        with main.search_executor_lock:
            created_executor = main.search_executor
            main.search_executor = previous_executor
        if created_executor is not None:
            created_executor.shutdown(wait=True)


def test_search_category_parallel_expired_deadline_skips_db_checkout():
    diagnostics = {}
    with (
        mock.patch.object(main, "get_db_connection") as db_mock,
        mock.patch.object(main, "search_category") as search_mock,
    ):
        expired_deadline = time.monotonic() - 0.01
        rows = main.search_category_parallel(
            "agent",
            "query",
            "[0]",
            3,
            None,
            diagnostics=diagnostics,
            deadline=expired_deadline,
        )
        assert rows == []
        assert diagnostics["budget_timed_out"] is True
        db_mock.assert_not_called()
        search_mock.assert_not_called()


def test_search_category_parallel_sets_remaining_statement_timeout_from_deadline():
    with (
        mock.patch.object(main, "get_db_connection") as db,
        mock.patch.object(main, "search_category", return_value=[]) as search_mock,
        mock.patch.object(main.time, "monotonic", return_value=100.0),
    ):
        cursor = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        main.search_category_parallel(
            "agent",
            "query",
            "[0]",
            3,
            None,
            deadline=100.45,
        )
        assert cursor.execute.call_args_list == [
            mock.call("SET LOCAL statement_timeout = 450"),
        ]
        assert search_mock.call_args.kwargs["deadline"] == 100.45


def test_search_category_clamps_lexical_statement_timeout_to_short_remaining_budget():
    cur = ExplainFakeCursor(
        vector_rows=[{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}],
        lexical_rows=[{"id": 2, "created_at": None, "distance": None, "lexical_rank": 0.9}],
    )
    # Deadline at 100.120s (120 ms remaining initially, 70 ms before lexical, 40 ms after lexical)
    deadline = 100.12
    # Monotonic calls:
    # 1: search_category_parallel pre-checkout -> 100.00 (120 ms)
    # 2: search_category_parallel post-checkout -> 100.00 (120 ms)
    # 3: search_category entry -> 100.00 (120 ms)
    # 4: search_category pre-vector -> 100.00 (120 ms)
    # 5: search_category pre-lexical -> 100.05 (70 ms)
    # 6: search_category post-lexical -> 100.08 (40 ms)
    clock_values = iter([100.0, 100.0, 100.0, 100.0, 100.05, 100.08])
    diag = {}

    with (
        mock.patch.object(main, "SEARCH_LEXICAL_TIMEOUT_MS", 400),
        mock.patch.object(main, "get_db_connection", return_value=contextlib.nullcontext(FakeConnection(cur))),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main.time, "monotonic", side_effect=lambda: next(clock_values)),
    ):
        results = main.search_category_parallel(
            "agent",
            "deployment pipeline",
            "[0.1,0.2]",
            5,
            None,
            diagnostics=diag,
            deadline=deadline,
        )

    assert {row["id"] for row in results} == {1, 2}
    assert diag.get("budget_timed_out") is not True
    assert diag.get("lexical_timed_out") is False
    timeout_sqls = [sql for sql, _ in cur.executed if sql.startswith("SET LOCAL statement_timeout")]
    assert "SET LOCAL statement_timeout = 400" not in timeout_sqls
    assert "SET LOCAL statement_timeout = 0" not in timeout_sqls
    # Lexical timeout clamped to 70 ms (< SEARCH_LEXICAL_TIMEOUT_MS=400), post-lexical restored to 40 ms
    assert "SET LOCAL statement_timeout = 70" in timeout_sqls
    assert timeout_sqls[-1] == "SET LOCAL statement_timeout = 40"


def test_search_category_skips_lexical_sql_when_deadline_exhausted_after_vector():
    cur = ExplainFakeCursor(
        vector_rows=[{"id": 10, "created_at": None, "distance": 0.2, "lexical_rank": 0.0}],
        lexical_rows=[{"id": 11, "created_at": None, "distance": None, "lexical_rank": 0.8}],
    )
    deadline = 100.10
    # 1: search_category entry -> 100.00 (100 ms)
    # 2: pre-vector -> 100.00 (100 ms)
    # 3: pre-lexical -> 100.11 (-10 ms, exhausted)
    clock_values = iter([100.0, 100.0, 100.11])
    diag = {}

    with (
        mock.patch.object(main, "SEARCH_LEXICAL_TIMEOUT_MS", 400),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main.time, "monotonic", side_effect=lambda: next(clock_values)),
    ):
        results = main.search_category(
            cur,
            "agent",
            "deployment pipeline",
            "[0.1,0.2]",
            5,
            None,
            diagnostics=diag,
            deadline=deadline,
        )

    assert diag["budget_timed_out"] is True
    assert diag["lexical_timed_out"] is False
    assert [row["id"] for row in results] == [10]
    executed_sql = [sql for sql, _ in cur.executed]
    assert not any("SAVEPOINT lexical_search" in sql for sql in executed_sql)
    assert not any("ts_rank_cd" in sql for sql in executed_sql)
    assert not any("SET LOCAL statement_timeout = 400" in sql for sql in executed_sql)
    assert not any("SET LOCAL statement_timeout = 0" in sql for sql in executed_sql)


def test_search_category_expired_deadline_starts_no_sql():
    cur = ExplainFakeCursor(
        vector_rows=[{"id": 10, "created_at": None, "distance": 0.2, "lexical_rank": 0.0}],
    )
    diag = {}
    with (
        mock.patch.object(main, "table_search_metadata") as meta_mock,
        mock.patch.object(main.time, "monotonic", return_value=100.5),
    ):
        results = main.search_category(
            cur,
            "agent",
            "deployment pipeline",
            "[0.1,0.2]",
            5,
            None,
            diagnostics=diag,
            deadline=100.5,
        )

    assert results == []
    assert diag["budget_timed_out"] is True
    assert cur.executed == []
    meta_mock.assert_not_called()


def test_search_category_parallel_query_canceled_with_deadline_marks_budget_timed_out():
    class _CancelingVectorCursor(ExplainFakeCursor):
        def execute(self, sql, params=None):
            self.executed.append((sql, params))
            if "ORDER BY embedding" in sql:
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")

    cur = _CancelingVectorCursor(vector_rows=[])
    diag = {}
    with (
        mock.patch.object(main, "get_db_connection", return_value=contextlib.nullcontext(FakeConnection(cur))),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main.time, "monotonic", return_value=100.0),
    ):
        results = main.search_category_parallel(
            "agent",
            "deployment pipeline",
            "[0.1,0.2]",
            5,
            None,
            diagnostics=diag,
            deadline=100.05,
        )

    assert results == []
    assert diag["budget_timed_out"] is True
    assert not any("ts_rank_cd" in sql for sql, _ in cur.executed)


def test_search_category_lexical_query_canceled_by_clamped_deadline_marks_budget_timed_out():
    class _CancelingLexicalCursor(ExplainFakeCursor):
        def execute(self, sql, params=None):
            if "ts_rank_cd" in sql:
                self.executed.append((sql, params))
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
            return super().execute(sql, params)

    cur = _CancelingLexicalCursor(
        vector_rows=[{"id": 10, "created_at": None, "distance": 0.2, "lexical_rank": 0.0}],
    )
    diag = {}
    with (
        mock.patch.object(main, "SEARCH_LEXICAL_TIMEOUT_MS", 400),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main.time, "monotonic", return_value=100.0),
    ):
        results = main.search_category(
            cur,
            "agent",
            "deployment pipeline",
            "[0.1,0.2]",
            5,
            None,
            diagnostics=diag,
            deadline=100.125,
        )

    assert [row["id"] for row in results] == [10]
    assert diag["lexical_timed_out"] is True
    assert diag["budget_timed_out"] is True
    assert any(sql == "SET LOCAL statement_timeout = 125" for sql, _ in cur.executed)


def test_search_multi_classifies_deadline_query_canceled_as_budget_timeout():
    code_table = main.table_for("code")

    class _CategoryCursor(ExplainFakeCursor):
        def execute(self, sql, params=None):
            if f"FROM {code_table}" in sql and "ORDER BY embedding" in sql:
                self.executed.append((sql, params))
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
            return super().execute(sql, params)

    @main.contextmanager
    def _fake_db():
        cur = _CategoryCursor(
            vector_rows=[{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}],
        )
        yield FakeConnection(cur)

    def _fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, False)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(query="deadline cancel test", categories=["agent", "code"], limit=5, explain=True),
            token="test",
        )

    assert resp["success"] is True
    assert resp["partial"] is True
    assert resp["timed_out_categories"] == ["code"]
    assert resp["failed_categories"] == []
    assert resp["explanation"]["budget_timed_out"] is True
    assert [row["category"] for row in resp["results"]] == ["agent"]
    assert len(main.search_cache) == 0


def test_search_multi_classifies_propagated_query_canceled_as_budget_timeout():
    def fake_parallel(category, *args, **kwargs):
        if category == "code":
            raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
        return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0.0, "created_at": None}]

    def fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
        mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(query="propagated cancel test", categories=["agent", "code"], limit=5, explain=True),
            token="test",
        )

    assert resp["success"] is True
    assert resp["partial"] is True
    assert resp["timed_out_categories"] == ["code"]
    assert resp["failed_categories"] == []
    assert resp["explanation"]["budget_timed_out"] is True
    assert len(main.search_cache) == 0


def test_search_multi_marks_category_timed_out_when_deadline_diagnostics_set():
    def fake_parallel(category, *args, **kwargs):
        diagnostics = kwargs.get("diagnostics")
        if category == "code":
            if diagnostics is not None:
                diagnostics["budget_timed_out"] = True
            return []
        return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0.0, "created_at": None}]

    def fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
        mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(query="deadline test", categories=["agent", "code"], limit=5, explain=True),
            token="test",
        )
        assert resp["success"] is True
        assert resp["partial"] is True
        assert resp["timed_out_categories"] == ["code"]
        assert resp["failed_categories"] == []
        assert resp["explanation"]["budget_timed_out"] is True
        assert len(main.search_cache) == 0


def test_search_multi_retains_vector_candidates_when_budget_expires_before_lexical():
    import threading

    agent_table = main.table_for("agent")
    code_table = main.table_for("code")
    agent_done = threading.Event()
    now = [100.0]

    class _CategoryCursor(ExplainFakeCursor):
        def execute(self, sql, params=None):
            res = super().execute(sql, params)
            if f"FROM {agent_table}" in sql and "ts_rank_cd" in sql:
                self.finished_agent = True
            elif f"FROM {code_table}" in sql and "ORDER BY embedding" in sql:
                assert agent_done.wait(timeout=5.0)
                now[0] = 100.0 + main.SEARCH_TOTAL_BUDGET_MS / 1000.0 + 1.0
            return res

    @main.contextmanager
    def _fake_db():
        cur = _CategoryCursor(
            vector_rows=[{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}],
            lexical_rows=[{"id": 1, "created_at": None, "distance": None, "lexical_rank": 0.5}],
        )
        yield FakeConnection(cur)
        # Only now has the agent search passed its last budget check.
        if getattr(cur, "finished_agent", False):
            agent_done.set()

    def _fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 2),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
        mock.patch.object(main.time, "monotonic", side_effect=lambda: now[0]),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(
                query="deployment pipeline",
                categories=["agent", "code"],
                limit=5,
                explain=True,
            ),
            token="test",
        )

    assert resp["success"] is True
    assert resp["partial"] is True
    assert resp["timed_out_categories"] == ["code"]
    assert resp["failed_categories"] == []
    assert resp["explanation"]["budget_timed_out"] is True
    assert resp["explanation"]["lexical_timed_out"] is False
    assert {row["category"] for row in resp["results"]} == {"agent", "code"}
    code_row = next(row for row in resp["results"] if row["category"] == "code")
    assert code_row["id"] == 1
    assert code_row["document"] == "doc-code-1"
    assert len(main.search_cache) == 0


def test_search_multi_retains_vector_candidates_on_clamped_lexical_query_canceled():
    code_table = main.table_for("code")

    class _CategoryCursor(ExplainFakeCursor):
        def execute(self, sql, params=None):
            if f"FROM {code_table}" in sql and "ts_rank_cd" in sql:
                self.executed.append((sql, params))
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
            return super().execute(sql, params)

    @main.contextmanager
    def _fake_db():
        cur = _CategoryCursor(
            vector_rows=[{"id": 10, "created_at": None, "distance": 0.2, "lexical_rank": 0.0}],
            lexical_rows=[{"id": 10, "created_at": None, "distance": None, "lexical_rank": 0.6}],
        )
        yield FakeConnection(cur)

    def _fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 125),
        mock.patch.object(main, "SEARCH_LEXICAL_TIMEOUT_MS", 400),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
        mock.patch.object(main.time, "monotonic", return_value=100.0),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(
                query="deployment pipeline",
                categories=["agent", "code"],
                limit=5,
                explain=True,
            ),
            token="test",
        )

    assert resp["success"] is True
    assert resp["partial"] is True
    assert resp["timed_out_categories"] == ["code"]
    assert resp["failed_categories"] == []
    assert resp["explanation"]["budget_timed_out"] is True
    assert resp["explanation"]["lexical_timed_out"] is True
    assert {row["category"] for row in resp["results"]} == {"agent", "code"}
    code_row = next(row for row in resp["results"] if row["category"] == "code")
    assert code_row["id"] == 10
    assert code_row["document"] == "doc-code-10"
    assert len(main.search_cache) == 0


def test_search_multi_skips_failed_category_when_lexical_fails_after_vector_hits():
    import threading
    import time

    agent_table = main.table_for("agent")
    code_table = main.table_for("code")
    agent_vector_done = threading.Event()

    agent_vector_rows = [
        {"id": i, "created_at": None, "distance": 0.01 * i, "lexical_rank": 0.0}
        for i in range(1, 12)
    ]
    code_vector_rows = [
        {"id": 100 + i, "created_at": None, "distance": 0.35 + 0.01 * i, "lexical_rank": 0.0}
        for i in range(1, 4)
    ]
    code_lexical_rows = [
        {"id": 100 + i, "created_at": None, "distance": None, "lexical_rank": 0.3}
        for i in range(1, 4)
    ]

    class _CategoryCursor(ExplainFakeCursor):
        def execute(self, sql, params=None):
            if f"FROM {agent_table}" in sql and "ORDER BY embedding" in sql:
                self.vector_rows = agent_vector_rows
                res = super().execute(sql, params)
                agent_vector_done.set()
                return res
            if f"FROM {agent_table}" in sql and "ts_rank_cd" in sql:
                assert agent_vector_done.wait(timeout=5.0)
                time.sleep(0.02)
                self.executed.append((sql, params))
                raise RuntimeError("agent lexical failure")
            if f"FROM {code_table}" in sql:
                self.vector_rows = code_vector_rows
                self.lexical_rows = code_lexical_rows
            return super().execute(sql, params)

    @main.contextmanager
    def _fake_db():
        yield FakeConnection(_CategoryCursor([]))

    def _fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 12),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 8),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(
                query="deployment pipeline",
                categories=["agent", "code"],
                limit=3,
                explain=True,
            ),
            token="test",
        )

    assert resp["success"] is True
    assert resp["partial"] is True
    assert resp["failed_categories"] == ["agent"]
    assert resp["timed_out_categories"] == []
    assert len(resp["results"]) == 3
    assert [row["category"] for row in resp["results"]] == ["code", "code", "code"]
    assert {row["id"] for row in resp["results"]} == {101, 102, 103}
    assert len(main.search_cache) == 0


def test_search_multi_skips_failed_category_when_lexical_fails_before_vector_hits():
    import threading
    import time

    agent_table = main.table_for("agent")
    code_table = main.table_for("code")
    agent_lexical_failed = threading.Event()

    agent_vector_rows = [
        {"id": i, "created_at": None, "distance": 0.01 * i, "lexical_rank": 0.0}
        for i in range(1, 12)
    ]
    code_vector_rows = [
        {"id": 200 + i, "created_at": None, "distance": 0.35 + 0.01 * i, "lexical_rank": 0.0}
        for i in range(1, 4)
    ]
    code_lexical_rows = [
        {"id": 200 + i, "created_at": None, "distance": None, "lexical_rank": 0.3}
        for i in range(1, 4)
    ]

    class _CategoryCursor(ExplainFakeCursor):
        def execute(self, sql, params=None):
            if f"FROM {agent_table}" in sql and "ts_rank_cd" in sql:
                self.executed.append((sql, params))
                agent_lexical_failed.set()
                raise RuntimeError("agent lexical failure")
            if f"FROM {agent_table}" in sql and "ORDER BY embedding" in sql:
                assert agent_lexical_failed.wait(timeout=5.0)
                time.sleep(0.02)
                self.vector_rows = agent_vector_rows
                return super().execute(sql, params)
            if f"FROM {code_table}" in sql:
                self.vector_rows = code_vector_rows
                self.lexical_rows = code_lexical_rows
            return super().execute(sql, params)

    @main.contextmanager
    def _fake_db():
        yield FakeConnection(_CategoryCursor([]))

    def _fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 12),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 8),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(
                query="deployment pipeline",
                categories=["agent", "code"],
                limit=3,
                explain=True,
            ),
            token="test",
        )

    assert resp["success"] is True
    assert resp["partial"] is True
    assert resp["failed_categories"] == ["agent"]
    assert resp["timed_out_categories"] == []
    assert len(resp["results"]) == 3
    assert [row["category"] for row in resp["results"]] == ["code", "code", "code"]
    assert {row["id"] for row in resp["results"]} == {201, 202, 203}
    assert len(main.search_cache) == 0


def test_search_multi_skips_failed_category_when_vector_fails_with_lexical_hits():
    import threading
    import time

    agent_table = main.table_for("agent")
    code_table = main.table_for("code")

    for vector_fails_first in (False, True):
        gate = threading.Event()
        agent_lexical_rows = [
            {"id": i, "created_at": None, "distance": None, "lexical_rank": 0.99 - 0.01 * i}
            for i in range(1, 12)
        ]
        code_vector_rows = [
            {"id": 300 + i, "created_at": None, "distance": 0.35 + 0.01 * i, "lexical_rank": 0.0}
            for i in range(1, 4)
        ]
        code_lexical_rows = [
            {"id": 300 + i, "created_at": None, "distance": None, "lexical_rank": 0.3}
            for i in range(1, 4)
        ]

        class _CategoryCursor(ExplainFakeCursor):
            def execute(self, sql, params=None):
                if f"FROM {agent_table}" in sql and "ORDER BY embedding" in sql:
                    if vector_fails_first:
                        self.executed.append((sql, params))
                        gate.set()
                        raise RuntimeError("agent vector failure")
                    assert gate.wait(timeout=5.0)
                    time.sleep(0.02)
                    self.executed.append((sql, params))
                    raise RuntimeError("agent vector failure")
                if f"FROM {agent_table}" in sql and "ts_rank_cd" in sql:
                    if vector_fails_first:
                        assert gate.wait(timeout=5.0)
                        time.sleep(0.02)
                    self.lexical_rows = agent_lexical_rows
                    res = super().execute(sql, params)
                    if not vector_fails_first:
                        gate.set()
                    return res
                if f"FROM {code_table}" in sql:
                    self.vector_rows = code_vector_rows
                    self.lexical_rows = code_lexical_rows
                return super().execute(sql, params)

        @main.contextmanager
        def _fake_db():
            yield FakeConnection(_CategoryCursor([]))

        def _fake_hydrate(candidates, cur=None):
            for c in candidates:
                c["document"] = f"doc-{c['category']}-{c['id']}"
                c["metadata"] = {}
            return candidates

        main.search_cache.clear()
        with (
            mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 12),
            mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 8),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
            mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
            mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            resp = main.search_multi(
                main.MultiSearchQuery(
                    query="deployment pipeline",
                    categories=["agent", "code"],
                    limit=3,
                    explain=True,
                ),
                token="test",
            )

        assert resp["success"] is True
        assert resp["partial"] is True
        assert resp["failed_categories"] == ["agent"]
        assert resp["timed_out_categories"] == []
        assert len(resp["results"]) == 3
        assert [row["category"] for row in resp["results"]] == ["code", "code", "code"]
        assert {row["id"] for row in resp["results"]} == {301, 302, 303}
        assert len(main.search_cache) == 0


def test_search_multi_returns_empty_results_when_all_parallel_categories_fail():
    class _FailingLexicalCursor(ExplainFakeCursor):
        def execute(self, sql, params=None):
            if "ts_rank_cd" in sql:
                self.executed.append((sql, params))
                raise RuntimeError("lexical failure")
            return super().execute(sql, params)

    @main.contextmanager
    def _fake_db():
        cur = _FailingLexicalCursor(
            vector_rows=[{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}],
        )
        yield FakeConnection(cur)

    def _fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 12),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", 8),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(
                query="deployment pipeline",
                categories=["agent", "code"],
                limit=3,
                explain=True,
            ),
            token="test",
        )

    assert resp["success"] is True
    assert resp["partial"] is True
    assert resp["results"] == []
    assert resp["failed_categories"] == ["agent", "code"]
    assert resp["timed_out_categories"] == []
    assert len(main.search_cache) == 0


def test_search_multi_three_concurrent_five_category_requests_complete_without_timeouts():
    from concurrent.futures import ThreadPoolExecutor

    categories = ["agent", "emails", "obsidian", "documents", "code"]

    class _DummyCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            return None

    class _DummyConn:
        def cursor(self):
            return _DummyCursor()

    @main.contextmanager
    def _fake_db():
        yield _DummyConn()

    def _slow_category(cur, category, *args, **kwargs):
        time.sleep(0.2)
        return [{"id": 1, "category": category, "distance": 0.1, "lexical_rank": 0.0, "created_at": None}]

    def _fake_hydrate(candidates, cur=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    with main.search_executor_lock:
        previous_executor = main.search_executor
        main.search_executor = None

    try:
        main.search_cache.clear()
        with (
            mock.patch.object(os, "cpu_count", return_value=4),
            mock.patch.object(main, "ALLOWED_CATEGORIES", set(categories)),
            mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 50),
            mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
            mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 1100),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
            mock.patch.object(main, "search_category", side_effect=_slow_category),
            mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            def _run(idx):
                return main.search_multi(
                    main.MultiSearchQuery(
                        query=f"concurrent-5cat-{idx}",
                        categories=categories,
                        limit=5,
                    ),
                    token="test",
                )

            with ThreadPoolExecutor(max_workers=3) as callers:
                responses = list(callers.map(_run, range(3)))

            assert len(responses) == 3
            for resp in responses:
                assert resp["success"] is True
                assert resp["partial"] is False
                assert resp["timed_out_categories"] == []
                assert resp["failed_categories"] == []
                assert len(resp["results"]) == 5
            assert len(main.search_cache) == 3
    finally:
        with main.search_executor_lock:
            created_executor = main.search_executor
            main.search_executor = previous_executor
        if created_executor is not None:
            created_executor.shutdown(wait=True)


class TestSearchDocumentMaxChars(unittest.TestCase):
    def test_search_query_models_validate_document_max_chars(self):
        for valid in (None, 1, 260, 1024, 500000):
            sq = main.SearchQuery(query="hello", category="agent", document_max_chars=valid)
            msq = main.MultiSearchQuery(query="hello", categories=["agent"], document_max_chars=valid)
            self.assertEqual(sq.document_max_chars, valid)
            self.assertEqual(msq.document_max_chars, valid)

        for invalid in (0, -1, 500001, True, False, "100", 12.5):
            with self.subTest(invalid=invalid):
                with self.assertRaises(Exception):
                    main.SearchQuery(query="hello", category="agent", document_max_chars=invalid)
                with self.assertRaises(Exception):
                    main.MultiSearchQuery(query="hello", categories=["agent"], document_max_chars=invalid)

        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        for endpoint, base_payload in (
            ("/search", {"query": "hello", "category": "agent"}),
            ("/search-multi", {"query": "hello", "categories": ["agent"]}),
        ):
            for invalid in (0, -5, 500001, True, False):
                resp = client.post(
                    endpoint,
                    headers=headers,
                    json={**base_payload, "document_max_chars": invalid},
                )
                self.assertEqual(resp.status_code, 422)

    def test_hydrate_candidates_applies_document_max_chars_sql_limit(self):
        items = [{"id": 11, "category": "code", "score": 0.7}]
        with mock.patch.object(main, "SEARCH_DOCUMENT_MAX_CHARS", 12000):
            for requested, expected_sql_limit in (
                (None, 12000),
                (500, 500),
                (12000, 12000),
                (50000, 12000),
            ):
                cur = _StubCursor(
                    rows=[{"id": 11, "document": "x" * min(100, expected_sql_limit), "metadata": {}}]
                )
                with mock.patch.object(
                    main, "table_search_metadata", return_value=({"id", "document"}, False)
                ):
                    main.hydrate_candidates(
                        [dict(item) for item in items],
                        cur=cur,
                        document_max_chars=requested,
                    )
                self.assertEqual(len(cur.executed), 1)
                sql, params = cur.executed[0]
                self.assertIn("left(document, %s)", sql)
                self.assertEqual(params[0], expected_sql_limit)

    def test_search_and_search_multi_truncate_without_reranker_in_sql(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        main.search_cache.clear()
        hydrated_calls: list[dict[str, Any]] = []

        def recording_hydrate(candidates, cur=None, document_max_chars=None):
            hydrated_calls.append({"document_max_chars": document_max_chars, "count": len(candidates)})
            for c in candidates:
                c.pop("created_at", None)
                doc = "A" * 5000
                c["document"] = doc[:document_max_chars] if document_max_chars is not None else doc
                c["metadata"] = {}
            return candidates

        def make_conn():
            cur = ExplainFakeCursor(
                vector_rows=[{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}],
                lexical_rows=[],
            )
            return contextlib.nullcontext(FakeConnection(cur))

        def fake_parallel(category, *args, **kwargs):
            return [{"id": 1, "category": category, "distance": 0.1, "score": 0.9, "lexical_rank": 0.0}]

        with (
            mock.patch.object(main, "get_db_connection", side_effect=make_conn),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "table_search_metadata", return_value=({"id", "document", "created_at"}, False)),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
            mock.patch.object(main, "hydrate_candidates", side_effect=recording_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            # Short queries (< _GROUNDING_MIN_QUERY_TERMS) keep SQL-level truncation.
            r_single_short = client.post(
                "/search",
                headers=headers,
                json={"query": "sql trunc", "category": "agent", "limit": 1, "document_max_chars": 300},
            )
            self.assertEqual(r_single_short.status_code, 200)
            self.assertEqual(len(r_single_short.json()["results"][0]["document"]), 300)
            self.assertEqual(hydrated_calls[-1]["document_max_chars"], 300)

            r_multi_short = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "sql trunc", "categories": ["agent", "code"], "limit": 2, "document_max_chars": 400},
            )
            self.assertEqual(r_multi_short.status_code, 200)
            for row in r_multi_short.json()["results"]:
                self.assertEqual(len(row["document"]), 400)
            self.assertEqual(hydrated_calls[-1]["document_max_chars"], 400)

            # Multiword grounded queries (>= _GROUNDING_MIN_QUERY_TERMS) hydrate
            # SEARCH_DOCUMENT_MAX_CHARS before ranking and truncate post-ranking.
            r_single_grounded = client.post(
                "/search",
                headers=headers,
                json={"query": "sql trunc single", "category": "agent", "limit": 1, "document_max_chars": 300},
            )
            self.assertEqual(r_single_grounded.status_code, 200)
            self.assertEqual(len(r_single_grounded.json()["results"][0]["document"]), 300)
            self.assertEqual(hydrated_calls[-1]["document_max_chars"], main.SEARCH_DOCUMENT_MAX_CHARS)

            r_multi_grounded = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "sql trunc multi", "categories": ["agent", "code"], "limit": 2, "document_max_chars": 400},
            )
            self.assertEqual(r_multi_grounded.status_code, 200)
            for row in r_multi_grounded.json()["results"]:
                self.assertEqual(len(row["document"]), 400)
            self.assertEqual(hydrated_calls[-1]["document_max_chars"], main.SEARCH_DOCUMENT_MAX_CHARS)

    def test_search_and_search_multi_preserve_reranker_inputs_and_truncate_post_rerank(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        main.search_cache.clear()
        seen_pairs: list[tuple[str, str]] = []

        # Marker appears AFTER char 200 so reranker only ranks doc 2 higher if it sees full text.
        doc_1 = ("A" * 250) + " irrelevant tail"
        doc_2 = ("B" * 250) + " TARGET_MATCH_TOKEN"

        class TailSensitiveReranker:
            def predict(self, pairs):
                seen_pairs.extend(pairs)
                return [9.0 if "TARGET_MATCH_TOKEN" in doc else 1.0 for _, doc in pairs]

        def make_conn():
            cur = ExplainFakeCursor(
                vector_rows=[
                    {"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0},
                    {"id": 2, "created_at": None, "distance": 0.2, "lexical_rank": 0.0},
                ],
                lexical_rows=[],
            )
            return contextlib.nullcontext(FakeConnection(cur))

        def fake_hydrate(candidates, cur=None):
            for c in candidates:
                c.pop("created_at", None)
                c["document"] = doc_1 if c["id"] == 1 else doc_2
                c["metadata"] = {}
            return candidates

        def fake_parallel(category, *args, **kwargs):
            if category == "agent":
                return [{"id": 1, "category": "agent", "distance": 0.1, "score": 0.9, "lexical_rank": 0.0}]
            return [{"id": 2, "category": "code", "distance": 0.2, "score": 0.8, "lexical_rank": 0.0}]

        with (
            mock.patch.object(main, "get_db_connection", side_effect=make_conn),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "table_search_metadata", return_value=({"id", "document", "created_at"}, False)),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", TailSensitiveReranker()),
        ):
            r_single = client.post(
                "/search",
                headers=headers,
                json={"query": "find target", "category": "agent", "limit": 2, "document_max_chars": 100},
            )
            self.assertEqual(r_single.status_code, 200)
            single_results = r_single.json()["results"]
            self.assertEqual([r["id"] for r in single_results], [2, 1])
            self.assertEqual(single_results[0]["document"], doc_2[:100])
            self.assertEqual(single_results[1]["document"], doc_1[:100])
            self.assertTrue(any("TARGET_MATCH_TOKEN" in doc for _, doc in seen_pairs))

            seen_pairs.clear()
            r_multi = client.post(
                "/search-multi",
                headers=headers,
                json={"query": "find target multi", "categories": ["agent", "code"], "limit": 2, "document_max_chars": 120},
            )
            self.assertEqual(r_multi.status_code, 200)
            multi_results = r_multi.json()["results"]
            self.assertEqual([r["id"] for r in multi_results], [2, 1])
            self.assertEqual(multi_results[0]["document"], doc_2[:120])
            self.assertEqual(multi_results[1]["document"], doc_1[:120])
            self.assertTrue(any("TARGET_MATCH_TOKEN" in doc for _, doc in seen_pairs))


def test_search_runs_vector_and_lexical_in_parallel_and_falls_back_when_headroom_exhausted():
    import threading

    barrier = threading.Barrier(2, timeout=2.0)
    traces_lock = threading.Lock()
    cursor_traces: list[list[str]] = []

    class _ParallelTraceCursor:
        def __init__(self, use_barrier: bool):
            self._use_barrier = use_barrier
            self.sqls: list[str] = []
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            with traces_lock:
                cursor_traces.append(list(self.sqls))
            return False

        def execute(self, sql, params=None):
            self.sqls.append(sql)
            if "ORDER BY embedding" in sql:
                if self._use_barrier:
                    barrier.wait()
                self._rows = [{"id": 1, "created_at": None, "distance": 0.2, "lexical_rank": 0.0}]
            elif "ts_rank_cd" in sql:
                if self._use_barrier:
                    barrier.wait()
                self._rows = [{"id": 2, "created_at": None, "distance": None, "lexical_rank": 0.9}]
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

    class _TrackedPool:
        def __init__(self, use_barrier: bool):
            self.use_barrier = use_barrier
            self._lock = threading.Lock()
            self.active = 0
            self.peak = 0
            self.checkouts = 0

        def getconn(self):
            with self._lock:
                self.active += 1
                self.checkouts += 1
                self.peak = max(self.peak, self.active)

            pool_ref = self

            class _Conn:
                autocommit = False

                def cursor(self):
                    return _ParallelTraceCursor(pool_ref.use_barrier)

                def commit(self):
                    return None

                def rollback(self):
                    return None

            return _Conn()

        def putconn(self, conn):
            with self._lock:
                self.active -= 1

    def _fake_hydrate(candidates, cur=None, document_max_chars=None):
        for c in candidates:
            c["document"] = f"doc-{c['id']}"
            c["metadata"] = {}
        return candidates

    observed_active = {}

    # 1. Parallel execution when pool headroom is available
    parallel_pool = _TrackedPool(use_barrier=True)

    def _fake_embed(query):
        observed_active["embedding"] = parallel_pool.active
        return [0.1, 0.2]

    def _fake_rerank(query, candidates, limit, **kwargs):
        observed_active["rerank"] = parallel_pool.active
        return candidates[:limit]

    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 50),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
        mock.patch.object(main, "db_pool", parallel_pool),
        mock.patch.object(main, "get_cached_embedding", side_effect=_fake_embed),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "rerank_candidates", side_effect=_fake_rerank),
    ):
        parallel_resp = main.search(
            main.SearchQuery(query="deployment pipeline", category="agent", limit=5, explain=True),
            token="test",
        )

    assert parallel_resp["success"] is True
    assert {r["id"] for r in parallel_resp["results"]} == {1, 2}
    assert observed_active["embedding"] == 0
    assert observed_active["rerank"] == 0
    assert parallel_pool.peak == 2
    assert parallel_pool.active == 0
    assert main._parallel_lexical_slots_in_use == 0

    vector_trace = next(t for t in cursor_traces if any("ORDER BY embedding" in s for s in t))
    lexical_trace = next(t for t in cursor_traces if any("ts_rank_cd" in s for s in t))
    assert not any("SAVEPOINT" in s for s in vector_trace)
    assert not any("SAVEPOINT" in s for s in lexical_trace)
    assert [s for s in lexical_trace if s.startswith("SET LOCAL")] == [
        f"SET LOCAL statement_timeout = {main.SEARCH_LEXICAL_TIMEOUT_MS}",
        main.LEXICAL_PARALLEL_SQL,
    ]
    assert [s for s in vector_trace if s.startswith("SET LOCAL")] == [
        f"SET LOCAL hnsw.ef_search = {main.HNSW_EF_SEARCH}"
    ]

    # 2. Single-connection fallback when pool headroom is exhausted (small pool)
    main.search_cache.clear()
    cursor_traces.clear()
    small_pool = _TrackedPool(use_barrier=False)
    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 2),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
        mock.patch.object(main, "db_pool", small_pool),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        seq_resp = main.search(
            main.SearchQuery(query="deployment pipeline", category="agent", limit=5, explain=True),
            token="test",
        )

    assert seq_resp["success"] is True
    assert [r["id"] for r in seq_resp["results"]] == [r["id"] for r in parallel_resp["results"]]
    assert small_pool.peak == 1
    assert small_pool.checkouts == 1
    assert small_pool.active == 0
    assert len(cursor_traces) == 1
    assert any("SAVEPOINT lexical_search" in s for s in cursor_traces[0])

    # 3. Single-connection fallback when all parallel lexical slots are already occupied
    main.search_cache.clear()
    cursor_traces.clear()
    busy_pool = _TrackedPool(use_barrier=False)
    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 50),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
        mock.patch.object(main, "_parallel_lexical_slots_in_use", main._parallel_query_slot_limit()),
        mock.patch.object(main, "db_pool", busy_pool),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        busy_resp = main.search(
            main.SearchQuery(query="deployment pipeline", category="agent", limit=5, explain=True),
            token="test",
        )
    assert busy_resp["success"] is True
    assert busy_pool.peak == 1
    assert busy_pool.checkouts == 1
    assert busy_pool.active == 0


def test_search_multi_runs_vector_and_lexical_in_parallel_without_savepoints_or_redundant_timeouts():
    import threading

    barrier = threading.Barrier(2, timeout=2.0)
    traces_lock = threading.Lock()
    cursor_traces: list[list[str]] = []

    class _ParallelMultiCursor:
        def __init__(self):
            self.sqls: list[str] = []
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            with traces_lock:
                cursor_traces.append(list(self.sqls))
            return False

        def execute(self, sql, params=None):
            self.sqls.append(sql)
            if "ORDER BY embedding" in sql:
                barrier.wait()
                self._rows = [{"id": 10, "created_at": None, "distance": 0.15, "lexical_rank": 0.0}]
            elif "ts_rank_cd" in sql:
                barrier.wait()
                self._rows = [{"id": 11, "created_at": None, "distance": None, "lexical_rank": 0.85}]
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

    @main.contextmanager
    def _fake_db():
        yield FakeConnection(_ParallelMultiCursor())

    def _fake_hydrate(candidates, cur=None, document_max_chars=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 50),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        resp = main.search_multi(
            main.MultiSearchQuery(query="deployment pipeline", categories=["agent"], limit=5, explain=True),
            token="test",
        )

    assert resp["success"] is True
    assert resp["partial"] is False
    assert resp["timed_out_categories"] == []
    assert resp["failed_categories"] == []
    assert {r["id"] for r in resp["results"]} == {10, 11}
    assert len(main.search_cache) == 1
    assert main._parallel_lexical_slots_in_use == 0

    vector_trace = next(t for t in cursor_traces if any("ORDER BY embedding" in s for s in t))
    lexical_trace = next(t for t in cursor_traces if any("ts_rank_cd" in s for s in t))
    vector_set_locals = [s for s in vector_trace if s.startswith("SET LOCAL")]
    lexical_set_locals = [s for s in lexical_trace if s.startswith("SET LOCAL")]
    assert len(vector_set_locals) == 1
    assert "SET LOCAL statement_timeout =" in vector_set_locals[0]
    assert f"SET LOCAL hnsw.ef_search = {main.HNSW_EF_SEARCH}" in vector_set_locals[0]
    assert len(lexical_set_locals) == 2
    assert lexical_set_locals[0].startswith("SET LOCAL statement_timeout = ")
    assert lexical_set_locals[1] == main.LEXICAL_PARALLEL_SQL
    assert not any("SAVEPOINT" in s for s in vector_trace)
    assert not any("SAVEPOINT" in s for s in lexical_trace)


def test_search_multi_small_pool_parallel_gating_respects_headroom_bounds():
    import threading

    categories = ["agent", "emails", "obsidian", "documents", "code"]

    class _QueryCursor:
        def __init__(self):
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            if "ORDER BY embedding" in sql:
                time.sleep(0.015)
                self._rows = [{"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}]
            elif "ts_rank_cd" in sql:
                time.sleep(0.015)
                self._rows = [{"id": 2, "created_at": None, "distance": None, "lexical_rank": 0.7}]
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

    class _BoundedPool:
        def __init__(self, maxconn: int):
            self.maxconn = maxconn
            self._lock = threading.Lock()
            self.in_use = 0
            self.peak_in_use = 0

        def getconn(self):
            with self._lock:
                if self.in_use >= self.maxconn:
                    raise psycopg2.pool.PoolError("connection pool exhausted")
                self.in_use += 1
                self.peak_in_use = max(self.peak_in_use, self.in_use)

            class _Conn:
                autocommit = False

                def cursor(self):
                    return _QueryCursor()

                def commit(self):
                    return None

                def rollback(self):
                    return None

            return _Conn()

        def putconn(self, conn):
            with self._lock:
                self.in_use -= 1

    def _fake_hydrate(candidates, cur=None, document_max_chars=None):
        for c in candidates:
            c["document"] = f"doc-{c['category']}-{c['id']}"
            c["metadata"] = {}
        return candidates

    for pool_size, expected_workers in ((1, 1), (2, 1), (8, 3)):
        bounded_pool = _BoundedPool(maxconn=pool_size)
        with main.search_executor_lock:
            previous_executor = main.search_executor
            main.search_executor = None

        try:
            main.search_cache.clear()
            with (
                mock.patch.object(main, "ALLOWED_CATEGORIES", set(categories)),
                mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", pool_size),
                mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
                mock.patch.object(main, "db_pool", bounded_pool),
                mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
                mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
                mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
                mock.patch.object(main, "reranker_model", None),
            ):
                resp = main.search_multi(
                    main.MultiSearchQuery(
                        query=f"small-pool-real-sql-{pool_size}",
                        categories=categories,
                        limit=5,
                    ),
                    token="test",
                )
                assert main.search_executor._max_workers == expected_workers
                assert 1 <= bounded_pool.peak_in_use <= expected_workers
                assert bounded_pool.peak_in_use <= pool_size
                assert bounded_pool.in_use == 0
                assert main._parallel_lexical_slots_in_use == 0
                assert resp["success"] is True
                assert resp["partial"] is False
                assert resp["failed_categories"] == []
                assert resp["timed_out_categories"] == []
                assert len(resp["results"]) == 5
                assert len(main.search_cache) == 1
        finally:
            with main.search_executor_lock:
                created_executor = main.search_executor
                main.search_executor = previous_executor
            if created_executor is not None:
                created_executor.shutdown(wait=True)


def test_search_and_search_multi_parallel_lexical_query_canceled_isolation():
    import threading

    traces_lock = threading.Lock()
    lexical_traces: list[list[str]] = []

    class _CancelingLexicalParallelCursor:
        def __init__(self):
            self.sqls: list[str] = []
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            if any("ts_rank_cd" in s for s in self.sqls):
                with traces_lock:
                    lexical_traces.append(list(self.sqls))
            return False

        def execute(self, sql, params=None):
            self.sqls.append(sql)
            if "ORDER BY embedding" in sql:
                self._rows = [{"id": 77, "created_at": None, "distance": 0.12, "lexical_rank": 0.0}]
            elif "ts_rank_cd" in sql:
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

    @main.contextmanager
    def _fake_db():
        yield FakeConnection(_CancelingLexicalParallelCursor())

    def _fake_hydrate(candidates, cur=None, document_max_chars=None):
        for c in candidates:
            c["document"] = f"doc-{c['id']}"
            c["metadata"] = {}
        return candidates

    main.search_cache.clear()
    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 50),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        single_resp = main.search(
            main.SearchQuery(query="deployment pipeline", category="agent", limit=5, explain=True),
            token="test",
        )
        multi_resp = main.search_multi(
            main.MultiSearchQuery(query="deployment pipeline", categories=["agent"], limit=5, explain=True),
            token="test",
        )

    assert single_resp["success"] is True
    assert [r["id"] for r in single_resp["results"]] == [77]
    assert single_resp["explanation"]["lexical_timed_out"] is True
    assert single_resp["explanation"]["budget_timed_out"] is False

    assert multi_resp["success"] is True
    assert [r["id"] for r in multi_resp["results"]] == [77]
    assert multi_resp["partial"] is True
    assert multi_resp["timed_out_categories"] == []
    assert multi_resp["failed_categories"] == []
    assert multi_resp["explanation"]["lexical_timed_out"] is True
    assert len(main.search_cache) == 0
    assert main._parallel_lexical_slots_in_use == 0
    assert len(lexical_traces) == 2
    for trace in lexical_traces:
        assert not any("SAVEPOINT" in s for s in trace)


def test_search_parallel_lexical_syntax_error_isolation():
    class _SyntaxErrorParallelCursor:
        def __init__(self):
            self.sqls: list[str] = []
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            self.sqls.append(sql)
            if "ORDER BY embedding" in sql:
                self._rows = [{"id": 55, "created_at": None, "distance": 0.2, "lexical_rank": 0.0}]
            elif "ts_rank_cd" in sql:
                raise psycopg2.errors.SyntaxError("syntax error in tsquery")
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

    @main.contextmanager
    def _fake_db():
        yield FakeConnection(_SyntaxErrorParallelCursor())

    def _fake_hydrate(candidates, cur=None, document_max_chars=None):
        for c in candidates:
            c["document"] = f"doc-{c['id']}"
            c["metadata"] = {}
        return candidates

    with (
        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 50),
        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
        mock.patch.object(main, "get_db_connection", side_effect=_fake_db),
        mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)),
        mock.patch.object(main, "hydrate_candidates", side_effect=_fake_hydrate),
        mock.patch.object(main, "reranker_model", None),
    ):
        resp = main.search(
            main.SearchQuery(query="deployment pipeline", category="agent", limit=5, explain=True),
            token="test",
        )

    assert resp["success"] is True
    assert [r["id"] for r in resp["results"]] == [55]
    assert resp["explanation"]["lexical_timed_out"] is False
    assert main._parallel_lexical_slots_in_use == 0


class TestTwoStageSearchHydration(unittest.TestCase):
    def test_reranker_document_max_chars_default_and_clamping(self):
        self.assertEqual(main.RERANKER_DOCUMENT_MAX_CHARS, 1200)
        self.assertLessEqual(main.RERANKER_DOCUMENT_MAX_CHARS, main.SEARCH_DOCUMENT_MAX_CHARS)
        with (
            mock.patch.object(main, "SEARCH_DOCUMENT_MAX_CHARS", 2000),
            mock.patch.object(main, "RERANKER_DOCUMENT_MAX_CHARS", 5000),
        ):
            self.assertEqual(main._effective_reranker_document_max_chars(), 2000)

    def test_hydrate_candidates_stage_flags_control_sql_columns(self):
        # Stage 1: document prefix only, no metadata projection and no table_search_metadata lookup.
        stage1_cur = _StubCursor(rows=[{"id": 11, "document": "x" * 100}])
        with mock.patch.object(main, "table_search_metadata") as mock_schema:
            stage1_rows = main.hydrate_candidates(
                [{"id": 11, "category": "code", "score": 0.7, "created_at": "2026-01-01"}],
                cur=stage1_cur,
                document_max_chars=3000,
                include_document=True,
                include_metadata=False,
            )
        mock_schema.assert_not_called()
        self.assertEqual(len(stage1_cur.executed), 1)
        sql1, params1 = stage1_cur.executed[0]
        self.assertIn("left(document, %s) AS document", sql1)
        self.assertNotIn("AS metadata", sql1)
        self.assertEqual(params1, (3000, [11]))
        self.assertEqual(stage1_rows[0]["document"], "x" * 100)
        self.assertNotIn("metadata", stage1_rows[0])
        self.assertNotIn("created_at", stage1_rows[0])

        # Stage 2 (compact): metadata only, no document re-read.
        stage2_cur = _StubCursor(rows=[{"id": 11, "metadata": {"project": "hub"}}])
        with mock.patch.object(
            main, "table_search_metadata", return_value=({"id", "document", "project"}, False)
        ):
            stage2_rows = main.hydrate_candidates(
                stage1_rows,
                cur=stage2_cur,
                include_document=False,
                include_metadata=True,
            )
        self.assertEqual(len(stage2_cur.executed), 1)
        sql2, params2 = stage2_cur.executed[0]
        self.assertNotIn("left(document", sql2)
        self.assertIn("AS metadata", sql2)
        self.assertEqual(params2, ([11],))
        self.assertEqual(stage2_rows[0]["document"], "x" * 100)
        self.assertEqual(stage2_rows[0]["metadata"], {"project": "hub"})

    def test_rerank_candidates_clips_documents_to_reranker_max_chars(self):
        seen_pairs: list[tuple[str, str]] = []

        class RecordingReranker:
            def predict(self, pairs):
                seen_pairs.extend(pairs)
                return [float(len(pairs) - idx) for idx in range(len(pairs))]

        long_doc_1 = "A" * 12000
        long_doc_2 = "B" * 8000
        candidates = [
            {"id": 1, "document": long_doc_1},
            {"id": 2, "document": long_doc_2},
        ]
        with (
            mock.patch.object(main, "reranker_model", RecordingReranker()),
            mock.patch.object(main, "RERANKER_DOCUMENT_MAX_CHARS", 3000),
            mock.patch.object(main, "SEARCH_DOCUMENT_MAX_CHARS", 12000),
        ):
            ranked = main.rerank_candidates("test query", candidates, limit=2)

        self.assertEqual(len(seen_pairs), 2)
        for _, doc in seen_pairs:
            self.assertLessEqual(len(doc), 3000)
        self.assertEqual(len(seen_pairs[0][1]), 3000)
        self.assertEqual(len(seen_pairs[1][1]), 3000)
        # Clipping for predict must not mutate candidate documents in place.
        self.assertEqual(len(ranked[0]["document"]), 12000)
        self.assertEqual(len(ranked[1]["document"]), 8000)

    def _make_two_stage_db(self, docs: dict[int, str], metas: dict[int, dict]):
        import threading

        state_lock = threading.Lock()
        hydration_queries: list[tuple[str, tuple]] = []
        pool_state = {"active": 0, "peak": 0, "checkouts": 0}

        class TwoStageCursor:
            def __init__(self):
                self._rows = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                if "SET LOCAL hnsw.ef_search" in sql or "SET LOCAL statement_timeout" in sql:
                    self._rows = []
                    return
                if "WHERE id = ANY(%s)" in sql:
                    with state_lock:
                        hydration_queries.append((sql, params))
                    has_doc = "left(document, %s)" in sql
                    has_meta = "AS metadata" in sql
                    if has_doc:
                        max_chars, ids = params[0], params[1]
                    else:
                        max_chars, ids = None, params[0]
                    rows = []
                    for row_id in ids:
                        row = {"id": row_id}
                        if has_doc:
                            row["document"] = docs[row_id][:max_chars]
                        if has_meta:
                            row["metadata"] = metas[row_id]
                        rows.append(row)
                    self._rows = rows
                    return
                self._rows = []

            def fetchall(self):
                return list(self._rows)

        class TwoStageConn:
            def cursor(self):
                return TwoStageCursor()

        @contextmanager
        def fake_get_db_connection():
            with state_lock:
                pool_state["checkouts"] += 1
                pool_state["active"] += 1
                pool_state["peak"] = max(pool_state["peak"], pool_state["active"])
            try:
                yield TwoStageConn()
            finally:
                with state_lock:
                    pool_state["active"] -= 1

        return fake_get_db_connection, hydration_queries, pool_state

    def test_search_two_stage_hydration_compact_and_full_with_active_reranker(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        docs = {
            1: "A" * 12000,
            2: ("B" * 250) + " TARGET_ONE " + ("b" * 12000),
            3: "C" * 12000,
            4: ("D" * 250) + " TARGET_TWO " + ("d" * 12000),
        }
        metas = {i: {"source": f"src-{i}"} for i in range(1, 5)}

        def fake_search_category(cur, category, query_text, emb_str, limit, *args, **kwargs):
            return [
                {"id": i, "category": category, "score": 1.0 - (i * 0.1), "created_at": "2026-01-01"}
                for i in range(1, 5)
            ]

        for doc_max_chars, expect_stage2_doc, expected_final_len, expected_stage2_sql_limit in (
            (1024, False, 1024, None),
            (3000, False, 3000, None),
            (5000, True, 5000, 5000),
            (None, True, 12000, 12000),
        ):
            with self.subTest(document_max_chars=doc_max_chars):
                fake_conn, hydration_queries, pool_state = self._make_two_stage_db(docs, metas)
                seen_pairs: list[tuple[str, str]] = []
                active_during_rerank: list[int] = []

                class TrackingReranker:
                    def predict(self, pairs):
                        active_during_rerank.append(pool_state["active"])
                        seen_pairs.extend(pairs)
                        scores = []
                        for _, doc in pairs:
                            if "TARGET_TWO" in doc:
                                scores.append(9.0)
                            elif "TARGET_ONE" in doc:
                                scores.append(8.0)
                            else:
                                scores.append(1.0)
                        return scores

                payload = {"query": "find targets", "category": "agent", "limit": 2}
                if doc_max_chars is not None:
                    payload["document_max_chars"] = doc_max_chars

                with (
                    mock.patch.object(main, "get_db_connection", side_effect=fake_conn),
                    mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
                    mock.patch.object(main, "search_category", side_effect=fake_search_category),
                    mock.patch.object(
                        main, "table_search_metadata", return_value=({"id", "document", "source"}, False)
                    ),
                    mock.patch.object(main, "reranker_model", TrackingReranker()),
                    mock.patch.object(main, "RERANKER_DOCUMENT_MAX_CHARS", 3000),
                    mock.patch.object(main, "SEARCH_DOCUMENT_MAX_CHARS", 12000),
                ):
                    resp = client.post("/search", headers=headers, json=payload)

                self.assertEqual(resp.status_code, 200)
                results = resp.json()["results"]
                self.assertEqual([r["id"] for r in results], [4, 2])
                for r in results:
                    self.assertEqual(len(r["document"]), expected_final_len)
                    self.assertEqual(r["metadata"], {"source": f"src-{r['id']}"})

                # No DB connection held during reranking; peak stays 1.
                self.assertEqual(active_during_rerank, [0])
                self.assertEqual(pool_state["peak"], 1)
                self.assertEqual(pool_state["active"], 0)

                # Reranker received bounded inputs for all 4 candidates.
                self.assertEqual(len(seen_pairs), 4)
                self.assertTrue(all(len(doc) <= 3000 for _, doc in seen_pairs))

                # Exactly 2 hydration SQL queries: stage 1 (all 4 IDs, doc only) + stage 2 (2 surviving IDs).
                self.assertEqual(len(hydration_queries), 2)
                s1_sql, s1_params = hydration_queries[0]
                self.assertIn("left(document, %s) AS document", s1_sql)
                self.assertNotIn("AS metadata", s1_sql)
                self.assertEqual(s1_params, (3000, [1, 2, 3, 4]))

                s2_sql, s2_params = hydration_queries[1]
                self.assertIn("AS metadata", s2_sql)
                if expect_stage2_doc:
                    self.assertIn("left(document, %s) AS document", s2_sql)
                    self.assertEqual(s2_params, (expected_stage2_sql_limit, [4, 2]))
                else:
                    self.assertNotIn("left(document", s2_sql)
                    self.assertEqual(s2_params, ([4, 2],))

    def test_search_multi_two_stage_hydration_compact_and_full_with_active_reranker(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        docs = {
            1: "A" * 12000,
            2: ("B" * 250) + " TARGET_ONE " + ("b" * 12000),
            3: "C" * 12000,
            4: ("D" * 250) + " TARGET_TWO " + ("d" * 12000),
        }
        metas = {i: {"project": f"proj-{i}"} for i in range(1, 5)}

        def fake_parallel(category, *args, **kwargs):
            if category == "agent":
                return [
                    {"id": 1, "category": "agent", "distance": 0.1, "score": 0.9, "lexical_rank": 0.0},
                    {"id": 2, "category": "agent", "distance": 0.2, "score": 0.8, "lexical_rank": 0.0},
                ]
            return [
                {"id": 3, "category": "code", "distance": 0.15, "score": 0.85, "lexical_rank": 0.0},
                {"id": 4, "category": "code", "distance": 0.25, "score": 0.75, "lexical_rank": 0.0},
            ]

        for query_text, doc_max_chars, expected_s1_limit, expect_stage2_doc, expected_final_len, expected_stage2_sql_limit in (
            ("find targets", 1024, 3000, False, 1024, None),
            ("find targets", None, 3000, True, 12000, 12000),
            ("find targets multi", 1024, 12000, False, 1024, None),
            ("find targets multi", None, 12000, False, 12000, None),
        ):
            with self.subTest(query=query_text, document_max_chars=doc_max_chars):
                main.search_cache.clear()
                fake_conn, hydration_queries, pool_state = self._make_two_stage_db(docs, metas)
                seen_pairs: list[tuple[str, str]] = []

                class TrackingReranker:
                    def predict(self, pairs):
                        seen_pairs.extend(pairs)
                        scores = []
                        for _, doc in pairs:
                            if "TARGET_TWO" in doc:
                                scores.append(9.5)
                            elif "TARGET_ONE" in doc:
                                scores.append(8.5)
                            else:
                                scores.append(1.0)
                        return scores

                payload = {
                    "query": query_text,
                    "categories": ["agent", "code"],
                    "limit": 2,
                }
                if doc_max_chars is not None:
                    payload["document_max_chars"] = doc_max_chars

                with (
                    mock.patch.object(main, "get_db_connection", side_effect=fake_conn),
                    mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
                    mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
                    mock.patch.object(
                        main, "table_search_metadata", return_value=({"id", "document", "project"}, False)
                    ),
                    mock.patch.object(main, "reranker_model", TrackingReranker()),
                    mock.patch.object(main, "RERANKER_DOCUMENT_MAX_CHARS", 3000),
                    mock.patch.object(main, "SEARCH_DOCUMENT_MAX_CHARS", 12000),
                ):
                    resp = client.post("/search-multi", headers=headers, json=payload)

                self.assertEqual(resp.status_code, 200)
                results = resp.json()["results"]
                self.assertEqual([r["id"] for r in results], [4, 2])
                for r in results:
                    self.assertEqual(len(r["document"]), expected_final_len)
                    self.assertEqual(r["metadata"], {"project": f"proj-{r['id']}"})

                self.assertEqual(len(seen_pairs), 4)
                self.assertTrue(all(len(doc) <= 3000 for _, doc in seen_pairs))
                self.assertGreaterEqual(pool_state["peak"], 1)
                self.assertLessEqual(pool_state["peak"], 2)
                self.assertEqual(pool_state["active"], 0)

                # Stage 1: 2 category queries (agent + code), doc-only left(document, expected_s1_limit).
                stage1_queries = hydration_queries[:2]
                stage2_queries = hydration_queries[2:]
                self.assertEqual(len(stage1_queries), 2)
                self.assertEqual(len(stage2_queries), 2)

                s1_ids = []
                for sql, params in stage1_queries:
                    self.assertIn("left(document, %s) AS document", sql)
                    self.assertNotIn("AS metadata", sql)
                    self.assertEqual(params[0], expected_s1_limit)
                    s1_ids.extend(params[1])
                self.assertCountEqual(s1_ids, [1, 2, 3, 4])

                s2_ids = []
                for sql, params in stage2_queries:
                    self.assertIn("AS metadata", sql)
                    if expect_stage2_doc:
                        self.assertIn("left(document, %s) AS document", sql)
                        self.assertEqual(params[0], expected_stage2_sql_limit)
                        s2_ids.extend(params[1])
                    else:
                        self.assertNotIn("left(document", sql)
                        s2_ids.extend(params[0])
                self.assertCountEqual(s2_ids, [4, 2])

    def test_search_builtin_parallel_and_sequential_paths_use_two_stage_hydration(self):
        import threading

        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        docs = {
            1: "A" * 12000,
            2: ("B" * 250) + " TARGET_ONE " + ("b" * 12000),
            3: "C" * 12000,
            4: ("D" * 250) + " TARGET_TWO " + ("d" * 12000),
        }
        metas = {i: {"source": f"src-{i}"} for i in range(1, 5)}

        for mode, pool_max in (("parallel", 50), ("sequential", 2)):
            for doc_max_chars, expect_stage2_doc, expected_final_len, expected_stage2_sql_limit in (
                (1024, False, 1024, None),
                (None, True, 12000, 12000),
            ):
                with self.subTest(mode=mode, document_max_chars=doc_max_chars):
                    main.search_cache.clear()
                    hydration_queries: list[tuple[str, tuple]] = []
                    pool_state = {"active": 0, "peak": 0}
                    pool_lock = threading.Lock()
                    seen_pairs: list[tuple[str, str]] = []
                    active_during_rerank: list[int] = []

                    class BuiltinTwoStageCursor:
                        def __init__(self):
                            self._rows = []

                        def __enter__(self):
                            return self

                        def __exit__(self, *args):
                            return False

                        def execute(self, sql, params=None):
                            if "ORDER BY embedding" in sql:
                                self._rows = [
                                    {"id": 1, "distance": 0.1, "created_at": "2026-01-01"},
                                    {"id": 2, "distance": 0.2, "created_at": "2026-01-01"},
                                ]
                                return
                            if "ts_rank_cd" in sql:
                                self._rows = [
                                    {"id": 3, "lexical_rank": 0.9, "created_at": "2026-01-01"},
                                    {"id": 4, "lexical_rank": 0.8, "created_at": "2026-01-01"},
                                ]
                                return
                            if "WHERE id = ANY(%s)" in sql:
                                hydration_queries.append((sql, params))
                                has_doc = "left(document, %s)" in sql
                                has_meta = "AS metadata" in sql
                                if has_doc:
                                    max_chars, ids = params[0], params[1]
                                else:
                                    max_chars, ids = None, params[0]
                                rows = []
                                for row_id in ids:
                                    row = {"id": row_id}
                                    if has_doc:
                                        row["document"] = docs[row_id][:max_chars]
                                    if has_meta:
                                        row["metadata"] = metas[row_id]
                                    rows.append(row)
                                self._rows = rows
                                return
                            self._rows = []

                        def fetchall(self):
                            return list(self._rows)

                    class BuiltinTwoStageConn:
                        def cursor(self):
                            return BuiltinTwoStageCursor()

                    @contextmanager
                    def fake_get_db_connection():
                        with pool_lock:
                            pool_state["active"] += 1
                            pool_state["peak"] = max(pool_state["peak"], pool_state["active"])
                        try:
                            yield BuiltinTwoStageConn()
                        finally:
                            with pool_lock:
                                pool_state["active"] -= 1

                    class TrackingReranker:
                        def predict(self, pairs):
                            with pool_lock:
                                active_during_rerank.append(pool_state["active"])
                            seen_pairs.extend(pairs)
                            scores = []
                            for _, doc in pairs:
                                if "TARGET_TWO" in doc:
                                    scores.append(9.0)
                                elif "TARGET_ONE" in doc:
                                    scores.append(8.0)
                                else:
                                    scores.append(1.0)
                            return scores

                    payload = {"query": "find targets", "category": "agent", "limit": 2}
                    if doc_max_chars is not None:
                        payload["document_max_chars"] = doc_max_chars

                    with (
                        mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", pool_max),
                        mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
                        mock.patch.object(main, "get_db_connection", side_effect=fake_get_db_connection),
                        mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
                        mock.patch.object(
                            main, "table_search_metadata", return_value=({"id", "document", "source"}, True)
                        ),
                        mock.patch.object(main, "reranker_model", TrackingReranker()),
                        mock.patch.object(main, "RERANKER_DOCUMENT_MAX_CHARS", 3000),
                        mock.patch.object(main, "SEARCH_DOCUMENT_MAX_CHARS", 12000),
                    ):
                        resp = client.post("/search", headers=headers, json=payload)

                    self.assertEqual(resp.status_code, 200)
                    results = resp.json()["results"]
                    self.assertEqual([r["id"] for r in results], [4, 2])
                    for r in results:
                        self.assertEqual(len(r["document"]), expected_final_len)
                        self.assertEqual(r["metadata"], {"source": f"src-{r['id']}"})

                    self.assertEqual(active_during_rerank, [0])
                    self.assertEqual(pool_state["active"], 0)
                    self.assertEqual(len(seen_pairs), 4)
                    self.assertTrue(all(len(doc) <= 3000 for _, doc in seen_pairs))

                    self.assertEqual(len(hydration_queries), 2)
                    s1_sql, s1_params = hydration_queries[0]
                    self.assertIn("left(document, %s) AS document", s1_sql)
                    self.assertNotIn("AS metadata", s1_sql)
                    self.assertEqual(s1_params[0], 3000)
                    self.assertCountEqual(s1_params[1], [1, 2, 3, 4])

                    s2_sql, s2_params = hydration_queries[1]
                    self.assertIn("AS metadata", s2_sql)
                    if expect_stage2_doc:
                        self.assertIn("left(document, %s) AS document", s2_sql)
                        self.assertEqual(s2_params, (expected_stage2_sql_limit, [4, 2]))
                    else:
                        self.assertNotIn("left(document", s2_sql)
                        self.assertEqual(s2_params, ([4, 2],))
                    self.assertEqual(main._parallel_lexical_slots_in_use, 0)


class TestPr1PerformanceOptimizations(unittest.TestCase):
    def setUp(self):
        main.search_cache.clear()

    def test_emails_hybrid_plan_uses_and_while_fallback_preserves_or(self):
        cols = {"id", "document", "document_tsv", "embedding", "created_at"}
        hybrid = main._build_category_search_plan(
            category="emails",
            table_name="memory_emails",
            existing_cols=cols,
            lexical_ready=True,
            query_text="invoice april payment",
            emb_str="[0.1,0.2]",
            limit=10,
            metadata=None,
        )
        self.assertEqual(hybrid.lexical_params[0], "invoice:* & april:* & payment:*")

        hybrid_long = main._build_category_search_plan(
            category="emails",
            table_name="memory_emails",
            existing_cols=cols,
            lexical_ready=True,
            query_text="aaa bbb ccccc dddddddd eeeeee",
            emb_str="[0.1,0.2]",
            limit=10,
            metadata=None,
        )
        self.assertEqual(hybrid_long.lexical_params[0], "dddddddd:* & eeeeee:* & ccccc:*")

        fallback = main._build_category_search_plan(
            category="emails",
            table_name="memory_emails",
            existing_cols=cols,
            lexical_ready=True,
            query_text="invoice april payment",
            emb_str="",
            limit=10,
            metadata=None,
        )
        self.assertEqual(fallback.lexical_params[0], "invoice:* | april:* | payment:*")

    def test_metadata_projection_chunks_over_40_columns_with_jsonb_strip_nulls(self):
        cols = {"id", "document", "embedding", *(f"c{i:03d}" for i in range(105))}
        proj = main.metadata_projection_for_columns(cols, "t")
        self.assertTrue(proj.startswith("jsonb_strip_nulls("))
        self.assertTrue(proj.endswith(") AS metadata"))
        self.assertEqual(proj.count("jsonb_build_object("), 3)
        self.assertEqual(proj.count(" || "), 2)
        self.assertNotIn("embedding", proj)

    def test_search_caches_single_category_and_caps_ef_search(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        seen_ef = []

        def fake_search_category(cur, category, *args, **kwargs):
            return [{"id": 1, "category": category, "score": 0.9, "created_at": "2026-01-01"}]

        class RecordingCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                if "SET LOCAL hnsw.ef_search" in sql:
                    seen_ef.append(sql)
                self._rows = [{"id": 1, "document": "doc", "metadata": {}}]

            def fetchall(self):
                return list(self._rows)

        class RecordingConn:
            def cursor(self):
                return RecordingCursor()

        @contextmanager
        def fake_db():
            yield RecordingConn()

        payload = {"query": "cached single", "category": "agent", "limit": 5, "ef_search": 9999, "explain": True}
        with (
            mock.patch.object(main, "get_db_connection", fake_db),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category", side_effect=fake_search_category) as sc,
            mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, False)),
            mock.patch.object(main, "reranker_model", None),
        ):
            r1 = client.post("/search", headers=headers, json=payload)
            r2 = client.post("/search", headers=headers, json=payload)

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(sc.call_count, 1)
        self.assertEqual(seen_ef, ["SET LOCAL hnsw.ef_search = 400"])
        self.assertFalse(r1.json()["explanation"]["cache_hit"])
        self.assertTrue(r2.json()["cache_hit"])
        self.assertTrue(r2.json()["explanation"]["cache_hit"])

    def test_rerank_candidates_sorts_and_passes_batch_size_for_sentence_transformers_model(self):
        captured = {}

        class FakeCrossEncoder:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None):
                captured["pairs"] = list(pairs)
                captured["batch_size"] = batch_size
                captured["show_progress_bar"] = show_progress_bar
                return [float(len(doc)) for _, doc in pairs]

        candidates = [
            {"id": 1, "document": "x" * 50},
            {"id": 2, "document": "y" * 10},
            {"id": 3, "document": "z" * 30},
        ]
        with (
            mock.patch.object(main, "reranker_model", FakeCrossEncoder()),
            mock.patch.object(main, "RERANKER_BATCH_SIZE", 4),
        ):
            ranked = main.rerank_candidates("q", candidates, limit=3)

        self.assertEqual([len(doc) for _, doc in captured["pairs"]], [10, 30, 50])
        self.assertEqual(captured["batch_size"], 4)
        self.assertIs(captured["show_progress_bar"], False)
        self.assertEqual([r["id"] for r in ranked], [1, 3, 2])

    def test_rerank_candidates_caps_sentence_transformers_pool_and_preserves_exact_name(self):
        captured = {}
        pre_slice = {}

        class FakeCrossEncoder:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None):
                captured["pairs"] = list(pairs)
                captured["batch_size"] = batch_size
                captured["show_progress_bar"] = show_progress_bar
                return [float(len(doc)) for _, doc in pairs]

        def capture_pin(candidates, limit, pinned_ids=None):
            pre_slice["candidates"] = list(candidates)
            return original_pin(candidates, limit, pinned_ids=pinned_ids)

        original_pin = main._pin_exact_names
        candidates = [
            {"id": idx, "document": f"{'a' * (idx + 1)}"}
            for idx in range(10)
        ]
        # Mark a tail candidate as exact-name so it must be promoted into the scored slice.
        candidates[8]["_exact_name"] = True
        with (
            mock.patch.object(main, "reranker_model", FakeCrossEncoder()),
            mock.patch.object(main, "RERANKER_BATCH_SIZE", 2),
            mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 4),
            mock.patch.object(main, "_pin_exact_names", side_effect=capture_pin),
        ):
            ranked = main.rerank_candidates("q", candidates, limit=3)

        # pool_size = max(limit=3, RERANKER_MAX_CANDIDATES=4) = 4:
        # exact-name index 8 + top remaining indices 0, 1, 2 (length-sorted docs: 1, 2, 3, 9)
        self.assertEqual([len(doc) for _, doc in captured["pairs"]], [1, 2, 3, 9])
        self.assertEqual(captured["batch_size"], 2)
        self.assertIs(captured["show_progress_bar"], False)
        ordered = pre_slice["candidates"]
        self.assertEqual([c["id"] for c in ordered], [8, 2, 1, 0, 3, 4, 5, 6, 7, 9])
        for cand in ordered[:4]:
            self.assertIn("cross_encoder_score", cand)
        for cand in ordered[4:]:
            self.assertNotIn("cross_encoder_score", cand)
        self.assertEqual([r["id"] for r in ranked], [8, 2, 1])

    def test_rerank_candidates_cap_respects_limit_larger_than_max_and_leaves_test_doubles_uncapped(self):
        st_captured = {}
        double_captured = {}

        class FakeCrossEncoder:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None):
                st_captured["count"] = len(pairs)
                return [float(len(doc)) for _, doc in pairs]

        class PlainFakeReranker:
            def predict(self, pairs):
                double_captured["count"] = len(pairs)
                return [float(len(doc)) for _, doc in pairs]

        candidates_st = [{"id": idx, "document": "d" * (idx + 1)} for idx in range(8)]
        candidates_double = [{"id": idx, "document": "d" * (idx + 1)} for idx in range(8)]
        with (
            mock.patch.object(main, "reranker_model", FakeCrossEncoder()),
            mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 3),
        ):
            main.rerank_candidates("q", candidates_st, limit=5)

        with (
            mock.patch.object(main, "reranker_model", PlainFakeReranker()),
            mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 3),
        ):
            main.rerank_candidates("q", candidates_double, limit=5)

        self.assertEqual(st_captured["count"], 5)
        self.assertEqual(double_captured["count"], 8)


class TestSearchRecencyDecayValidation(unittest.TestCase):
    def test_search_query_models_and_endpoints_validate_recency_decay(self):
        for valid in (None, 7, 7.0, 0.5):
            sq = main.SearchQuery(query="hello", category="agent", recency_decay=valid)
            msq = main.MultiSearchQuery(query="hello", categories=["agent"], recency_decay=valid)
            expected = None if valid is None else float(valid)
            self.assertEqual(sq.recency_decay, expected)
            self.assertEqual(msq.recency_decay, expected)

        for invalid in (0, 0.0, -7.0, float("nan"), float("inf"), float("-inf"), True, False, "7.0", ""):
            with self.subTest(invalid=invalid):
                with self.assertRaises(Exception):
                    main.SearchQuery(query="hello", category="agent", recency_decay=invalid)
                with self.assertRaises(Exception):
                    main.MultiSearchQuery(query="hello", categories=["agent"], recency_decay=invalid)

        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        for endpoint, base_payload in (
            ("/search", {"query": "hello", "category": "agent"}),
            ("/search-multi", {"query": "hello", "categories": ["agent"]}),
        ):
            for invalid in (0, 0.0, -7.0, True, False, "7.0", "", 10**400):
                resp = client.post(
                    endpoint,
                    headers=headers,
                    json={**base_payload, "recency_decay": invalid},
                )
                self.assertEqual(resp.status_code, 422, f"{endpoint} should reject {invalid!r}")

            for raw_token in ("NaN", "Infinity", "-Infinity"):
                raw_base = (
                    '{"query": "hello", "category": "agent"'
                    if endpoint == "/search"
                    else '{"query": "hello", "categories": ["agent"]'
                )
                resp = client.post(
                    endpoint,
                    headers={**headers, "Content-Type": "application/json"},
                    content=f'{raw_base}, "recency_decay": {raw_token}}}',
                )
                self.assertEqual(resp.status_code, 422, f"{endpoint} should reject raw {raw_token}")

    def test_combine_candidates_ignores_non_positive_or_non_finite_recency_decay(self):
        old_ts = str(time.time() - (30 * 86400))
        rows = [{"id": 1, "category": "agent", "distance": 0.2, "lexical_rank": 0.0, "created_at": old_ts}]

        for bad_decay in (None, 0, 0.0, -7.0, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(recency_decay=bad_decay):
                combined = main.combine_candidates("agent", rows, 5, recency_decay=bad_decay, explain=True)
                self.assertEqual(combined[0]["_recency_multiplier"], 1.0)
                self.assertEqual(combined[0]["explanation"]["recency_multiplier"], 1.0)

        decayed = main.combine_candidates("agent", rows, 5, recency_decay=7.0, explain=True)
        self.assertLess(decayed[0]["_recency_multiplier"], 0.1)
        self.assertAlmostEqual(
            decayed[0]["explanation"]["recency_multiplier"],
            decayed[0]["_recency_multiplier"],
            places=9,
        )


class TestParallelCategoryHydration(unittest.TestCase):
    def test_hydrate_candidates_dispatches_five_categories_in_parallel_with_statement_timeout(self):
        import threading

        categories = ["agent", "emails", "obsidian", "documents", "code"]
        barrier = threading.Barrier(len(categories), timeout=2.0)
        lock = threading.Lock()
        pool_state = {"active": 0, "peak": 0, "checkouts": 0}
        worker_sqls: list[list[str]] = []

        class ParallelHydrationCursor:
            def __init__(self):
                self.sqls: list[str] = []
                self._rows: list[dict] = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                with lock:
                    worker_sqls.append(list(self.sqls))
                return False

            def execute(self, sql, params=None):
                self.sqls.append(sql)
                if "SET LOCAL statement_timeout" in sql:
                    self._rows = []
                    return
                if "WHERE id = ANY(%s)" in sql:
                    # All 5 category workers must reach execute concurrently.
                    barrier.wait()
                    max_chars, ids = params[0], params[1]
                    table = sql.split("FROM ")[1].split()[0]
                    self._rows = [
                        {
                            "id": row_id,
                            "document": f"{table}-doc-{row_id}"[:max_chars],
                            "metadata": {"source": table},
                        }
                        for row_id in ids
                    ]
                    return
                self._rows = []

            def fetchall(self):
                return list(self._rows)

        class ParallelHydrationConn:
            def cursor(self):
                return ParallelHydrationCursor()

        @contextmanager
        def fake_get_db_connection():
            with lock:
                pool_state["checkouts"] += 1
                pool_state["active"] += 1
                pool_state["peak"] = max(pool_state["peak"], pool_state["active"])
            try:
                yield ParallelHydrationConn()
            finally:
                with lock:
                    pool_state["active"] -= 1

        candidates = [
            {"id": idx + 1, "category": cat, "score": 1.0 - idx * 0.1, "created_at": "2026-01-01"}
            for idx, cat in enumerate(categories)
        ]
        deadline = time.monotonic() + 1.1
        diag: dict = {}
        with (
            mock.patch.object(main, "get_db_connection", side_effect=fake_get_db_connection),
            mock.patch.object(
                main, "table_search_metadata", return_value=({"id", "document", "source"}, False)
            ),
        ):
            results = main.hydrate_candidates(candidates, deadline=deadline, diagnostics=diag)

        self.assertEqual([r["id"] for r in results], [1, 2, 3, 4, 5])
        self.assertEqual([r["category"] for r in results], categories)
        for idx, cat in enumerate(categories):
            self.assertEqual(results[idx]["document"], f"memory_{cat}-doc-{idx + 1}")
            self.assertEqual(results[idx]["metadata"], {"source": f"memory_{cat}"})
            self.assertNotIn("created_at", results[idx])
        self.assertEqual(pool_state["checkouts"], 5)
        self.assertEqual(pool_state["peak"], 5)
        self.assertEqual(pool_state["active"], 0)
        self.assertEqual(main._parallel_hydration_slots_in_use, 0)
        self.assertEqual(diag, {})
        self.assertEqual(len(worker_sqls), 5)
        for sqls in worker_sqls:
            timeout_stmts = [s for s in sqls if s.startswith("SET LOCAL statement_timeout = ")]
            self.assertEqual(len(timeout_stmts), 1)
            timeout_ms = int(timeout_stmts[0].split("=")[1].strip())
            self.assertGreater(timeout_ms, 0)
            self.assertLessEqual(timeout_ms, 1100)

    def test_hydrate_candidates_single_category_and_cur_reuse_check_out_zero_extra_connections(self):
        pool = _TrackingPool(
            rows=[{"id": 7, "document": "single cat doc", "metadata": {"project": "hub"}}]
        )
        # Single category with cur=None: 1 checkout, 0 parallel slots, statement_timeout applied.
        with (
            mock.patch.object(main, "db_pool", pool),
            mock.patch.object(
                main, "table_search_metadata", return_value=({"id", "document", "project"}, False)
            ),
        ):
            res_single = main.hydrate_candidates(
                [{"id": 7, "category": "code", "score": 0.9}],
                deadline=time.monotonic() + 1.0,
            )
        self.assertEqual(len(res_single), 1)
        self.assertEqual(pool.checkouts, 1)
        self.assertEqual(pool.peak, 1)
        self.assertEqual(pool.active, 0)
        self.assertEqual(main._parallel_hydration_slots_in_use, 0)

        # Caller-supplied cursor with multiple categories: 0 pool checkouts, statement_timeout applied.
        pool2 = _TrackingPool()
        cur = _StubCursor(
            rows=[{"id": 11, "document": "shared doc", "metadata": {"source": "shared"}}]
        )
        with (
            mock.patch.object(main, "db_pool", pool2),
            mock.patch.object(
                main, "table_search_metadata", return_value=({"id", "document", "source"}, False)
            ),
        ):
            res_cur = main.hydrate_candidates(
                [
                    {"id": 11, "category": "code", "score": 0.8},
                    {"id": 12, "category": "agent", "score": 0.7},
                ],
                cur=cur,
                deadline=time.monotonic() + 1.0,
            )
        self.assertEqual(pool2.checkouts, 0)
        self.assertEqual(main._parallel_hydration_slots_in_use, 0)
        timeout_stmts = [sql for sql, _ in cur.executed if sql.startswith("SET LOCAL statement_timeout = ")]
        self.assertEqual(len(timeout_stmts), 2)
        self.assertEqual([r["id"] for r in res_cur], [11])

    def test_hydrate_candidates_slot_exhaustion_and_small_pool_fallback_to_single_connection(self):
        categories = ["agent", "emails", "obsidian", "documents", "code"]

        for label, extra_patch in (
            ("small_pool", mock.patch.object(main, "DB_POOL_MAX_CONNECTIONS", 2)),
            (
                "slots_exhausted",
                mock.patch.object(
                    main,
                    "_parallel_hydration_slots_in_use",
                    main._parallel_query_slot_limit(),
                ),
            ),
        ):
            with self.subTest(mode=label):
                pool_state = {"active": 0, "peak": 0, "checkouts": 0}
                executed_sqls: list[str] = []

                class FallbackCursor:
                    def __init__(self):
                        self._rows: list[dict] = []

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                    def execute(self, sql, params=None):
                        executed_sqls.append(sql)
                        if "SET LOCAL statement_timeout" in sql:
                            self._rows = []
                            return
                        if "WHERE id = ANY(%s)" in sql:
                            ids = params[-1]
                            table = sql.split("FROM ")[1].split()[0]
                            self._rows = [
                                {"id": row_id, "document": f"{table}-{row_id}", "metadata": {}}
                                for row_id in ids
                            ]
                            return
                        self._rows = []

                    def fetchall(self):
                        return list(self._rows)

                class FallbackConn:
                    def cursor(self):
                        return FallbackCursor()

                @contextmanager
                def fake_conn():
                    pool_state["checkouts"] += 1
                    pool_state["active"] += 1
                    pool_state["peak"] = max(pool_state["peak"], pool_state["active"])
                    try:
                        yield FallbackConn()
                    finally:
                        pool_state["active"] -= 1

                candidates = [
                    {"id": idx + 1, "category": cat, "score": 1.0 - idx * 0.1}
                    for idx, cat in enumerate(categories)
                ]
                with (
                    extra_patch,
                    mock.patch.object(main, "SEARCH_EXECUTOR_MAX_WORKERS", None),
                    mock.patch.object(main, "get_db_connection", side_effect=fake_conn),
                    mock.patch.object(
                        main, "table_search_metadata", return_value=({"id", "document"}, False)
                    ),
                ):
                    results = main.hydrate_candidates(candidates, deadline=time.monotonic() + 1.0)

                self.assertEqual([r["id"] for r in results], [1, 2, 3, 4, 5])
                self.assertEqual(pool_state["checkouts"], 1)
                self.assertEqual(pool_state["peak"], 1)
                self.assertEqual(pool_state["active"], 0)
                timeout_stmts = [s for s in executed_sqls if s.startswith("SET LOCAL statement_timeout = ")]
                self.assertEqual(len(timeout_stmts), 5)

    def test_search_multi_hydration_query_canceled_isolates_stalled_category_with_partial_results(self):
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        main.search_cache.clear()

        def fake_parallel(category, *args, **kwargs):
            return [
                {
                    "id": {"agent": 1, "emails": 2, "code": 3}[category],
                    "category": category,
                    "distance": 0.1,
                    "score": 0.9,
                    "lexical_rank": 0.0,
                }
            ]

        class PartialTimeoutCursor:
            def __init__(self):
                self._rows: list[dict] = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                if "SET LOCAL statement_timeout" in sql:
                    self._rows = []
                    return
                if "FROM memory_emails " in sql:
                    raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
                if "WHERE id = ANY(%s)" in sql:
                    ids = params[-1]
                    table = sql.split("FROM ")[1].split()[0]
                    self._rows = [
                        {
                            "id": row_id,
                            "document": f"hydrated-{table}-{row_id}",
                            "metadata": {"table": table},
                        }
                        for row_id in ids
                    ]
                    return
                self._rows = []

            def fetchall(self):
                return list(self._rows)

        class PartialTimeoutConn:
            def cursor(self):
                return PartialTimeoutCursor()

        @contextmanager
        def fake_conn():
            yield PartialTimeoutConn()

        with (
            mock.patch.object(main, "get_db_connection", side_effect=fake_conn),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
            mock.patch.object(
                main, "table_search_metadata", return_value=({"id", "document", "table"}, False)
            ),
            mock.patch.object(main, "reranker_model", None),
        ):
            resp = client.post(
                "/search-multi",
                headers=headers,
                json={
                    "query": "hydration timeout",
                    "categories": ["agent", "emails", "code"],
                    "limit": 5,
                    "explain": True,
                },
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["partial"])
        self.assertEqual(body["timed_out_categories"], ["emails"])
        self.assertEqual(body["failed_categories"], [])
        self.assertTrue(body["explanation"]["budget_timed_out"])
        self.assertCountEqual([r["category"] for r in body["results"]], ["agent", "code"])
        for row in body["results"]:
            self.assertEqual(row["document"], f"hydrated-memory_{row['category']}-{row['id']}")
            self.assertEqual(row["metadata"], {"table": f"memory_{row['category']}"})
        self.assertEqual(len(main.search_cache), 0)
        self.assertEqual(main._parallel_hydration_slots_in_use, 0)

    def test_search_multi_hydration_futures_timeout_returns_completed_categories(self):
        import threading

        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        main.search_cache.clear()
        release_stalled = threading.Event()

        def fake_parallel(category, *args, **kwargs):
            return [
                {
                    "id": 1 if category == "agent" else 2,
                    "category": category,
                    "distance": 0.1,
                    "score": 0.9,
                    "lexical_rank": 0.0,
                }
            ]

        class StallingCursor:
            def __init__(self):
                self._rows: list[dict] = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                if "SET LOCAL statement_timeout" in sql:
                    self._rows = []
                    return
                if "FROM memory_code " in sql:
                    release_stalled.wait(timeout=0.5)
                    self._rows = [{"id": 2, "document": "late-code", "metadata": {}}]
                    return
                if "WHERE id = ANY(%s)" in sql:
                    self._rows = [{"id": 1, "document": "fast-agent", "metadata": {"ok": True}}]
                    return
                self._rows = []

            def fetchall(self):
                return list(self._rows)

        class StallingConn:
            def cursor(self):
                return StallingCursor()

        @contextmanager
        def fake_conn():
            yield StallingConn()

        try:
            with (
                mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 80),
                mock.patch.object(main, "get_db_connection", side_effect=fake_conn),
                mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
                mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
                mock.patch.object(
                    main, "table_search_metadata", return_value=({"id", "document"}, False)
                ),
                mock.patch.object(main, "reranker_model", None),
            ):
                resp = client.post(
                    "/search-multi",
                    headers=headers,
                    json={
                        "query": "futures timeout",
                        "categories": ["agent", "code"],
                        "limit": 5,
                        "explain": True,
                    },
                )
        finally:
            release_stalled.set()

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["partial"])
        self.assertEqual(body["timed_out_categories"], ["code"])
        self.assertTrue(body["explanation"]["budget_timed_out"])
        self.assertEqual([r["category"] for r in body["results"]], ["agent"])
        self.assertEqual(body["results"][0]["document"], "fast-agent")

    def test_hydrate_candidates_expired_deadline_skips_db_and_records_diagnostics(self):
        pool = _TrackingPool()
        diag: dict = {}
        with mock.patch.object(main, "db_pool", pool):
            results = main.hydrate_candidates(
                [
                    {"id": 1, "category": "agent", "score": 0.9},
                    {"id": 2, "category": "code", "score": 0.8},
                ],
                deadline=time.monotonic() - 0.1,
                diagnostics=diag,
            )
        self.assertEqual(results, [])
        self.assertEqual(pool.checkouts, 0)
        self.assertTrue(diag["budget_timed_out"])
        self.assertEqual(diag["timed_out_categories"], ["agent", "code"])
        self.assertEqual(main._parallel_hydration_slots_in_use, 0)





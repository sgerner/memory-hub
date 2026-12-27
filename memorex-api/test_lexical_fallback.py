"""Tests for fast lexical fallback when query embeddings are slow/unavailable."""

import contextlib
import importlib.util
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)

LEXICAL_ROWS = [
    {"id": 1, "created_at": "2026-01-01T00:00:00+00:00", "distance": None, "lexical_rank": 0.5},
    {"id": 2, "created_at": "2026-01-01T00:00:00+00:00", "distance": None, "lexical_rank": 0.25},
]
TABLE_COLS = {"id", "document", "created_at"}


class _FakeCursor:
    def __init__(self, lexical_rows, executed):
        self._lexical_rows = lexical_rows
        self._executed = executed
        self._last = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self._executed.append(sql)
        if "ts_rank_cd" in sql:
            self._last = [dict(row) for row in self._lexical_rows]
        elif "id = ANY" in sql:
            ids = list(params[-1]) if params else []
            self._last = [
                {
                    "id": doc_id,
                    "document": f"document {doc_id} alpha beta",
                    "metadata": {"source": "unit"},
                }
                for doc_id in ids
            ]
        elif "information_schema" in sql:
            self._last = [{"column_name": col} for col in sorted(TABLE_COLS)]
        else:
            self._last = []

    def fetchall(self):
        return list(self._last)

    def fetchone(self):
        return self._last[0] if self._last else None


class _FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


def _make_fake_conn(lexical_rows, executed):
    @contextlib.contextmanager
    def fake_get_db_connection():
        yield _FakeConn(_FakeCursor(lexical_rows, executed))

    return fake_get_db_connection


class EmbeddingHelperTests(unittest.TestCase):
    def setUp(self):
        with main.embedding_cache_lock:
            main.embedding_cache.clear()

    def tearDown(self):
        with main.embedding_cache_lock:
            main.embedding_cache.clear()

    def test_helper_returns_fast_embedding(self):
        with mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]):
            result = main.get_cached_embedding_with_timeout("fast query", timeout_seconds=5)
        self.assertEqual(result, [0.1, 0.2])

    def test_helper_serves_fresh_cache_without_calling_embedding(self):
        key = "cached query"
        with main.embedding_cache_lock:
            main.embedding_cache[key] = (time.time(), [9.9])
        with mock.patch.object(
            main, "get_cached_embedding", side_effect=AssertionError("must not be called")
        ):
            result = main.get_cached_embedding_with_timeout(key, timeout_seconds=0.01)
        self.assertEqual(result, [9.9])

    def test_helper_times_out_and_does_not_cache_failure(self):
        def slow_embedding(text):
            time.sleep(0.6)
            return [0.1, 0.2]

        started = time.monotonic()
        with mock.patch.object(main, "get_cached_embedding", side_effect=slow_embedding):
            result = main.get_cached_embedding_with_timeout("slow query", timeout_seconds=0.05)
        elapsed = time.monotonic() - started
        self.assertEqual(result, [])
        self.assertLess(elapsed, 0.5)
        with main.embedding_cache_lock:
            self.assertNotIn("slow query", main.embedding_cache)

    def test_default_timeout_allows_extra_time_for_long_queries(self):
        def slow_embedding(text):
            time.sleep(0.3)
            return [0.1, 0.2]

        with (
            mock.patch.object(main, "get_cached_embedding", side_effect=slow_embedding),
            mock.patch.object(main, "SEARCH_EMBED_TIMEOUT_SECONDS", 0.05),
        ):
            self.assertEqual(main.get_cached_embedding_with_timeout("short"), [])
            self.assertEqual(main.get_cached_embedding_with_timeout("x" * 1000), [0.1, 0.2])

    def test_default_timeout_growth_is_capped(self):
        with (
            mock.patch.object(main, "SEARCH_EMBED_TIMEOUT_SECONDS", 0.8),
            mock.patch.object(main, "_search_embedding_executor") as executor,
        ):
            main.get_cached_embedding_with_timeout("x" * 50_000)
            # The fake future never runs callbacks, so return the slot here.
            main._embed_slots.release()
        timeout = executor.submit.return_value.result.call_args.kwargs["timeout"]
        self.assertAlmostEqual(timeout, 2.3)

    def test_helper_empty_result_is_not_cached(self):
        with mock.patch.object(main, "get_cached_embedding", return_value=[]):
            result = main.get_cached_embedding_with_timeout("empty query", timeout_seconds=5)
        self.assertEqual(result, [])
        with main.embedding_cache_lock:
            self.assertEqual(main.embedding_cache, {})


class LexicalFallbackEndpointTests(unittest.TestCase):
    def setUp(self):
        with main.embedding_cache_lock:
            main.embedding_cache.clear()
        with main.search_cache_lock:
            main.search_cache.clear()
        self.headers = {"Authorization": f"Bearer {main.AUTH_TOKEN}"}
        self.client = TestClient(main.app)
        self.executed: list[str] = []

    def _fallback_patches(self, embedding_patch):
        return (
            mock.patch.object(
                main, "get_db_connection", side_effect=_make_fake_conn(LEXICAL_ROWS, self.executed)
            ),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, True)),
            embedding_patch,
        )

    def test_search_falls_back_to_lexical_when_embedding_unavailable(self):
        patches = self._fallback_patches(
            mock.patch.object(main, "get_cached_embedding", return_value=[])
        )
        with patches[0], patches[1], patches[2]:
            resp = self.client.post(
                "/search",
                headers=self.headers,
                json={"query": "alpha beta", "category": "agent", "limit": 10},
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["partial"])
        self.assertTrue(body["degraded"])
        self.assertTrue(body["embedding_fallback"])
        self.assertAlmostEqual(body["fallback_score_ceiling"], main.SEARCH_TEXT_WEIGHT)
        self.assertEqual([row["id"] for row in body["results"]], [1, 2])
        self.assertAlmostEqual(body["results"][0]["score"], main.SEARCH_TEXT_WEIGHT)
        self.assertAlmostEqual(body["results"][1]["score"], main.SEARCH_TEXT_WEIGHT * 0.5)
        self.assertIn("alpha", body["results"][0]["document"])
        # Vector similarity query must never run in the fallback path.
        self.assertFalse(any("<=>" in sql for sql in self.executed))
        self.assertTrue(any("ts_rank_cd" in sql for sql in self.executed))

    def test_search_fallback_explain_marks_embedding_fallback(self):
        patches = self._fallback_patches(
            mock.patch.object(main, "get_cached_embedding", return_value=[])
        )
        with patches[0], patches[1], patches[2]:
            resp = self.client.post(
                "/search",
                headers=self.headers,
                json={"query": "alpha beta", "category": "agent", "limit": 10, "explain": True},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["explanation"]["embedding_fallback"])

    def test_search_falls_back_fast_when_embedding_is_slow(self):
        def slow_embedding(text):
            time.sleep(0.6)
            return [0.1, 0.2]

        with (
            mock.patch.object(
                main, "get_db_connection", side_effect=_make_fake_conn(LEXICAL_ROWS, self.executed)
            ),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, True)),
            mock.patch.object(main, "get_cached_embedding", side_effect=slow_embedding),
            mock.patch.object(main, "SEARCH_EMBED_TIMEOUT_SECONDS", 0.05),
        ):
            started = time.monotonic()
            resp = self.client.post(
                "/search",
                headers=self.headers,
                json={"query": "alpha beta", "category": "agent", "limit": 10},
            )
            elapsed = time.monotonic() - started
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["embedding_fallback"])
        self.assertLess(elapsed, 0.5)

    def test_search_multi_fallback_is_partial_and_never_cached(self):
        patches = self._fallback_patches(
            mock.patch.object(main, "get_cached_embedding", return_value=[])
        )
        with patches[0], patches[1], patches[2], mock.patch.object(
            main, "put_cached_search"
        ) as put_cached:
            resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={
                    "query": "alpha beta",
                    "categories": ["agent", "code"],
                    "limit": 10,
                    "explain": True,
                },
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["degraded"])
        self.assertTrue(body["embedding_fallback"])
        self.assertAlmostEqual(body["fallback_score_ceiling"], main.SEARCH_TEXT_WEIGHT)
        self.assertTrue(body["partial"])
        self.assertTrue(body["explanation"]["embedding_fallback"])
        self.assertTrue(body["results"])
        self.assertLessEqual(max(row["score"] for row in body["results"]), main.SEARCH_TEXT_WEIGHT)
        put_cached.assert_not_called()
        with main.search_cache_lock:
            self.assertEqual(main.search_cache, {})
        self.assertFalse(any("<=>" in sql for sql in self.executed))

    def test_search_multi_fallback_fans_out_five_categories_within_budget(self):
        categories = ["agent", "emails", "obsidian", "documents", "code"]
        delay_seconds = 0.25

        class _DelayedFakeCursor(_FakeCursor):
            def execute(self, sql, params=None):
                if "ts_rank_cd" in sql:
                    time.sleep(delay_seconds)
                super().execute(sql, params)

        @contextlib.contextmanager
        def delayed_conn():
            yield _FakeConn(_DelayedFakeCursor(LEXICAL_ROWS[:1], self.executed))

        with (
            mock.patch.object(main, "get_db_connection", side_effect=delayed_conn),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, True)),
            mock.patch.object(main, "get_cached_embedding", return_value=[]),
            mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 1100),
            mock.patch.object(main, "put_cached_search") as put_cached,
        ):
            started = time.monotonic()
            resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={
                    "query": "alpha beta",
                    "categories": categories,
                    "limit": 10,
                    "explain": True,
                },
            )
            elapsed = time.monotonic() - started

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["degraded"])
        self.assertTrue(body["embedding_fallback"])
        self.assertTrue(body["partial"])
        self.assertEqual(body["timed_out_categories"], [])
        self.assertEqual(body["failed_categories"], [])
        self.assertEqual({row["category"] for row in body["results"]}, set(categories))
        # Sequential execution of 5 * 250ms would take >= 1.25s and exceed the 1100ms budget.
        self.assertLess(elapsed, 0.9)
        put_cached.assert_not_called()
        with main.search_cache_lock:
            self.assertEqual(main.search_cache, {})
        self.assertFalse(any("<=>" in sql for sql in self.executed))

    def test_search_multi_fallback_preserves_input_category_order_on_tie(self):
        categories = ["agent", "emails", "obsidian", "documents", "code"]
        # Later categories finish faster than earlier ones; tie-breaking must follow input order.
        delays = {
            "agent": 0.12,
            "emails": 0.09,
            "obsidian": 0.06,
            "documents": 0.03,
            "code": 0.0,
        }

        def fake_lex_task(plan, deadline=None, release_slot=None):
            time.sleep(delays[plan.category])
            return [dict(LEXICAL_ROWS[0])], {"lexical_timed_out": False}

        with (
            mock.patch.object(
                main, "get_db_connection", side_effect=_make_fake_conn(LEXICAL_ROWS[:1], self.executed)
            ),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, True)),
            mock.patch.object(main, "get_cached_embedding", return_value=[]),
            mock.patch.object(main, "_execute_lexical_query_task", side_effect=fake_lex_task),
        ):
            resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={"query": "alpha beta", "categories": categories, "limit": 10},
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual([row["category"] for row in body["results"]], categories)

    def test_search_multi_fallback_handles_worker_failure_and_timeout(self):
        categories = ["agent", "code", "emails"]

        def fake_lex_task(plan, deadline=None, release_slot=None):
            if plan.category == "code":
                raise RuntimeError("db error")
            if plan.category == "emails":
                time.sleep(0.4)
            return [dict(LEXICAL_ROWS[0])], {"lexical_timed_out": False}

        with (
            mock.patch.object(
                main, "get_db_connection", side_effect=_make_fake_conn(LEXICAL_ROWS[:1], self.executed)
            ),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, True)),
            mock.patch.object(main, "get_cached_embedding", return_value=[]),
            mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 120),
            mock.patch.object(main, "_execute_lexical_query_task", side_effect=fake_lex_task),
        ):
            resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={"query": "alpha beta", "categories": categories, "limit": 10},
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["partial"])
        self.assertTrue(body["embedding_fallback"])
        self.assertEqual(body["failed_categories"], ["code"])
        self.assertEqual(body["timed_out_categories"], ["emails"])
        self.assertEqual([row["category"] for row in body["results"]], ["agent"])

    def test_lexical_fallback_multi_cancels_pending_futures_on_http_exception(self):
        pending = mock.MagicMock()
        pending.done.return_value = False
        fake_executor = mock.MagicMock()
        fake_executor.submit.return_value = pending

        call_count = 0

        def fake_prepare(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise main.HTTPException(status_code=400, detail="invalid filter")
            return mock.MagicMock(category=kwargs["category"], empty=False, run_lexical=True)

        data = main.MultiSearchQuery(query="alpha beta", categories=["agent", "code"], limit=10)
        with mock.patch.object(main, "_prepare_category_search_plan", side_effect=fake_prepare):
            with self.assertRaises(main.HTTPException) as ctx:
                main._lexical_fallback_multi(
                    data,
                    ["agent", "code"],
                    result_limit=10,
                    per_category_limit=20,
                    deadline=time.monotonic() + 5.0,
                    executor=fake_executor,
                )

        self.assertEqual(ctx.exception.status_code, 400)
        pending.cancel.assert_called_once()

    def test_search_multi_fallback_all_lexical_timeouts_with_budget_remaining(self):
        categories = ["agent", "code"]

        class _QueryCanceledCursor(_FakeCursor):
            def execute(self, sql, params=None):
                self._executed.append(sql)
                if "ts_rank_cd" in sql:
                    raise main.psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
                super().execute(sql, params)

        @contextlib.contextmanager
        def canceled_conn():
            yield _FakeConn(_QueryCanceledCursor(LEXICAL_ROWS, self.executed))

        with (
            mock.patch.object(main, "get_db_connection", side_effect=canceled_conn),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, True)),
            mock.patch.object(main, "get_cached_embedding", return_value=[]),
            mock.patch.object(main, "SEARCH_LEXICAL_TIMEOUT_MS", 400),
            mock.patch.object(main, "SEARCH_TOTAL_BUDGET_MS", 5000),
        ):
            resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={
                    "query": "alpha beta",
                    "categories": categories,
                    "limit": 10,
                    "explain": True,
                },
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["degraded"])
        self.assertTrue(body["embedding_fallback"])
        self.assertTrue(body["partial"])
        self.assertEqual(body["results"], [])
        self.assertEqual(body["failed_categories"], [])
        self.assertEqual(body["timed_out_categories"], categories)
        self.assertTrue(body["explanation"]["lexical_timed_out"])
        self.assertFalse(body["explanation"]["budget_timed_out"])

    def test_search_multi_fallback_mixed_lexical_timeout_and_success(self):
        categories = ["agent", "code"]

        def fake_lex_task(plan, deadline=None, release_slot=None):
            if plan.category == "agent":
                return [], {"lexical_timed_out": True}
            return [dict(LEXICAL_ROWS[0])], {"lexical_timed_out": False}

        with (
            mock.patch.object(
                main, "get_db_connection", side_effect=_make_fake_conn(LEXICAL_ROWS[:1], self.executed)
            ),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, True)),
            mock.patch.object(main, "get_cached_embedding", return_value=[]),
            mock.patch.object(main, "_execute_lexical_query_task", side_effect=fake_lex_task),
        ):
            resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={
                    "query": "alpha beta",
                    "categories": categories,
                    "limit": 10,
                    "explain": True,
                },
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["partial"])
        self.assertTrue(body["embedding_fallback"])
        self.assertEqual(body["failed_categories"], [])
        self.assertEqual(body["timed_out_categories"], ["agent"])
        self.assertEqual([row["category"] for row in body["results"]], ["code"])
        self.assertTrue(body["explanation"]["lexical_timed_out"])
        self.assertFalse(body["explanation"]["budget_timed_out"])

    def test_search_multi_fallback_simultaneous_lexical_and_budget_timeout(self):
        categories = ["agent", "code"]

        def fake_lex_task(plan, deadline=None, release_slot=None):
            if plan.category == "agent":
                return [], {"lexical_timed_out": True, "budget_timed_out": True}
            return [dict(LEXICAL_ROWS[0])], {"lexical_timed_out": False}

        with (
            mock.patch.object(
                main, "get_db_connection", side_effect=_make_fake_conn(LEXICAL_ROWS[:1], self.executed)
            ),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, True)),
            mock.patch.object(main, "get_cached_embedding", return_value=[]),
            mock.patch.object(main, "_execute_lexical_query_task", side_effect=fake_lex_task),
        ):
            resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={
                    "query": "alpha beta",
                    "categories": categories,
                    "limit": 10,
                    "explain": True,
                },
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["partial"])
        self.assertEqual(body["failed_categories"], [])
        self.assertEqual(body["timed_out_categories"], ["agent"])
        self.assertEqual([row["category"] for row in body["results"]], ["code"])
        self.assertTrue(body["explanation"]["lexical_timed_out"])
        self.assertTrue(body["explanation"]["budget_timed_out"])

    def test_search_multi_fallback_non_lexical_plan_remains_completed(self):
        categories = ["agent", "code"]
        patches = self._fallback_patches(
            mock.patch.object(main, "get_cached_embedding", return_value=[])
        )
        with patches[0], patches[1], patches[2]:
            resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={
                    "query": "!!!",
                    "categories": categories,
                    "limit": 10,
                    "explain": True,
                },
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["embedding_fallback"])
        self.assertEqual(body["results"], [])
        self.assertEqual(body["failed_categories"], [])
        self.assertEqual(body["timed_out_categories"], [])
        self.assertFalse(body["explanation"]["lexical_timed_out"])
        self.assertFalse(body["explanation"]["budget_timed_out"])

    def test_search_normal_path_has_no_degraded_flags(self):
        def fake_search_category(cur, category, query_text, emb_str, limit, metadata, filters, recency_decay, include_inactive=True, project=None, base_limit=None, **kwargs):
            return [{"id": 7, "category": category, "distance": 0.1, "score": 0.9, "created_at": "2026-01-01"}]

        with (
            mock.patch.object(
                main, "get_db_connection", side_effect=_make_fake_conn(LEXICAL_ROWS, self.executed)
            ),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, False)),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category", side_effect=fake_search_category),
        ):
            resp = self.client.post(
                "/search",
                headers=self.headers,
                json={"query": "alpha beta", "category": "agent", "limit": 10, "explain": True},
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual([row["id"] for row in body["results"]], [7])
        self.assertFalse(body["partial"])
        self.assertNotIn("degraded", body)
        self.assertNotIn("embedding_fallback", body)
        self.assertNotIn("fallback_score_ceiling", body)
        self.assertFalse(body["explanation"]["embedding_fallback"])

    def test_fallback_reports_custom_search_text_weight_ceiling_and_preserves_weighted_scores(self):
        patches = self._fallback_patches(
            mock.patch.object(main, "get_cached_embedding", return_value=[])
        )
        with (
            patches[0],
            patches[1],
            patches[2],
            mock.patch.object(main, "SEARCH_TEXT_WEIGHT", 0.4),
        ):
            single_resp = self.client.post(
                "/search",
                headers=self.headers,
                json={"query": "alpha beta", "category": "agent", "limit": 10},
            )
            multi_resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={"query": "alpha beta", "categories": ["agent", "code"], "limit": 10},
            )

        self.assertEqual(single_resp.status_code, 200)
        single_body = single_resp.json()
        self.assertTrue(single_body["embedding_fallback"])
        self.assertAlmostEqual(single_body["fallback_score_ceiling"], 0.4)
        self.assertAlmostEqual(single_body["results"][0]["score"], 0.4)
        self.assertAlmostEqual(single_body["results"][1]["score"], 0.2)

        self.assertEqual(multi_resp.status_code, 200)
        multi_body = multi_resp.json()
        self.assertTrue(multi_body["embedding_fallback"])
        self.assertAlmostEqual(multi_body["fallback_score_ceiling"], 0.4)
        self.assertAlmostEqual(max(row["score"] for row in multi_body["results"]), 0.4)

    def test_search_sequential_lexical_timeout_sets_partial_without_explain(self):
        class _LexicalTimeoutCursor(_FakeCursor):
            def execute(self, sql, params=None):
                self._executed.append(sql)
                if "ts_rank_cd" in sql:
                    raise main.psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
                if "<=>" in sql:
                    self._last = [
                        {
                            "id": 1,
                            "created_at": "2026-01-01T00:00:00+00:00",
                            "distance": 0.1,
                            "lexical_rank": None,
                        }
                    ]
                elif "id = ANY" in sql:
                    ids = list(params[-1]) if params else []
                    self._last = [
                        {
                            "id": doc_id,
                            "document": f"document {doc_id} alpha beta",
                            "metadata": {"source": "unit"},
                        }
                        for doc_id in ids
                    ]
                elif "information_schema" in sql:
                    self._last = [{"column_name": col} for col in sorted(TABLE_COLS)]
                else:
                    self._last = []

        @contextlib.contextmanager
        def timeout_conn():
            yield _FakeConn(_LexicalTimeoutCursor(LEXICAL_ROWS, self.executed))

        with (
            mock.patch.object(main, "get_db_connection", side_effect=timeout_conn),
            mock.patch.object(main, "table_search_metadata", return_value=(TABLE_COLS, True)),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(main, "_try_acquire_parallel_lexical_slot", return_value=False),
        ):
            resp = self.client.post(
                "/search",
                headers=self.headers,
                json={"query": "alpha beta", "category": "agent", "limit": 10, "explain": False},
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["partial"])
        self.assertNotIn("degraded", body)
        self.assertNotIn("embedding_fallback", body)
        self.assertNotIn("explanation", body)
        self.assertEqual([row["id"] for row in body["results"]], [1])

    def test_request_timeout_threaded_and_singleflight_coalesces_misses(self):
        import threading

        seen_timeouts = []
        started = threading.Event()
        release = threading.Event()
        calls = 0
        calls_lock = threading.Lock()

        fake_session = mock.MagicMock()

        def fake_post(url, json=None, timeout=None, headers=None):
            nonlocal calls
            with calls_lock:
                calls += 1
            seen_timeouts.append(timeout)
            started.set()
            release.wait(timeout=2.0)
            resp = mock.MagicMock(status_code=200)
            resp.json.return_value = {"embeddings": [[0.25, 0.75]]}
            return resp

        fake_session.post.side_effect = fake_post
        with (
            mock.patch.object(main, "_get_embed_session", return_value=fake_session),
            mock.patch.object(main, "VERCEL_API_KEY", ""),
            mock.patch.object(main, "split_embedding_text", return_value=["coalesce me"]),
        ):
            results = {}

            def run(name):
                results[name] = main.get_cached_embedding_with_timeout("coalesce me", timeout_seconds=1.2)

            t1 = threading.Thread(target=run, args=("a",))
            t1.start()
            self.assertTrue(started.wait(timeout=2.0))
            t2 = threading.Thread(target=run, args=("b",))
            t2.start()
            time.sleep(0.05)
            release.set()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)

        self.assertEqual(calls, 1)
        self.assertEqual(seen_timeouts, [(2.0, 4.5)])
        self.assertEqual(results["a"], [0.25, 0.75])
        self.assertEqual(results["b"], [0.25, 0.75])

    def test_search_embed_timeout_default_and_scaled_request_timeout(self):
        self.assertEqual(main.SEARCH_EMBED_TIMEOUT_MS, 2500)
        self.assertAlmostEqual(main.SEARCH_EMBED_TIMEOUT_SECONDS, 2.5)

        seen_timeouts = []

        def fake_post(url, json=None, timeout=None, headers=None):
            seen_timeouts.append(timeout)
            resp = mock.MagicMock(status_code=200)
            resp.json.return_value = {"embeddings": [[0.5, 0.5]]}
            return resp

        fake_session = mock.MagicMock()
        fake_session.post.side_effect = fake_post
        with (
            mock.patch.object(main, "_get_embed_session", return_value=fake_session),
            mock.patch.object(main, "VERCEL_API_KEY", ""),
            mock.patch.object(main, "split_embedding_text", side_effect=lambda t: [t]),
        ):
            self.assertEqual(
                main.get_cached_embedding_with_timeout("short timeout", timeout_seconds=2.5),
                [0.5, 0.5],
            )
            self.assertEqual(
                main.get_cached_embedding_with_timeout("long timeout", timeout_seconds=4.0),
                [0.5, 0.5],
            )

        self.assertEqual(seen_timeouts, [(2.0, 4.5), (2.0, 5.5)])

    def test_custom_category_lexical_fallback_single_and_multi(self):
        allowed = {"agent", "notes"}
        derived_lexical = main._parse_lexical_index_categories("", allowed)
        patches = self._fallback_patches(
            mock.patch.object(main, "get_cached_embedding", return_value=[])
        )
        with (
            patches[0],
            patches[1],
            patches[2],
            mock.patch.object(main, "ALLOWED_CATEGORIES", allowed),
            mock.patch.object(main, "LEXICAL_INDEX_CATEGORIES", derived_lexical),
        ):
            single_resp = self.client.post(
                "/search",
                headers=self.headers,
                json={"query": "alpha beta", "category": "notes", "limit": 10},
            )
            multi_resp = self.client.post(
                "/search-multi",
                headers=self.headers,
                json={"query": "alpha beta", "categories": ["agent", "notes"], "limit": 10},
            )

        self.assertEqual(single_resp.status_code, 200)
        single_body = single_resp.json()
        self.assertTrue(single_body["embedding_fallback"])
        self.assertEqual([row["id"] for row in single_body["results"]], [1, 2])

        self.assertEqual(multi_resp.status_code, 200)
        multi_body = multi_resp.json()
        self.assertTrue(multi_body["embedding_fallback"])
        self.assertEqual({row["category"] for row in multi_body["results"]}, {"agent", "notes"})


if __name__ == "__main__":
    unittest.main()

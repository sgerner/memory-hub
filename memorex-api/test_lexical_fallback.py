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
        self.assertTrue(body["degraded"])
        self.assertTrue(body["embedding_fallback"])
        self.assertEqual([row["id"] for row in body["results"]], [1, 2])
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
        self.assertTrue(body["partial"])
        self.assertTrue(body["explanation"]["embedding_fallback"])
        self.assertTrue(body["results"])
        put_cached.assert_not_called()
        with main.search_cache_lock:
            self.assertEqual(main.search_cache, {})
        self.assertFalse(any("<=>" in sql for sql in self.executed))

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
        self.assertNotIn("degraded", body)
        self.assertNotIn("embedding_fallback", body)
        self.assertFalse(body["explanation"]["embedding_fallback"])


if __name__ == "__main__":
    unittest.main()

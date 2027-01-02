import importlib.util
import os
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location(
    "memorex_api_main_reranker_concurrency", Path(__file__).with_name("main.py")
)
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


def _candidate(doc_id, document, score, distance, lexical_rank=0.0, exact_name=False, category="agent"):
    item = {
        "id": doc_id,
        "category": category,
        "document": document,
        "score": score,
        "distance": distance,
        "lexical_rank": lexical_rank,
        "explanation": {
            "matched_via": "hybrid" if lexical_rank > 0 else "vector",
            "vector_score": main.vector_score(distance),
            "text_score": 0.5 if lexical_rank > 0 else 0.0,
            "recency_multiplier": 1.0,
            "hybrid_score": score,
            "cross_encoder_score": None,
            "rerank_score": None,
            "ranked_by": "hybrid",
        },
    }
    if exact_name:
        item["_exact_name"] = True
    return item


class _TrackingPool:
    def __init__(self, rows=None):
        self.rows = list(rows or [])

    def getconn(self):
        return _FakeConn(self.rows)

    def putconn(self, conn):
        pass


class _FakeCursor:
    def __init__(self, rows):
        self.rows = list(rows)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        pass

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _FakeConn:
    def __init__(self, rows):
        self.rows = list(rows)

    def cursor(self, cursor_factory=None):
        return _FakeCursor(self.rows)

    def commit(self):
        pass

    def rollback(self):
        pass


class RerankerConcurrencyTests(unittest.TestCase):
    def test_default_reranker_concurrency_config(self):
        expected = max(1, (os.cpu_count() or 4) // main.RERANKER_NUM_THREADS)
        if not os.getenv("RERANKER_MAX_CONCURRENCY"):
            self.assertEqual(main.RERANKER_MAX_CONCURRENCY, expected)
        self.assertGreaterEqual(main.RERANKER_MAX_CONCURRENCY, 1)
        self.assertGreater(main.RERANKER_WAIT_TIMEOUT_SECONDS, 0.0)
        self.assertIsInstance(main._reranker_slots, threading.BoundedSemaphore)

    def test_rerank_candidates_limits_concurrent_predict_calls(self):
        for max_conc in (1, 2):
            with self.subTest(max_concurrency=max_conc):
                lock = threading.Lock()
                state = {"active": 0, "peak": 0, "calls": 0}
                barrier = threading.Barrier(16)

                class SlowCrossEncoder:
                    __module__ = "sentence_transformers.cross_encoder"

                    def predict(
                        self, pairs, batch_size=None, show_progress_bar=None, convert_to_numpy=None
                    ):
                        with lock:
                            state["active"] += 1
                            state["calls"] += 1
                            if state["active"] > state["peak"]:
                                state["peak"] = state["active"]
                        try:
                            time.sleep(0.015)
                            return [float(idx) for idx in range(len(pairs))]
                        finally:
                            with lock:
                                state["active"] -= 1

                sem = threading.BoundedSemaphore(max_conc)

                def run_one(i):
                    cands = [
                        _candidate(1, "alpha memory document", 0.7, 0.2, lexical_rank=0.4),
                        _candidate(2, "beta memory document", 0.8, 0.1, lexical_rank=0.5),
                    ]
                    diag = {}
                    barrier.wait(timeout=5.0)
                    ranked = main.rerank_candidates(
                        "memory document", cands, 2, explain=True, diagnostics=diag
                    )
                    return ranked, diag

                with (
                    mock.patch.object(main, "reranker_model", SlowCrossEncoder()),
                    mock.patch.object(main, "_reranker_slots", sem),
                    mock.patch.object(main, "RERANKER_WAIT_TIMEOUT_SECONDS", 2.0),
                ):
                    with ThreadPoolExecutor(max_workers=16) as pool:
                        results = list(pool.map(run_one, range(16)))

                self.assertEqual(state["calls"], 16)
                self.assertLessEqual(state["peak"], max_conc)
                self.assertEqual(state["peak"], max_conc)
                self.assertEqual(state["active"], 0)
                for ranked, diag in results:
                    self.assertEqual(len(ranked), 2)
                    self.assertTrue(diag["reranker_applied"])
                    self.assertFalse(diag["reranker_skipped_overloaded"])

    def test_rerank_candidates_timeout_skips_predict_and_reuses_fallback(self):
        class NeverCalledReranker:
            def __init__(self):
                self.calls = 0

            def predict(self, pairs):
                self.calls += 1
                return [1.0 for _ in pairs]

        model = NeverCalledReranker()
        sem = threading.BoundedSemaphore(1)
        self.assertTrue(sem.acquire(blocking=False))
        try:
            # Grounding-coverage fallback + exact-name pinning should remain intact
            candidates = [
                _candidate(
                    1,
                    "Fluffy pancake recipes with blueberries and maple syrup.",
                    score=0.90,
                    distance=0.05,
                ),
                _candidate(
                    2,
                    "Reflection worker notes without the third word.",
                    score=0.60,
                    distance=0.25,
                    lexical_rank=0.6,
                ),
                _candidate(
                    3,
                    "The reflection worker writes durable memory after review.",
                    score=0.50,
                    distance=0.30,
                    lexical_rank=0.8,
                ),
                _candidate(
                    4,
                    "Pinned exact name document about memory only.",
                    score=0.10,
                    distance=0.50,
                    lexical_rank=0.2,
                    exact_name=True,
                    category="code",
                ),
            ]
            diag = {}
            with (
                mock.patch.object(main, "reranker_model", model),
                mock.patch.object(main, "_reranker_slots", sem),
                mock.patch.object(main, "RERANKER_WAIT_TIMEOUT_SECONDS", 0.02),
            ):
                ranked = main.rerank_candidates(
                    "reflection worker memory", candidates, 2, explain=True, diagnostics=diag
                )

            self.assertEqual(model.calls, 0)
            self.assertFalse(diag["reranker_applied"])
            self.assertTrue(diag["reranker_skipped_overloaded"])
            self.assertEqual(diag["grounding_dropped"], 1)
            self.assertTrue(diag["grounding_coverage_ranked"])
            self.assertEqual(len(ranked), 2)
            # Top grounded hit plus pinned exact-name hit
            self.assertEqual({cand["id"] for cand in ranked}, {3, 4})
            for cand in ranked:
                self.assertIsNone(cand["explanation"]["cross_encoder_score"])
                self.assertIsNone(cand["explanation"]["rerank_score"])
                self.assertEqual(cand["explanation"]["ranked_by"], "grounding_coverage")
            pinned = [cand for cand in ranked if cand["id"] == 4][0]
            self.assertTrue(pinned.get("exact_name_pinned"))
        finally:
            sem.release()

    def test_rerank_candidates_exception_releases_semaphore_immediately(self):
        class FailingGenericReranker:
            def predict(self, pairs):
                raise RuntimeError("inference boom")

        class FailingSentenceTransformersReranker:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None, convert_to_numpy=None):
                raise RuntimeError("torch boom")

        class WorkingReranker:
            def predict(self, pairs):
                return [2.0 if "second" in doc else 0.5 for _, doc in pairs]

        for failing_model in (FailingGenericReranker(), FailingSentenceTransformersReranker()):
            with self.subTest(model=type(failing_model).__name__):
                sem = threading.BoundedSemaphore(1)
                cands = [
                    _candidate(1, "first doc", 0.8, 0.1),
                    _candidate(2, "second doc", 0.7, 0.2),
                ]
                diag = {}
                with (
                    mock.patch.object(main, "reranker_model", failing_model),
                    mock.patch.object(main, "_reranker_slots", sem),
                    mock.patch.object(main, "RERANKER_WAIT_TIMEOUT_SECONDS", 0.1),
                ):
                    ranked = main.rerank_candidates(
                        "short query", cands, 2, explain=True, diagnostics=diag
                    )

                self.assertFalse(diag["reranker_applied"])
                self.assertFalse(diag["reranker_skipped_overloaded"])
                self.assertEqual([c["id"] for c in ranked], [1, 2])

                # Permit must be immediately available (no leak)
                self.assertTrue(sem.acquire(blocking=False))
                sem.release()

                # Subsequent rerank succeeds using the released permit
                diag2 = {}
                cands2 = [
                    _candidate(1, "first doc", 0.8, 0.1),
                    _candidate(2, "second doc", 0.7, 0.2),
                ]
                with (
                    mock.patch.object(main, "reranker_model", WorkingReranker()),
                    mock.patch.object(main, "_reranker_slots", sem),
                    mock.patch.object(main, "RERANKER_WAIT_TIMEOUT_SECONDS", 0.1),
                ):
                    ranked2 = main.rerank_candidates(
                        "short query", cands2, 2, explain=True, diagnostics=diag2
                    )
                self.assertTrue(diag2["reranker_applied"])
                self.assertFalse(diag2["reranker_skipped_overloaded"])
                self.assertEqual([c["id"] for c in ranked2], [2, 1])

    def test_search_overloaded_skips_cache_and_exposes_explain_flag(self):
        class DummyReranker:
            def predict(self, pairs):
                return [1.0 for _ in pairs]

        pool = _TrackingPool(
            rows=[{"id": 10, "document": "memory hub doc", "metadata": {"source": "unit"}}]
        )

        def fake_search_category(cur, category, query_text, emb_str, limit, *args, **kwargs):
            return [
                _candidate(10, "memory hub doc", 0.85, 0.15, lexical_rank=0.6),
            ]

        req = main.SearchQuery(query="memory hub", category="code", limit=5, explain=True)

        # 1. Overloaded: semaphore exhausted -> skip predict, skip cache, explain flag True
        sem = threading.BoundedSemaphore(1)
        self.assertTrue(sem.acquire(blocking=False))
        try:
            with (
                mock.patch.object(main, "db_pool", pool),
                mock.patch.object(main, "reranker_model", DummyReranker()),
                mock.patch.object(main, "_reranker_slots", sem),
                mock.patch.object(main, "RERANKER_WAIT_TIMEOUT_SECONDS", 0.01),
                mock.patch.object(main, "get_cached_search", return_value=None),
                mock.patch.object(main, "put_cached_search") as mock_put_cache,
                mock.patch.object(main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2]),
                mock.patch.object(main, "search_category", side_effect=fake_search_category),
                mock.patch.object(
                    main, "table_search_metadata", return_value=({"id", "document", "source"}, False)
                ),
            ):
                resp = main.search(req, token="test")

            self.assertTrue(resp["success"])
            self.assertEqual(len(resp["results"]), 1)
            self.assertFalse(resp["explanation"]["reranker_applied"])
            self.assertTrue(resp["explanation"]["reranker_skipped_overloaded"])
            mock_put_cache.assert_not_called()
        finally:
            sem.release()

        # 2. Normal: semaphore available -> reranker applied, cache written, explain flag False
        with (
            mock.patch.object(main, "db_pool", pool),
            mock.patch.object(main, "reranker_model", DummyReranker()),
            mock.patch.object(main, "_reranker_slots", sem),
            mock.patch.object(main, "RERANKER_WAIT_TIMEOUT_SECONDS", 0.25),
            mock.patch.object(main, "get_cached_search", return_value=None),
            mock.patch.object(main, "put_cached_search") as mock_put_cache_ok,
            mock.patch.object(main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category", side_effect=fake_search_category),
            mock.patch.object(
                main, "table_search_metadata", return_value=({"id", "document", "source"}, False)
            ),
        ):
            resp_ok = main.search(req, token="test")

        self.assertTrue(resp_ok["success"])
        self.assertTrue(resp_ok["explanation"]["reranker_applied"])
        self.assertFalse(resp_ok["explanation"]["reranker_skipped_overloaded"])
        mock_put_cache_ok.assert_called_once()

    def test_search_multi_overloaded_skips_cache_and_exposes_explain_flag(self):
        class DummyReranker:
            def predict(self, pairs):
                return [1.0 for _ in pairs]

        pool = _TrackingPool(
            rows=[{"id": 20, "document": "multi memory doc", "metadata": {"source": "unit"}}]
        )

        def fake_search_category(cur, category, query_text, emb_str, limit, *args, **kwargs):
            return [
                {
                    "id": 20,
                    "category": category,
                    "document": "multi memory doc",
                    "distance": 0.15,
                    "lexical_rank": 0.6,
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ]

        req = main.MultiSearchQuery(
            query="multi memory", categories=["code", "agent"], limit=5, explain=True
        )

        # 1. Overloaded: semaphore exhausted -> skip predict, skip cache, explain flag True
        sem = threading.BoundedSemaphore(1)
        self.assertTrue(sem.acquire(blocking=False))
        try:
            with (
                mock.patch.object(main, "db_pool", pool),
                mock.patch.object(main, "reranker_model", DummyReranker()),
                mock.patch.object(main, "_reranker_slots", sem),
                mock.patch.object(main, "RERANKER_WAIT_TIMEOUT_SECONDS", 0.01),
                mock.patch.object(main, "get_cached_search", return_value=None),
                mock.patch.object(main, "put_cached_search") as mock_put_cache,
                mock.patch.object(main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2]),
                mock.patch.object(main, "search_category", side_effect=fake_search_category),
                mock.patch.object(
                    main, "table_search_metadata", return_value=({"id", "document", "source"}, False)
                ),
            ):
                resp = main.search_multi(req, token="test")

            self.assertTrue(resp["success"])
            self.assertGreaterEqual(len(resp["results"]), 1)
            self.assertFalse(resp["explanation"]["reranker_applied"])
            self.assertTrue(resp["explanation"]["reranker_skipped_overloaded"])
            mock_put_cache.assert_not_called()
        finally:
            sem.release()

        # 2. Normal: semaphore available -> reranker applied, cache written, explain flag False
        with (
            mock.patch.object(main, "db_pool", pool),
            mock.patch.object(main, "reranker_model", DummyReranker()),
            mock.patch.object(main, "_reranker_slots", sem),
            mock.patch.object(main, "RERANKER_WAIT_TIMEOUT_SECONDS", 0.25),
            mock.patch.object(main, "get_cached_search", return_value=None),
            mock.patch.object(main, "put_cached_search") as mock_put_cache_ok,
            mock.patch.object(main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2]),
            mock.patch.object(main, "search_category", side_effect=fake_search_category),
            mock.patch.object(
                main, "table_search_metadata", return_value=({"id", "document", "source"}, False)
            ),
        ):
            resp_ok = main.search_multi(req, token="test")

        self.assertTrue(resp_ok["success"])
        self.assertTrue(resp_ok["explanation"]["reranker_applied"])
        self.assertFalse(resp_ok["explanation"]["reranker_skipped_overloaded"])
        mock_put_cache_ok.assert_called_once()


if __name__ == "__main__":
    unittest.main()

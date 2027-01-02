import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main_grounding", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


QUERY = "reflection worker memory"
RELEVANT_DOC = "The reflection worker writes durable memory after each review cycle."
PARTIAL_DOC = "Memory care tips for a better night of sleep."
UNRELATED_DOC = "Fluffy pancake recipes with blueberries and maple syrup for breakfast."


def _candidate(doc_id, document, score, distance, lexical_rank=0.0):
    return {
        "id": doc_id,
        "category": "agent",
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


class CombineGroundingTests(unittest.TestCase):
    def test_vector_only_hit_cannot_evict_grounded_hit_at_fetch_limit(self):
        rows = [
            # Closest vector neighbour, but no lexical evidence at all.
            {"id": 1, "category": "agent", "distance": 0.05, "lexical_rank": 0.0, "created_at": None},
            # Lexical-only hit: matched a query term in the full document.
            {"id": 2, "category": "agent", "distance": None, "lexical_rank": 0.9, "created_at": None},
            {"id": 3, "category": "agent", "distance": 0.4, "lexical_rank": 0.0, "created_at": None},
        ]
        results = main.combine_candidates("agent", rows, limit=2, explain=True)

        self.assertEqual([row["id"] for row in results], [1, 2])
        # Retain the best semantic result alongside lexical evidence.
        by_id = {row["id"]: row for row in results}
        self.assertAlmostEqual(
            by_id[1]["score"], main.SEARCH_VECTOR_WEIGHT * main.vector_score(0.05), places=6
        )
        self.assertEqual(by_id[2]["explanation"]["matched_via"], "lexical")
        self.assertEqual(by_id[1]["explanation"]["matched_via"], "vector")

    def test_ordering_unchanged_when_no_grounded_rows(self):
        # Lexical unavailable/timed out: the batch carries no lexical
        # evidence, so vector ordering must be preserved as before.
        rows = [
            {"id": 1, "category": "agent", "distance": 0.4, "lexical_rank": 0.0, "created_at": None},
            {"id": 2, "category": "agent", "distance": 0.1, "lexical_rank": 0.0, "created_at": None},
        ]
        results = main.combine_candidates("agent", rows, limit=10)
        self.assertEqual([row["id"] for row in results], [2, 1])


class RerankGroundingFallbackTests(unittest.TestCase):
    def test_abstains_on_unrelated_vector_only_hit_when_grounded_exists(self):
        candidates = [
            _candidate(1, UNRELATED_DOC, score=0.69, distance=0.05),
            _candidate(2, PARTIAL_DOC, score=0.30, distance=None, lexical_rank=0.4),
            _candidate(3, RELEVANT_DOC, score=0.50, distance=0.3, lexical_rank=0.8),
        ]
        diag = {}
        with mock.patch.object(main, "reranker_model", None):
            ranked = main.rerank_candidates(QUERY, candidates, 10, explain=True, diagnostics=diag)

        self.assertFalse(diag["reranker_applied"])
        self.assertEqual(diag["grounding_dropped"], 1)
        self.assertTrue(diag["grounding_coverage_ranked"])
        self.assertFalse(diag["grounding_partitioned"])
        # Unrelated vector-only hit is dropped; grounded hits are ordered
        # by coverage (full match before the one-term partial match),
        # not by their weaker hybrid scores.
        self.assertEqual([cand["id"] for cand in ranked], [3, 2])
        self.assertEqual(ranked[0]["explanation"]["ranked_by"], "grounding_coverage")
        self.assertEqual(ranked[1]["explanation"]["ranked_by"], "grounding_coverage")
        self.assertTrue(ranked[0]["explanation"]["grounded"])
        self.assertEqual(ranked[0]["explanation"]["grounding_coverage"], 1.0)
        self.assertEqual(ranked[1]["explanation"]["grounding_coverage"], 1 / 3)

    def test_keeps_all_hits_when_nothing_is_grounded(self):
        # Semantic-only results are preserved when no grounded
        # alternative exists to compare against.
        candidates = [
            _candidate(1, UNRELATED_DOC, score=0.69, distance=0.05),
            _candidate(2, "Synonym heavy paraphrase about thoughtful agents.", score=0.5, distance=0.2),
        ]
        diag = {}
        with mock.patch.object(main, "reranker_model", None):
            ranked = main.rerank_candidates(QUERY, candidates, 10, explain=True, diagnostics=diag)

        self.assertEqual([cand["id"] for cand in ranked], [1, 2])
        self.assertEqual(diag["grounding_dropped"], 0)
        self.assertFalse(diag["grounding_coverage_ranked"])
        self.assertFalse(diag["grounding_partitioned"])
        for cand in ranked:
            self.assertEqual(cand["explanation"]["ranked_by"], "hybrid")
            self.assertFalse(cand["explanation"]["grounded"])
            self.assertEqual(cand["explanation"]["grounding_coverage"], 0.0)

    def test_short_queries_keep_legacy_behaviour(self):
        candidates = [
            _candidate(1, UNRELATED_DOC, score=0.69, distance=0.05),
            _candidate(2, RELEVANT_DOC, score=0.50, distance=0.3),
        ]
        diag = {}
        with mock.patch.object(main, "reranker_model", None):
            ranked = main.rerank_candidates("worker memory", candidates, 10, explain=True, diagnostics=diag)

        self.assertEqual([cand["id"] for cand in ranked], [1, 2])
        self.assertEqual(diag["grounding_dropped"], 0)
        self.assertFalse(diag["grounding_coverage_ranked"])
        self.assertFalse(diag["grounding_partitioned"])
        self.assertEqual(ranked[0]["explanation"]["ranked_by"], "hybrid")
        self.assertEqual(ranked[1]["explanation"]["ranked_by"], "hybrid")

    def test_lexical_rank_counts_as_grounded_when_text_is_truncated(self):
        # The term matched beyond the hydrated prefix, so visible text has
        # no coverage; lexical_rank still proves grounding.
        candidates = [
            _candidate(1, UNRELATED_DOC, score=0.69, distance=0.05),
            _candidate(2, "A" * 500, score=0.40, distance=None, lexical_rank=0.7),
        ]
        with mock.patch.object(main, "reranker_model", None):
            ranked = main.rerank_candidates(QUERY, candidates, 10, explain=True)

        self.assertEqual([cand["id"] for cand in ranked], [2])
        self.assertTrue(ranked[0]["explanation"]["grounded"])
        self.assertEqual(ranked[0]["explanation"]["grounding_coverage"], 0.0)

    def test_mixed_short_technical_query_ranks_grounded_hit_above_ungrounded_distractor(self):
        query = "deploy go v2 to s3"
        candidates = [
            _candidate(
                1,
                "Google cloud newsletter about weekend recipes and gardening.",
                score=0.72,
                distance=0.05,
            ),
            _candidate(
                2,
                "Runbook to deploy go v2 service artifacts to s3 storage.",
                score=0.45,
                distance=0.35,
            ),
        ]
        with mock.patch.object(main, "reranker_model", None):
            ranked = main.rerank_candidates(query, candidates, 10, explain=True)

        # Distractor containing "google" must not falsely match exact 2-char token "go".
        self.assertEqual([cand["id"] for cand in ranked], [2])
        self.assertTrue(ranked[0]["explanation"]["grounded"])
        self.assertEqual(ranked[0]["explanation"]["grounding_coverage"], 1.0)


class RerankGroundingCrossEncoderTests(unittest.TestCase):
    def test_grounded_hit_outranks_ungrounded_despite_cross_encoder(self):
        class VectorOnlyFanReranker:
            def predict(self, pairs):
                # Cross-encoder (wrongly) prefers the unrelated document.
                return [5.0 if "pancake" in doc else 1.0 for _, doc in pairs]

        candidates = [
            _candidate(1, UNRELATED_DOC, score=0.69, distance=0.05),
            _candidate(2, RELEVANT_DOC, score=0.50, distance=0.3),
        ]
        diag = {}
        with mock.patch.object(main, "reranker_model", VectorOnlyFanReranker()):
            ranked = main.rerank_candidates(QUERY, candidates, 2, explain=True, diagnostics=diag)
            top_only = main.rerank_candidates(
                QUERY,
                [_candidate(1, UNRELATED_DOC, score=0.69, distance=0.05),
                 _candidate(2, RELEVANT_DOC, score=0.50, distance=0.3)],
                1,
                explain=True,
            )

        self.assertEqual([cand["id"] for cand in ranked], [2, 1])
        self.assertEqual([cand["id"] for cand in top_only], [2])
        self.assertTrue(diag["reranker_applied"])
        self.assertTrue(diag["grounding_partitioned"])
        self.assertFalse(diag["grounding_coverage_ranked"])
        self.assertEqual(diag["grounding_dropped"], 0)
        self.assertEqual(ranked[0]["explanation"]["ranked_by"], "cross_encoder")
        self.assertEqual(ranked[1]["explanation"]["ranked_by"], "cross_encoder")

    def test_cross_encoder_order_preserved_when_nothing_grounded(self):
        class RecordingReranker:
            def predict(self, pairs):
                return [1.0 if "pancake" in doc else 5.0 for _, doc in pairs]

        candidates = [
            _candidate(1, UNRELATED_DOC, score=0.69, distance=0.05),
            _candidate(2, "Completely different prose about gardening tools.", score=0.5, distance=0.2),
        ]
        with mock.patch.object(main, "reranker_model", RecordingReranker()):
            ranked = main.rerank_candidates(QUERY, candidates, 10)

        self.assertEqual([cand["id"] for cand in ranked], [2, 1])

    def test_sentence_transformers_pool_prioritizes_tail_grounded_hits_and_ranks_by_cross_encoder(self):
        captured = {}

        class FakeSentenceTransformersCrossEncoder:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None, convert_to_numpy=None):
                captured["pairs"] = list(pairs)
                scores = []
                for _, doc in pairs:
                    if "hit-102" in doc:
                        scores.append(6.0)
                    elif "hit-101" in doc:
                        scores.append(1.0)
                    elif "ungrounded-1" in doc:
                        scores.append(2.0)
                    else:
                        scores.append(-3.0)
                return scores

        candidates = [
            _candidate(
                idx,
                f"ungrounded-{idx} {UNRELATED_DOC}",
                score=0.90 - idx * 0.01,
                distance=0.05 + idx * 0.005,
            )
            for idx in range(1, 21)
        ]
        # Tail grounded hits beyond RERANKER_MAX_CANDIDATES (indices 20 and 21),
        # with lower hybrid scores and inverted relative hybrid order compared to cross-encoder logits.
        candidates.append(
            _candidate(
                101,
                f"hit-101 {RELEVANT_DOC}",
                score=0.45,
                distance=0.35,
                lexical_rank=0.6,
            )
        )
        candidates.append(
            _candidate(
                102,
                f"hit-102 {RELEVANT_DOC}",
                score=0.40,
                distance=0.40,
                lexical_rank=0.5,
            )
        )

        diag = {}
        with (
            mock.patch.object(main, "reranker_model", FakeSentenceTransformersCrossEncoder()),
            mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 20),
        ):
            ranked = main.rerank_candidates(QUERY, candidates, limit=5, explain=True, diagnostics=diag)

        self.assertEqual(len(captured["pairs"]), 20)
        self.assertTrue(diag["reranker_applied"])
        self.assertTrue(diag["grounding_partitioned"])
        self.assertEqual([cand["id"] for cand in ranked[:3]], [102, 101, 1])

        self.assertAlmostEqual(ranked[0]["cross_encoder_score"], 6.0)
        self.assertAlmostEqual(ranked[0]["rerank_score"], main._sigmoid(6.0), places=6)
        self.assertEqual(ranked[0]["explanation"]["ranked_by"], "cross_encoder")
        self.assertTrue(ranked[0]["explanation"]["grounded"])

        self.assertAlmostEqual(ranked[1]["cross_encoder_score"], 1.0)
        self.assertAlmostEqual(ranked[1]["rerank_score"], main._sigmoid(1.0), places=6)
        self.assertEqual(ranked[1]["explanation"]["ranked_by"], "cross_encoder")
        self.assertTrue(ranked[1]["explanation"]["grounded"])

        # Ungrounded hit 1 also scored and placed after grounded hits.
        self.assertAlmostEqual(ranked[2]["cross_encoder_score"], 2.0)
        self.assertAlmostEqual(ranked[2]["rerank_score"], main._sigmoid(2.0), places=6)
        self.assertEqual(ranked[2]["explanation"]["ranked_by"], "cross_encoder")
        self.assertFalse(ranked[2]["explanation"]["grounded"])

    def test_sentence_transformers_pool_preserves_exact_name_tier_one_and_caps_total_pairs(self):
        captured = {}

        class FakeSentenceTransformersCrossEncoder:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None, convert_to_numpy=None):
                captured["pairs"] = list(pairs)
                return [float(idx) for idx, _ in enumerate(pairs)]

        # 8 candidates, pool_size = max(limit=3, RERANKER_MAX_CANDIDATES=4) = 4:
        # - Tier 1 (exact_name): id=7 (idx 6), id=8 (idx 7) -> 2 slots
        # - Tier 2 (grounded): id=5 (idx 4, full coverage), id=6 (idx 5, partial coverage) -> 2 slots
        # - Tier 3 (ungrounded): ids 1..4 (indices 0..3) -> 0 slots remaining
        candidates = [
            _candidate(idx, f"ungrounded-{idx} {UNRELATED_DOC}", score=0.9 - idx * 0.05, distance=0.05 * idx)
            for idx in range(1, 5)
        ]
        candidates.append(_candidate(5, f"grounded-full {RELEVANT_DOC}", score=0.40, distance=0.30, lexical_rank=0.5))
        candidates.append(_candidate(6, f"grounded-partial {PARTIAL_DOC}", score=0.35, distance=0.35, lexical_rank=0.4))
        exact_1 = _candidate(7, "exact-7 start of file", score=0.20, distance=None, lexical_rank=0.1)
        exact_1["_exact_name"] = True
        exact_1["category"] = "code"
        exact_2 = _candidate(8, "exact-8 start of file", score=0.15, distance=None, lexical_rank=0.1)
        exact_2["_exact_name"] = True
        exact_2["category"] = "code"
        candidates.extend([exact_1, exact_2])

        with (
            mock.patch.object(main, "reranker_model", FakeSentenceTransformersCrossEncoder()),
            mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 4),
        ):
            ranked = main.rerank_candidates(QUERY, candidates, limit=3, explain=True)

        self.assertEqual(len(captured["pairs"]), 4)
        scored_docs = {doc for _, doc in captured["pairs"]}
        self.assertTrue(any("exact-7" in doc for doc in scored_docs))
        self.assertTrue(any("exact-8" in doc for doc in scored_docs))
        self.assertTrue(any("grounded-full" in doc for doc in scored_docs))
        self.assertTrue(any("grounded-partial" in doc for doc in scored_docs))
        self.assertFalse(any("ungrounded-" in doc for doc in scored_docs))
        for cand in ranked:
            self.assertIsNotNone(cand.get("cross_encoder_score"))
            self.assertIsNotNone(cand.get("rerank_score"))
            self.assertEqual(cand["explanation"]["ranked_by"], "cross_encoder")

    def test_sentence_transformers_pool_orders_excess_grounded_by_coverage_then_hybrid_order(self):
        captured = {}
        pre_slice = {}

        class FakeSentenceTransformersCrossEncoder:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None, convert_to_numpy=None):
                captured["pairs"] = list(pairs)
                # Score higher for higher numeric doc tag so ordering is deterministic.
                scores = []
                for _, doc in pairs:
                    tag = int(doc.split()[0].split("-")[1])
                    scores.append(float(tag))
                return scores

        original_pin = main._pin_exact_names

        def capture_pin(rows, limit, pinned_ids=None):
            pre_slice["rows"] = list(rows)
            return original_pin(rows, limit, pinned_ids=pinned_ids)

        # pool_size = max(limit=3, RERANKER_MAX_CANDIDATES=4) = 4, with 6 grounded candidates:
        # - id=1: ungrounded (idx 0)
        # - id=2: 1/3 coverage (idx 1)
        # - id=3: 2/3 coverage (idx 2)
        # - id=4: 2/3 coverage (idx 3)
        # - id=5: 2/3 coverage (idx 4)
        # - id=6: 3/3 coverage (idx 5)
        # - id=7: 3/3 coverage (idx 6)
        # Expected Tier 2 selection into pool of 4:
        #   3/3 coverage: id=6 (idx 5), id=7 (idx 6)
        #   2/3 coverage in hybrid order: id=3 (idx 2), id=4 (idx 3)
        # Excluded to overflow: id=5 (2/3, later hybrid), id=2 (1/3), id=1 (ungrounded).
        candidates = [
            _candidate(1, f"doc-1 {UNRELATED_DOC}", score=0.95, distance=0.05),
            _candidate(2, f"doc-2 {PARTIAL_DOC}", score=0.85, distance=0.10, lexical_rank=0.8),
            _candidate(3, "doc-3 reflection worker notes", score=0.80, distance=0.15, lexical_rank=0.7),
            _candidate(4, "doc-4 reflection worker design", score=0.75, distance=0.20, lexical_rank=0.6),
            _candidate(5, "doc-5 reflection worker archive", score=0.70, distance=0.25, lexical_rank=0.5),
            _candidate(6, f"doc-6 {RELEVANT_DOC}", score=0.60, distance=0.30, lexical_rank=0.4),
            _candidate(7, f"doc-7 {RELEVANT_DOC}", score=0.55, distance=0.35, lexical_rank=0.3),
        ]

        with (
            mock.patch.object(main, "reranker_model", FakeSentenceTransformersCrossEncoder()),
            mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 4),
            mock.patch.object(main, "_pin_exact_names", side_effect=capture_pin),
        ):
            ranked = main.rerank_candidates(QUERY, candidates, limit=3, explain=True)

        self.assertEqual(len(captured["pairs"]), 4)
        scored_tags = {int(doc.split()[0].split("-")[1]) for _, doc in captured["pairs"]}
        self.assertEqual(scored_tags, {3, 4, 6, 7})

        # Every returned top-limit hit is cross-encoder scored and sorted by cross-encoder score.
        self.assertEqual([cand["id"] for cand in ranked], [7, 6, 4])
        for cand in ranked:
            self.assertIsNotNone(cand.get("cross_encoder_score"))
            self.assertIsNotNone(cand.get("rerank_score"))
            self.assertEqual(cand["explanation"]["ranked_by"], "cross_encoder")

        # Post-rerank partitioning keeps scored grounded hits ahead of unscored grounded overflow,
        # and ungrounded hits last.
        ordered_ids = [row["id"] for row in pre_slice["rows"]]
        self.assertEqual(ordered_ids, [7, 6, 4, 3, 2, 5, 1])
        self.assertNotIn("cross_encoder_score", pre_slice["rows"][4])
        self.assertNotIn("cross_encoder_score", pre_slice["rows"][5])
        self.assertNotIn("cross_encoder_score", pre_slice["rows"][6])

    def test_sentence_transformers_pool_sets_cross_encoder_recency_on_scored_grounded_hits(self):
        class FakeSentenceTransformersCrossEncoder:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None, convert_to_numpy=None):
                return [3.0 for _ in pairs]

        candidates = [
            _candidate(idx, f"ungrounded-{idx} {UNRELATED_DOC}", score=0.9 - idx * 0.05, distance=0.05 * idx)
            for idx in range(1, 6)
        ]
        grounded = _candidate(99, RELEVANT_DOC, score=0.40, distance=0.30, lexical_rank=0.5)
        grounded["created_at"] = "2020-01-01T00:00:00+00:00"
        candidates.append(grounded)

        with (
            mock.patch.object(main, "reranker_model", FakeSentenceTransformersCrossEncoder()),
            mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 3),
        ):
            ranked = main.rerank_candidates(
                QUERY, candidates, limit=2, explain=True, recency_decay=0.05
            )

        self.assertEqual(ranked[0]["id"], 99)
        self.assertIsNotNone(ranked[0].get("cross_encoder_score"))
        self.assertIsNotNone(ranked[0].get("rerank_score"))
        self.assertEqual(ranked[0]["explanation"]["ranked_by"], "cross_encoder_recency")

    def test_sentence_transformers_pool_preserves_hybrid_order_when_grounding_does_not_apply_or_no_grounded(self):
        captured = {}

        class FakeSentenceTransformersCrossEncoder:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None, convert_to_numpy=None):
                captured["pairs"] = list(pairs)
                return [1.0 for _ in pairs]

        # 1. Single-term query (grounding_applies=False): tail matching doc must NOT jump ahead of hybrid top-3.
        candidates_short = [
            _candidate(1, "doc-1 unrelated", score=0.9, distance=0.1),
            _candidate(2, "doc-2 unrelated", score=0.8, distance=0.2),
            _candidate(3, "doc-3 unrelated", score=0.7, distance=0.3),
            _candidate(4, "doc-4 memory", score=0.6, distance=0.4, lexical_rank=0.9),
        ]
        with (
            mock.patch.object(main, "reranker_model", FakeSentenceTransformersCrossEncoder()),
            mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 3),
        ):
            main.rerank_candidates("memory", candidates_short, limit=2)
        self.assertEqual(
            {doc.split()[0] for _, doc in captured["pairs"]},
            {"doc-1", "doc-2", "doc-3"},
        )

        # 2. Multi-term query with no grounded candidates: preserves raw hybrid top-3.
        candidates_ungrounded = [
            _candidate(idx, f"doc-{idx} {UNRELATED_DOC}", score=0.9 - idx * 0.1, distance=0.1 * idx)
            for idx in range(1, 6)
        ]
        with (
            mock.patch.object(main, "reranker_model", FakeSentenceTransformersCrossEncoder()),
            mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 3),
        ):
            main.rerank_candidates(QUERY, candidates_ungrounded, limit=2)
        self.assertEqual(
            {doc.split()[0] for _, doc in captured["pairs"]},
            {"doc-1", "doc-2", "doc-3"},
        )


class GroundingMatcherTests(unittest.TestCase):
    def test_terms_strip_stop_words_and_short_tokens(self):
        self.assertEqual(
            main._lexical_query_terms("Reflection worker memory"),
            ["reflection", "worker", "memory"],
        )
        self.assertEqual(main._lexical_query_terms("what did our about the"), [])

    def test_coverage_handles_inflection_and_snake_case(self):
        terms = main._lexical_query_terms(QUERY)
        self.assertEqual(
            main._grounding_coverage(terms, "Reflections by workers, storing memories forever."),
            1.0,
        )
        self.assertEqual(
            main._grounding_coverage(terms, "REFLECTION_WORKER_PLAYBOOK"),
            2 / 3,
        )
        self.assertEqual(main._grounding_coverage(terms, UNRELATED_DOC), 0.0)
        self.assertEqual(main._grounding_coverage(terms, ""), 0.0)
        self.assertEqual(main._grounding_coverage(terms, None), 0.0)

    def test_exact_code_names_lead_but_leave_room_for_other_results(self):
        rows = [{"id": n, "distance": 0.1 * n, "lexical_rank": 0.0} for n in range(1, 6)]
        rows += [{"id": n, "distance": None, "lexical_rank": 0.1, "_exact_name": True} for n in range(10, 14)]
        combined = main.combine_candidates("multi", main.combine_candidates("code", rows, 5), 5)
        self.assertEqual([row["id"] for row in combined], [10, 11, 1, 2, 3])

        for row in combined:
            row["document"] = "start of file"
        model = mock.Mock()
        model.predict.return_value = [-9.0, -9.0, 3.0, 2.0, 1.0]
        with mock.patch.object(main, "reranker_model", model):
            ranked = main.rerank_candidates("budget_ms", combined, 4, explain=True)
        self.assertEqual([row["id"] for row in ranked], [10, 11, 1, 2])
        self.assertFalse(any("_exact_name" in row for row in ranked))
        self.assertTrue(ranked[0]["explanation"]["exact_name_pinned"])
        self.assertTrue(ranked[1]["explanation"]["exact_name_pinned"])
        self.assertNotIn("exact_name_pinned", ranked[2]["explanation"])
        self.assertNotIn("exact_name_pinned", ranked[3]["explanation"])

    def test_single_category_code_pinning_scales_with_limit(self):
        def make_code_candidates():
            return [
                {"id": 1, "category": "code", "document": "semantic hit 1", "score": 0.9, "distance": 0.1, "lexical_rank": 0.0},
                {"id": 2, "category": "code", "document": "semantic hit 2", "score": 0.8, "distance": 0.2, "lexical_rank": 0.0},
                {"id": 10, "category": "code", "document": "deep symbol 1", "score": 0.2, "distance": None, "lexical_rank": 0.1, "_exact_name": True},
                {"id": 11, "category": "code", "document": "deep symbol 2", "score": 0.1, "distance": None, "lexical_rank": 0.1, "_exact_name": True},
            ]

        model = mock.Mock()
        model.predict.return_value = [4.0, 3.0, -4.0, -5.0]
        with mock.patch.object(main, "reranker_model", model):
            ranked_1 = main.rerank_candidates("budget_ms", make_code_candidates(), 1, explain=True)
            ranked_2 = main.rerank_candidates("budget_ms", make_code_candidates(), 2, explain=True)
            ranked_3 = main.rerank_candidates("budget_ms", make_code_candidates(), 3, explain=True)
            ranked_4 = main.rerank_candidates("budget_ms", make_code_candidates(), 4, explain=True)

        self.assertEqual([r["id"] for r in ranked_1], [10])
        self.assertEqual([r["id"] for r in ranked_2], [10, 1])
        self.assertEqual([r["id"] for r in ranked_3], [10, 1, 2])
        self.assertEqual([r["id"] for r in ranked_4], [10, 11, 1, 2])
        self.assertTrue(ranked_2[0]["explanation"]["exact_name_pinned"])
        self.assertNotIn("exact_name_pinned", ranked_2[1]["explanation"])

    def test_multi_category_exact_name_pinning_preserves_top_agent_hits_with_reranker(self):
        def make_multi_candidates():
            return [
                {"id": 1, "category": "agent", "document": "top agent decision 1", "score": 0.95, "distance": 0.05, "lexical_rank": 0.8},
                {"id": 2, "category": "agent", "document": "top agent decision 2", "score": 0.90, "distance": 0.10, "lexical_rank": 0.7},
                {"id": 3, "category": "agent", "document": "top agent decision 3", "score": 0.85, "distance": 0.15, "lexical_rank": 0.6},
                {"id": 10, "category": "code", "document": "code file 1", "score": 0.20, "distance": None, "lexical_rank": 0.2, "_exact_name": True},
                {"id": 11, "category": "code", "document": "code file 2", "score": 0.15, "distance": None, "lexical_rank": 0.1, "_exact_name": True},
            ]

        model = mock.Mock()
        model.predict.return_value = [4.0, 3.5, 3.0, -3.0, -3.5]
        with mock.patch.object(main, "reranker_model", model):
            ranked_1 = main.rerank_candidates("budget_ms", make_multi_candidates(), 1, explain=True)
            ranked_2 = main.rerank_candidates("budget_ms", make_multi_candidates(), 2, explain=True)
            ranked_3 = main.rerank_candidates("budget_ms", make_multi_candidates(), 3, explain=True)

        # limit=1: top non-code memory is never evicted.
        self.assertEqual([(r["category"], r["id"]) for r in ranked_1], [("agent", 1)])
        self.assertNotIn("exact_name_pinned", ranked_1[0]["explanation"])

        # limit=2: top non-code memory stays #1; at most one tail slot for exact code hit.
        self.assertEqual([(r["category"], r["id"]) for r in ranked_2], [("agent", 1), ("code", 10)])
        self.assertNotIn("exact_name_pinned", ranked_2[0]["explanation"])
        self.assertTrue(ranked_2[1]["explanation"]["exact_name_pinned"])

        # limit=3 (MCP default): top 2 agent memories stay #1 and #2; 1 tail slot for exact code hit.
        self.assertEqual(
            [(r["category"], r["id"]) for r in ranked_3],
            [("agent", 1), ("agent", 2), ("code", 10)],
        )
        self.assertNotIn("exact_name_pinned", ranked_3[0]["explanation"])
        self.assertNotIn("exact_name_pinned", ranked_3[1]["explanation"])
        self.assertTrue(ranked_3[2]["explanation"]["exact_name_pinned"])
        self.assertFalse(any("_exact_name" in r for r in ranked_3))

    def test_multi_category_exact_name_pinning_reranker_disabled(self):
        rows = [
            {"id": 1, "category": "agent", "distance": 0.05, "lexical_rank": 0.9, "created_at": None},
            {"id": 2, "category": "agent", "distance": 0.10, "lexical_rank": 0.8, "created_at": None},
            {"id": 3, "category": "agent", "distance": 0.15, "lexical_rank": 0.7, "created_at": None},
            {"id": 10, "category": "code", "distance": None, "lexical_rank": 0.2, "created_at": None, "_exact_name": True},
            {"id": 11, "category": "code", "distance": None, "lexical_rank": 0.1, "created_at": None, "_exact_name": True},
        ]
        with mock.patch.object(main, "reranker_model", None):
            for limit, expected in (
                (1, [("agent", 1)]),
                (2, [("agent", 1), ("code", 10)]),
                (3, [("agent", 1), ("agent", 2), ("code", 10)]),
            ):
                with self.subTest(limit=limit):
                    combined = main.combine_candidates("multi", rows, limit=limit, explain=True)
                    for cand in combined:
                        cand["document"] = f"doc {cand['category']} {cand['id']}"
                    ranked = main.rerank_candidates("budget_ms", combined, limit=limit, explain=True)
                    self.assertEqual([(r["category"], r["id"]) for r in ranked], expected)
                    self.assertFalse(any("_exact_name" in r for r in ranked))
                    if limit >= 2:
                        self.assertTrue(ranked[-1]["explanation"]["exact_name_pinned"])
                        self.assertNotIn("exact_name_pinned", ranked[0]["explanation"])
                    else:
                        self.assertNotIn("exact_name_pinned", ranked[0]["explanation"])

    def test_multi_category_pins_within_existing_code_slots_without_moving_non_code(self):
        candidates = [
            {"id": 1, "category": "agent", "document": "agent 1", "score": 0.95, "distance": 0.05, "lexical_rank": 0.8},
            {"id": 20, "category": "code", "document": "semantic code", "score": 0.85, "distance": 0.10, "lexical_rank": 0.0},
            {"id": 2, "category": "agent", "document": "agent 2", "score": 0.80, "distance": 0.15, "lexical_rank": 0.7},
            {"id": 10, "category": "code", "document": "deep exact code", "score": 0.10, "distance": None, "lexical_rank": 0.2, "_exact_name": True},
        ]
        model = mock.Mock()
        model.predict.return_value = [4.0, 3.0, 2.0, -3.0]
        with mock.patch.object(main, "reranker_model", model):
            ranked = main.rerank_candidates("budget_ms", candidates, 3, explain=True)

        self.assertEqual(
            [(r["category"], r["id"]) for r in ranked],
            [("agent", 1), ("code", 10), ("agent", 2)],
        )
        self.assertNotIn("exact_name_pinned", ranked[0]["explanation"])
        self.assertTrue(ranked[1]["explanation"]["exact_name_pinned"])
        self.assertNotIn("exact_name_pinned", ranked[2]["explanation"])

    def test_rerank_candidates_emits_top_level_exact_name_pinned_regardless_of_explain(self):
        def make_multi_candidates():
            return [
                {"id": 1, "category": "agent", "document": "top agent decision 1", "score": 0.95, "distance": 0.05, "lexical_rank": 0.8},
                {"id": 2, "category": "agent", "document": "top agent decision 2", "score": 0.90, "distance": 0.10, "lexical_rank": 0.7},
                {"id": 3, "category": "agent", "document": "top agent decision 3", "score": 0.85, "distance": 0.15, "lexical_rank": 0.6},
                {"id": 10, "category": "code", "document": "exact code file", "score": 0.20, "distance": None, "lexical_rank": 0.2, "_exact_name": True},
            ]

        model = mock.Mock()
        model.predict.return_value = [4.0, 3.5, 3.0, -3.0]
        with mock.patch.object(main, "reranker_model", model):
            ranked_no_explain = main.rerank_candidates("budget_ms", make_multi_candidates(), 3, explain=False)
            ranked_explain = main.rerank_candidates("budget_ms", make_multi_candidates(), 3, explain=True)

        self.assertEqual([(r["category"], r["id"]) for r in ranked_no_explain], [("agent", 1), ("agent", 2), ("code", 10)])
        self.assertNotIn("exact_name_pinned", ranked_no_explain[0])
        self.assertNotIn("exact_name_pinned", ranked_no_explain[1])
        self.assertIs(ranked_no_explain[2].get("exact_name_pinned"), True)
        self.assertNotIn("explanation", ranked_no_explain[2])
        self.assertFalse(any("_exact_name" in r for r in ranked_no_explain))

        self.assertEqual([(r["category"], r["id"]) for r in ranked_explain], [("agent", 1), ("agent", 2), ("code", 10)])
        self.assertNotIn("exact_name_pinned", ranked_explain[0])
        self.assertNotIn("exact_name_pinned", ranked_explain[1])
        self.assertIs(ranked_explain[2].get("exact_name_pinned"), True)
        self.assertIs(ranked_explain[2]["explanation"].get("exact_name_pinned"), True)
        self.assertFalse(any("_exact_name" in r for r in ranked_explain))

    def test_build_lexical_tsquery_unchanged_by_term_refactor(self):
        self.assertEqual(
            main.build_lexical_tsquery("API key rotation and token config"),
            "api:* | key:* | rotation:* | token:* | config:*",
        )

    def test_short_technical_terms_enable_grounding_and_use_exact_matching(self):
        self.assertEqual(
            main._lexical_query_terms("deploy go v2 to s3"),
            ["deploy", "go", "v2", "s3"],
        )
        self.assertTrue(main._grounding_applies_for_query("deploy go v2 to s3"))
        # 1-2 term grounding exemption remains intact for pure short queries.
        self.assertFalse(main._grounding_applies_for_query("go db"))

        # 2-character ASCII terms require exact token matches (no prefix matching).
        self.assertTrue(main._document_token_matches_term("go", "go"))
        self.assertFalse(main._document_token_matches_term("go", "google"))
        self.assertFalse(main._document_token_matches_term("pr", "production"))
        self.assertFalse(main._document_token_matches_term("s3", "s3bucket"))
        # 2-character non-ASCII and 3+ character ASCII terms keep prefix matching.
        self.assertTrue(main._document_token_matches_term("東京", "東京都"))
        self.assertTrue(main._document_token_matches_term("api", "apis"))

    def test_grounding_coverage_for_mixed_short_technical_query(self):
        terms = main._lexical_query_terms("migrate production db to s3 bucket")
        self.assertEqual(terms, ["migrate", "production", "db", "s3", "bucket"])
        self.assertAlmostEqual(
            main._grounding_coverage(terms, "Migrate production bucket to a new region."),
            0.6,
        )
        # Prefix-only lookalikes for 2-char ASCII terms must not count as matches.
        self.assertAlmostEqual(
            main._grounding_coverage(terms, "Migrate production dbname to s3bucket bucket."),
            0.6,
        )
        self.assertAlmostEqual(
            main._grounding_coverage(terms, "Migrate production db to s3 bucket."),
            1.0,
        )


class _NoopCursor:
    def execute(self, sql, params=None):
        pass

    def fetchall(self):
        return []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _NoopConnection:
    def cursor(self):
        return _NoopCursor()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class SearchEndpointGroundingTests(unittest.TestCase):
    def test_search_abstains_on_unrelated_vector_hit_end_to_end(self):
        import contextlib

        headers = {"Authorization": "Bearer test"}

        from fastapi.testclient import TestClient

        documents = {1: UNRELATED_DOC, 2: RELEVANT_DOC}

        def fake_search_category(cur, category, query_text, emb_str, limit, metadata, filters, recency_decay=None, **kwargs):
            rows = [
                {"id": 1, "created_at": None, "distance": 0.05, "lexical_rank": 0.0},
                {"id": 2, "created_at": None, "distance": 0.35, "lexical_rank": 0.8},
            ]
            return main.combine_candidates(category, rows, limit)

        def fake_hydrate(candidates, cur=None, document_max_chars=None):
            for cand in candidates:
                cand.pop("created_at", None)
                cand["document"] = documents[cand["id"]]
                cand["metadata"] = {}
            return candidates

        with (
            mock.patch.object(main, "search_category", side_effect=fake_search_category),
            mock.patch.object(
                main, "get_db_connection", side_effect=lambda: contextlib.nullcontext(_NoopConnection())
            ),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(
                main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2], create=True
            ),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            resp = TestClient(main.app).post(
                "/search",
                headers=headers,
                json={"query": QUERY, "category": "agent", "limit": 5, "explain": True},
            )

        self.assertEqual(resp.status_code, 200)
        results = resp.json()["results"]
        self.assertEqual([row["id"] for row in results], [2])
        self.assertTrue(results[0]["explanation"]["grounded"])
        self.assertFalse(resp.json()["explanation"]["reranker_applied"])

    def test_compact_multiword_long_memory_vector_only_and_hybrid_search_and_search_multi(self):
        import contextlib
        from fastapi.testclient import TestClient

        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)

        # 1307-character document whose matching terms appear past character 1230.
        tail = "The reflection worker writes durable memory after review."
        prefix = ("Background operational notes for archival storage. " * 26)[: 1307 - len(tail)]
        self.assertGreater(len(prefix), 1230)
        long_exact_doc = prefix + tail
        self.assertEqual(len(long_exact_doc), 1307)
        partial_short_doc = "Memory care tips for a better night of sleep and focus."
        documents = {1: long_exact_doc, 2: partial_short_doc}

        for mode, long_lexical_rank in (("vector_only", 0.0), ("hybrid", 0.8)):
            with self.subTest(mode=mode):
                main.search_cache.clear()
                hydrated_limits: list[int | None] = []

                def fake_search_category(
                    cur, category, query_text, emb_str, limit, metadata, filters, recency_decay=None, **kwargs
                ):
                    rows = [
                        {"id": 1, "created_at": None, "distance": 0.15, "lexical_rank": long_lexical_rank},
                        {"id": 2, "created_at": None, "distance": 0.35, "lexical_rank": 0.4},
                    ]
                    return main.combine_candidates(
                        category, rows, limit, explain=kwargs.get("explain", False)
                    )

                def fake_parallel(category, *args, **kwargs):
                    if category == "agent":
                        return main.combine_candidates(
                            "agent",
                            [{"id": 1, "created_at": None, "distance": 0.15, "lexical_rank": long_lexical_rank}],
                            limit=5,
                            explain=False,
                        )
                    return main.combine_candidates(
                        "code",
                        [{"id": 2, "created_at": None, "distance": 0.35, "lexical_rank": 0.4}],
                        limit=5,
                        explain=False,
                    )

                def fake_hydrate(candidates, cur=None, document_max_chars=None):
                    hydrated_limits.append(document_max_chars)
                    effective_limit = (
                        min(main.SEARCH_DOCUMENT_MAX_CHARS, document_max_chars)
                        if document_max_chars is not None
                        else main.SEARCH_DOCUMENT_MAX_CHARS
                    )
                    for cand in candidates:
                        cand.pop("created_at", None)
                        cand["document"] = documents[cand["id"]][:effective_limit]
                        cand["metadata"] = {}
                    return candidates

                with (
                    mock.patch.object(main, "search_category", side_effect=fake_search_category),
                    mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
                    mock.patch.object(
                        main, "get_db_connection", side_effect=lambda: contextlib.nullcontext(_NoopConnection())
                    ),
                    mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
                    mock.patch.object(
                        main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2], create=True
                    ),
                    mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
                    mock.patch.object(main, "reranker_model", None),
                ):
                    r_single = client.post(
                        "/search",
                        headers=headers,
                        json={
                            "query": QUERY,
                            "category": "agent",
                            "limit": 5,
                            "document_max_chars": 1024,
                            "explain": True,
                        },
                    )
                    self.assertEqual(r_single.status_code, 200)
                    single_results = r_single.json()["results"]
                    for row in single_results:
                        self.assertLessEqual(len(row["document"]), 1024)
                    self.assertEqual(hydrated_limits[-1], 1024)
                    if mode == "hybrid":
                        # Both candidates remain grounded (doc 1 via lexical_rank > 0, doc 2 via partial coverage).
                        self.assertEqual(sorted(row["id"] for row in single_results), [1, 2])
                        doc1 = next(row for row in single_results if row["id"] == 1)
                        self.assertTrue(doc1["explanation"]["grounded"])
                        self.assertEqual(doc1["explanation"]["grounding_coverage"], 0.0)
                    else:
                        # Pure vector-only doc 1 past the 1024-char Stage-1 cap is ungrounded and dropped.
                        self.assertEqual([row["id"] for row in single_results], [2])
                        self.assertTrue(single_results[0]["explanation"]["grounded"])

                    r_multi = client.post(
                        "/search-multi",
                        headers=headers,
                        json={
                            "query": QUERY,
                            "categories": ["agent", "code"],
                            "limit": 5,
                            "document_max_chars": 1024,
                            "explain": True,
                        },
                    )
                    self.assertEqual(r_multi.status_code, 200)
                    multi_results = r_multi.json()["results"]
                    for row in multi_results:
                        self.assertLessEqual(len(row["document"]), 1024)
                    self.assertEqual(hydrated_limits[-1], 1024)
                    if mode == "hybrid":
                        self.assertEqual(sorted(row["id"] for row in multi_results), [1, 2])
                        doc1 = next(row for row in multi_results if row["id"] == 1)
                        self.assertTrue(doc1["explanation"]["grounded"])
                        self.assertEqual(doc1["explanation"]["grounding_coverage"], 0.0)
                    else:
                        self.assertEqual([row["id"] for row in multi_results], [2])
                        self.assertTrue(multi_results[0]["explanation"]["grounded"])

    def test_cross_encoder_grounds_past_3000_chars_while_clipping_reranker_input(self):
        import contextlib
        from fastapi.testclient import TestClient

        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)

        long_grounded_doc = ("Z" * 3500) + " The reflection worker writes durable memory."
        ungrounded_doc = UNRELATED_DOC
        documents = {1: ungrounded_doc, 2: long_grounded_doc}

        for mode, doc2_lexical_rank in (("hybrid", 0.8), ("vector_only", 0.0)):
            with self.subTest(mode=mode):
                main.search_cache.clear()
                seen_pairs: list[tuple[str, str]] = []
                hydrate_calls: list[dict] = []

                class ClippingCheckReranker:
                    def predict(self, pairs):
                        seen_pairs.extend(pairs)
                        # Prefer the unrelated doc so only grounding can promote doc 2 above doc 1.
                        return [5.0 if "pancake" in doc else 1.0 for _, doc in pairs]

                def fake_search_category(
                    cur, category, query_text, emb_str, limit, metadata, filters, recency_decay=None, **kwargs
                ):
                    rows = [
                        {"id": 1, "created_at": None, "distance": 0.05, "lexical_rank": 0.0},
                        {"id": 2, "created_at": None, "distance": 0.25, "lexical_rank": doc2_lexical_rank},
                    ]
                    return main.combine_candidates(category, rows, limit, explain=kwargs.get("explain", False))

                def fake_hydrate(
                    candidates,
                    cur=None,
                    document_max_chars=None,
                    *,
                    include_document=True,
                    include_metadata=True,
                ):
                    hydrate_calls.append(
                        {
                            "document_max_chars": document_max_chars,
                            "include_document": include_document,
                            "include_metadata": include_metadata,
                        }
                    )
                    effective_limit = (
                        min(main.SEARCH_DOCUMENT_MAX_CHARS, document_max_chars)
                        if document_max_chars is not None
                        else main.SEARCH_DOCUMENT_MAX_CHARS
                    )
                    for cand in candidates:
                        cand.pop("created_at", None)
                        if include_document:
                            cand["document"] = documents[cand["id"]][:effective_limit]
                        if include_metadata:
                            cand["metadata"] = {"source": f"src-{cand['id']}"}
                    return candidates

                with (
                    mock.patch.object(main, "search_category", side_effect=fake_search_category),
                    mock.patch.object(
                        main, "get_db_connection", side_effect=lambda: contextlib.nullcontext(_NoopConnection())
                    ),
                    mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
                    mock.patch.object(
                        main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2], create=True
                    ),
                    mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
                    mock.patch.object(main, "reranker_model", ClippingCheckReranker()),
                    mock.patch.object(main, "RERANKER_DOCUMENT_MAX_CHARS", 3000),
                    mock.patch.object(main, "SEARCH_DOCUMENT_MAX_CHARS", 12000),
                ):
                    reranker_cap = main._effective_reranker_document_max_chars()
                    resp = client.post(
                        "/search",
                        headers=headers,
                        json={
                            "query": QUERY,
                            "category": "agent",
                            "limit": 2,
                            "document_max_chars": 1024,
                            "explain": True,
                        },
                    )

                self.assertEqual(resp.status_code, 200)
                results = resp.json()["results"]
                self.assertLessEqual(len(results[0]["document"]), 1024)
                self.assertLessEqual(len(results[1]["document"]), 1024)

                if mode == "hybrid":
                    # Hybrid hits past the Stage-1 window stay grounded via lexical_rank > 0.
                    self.assertEqual([row["id"] for row in results], [2, 1])
                    self.assertTrue(results[0]["explanation"]["grounded"])
                    self.assertEqual(results[0]["explanation"]["grounding_coverage"], 0.0)
                    self.assertFalse(results[1]["explanation"]["grounded"])
                else:
                    # Pure vector-only hits strictly past the Stage-1 window do not get Python grounding.
                    self.assertEqual([row["id"] for row in results], [1, 2])
                    self.assertFalse(results[0]["explanation"]["grounded"])
                    self.assertFalse(results[1]["explanation"]["grounded"])
                    self.assertEqual(results[1]["explanation"]["grounding_coverage"], 0.0)

                # Cross-encoder receives inputs clipped to _effective_reranker_document_max_chars().
                self.assertEqual(len(seen_pairs), 2)
                self.assertTrue(all(len(doc) <= reranker_cap for _, doc in seen_pairs))
                self.assertTrue(all("reflection" not in doc for _, doc in seen_pairs))

                # Stage 1 is capped at _effective_reranker_document_max_chars() (3000), never 12000;
                # Stage 2 skips redundant document fetch since requested 1024 <= 3000.
                self.assertEqual(len(hydrate_calls), 2)
                self.assertEqual(hydrate_calls[0]["document_max_chars"], reranker_cap)
                self.assertTrue(hydrate_calls[0]["include_document"])
                self.assertFalse(hydrate_calls[0]["include_metadata"])
                self.assertEqual(hydrate_calls[1]["include_document"], False)
                self.assertTrue(hydrate_calls[1]["include_metadata"])

    def test_stage1_hydration_never_exceeds_reranker_window_for_grounded_queries(self):
        import contextlib
        from fastapi.testclient import TestClient

        reranker_cap = main._effective_reranker_document_max_chars()
        self.assertEqual(main._stage1_reranker_document_max_chars(False), reranker_cap)
        self.assertEqual(main._stage1_reranker_document_max_chars(True), reranker_cap)
        self.assertLess(reranker_cap, main.SEARCH_DOCUMENT_MAX_CHARS)

        recorded_limits: list[int | None] = []

        def recording_hydrate(
            candidates,
            cur=None,
            document_max_chars=None,
            *,
            include_document=True,
            include_metadata=True,
        ):
            recorded_limits.append(document_max_chars)
            return candidates

        class DummyReranker:
            def predict(self, pairs):
                return [float(len(pairs) - idx) for idx in range(len(pairs))]

        with (
            mock.patch.object(main, "reranker_model", DummyReranker()),
            mock.patch.object(main, "hydrate_candidates", side_effect=recording_hydrate),
        ):
            for grounding_applies in (False, True):
                for requested in (None, 300, 1200, 5000, main.SEARCH_DOCUMENT_MAX_CHARS):
                    main._hydrate_search_stage1(
                        [{"id": 1, "category": "agent"}],
                        requested,
                        grounding_applies=grounding_applies,
                    )
                    self.assertEqual(recorded_limits[-1], reranker_cap)
                    self.assertLessEqual(recorded_limits[-1], reranker_cap)
                    self.assertNotEqual(recorded_limits[-1], main.SEARCH_DOCUMENT_MAX_CHARS)

        # End-to-end /search: Stage-1 stays capped at reranker_cap (1200) while Stage-2 hydrates
        # the caller's larger document_max_chars (5000) only for surviving results.
        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        main.search_cache.clear()
        full_docs = {
            1: "The reflection worker writes durable memory. " + ("X" * 6000),
            2: "The reflection worker writes durable memory. " + ("Y" * 6000),
            3: "Unrelated notes. " + ("Z" * 6000),
        }
        stage_calls: list[dict] = []

        def fake_search_category(
            cur, category, query_text, emb_str, limit, metadata, filters, recency_decay=None, **kwargs
        ):
            rows = [
                {"id": 1, "created_at": None, "distance": 0.1, "lexical_rank": 0.8},
                {"id": 2, "created_at": None, "distance": 0.2, "lexical_rank": 0.6},
                {"id": 3, "created_at": None, "distance": 0.3, "lexical_rank": 0.0},
            ]
            return main.combine_candidates(category, rows, limit, explain=kwargs.get("explain", False))

        def fake_hydrate(
            candidates,
            cur=None,
            document_max_chars=None,
            *,
            include_document=True,
            include_metadata=True,
        ):
            stage_calls.append(
                {
                    "ids": [c["id"] for c in candidates],
                    "document_max_chars": document_max_chars,
                    "include_document": include_document,
                    "include_metadata": include_metadata,
                }
            )
            effective_limit = (
                min(main.SEARCH_DOCUMENT_MAX_CHARS, document_max_chars)
                if document_max_chars is not None
                else main.SEARCH_DOCUMENT_MAX_CHARS
            )
            for cand in candidates:
                cand.pop("created_at", None)
                if include_document:
                    cand["document"] = full_docs[cand["id"]][:effective_limit]
                if include_metadata:
                    cand["metadata"] = {"source": f"src-{cand['id']}"}
            return candidates

        with (
            mock.patch.object(main, "search_category", side_effect=fake_search_category),
            mock.patch.object(
                main, "get_db_connection", side_effect=lambda: contextlib.nullcontext(_NoopConnection())
            ),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(
                main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2], create=True
            ),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", DummyReranker()),
        ):
            resp = client.post(
                "/search",
                headers=headers,
                json={
                    "query": QUERY,
                    "category": "agent",
                    "limit": 2,
                    "document_max_chars": 5000,
                },
            )

        self.assertEqual(resp.status_code, 200)
        results = resp.json()["results"]
        self.assertEqual(len(results), 2)
        for row in results:
            self.assertEqual(len(row["document"]), 5000)
        self.assertEqual(len(stage_calls), 2)
        self.assertEqual(stage_calls[0]["ids"], [1, 2, 3])
        self.assertEqual(stage_calls[0]["document_max_chars"], reranker_cap)
        self.assertTrue(stage_calls[0]["include_document"])
        self.assertFalse(stage_calls[0]["include_metadata"])
        self.assertEqual(stage_calls[1]["ids"], [1, 2])
        self.assertEqual(stage_calls[1]["document_max_chars"], 5000)
        self.assertTrue(stage_calls[1]["include_document"])
        self.assertTrue(stage_calls[1]["include_metadata"])

    def test_grounding_coverage_matches_reference_token_matcher(self):
        import unicodedata

        def reference_coverage(terms, document):
            if not terms or not isinstance(document, str) or not document:
                return 0.0
            tokens = set(main._iter_lexical_tokens(unicodedata.normalize("NFC", document).lower()))
            matched = sum(
                1
                for term in terms
                if any(main._document_token_matches_term(term, token) for token in tokens)
            )
            return matched / len(terms)

        cases = [
            (["go", "db", "s3", "bucket", "reflection", "worker"], "Deploy go service to s3bucket with reflective work"),
            (["go", "db", "s3", "bucket", "reflection", "worker"], "golang dbname s3000 buck"),
            (["café", "naïve", "résumé", "東京"], "cafe\u0301 naive re\u0301sume\u0301 東京都"),
            (["api", "key", "token", "rotation"], "APIs keys tokenize rotating"),
            (["memory", "storage", "archival"], "memo stor arch"),
            (["memory", "storage", "archival"], "!!! --- ___"),
            (["memory", "storage", "archival"], ""),
        ]
        for terms, doc in cases:
            with self.subTest(terms=terms, doc=doc):
                self.assertEqual(
                    main._grounding_coverage(terms, doc),
                    reference_coverage(terms, doc),
                )

    def test_search_and_search_multi_expose_grounding_explain_diagnostics(self):
        import contextlib
        from fastapi.testclient import TestClient

        headers = {"Authorization": "Bearer test"}
        client = TestClient(main.app)
        documents = {1: UNRELATED_DOC, 2: PARTIAL_DOC, 3: RELEVANT_DOC}

        def fake_search_category(cur, category, query_text, emb_str, limit, metadata, filters, recency_decay=None, **kwargs):
            rows = [
                {"id": 1, "created_at": None, "distance": 0.05, "lexical_rank": 0.0},
                {"id": 2, "created_at": None, "distance": None, "lexical_rank": 0.4},
                {"id": 3, "created_at": None, "distance": 0.30, "lexical_rank": 0.8},
            ]
            return main.combine_candidates(category, rows, limit, explain=kwargs.get("explain", False))

        def fake_parallel(category, *args, **kwargs):
            if category == "agent":
                rows = [
                    {"id": 1, "created_at": None, "distance": 0.05, "lexical_rank": 0.0},
                    {"id": 3, "created_at": None, "distance": 0.30, "lexical_rank": 0.8},
                ]
            else:
                rows = [{"id": 2, "created_at": None, "distance": None, "lexical_rank": 0.4}]
            return main.combine_candidates(category, rows, limit=5, explain=False)

        def fake_hydrate(candidates, cur=None, document_max_chars=None, *, include_document=True, include_metadata=True):
            for cand in candidates:
                cand.pop("created_at", None)
                if include_document:
                    cand["document"] = documents[cand["id"]]
                if include_metadata:
                    cand["metadata"] = {}
            return candidates

        # 1. Unreranked multi-term query on /search and /search-multi
        main.search_cache.clear()
        with (
            mock.patch.object(main, "search_category", side_effect=fake_search_category),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
            mock.patch.object(
                main, "get_db_connection", side_effect=lambda: contextlib.nullcontext(_NoopConnection())
            ),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(
                main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2], create=True
            ),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", None),
        ):
            r_plain = client.post(
                "/search",
                headers=headers,
                json={"query": QUERY, "category": "agent", "limit": 5, "explain": False},
            )
            self.assertEqual(r_plain.status_code, 200)
            self.assertNotIn("explanation", r_plain.json())

            r_single = client.post(
                "/search",
                headers=headers,
                json={"query": QUERY, "category": "agent", "limit": 5, "explain": True},
            )
            self.assertEqual(r_single.status_code, 200)
            single_body = r_single.json()
            self.assertEqual([row["id"] for row in single_body["results"]], [3, 2])
            self.assertEqual(single_body["results"][0]["explanation"]["ranked_by"], "grounding_coverage")
            self.assertEqual(single_body["results"][1]["explanation"]["ranked_by"], "grounding_coverage")
            self.assertEqual(single_body["explanation"]["grounding_dropped"], 1)
            self.assertTrue(single_body["explanation"]["grounding_coverage_ranked"])
            self.assertFalse(single_body["explanation"]["grounding_partitioned"])

            r_multi = client.post(
                "/search-multi",
                headers=headers,
                json={"query": QUERY, "categories": ["agent", "code"], "limit": 5, "explain": True},
            )
            self.assertEqual(r_multi.status_code, 200)
            multi_body = r_multi.json()
            self.assertEqual([row["id"] for row in multi_body["results"]], [3, 2])
            self.assertEqual(multi_body["results"][0]["explanation"]["ranked_by"], "grounding_coverage")
            self.assertEqual(multi_body["explanation"]["grounding_dropped"], 1)
            self.assertTrue(multi_body["explanation"]["grounding_coverage_ranked"])
            self.assertFalse(multi_body["explanation"]["grounding_partitioned"])

        # 2. Reranked multi-term query on /search and /search-multi
        class DummyReranker:
            def predict(self, pairs):
                return [5.0 if "pancake" in doc else 1.0 for _, doc in pairs]

        main.search_cache.clear()
        with (
            mock.patch.object(main, "search_category", side_effect=fake_search_category),
            mock.patch.object(main, "search_category_parallel", side_effect=fake_parallel),
            mock.patch.object(
                main, "get_db_connection", side_effect=lambda: contextlib.nullcontext(_NoopConnection())
            ),
            mock.patch.object(main, "get_cached_embedding", return_value=[0.1, 0.2]),
            mock.patch.object(
                main, "get_cached_embedding_with_timeout", return_value=[0.1, 0.2], create=True
            ),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
            mock.patch.object(main, "reranker_model", DummyReranker()),
        ):
            r_reranked = client.post(
                "/search-multi",
                headers=headers,
                json={"query": QUERY, "categories": ["agent", "code"], "limit": 5, "explain": True},
            )
            self.assertEqual(r_reranked.status_code, 200)
            reranked_body = r_reranked.json()
            self.assertEqual(reranked_body["results"][-1]["id"], 1)
            self.assertEqual(reranked_body["results"][0]["explanation"]["ranked_by"], "cross_encoder")
            self.assertTrue(reranked_body["explanation"]["reranker_applied"])
            self.assertTrue(reranked_body["explanation"]["grounding_partitioned"])
            self.assertFalse(reranked_body["explanation"]["grounding_coverage_ranked"])
            self.assertEqual(reranked_body["explanation"]["grounding_dropped"], 0)


if __name__ == "__main__":
    unittest.main()


def test_reranker_sees_code_even_when_agent_keyword_hits_dominate():
    rows = [{"category": "agent", "id": i, "distance": .3, "lexical_rank": .5} for i in range(20)]
    rows.extend({"category": "code", "id": i, "distance": .25, "lexical_rank": 0} for i in range(12))
    with mock.patch.object(main, "reranker_model", object()):
        candidates = main.combine_candidates("multi", rows, limit=12)
        assert len(candidates) == 24
        assert sum(row["category"] == "code" for row in candidates) == 12
        assert len(main.combine_candidates("agent", rows[:20], limit=12)) == 12


def test_round_robin_backfill_five_categories_limit_10():
    # agent dominates the top 10 via lexical_rank; four underrepresented sources
    # have descending vector scores so linear backfill would starve later sources.
    rows = [{"category": "agent", "id": i, "distance": 0.2, "lexical_rank": 0.9} for i in range(15)]
    source_distances = [
        ("emails", 0.21),
        ("obsidian", 0.22),
        ("documents", 0.23),
        ("code", 0.24),
    ]
    for source, base_dist in source_distances:
        for i in range(10):
            rows.append({"category": source, "id": i, "distance": base_dist + i * 0.0001, "lexical_rank": 0.0})

    with mock.patch.object(main, "reranker_model", object()):
        candidates = main.combine_candidates("multi", rows, limit=10)

    # limit=10 -> extra=10, max_selected=20, quota=4
    assert len(candidates) == 20
    keys = [(row["category"], row["id"]) for row in candidates]
    assert len(keys) == len(set(keys))

    counts = {cat: sum(row["category"] == cat for row in candidates) for cat in ("agent", "emails", "obsidian", "documents", "code")}
    assert counts == {
        "agent": 10,
        "emails": 3,
        "obsidian": 3,
        "documents": 2,
        "code": 2,
    }


def test_round_robin_backfill_default_allowed_categories_limit_20():
    categories = sorted(main.ALLOWED_CATEGORIES)
    assert len(categories) == 5
    dominant = categories[0]
    underrepresented = categories[1:]

    rows = [{"category": dominant, "id": i, "distance": 0.2, "lexical_rank": 0.9} for i in range(25)]
    for idx, source in enumerate(underrepresented):
        base_dist = 0.25 + idx * 0.01
        for i in range(10):
            rows.append({"category": source, "id": i, "distance": base_dist + i * 0.0001, "lexical_rank": 0.0})

    with mock.patch.object(main, "reranker_model", object()):
        candidates = main.combine_candidates("multi", rows, limit=20)

    # limit=20 -> extra=16, max_selected=36, quota=7 -> 16 backfill slots split 4 each across 4 underrepresented categories
    assert len(candidates) == 36
    keys = [(row["category"], row["id"]) for row in candidates]
    assert len(keys) == len(set(keys))

    counts = {cat: sum(row["category"] == cat for row in candidates) for cat in categories}
    assert counts[dominant] == 20
    for source in underrepresented:
        assert counts[source] == 4


def test_round_robin_backfill_drains_short_source_and_caps_when_extra_smaller_than_sources():
    # Case 1: One underrepresented source has fewer unseen rows than quota; remaining slots flow to others.
    rows = [{"category": "agent", "id": i, "distance": 0.2, "lexical_rank": 0.9} for i in range(12)]
    rows.append({"category": "emails", "id": 0, "distance": 0.21, "lexical_rank": 0.0})
    for source, base_dist in [("obsidian", 0.22), ("documents", 0.23), ("code", 0.24)]:
        for i in range(6):
            rows.append({"category": source, "id": i, "distance": base_dist + i * 0.0001, "lexical_rank": 0.0})

    with mock.patch.object(main, "reranker_model", object()):
        candidates = main.combine_candidates("multi", rows, limit=10)

    assert len(candidates) == 20
    keys = [(row["category"], row["id"]) for row in candidates]
    assert len(keys) == len(set(keys))
    counts = {cat: sum(row["category"] == cat for row in candidates) for cat in ("agent", "emails", "obsidian", "documents", "code")}
    assert counts == {
        "agent": 10,
        "emails": 1,
        "obsidian": 3,
        "documents": 3,
        "code": 3,
    }

    # Case 2: extra < number of zero-representation categories -> top-scoring underrepresented sources get 1 each.
    small_rows = [{"category": "agent", "id": i, "distance": 0.1, "lexical_rank": 0.9} for i in range(4)]
    for source, dist in [("emails", 0.21), ("obsidian", 0.22), ("documents", 0.23), ("code", 0.24)]:
        small_rows.append({"category": source, "id": 0, "distance": dist, "lexical_rank": 0.0})

    with mock.patch.object(main, "reranker_model", object()):
        small_candidates = main.combine_candidates("multi", small_rows, limit=2)

    # limit=2 -> extra=2, max_selected=4
    assert len(small_candidates) == 4
    small_keys = [(row["category"], row["id"]) for row in small_candidates]
    assert len(small_keys) == len(set(small_keys))
    assert [row["category"] for row in small_candidates] == ["agent", "agent", "emails", "obsidian"]


def _make_fake_st_cross_encoder(captured: dict, high_tag: str = "agent:999"):
    class FakeCrossEncoder:
        __module__ = "sentence_transformers.cross_encoder"

        def predict(self, pairs, batch_size=None, show_progress_bar=None, convert_to_numpy=None):
            captured["pairs"] = list(pairs)
            scores = []
            for _, doc in pairs:
                if high_tag in doc:
                    scores.append(10.0)
                else:
                    scores.append(-5.0)
            return scores

    return FakeCrossEncoder()


def _hydrate_multi_rows(candidates: list[dict], doc_template: str) -> list[dict]:
    for cand in candidates:
        cand["document"] = f"{cand['category']}:{cand['id']} {doc_template}"
    return candidates


def test_combine_and_rerank_multi_backfill_promotes_high_logit_hit_for_two_term_query():
    # 2-term query: grounding_applies is False (_GROUNDING_MIN_QUERY_TERMS == 3).
    query = "reflection memory"
    rows = [
        {"category": "emails", "id": i, "distance": 0.10 + i * 0.001, "lexical_rank": 0.9}
        for i in range(25)
    ]
    rows.append({"category": "agent", "id": 999, "distance": 0.25, "lexical_rank": 0.0})
    for source, base_dist in [("agent", 0.26), ("obsidian", 0.27), ("documents", 0.28), ("code", 0.29)]:
        for i in range(6):
            rows.append({"category": source, "id": i, "distance": base_dist + i * 0.001, "lexical_rank": 0.0})

    captured: dict = {}
    fake_ce = _make_fake_st_cross_encoder(captured, high_tag="agent:999")
    with (
        mock.patch.object(main, "reranker_model", fake_ce),
        mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 20),
    ):
        combined = main.combine_candidates("multi", rows, limit=20)
        assert len(combined) == 36
        assert all(not row.get("_category_backfill") for row in combined[:20])
        assert all(row.get("_category_backfill") is True for row in combined[20:])

        _hydrate_multi_rows(combined, UNRELATED_DOC)
        ranked = main.rerank_candidates(query, combined, limit=10, explain=True)

    assert len(captured["pairs"]) <= 20
    assert len(captured["pairs"]) == 20
    assert len(ranked) == 10
    assert (ranked[0]["category"], ranked[0]["id"]) == ("agent", 999)
    assert ranked[0]["cross_encoder_score"] == 10.0
    for cand in ranked:
        assert "_category_backfill" not in cand
        assert "_exact_name" not in cand
    for cand in combined:
        assert "_category_backfill" not in cand


def test_combine_and_rerank_multi_backfill_promotes_high_logit_hit_for_three_term_query():
    # 3-term query: grounding_applies is True; both dominant emails and backfill rows are grounded.
    query = QUERY
    rows = [
        {"category": "emails", "id": i, "distance": 0.10 + i * 0.001, "lexical_rank": 0.9}
        for i in range(25)
    ]
    rows.append({"category": "agent", "id": 999, "distance": 0.25, "lexical_rank": 0.0})
    for source, base_dist in [("agent", 0.26), ("obsidian", 0.27), ("documents", 0.28), ("code", 0.29)]:
        for i in range(6):
            rows.append({"category": source, "id": i, "distance": base_dist + i * 0.001, "lexical_rank": 0.0})

    captured: dict = {}
    fake_ce = _make_fake_st_cross_encoder(captured, high_tag="agent:999")
    with (
        mock.patch.object(main, "reranker_model", fake_ce),
        mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 20),
    ):
        combined = main.combine_candidates("multi", rows, limit=20)
        assert len(combined) == 36
        _hydrate_multi_rows(combined, RELEVANT_DOC)
        diag: dict = {}
        ranked = main.rerank_candidates(query, combined, limit=10, explain=True, diagnostics=diag)

    assert diag["reranker_applied"] is True
    assert len(captured["pairs"]) == 20
    assert len(ranked) == 10
    assert (ranked[0]["category"], ranked[0]["id"]) == ("agent", 999)
    assert ranked[0]["cross_encoder_score"] == 10.0
    scored_docs = [doc for _, doc in captured["pairs"]]
    assert sum(doc.startswith("emails:") for doc in scored_docs) == 10
    assert sum(not doc.startswith("emails:") for doc in scored_docs) == 10
    for cand in ranked:
        assert "_category_backfill" not in cand
        assert "_exact_name" not in cand


def test_combine_and_rerank_multi_backfill_preserves_exact_name_priority_and_strips_flags():
    query = QUERY
    rows = [
        {
            "category": "code",
            "id": i,
            "distance": 0.10 + i * 0.001,
            "lexical_rank": 0.9,
            "_exact_name": True,
        }
        for i in range(20)
    ]
    rows.append({"category": "agent", "id": 999, "distance": 0.25, "lexical_rank": 0.0})
    for source, base_dist in [("emails", 0.26), ("obsidian", 0.27), ("documents", 0.28)]:
        for i in range(6):
            rows.append({"category": source, "id": i, "distance": base_dist + i * 0.001, "lexical_rank": 0.0})

    captured: dict = {}
    fake_ce = _make_fake_st_cross_encoder(captured, high_tag="agent:999")
    with (
        mock.patch.object(main, "reranker_model", fake_ce),
        mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 20),
    ):
        combined = main.combine_candidates("multi", rows, limit=20)
        assert len(combined) == 36
        _hydrate_multi_rows(combined, RELEVANT_DOC)
        ranked = main.rerank_candidates(query, combined, limit=10, explain=True)

    # All 20 slots are occupied by Tier 1 _exact_name hits; backfill takes 0 slots.
    assert len(captured["pairs"]) == 20
    scored_docs = [doc for _, doc in captured["pairs"]]
    assert all(doc.startswith("code:") for doc in scored_docs)
    assert not any("agent:999" in doc for doc in scored_docs)
    for cand in ranked:
        assert "_category_backfill" not in cand
        assert "_exact_name" not in cand
    for cand in combined:
        assert "_category_backfill" not in cand


def test_combine_and_rerank_multi_backfill_unused_slots_flow_to_top_hybrid_hits():
    query = "reflection memory"
    rows = [
        {"category": "emails", "id": i, "distance": 0.10 + i * 0.001, "lexical_rank": 0.9}
        for i in range(20)
    ]
    # Only 3 backfill rows total (< reserved share of 10).
    rows.append({"category": "agent", "id": 999, "distance": 0.25, "lexical_rank": 0.0})
    rows.append({"category": "obsidian", "id": 1, "distance": 0.26, "lexical_rank": 0.0})
    rows.append({"category": "code", "id": 2, "distance": 0.27, "lexical_rank": 0.0})

    captured: dict = {}
    fake_ce = _make_fake_st_cross_encoder(captured, high_tag="agent:999")
    with (
        mock.patch.object(main, "reranker_model", fake_ce),
        mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 20),
    ):
        combined = main.combine_candidates("multi", rows, limit=20)
        assert len(combined) == 23
        _hydrate_multi_rows(combined, UNRELATED_DOC)
        ranked = main.rerank_candidates(query, combined, limit=10, explain=True)

    assert len(captured["pairs"]) == 20
    scored_docs = [doc for _, doc in captured["pairs"]]
    assert sum(doc.startswith("emails:") for doc in scored_docs) == 17
    assert any("agent:999" in doc for doc in scored_docs)
    assert any("obsidian:1" in doc for doc in scored_docs)
    assert any("code:2" in doc for doc in scored_docs)
    assert (ranked[0]["category"], ranked[0]["id"]) == ("agent", 999)
    for cand in ranked:
        assert "_category_backfill" not in cand


def test_rerank_backfill_reservation_is_capped_at_half_across_grounding_tiers():
    # Grounded backfill uses the whole reservation; the ungrounded tier must not
    # reserve a second share on top of it.
    def rows(prefix, count, document, backfill):
        return [
            {"category": "agent", "id": f"{prefix}{i}", "document": f"{prefix} {document}",
             "_category_backfill": backfill}
            for i in range(count)
        ]

    candidates = (
        rows("primary-grounded", 2, RELEVANT_DOC, False)
        + rows("primary-other", 30, UNRELATED_DOC, False)
        + rows("backfill-grounded", 10, RELEVANT_DOC, True)
        + rows("backfill-other", 10, UNRELATED_DOC, True)
    )
    captured: dict = {}
    with (
        mock.patch.object(main, "reranker_model", _make_fake_st_cross_encoder(captured)),
        mock.patch.object(main, "RERANKER_MAX_CANDIDATES", 20),
    ):
        main.rerank_candidates(QUERY, candidates, limit=10)

    scored = [doc.split()[0] for _, doc in captured["pairs"]]
    assert len(scored) == 20
    assert scored.count("backfill-grounded") == 10
    assert scored.count("backfill-other") == 0
    assert scored.count("primary-grounded") == 2
    assert scored.count("primary-other") == 8

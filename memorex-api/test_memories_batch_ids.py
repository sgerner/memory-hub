import contextlib
import importlib.util
import os
import sys
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main_batch_ids", Path(__file__).with_name("main.py"))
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
            self._last_result = [{"column_name": col} for col in sorted(self.columns)]
        else:
            self._last_result = list(self.rows)

    def fetchone(self):
        return self._last_result[0] if self._last_result else None

    def fetchall(self):
        return list(self._last_result)


class _FakeConn:
    def __init__(self, cursor: _FakeCursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


class MemoriesBatchIdsAndRerankerTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.headers = {"Authorization": f"Bearer {main.AUTH_TOKEN}"}

    def _run_get(self, path: str, rows: list[dict]):
        cols = {"id", "document", "lifecycle_status", "account", "folder", "uid"}
        cur = _FakeCursor(cols, rows)

        @contextmanager
        def fake_db():
            yield _FakeConn(cur)

        with (
            mock.patch.object(main, "get_db_connection", fake_db),
            mock.patch.object(main, "existing_columns", return_value=cols),
        ):
            resp = self.client.get(path, headers=self.headers)
        return resp, cur

    def test_build_queue_status_query_uses_coalesce_matching_partial_index(self):
        sql, params = main.build_queue_status_query(
            [("emails", "memory_emails")],
            {"memory_emails": {"embedding", "embedding_status", "needs_enrichment"}},
        )
        self.assertIsNotNone(sql)
        self.assertIn(
            "WHERE LOWER(COALESCE(needs_enrichment, 'false')) IN ('true', '1', 'yes')",
            sql,
        )
        self.assertNotIn("WHERE LOWER(needs_enrichment) IN ('true', '1', 'yes')", sql)
        self.assertEqual(params, ["emails"])

    def test_build_queue_status_query_matches_embedding_queue_partial_index(self):
        sql, params = main.build_queue_status_query(
            [("emails", "memory_emails"), ("code", "memory_code")],
            {
                "memory_emails": {"embedding", "embedding_status", "needs_enrichment"},
                "memory_code": {"embedding"},
            },
        )
        self.assertIsNotNone(sql)
        self.assertEqual(params, ["emails", "code"])
        self.assertIn(
            f"FROM memory_emails WHERE {main.EMBEDDING_QUEUE_INDEX_PREDICATE_SQL} AND "
            "((embedding IS NULL AND COALESCE(LOWER(embedding_status), 'pending') != 'failed') OR "
            "(LOWER(embedding_status) IN ('pending', 'retry', 'processing') OR embedding_status IS NULL))",
            sql,
        )
        self.assertNotIn("LOWER(embedding_status) IS NULL", sql)
        self.assertIn("FROM memory_code WHERE embedding IS NULL)", sql)

    def test_get_memories_ids_uses_any_deduplicates_and_expands_default_limit(self):
        ids = ",".join(str(i) for i in range(1, 76)) + ",5,10"
        rows = [
            {"id": 75, "document": "doc 75", "metadata": {"account": "acct"}},
            {"id": 1, "document": "doc 1", "metadata": {"account": "acct"}},
        ]
        resp, cur = self._run_get(f"/memories/emails?ids={ids}", rows)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["success"], True)
        self.assertEqual([m["id"] for m in body["memories"]], [75, 1])

        select_sql, select_params = cur.executed[-1]
        self.assertIn("t.id = ANY(%s)", select_sql)
        self.assertIn("t.document", select_sql)
        self.assertEqual(select_params[0], list(range(1, 76)))
        # Default limit expands to len(deduplicated parsed_ids) = 75, not 50.
        self.assertEqual(select_params[-2], 75)
        self.assertEqual(select_params[-1], 0)

    def test_get_memories_include_document_false_omits_document_from_sql_and_response(self):
        rows = [{"id": 42, "metadata": {"account": "acct"}}]
        resp, cur = self._run_get(
            "/memories/emails?ids=42&include_document=false",
            rows,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {"success": True, "memories": [{"id": 42, "metadata": {"account": "acct"}}]},
        )
        select_sql, _ = cur.executed[-1]
        self.assertNotIn("t.document", select_sql)
        self.assertNotIn("AS document", select_sql)

    def test_get_memories_ids_validation_errors(self):
        too_many = ",".join(str(i) for i in range(1, 252))
        cases = [
            f"/memories/emails?ids={too_many}",
            "/memories/emails?ids=1,0,3",
            "/memories/emails?ids=1,-2",
            "/memories/emails?ids=1,abc",
            "/memories/emails?ids=1,2&before_id=10",
            "/memories/emails?ids=1,2&offset=5",
            "/memories/emails?include_document=false&document_max_chars=100",
        ]
        for path in cases:
            with self.subTest(path=path):
                resp, _ = self._run_get(path, [])
                self.assertEqual(resp.status_code, 422)

    def test_get_memories_empty_ids_validates_category_and_returns_empty_list(self):
        for raw_ids in ("", " , "):
            with self.subTest(ids=raw_ids):
                resp, cur = self._run_get(f"/memories/emails?ids={raw_ids}", [])
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), {"success": True, "memories": []})
                self.assertEqual(cur.executed, [])

        bad_resp, _ = self._run_get("/memories/not_a_category?ids=", [])
        self.assertEqual(bad_resp.status_code, 422)

    def test_get_memories_without_ids_defaults_limit_to_50(self):
        resp, cur = self._run_get("/memories/emails", [])
        self.assertEqual(resp.status_code, 200)
        _, select_params = cur.executed[-1]
        self.assertEqual(select_params[-2], 50)
        self.assertEqual(select_params[-1], 0)

    def test_rerank_candidates_sentence_transformers_inference_mode_and_numpy(self):
        events: list[str] = []
        captured: dict[str, object] = {}

        class FakeCrossEncoder:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None, convert_to_numpy=None):
                events.append("predict")
                captured["batch_size"] = batch_size
                captured["show_progress_bar"] = show_progress_bar
                captured["convert_to_numpy"] = convert_to_numpy
                return [float(len(doc)) for _, doc in pairs]

        class LegacyCrossEncoderStub:
            __module__ = "sentence_transformers.cross_encoder"

            def predict(self, pairs, batch_size=None, show_progress_bar=None):
                events.append("legacy_predict")
                return [float(len(doc)) for _, doc in pairs]

        @contextlib.contextmanager
        def fake_inference_mode():
            events.append("enter_inference_mode")
            try:
                yield
            finally:
                events.append("exit_inference_mode")

        fake_torch = types.SimpleNamespace(inference_mode=fake_inference_mode)
        candidates = [
            {"id": 1, "document": "short"},
            {"id": 2, "document": "much longer doc"},
        ]
        with (
            mock.patch.dict(sys.modules, {"torch": fake_torch}),
            mock.patch.object(main, "reranker_model", FakeCrossEncoder()),
            mock.patch.object(main, "RERANKER_BATCH_SIZE", 4),
        ):
            ranked = main.rerank_candidates("q", list(candidates), limit=2)

        self.assertEqual(events, ["enter_inference_mode", "predict", "exit_inference_mode"])
        self.assertIs(captured["convert_to_numpy"], True)
        self.assertEqual(captured["batch_size"], 4)
        self.assertIs(captured["show_progress_bar"], False)
        self.assertEqual([r["id"] for r in ranked], [2, 1])

        events.clear()
        with (
            mock.patch.dict(sys.modules, {"torch": fake_torch}),
            mock.patch.object(main, "reranker_model", LegacyCrossEncoderStub()),
        ):
            ranked_legacy = main.rerank_candidates("q", list(candidates), limit=2)

        self.assertEqual(events, ["enter_inference_mode", "legacy_predict", "exit_inference_mode"])
        self.assertEqual([r["id"] for r in ranked_legacy], [2, 1])


if __name__ == "__main__":
    unittest.main()

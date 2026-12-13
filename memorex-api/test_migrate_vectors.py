import asyncio
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch


def _ensure_stub_modules():
    if "aiohttp" not in sys.modules:
        try:
            import aiohttp  # noqa: F401
        except ModuleNotFoundError:
            aiohttp_stub = types.ModuleType("aiohttp")

            class _DummyClientSession:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return False

            aiohttp_stub.ClientSession = _DummyClientSession
            sys.modules["aiohttp"] = aiohttp_stub

    if "psycopg2" not in sys.modules:
        try:
            import psycopg2  # noqa: F401
        except ModuleNotFoundError:
            psycopg2_stub = types.ModuleType("psycopg2")
            psycopg2_stub.__path__ = []
            extras_stub = types.ModuleType("psycopg2.extras")
            extras_stub.RealDictCursor = object
            pool_stub = types.ModuleType("psycopg2.pool")
            pool_stub.ThreadedConnectionPool = MagicMock()
            psycopg2_stub.extras = extras_stub
            psycopg2_stub.pool = pool_stub
            psycopg2_stub.connect = MagicMock()
            sys.modules["psycopg2"] = psycopg2_stub
            sys.modules["psycopg2.extras"] = extras_stub
            sys.modules["psycopg2.pool"] = pool_stub


_ensure_stub_modules()
os.environ.setdefault("POSTGRES_PASSWORD", "test")

_SPEC = importlib.util.spec_from_file_location(
    "migrate_vectors_under_test", Path(__file__).with_name("migrate_vectors.py")
)
mv = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = mv
_SPEC.loader.exec_module(mv)


class FakeCursor:
    rowcount = 1
    def __init__(self, handler):
        self.handler = handler
        self.executed = []
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        self.executed.append((query, params))
        self._result = self.handler(query, params)

    def fetchone(self):
        if isinstance(self._result, list):
            return self._result[0] if self._result else None
        return self._result

    def fetchall(self):
        if self._result is None:
            return []
        if isinstance(self._result, list):
            return self._result
        return [self._result]


class FakeConnection:
    def __init__(self, handler):
        self.handler = handler
        self.closed = 0
        self.commit_count = 0
        self.rollback_count = 0
        self.close_count = 0
        self.events = []
        self.executed = []

    def cursor(self):
        def _wrapped(query, params):
            self.executed.append((query, params))
            return self.handler(query, params)

        return FakeCursor(_wrapped)

    def commit(self):
        self.commit_count += 1
        self.events.append("commit")

    def rollback(self):
        self.rollback_count += 1
        self.events.append("rollback")

    def close(self):
        self.close_count += 1
        self.closed = 1
        self.events.append("close")


class FakeHTTPResponse:
    def __init__(self, status=200, json_data=None, text_data=""):
        self.status = status
        self._json_data = json_data if json_data is not None else {}
        self._text_data = text_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._json_data

    async def text(self):
        return self._text_data


class FakeHTTPSession:
    def __init__(self, response):
        self._response = response
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append((url, json, timeout))
        if callable(self._response):
            return self._response(url, json, timeout)
        return self._response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class MigrateVectorsTests(unittest.IsolatedAsyncioTestCase):
    def test_enrichment_filter_sql_guards_missing_column(self):
        cur_missing = FakeCursor(lambda q, p: None)
        self.assertEqual(mv.enrichment_filter_sql(cur_missing, "memory_agent"), "")
        self.assertIn("information_schema.columns", cur_missing.executed[0][0])
        self.assertEqual(cur_missing.executed[0][1], ("memory_agent", "needs_enrichment"))

        cur_present = FakeCursor(lambda q, p: {"column_name": "needs_enrichment"})
        self.assertEqual(
            mv.enrichment_filter_sql(cur_present, "memory_emails"),
            "AND COALESCE(LOWER(needs_enrichment), 'false') NOT IN ('true', '1', 'yes')",
        )

    async def test_process_row_empty_text_marks_failed_immediately(self):
        for doc in ["", "   \n\t ", None]:
            with self.subTest(doc=doc):
                conn = FakeConnection(lambda q, p: None)
                session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embedding": [0.1, 0.2]}))
                db_lock = asyncio.Lock()

                result = await mv.process_row(
                    session,
                    "memory_agent",
                    {"id": 42, "document": doc, "embedding_source_text": None, "embedding_attempts": 1},
                    conn,
                    db_lock,
                )

                self.assertFalse(result)
                self.assertEqual(session.calls, [])
                self.assertEqual(conn.commit_count, 1)
                self.assertEqual(conn.rollback_count, 0)
                query, params = conn.executed[0]
                self.assertIn("SET embedding_status = %s", query)
                self.assertEqual(params[0], "failed")
                self.assertIsNone(params[2])  # embedding_available_at cleared
                self.assertEqual(params[4], 42)

    async def test_process_row_retries_until_max_attempts_then_fails(self):
        session = FakeHTTPSession(FakeHTTPResponse(status=500, text_data="internal error"))
        db_lock = asyncio.Lock()

        with patch.object(mv, "EMBEDDING_MAX_ATTEMPTS", 5):
            # Attempt 4 -> retry with backoff
            conn_retry = FakeConnection(lambda q, p: None)
            res_retry = await mv.process_row(
                session,
                "memory_agent",
                {"id": 10, "document": "valid text", "embedding_attempts": 4},
                conn_retry,
                db_lock,
            )
            self.assertFalse(res_retry)
            self.assertEqual(conn_retry.commit_count, 1)
            _, params_retry = conn_retry.executed[0]
            self.assertEqual(params_retry[0], "retry")
            self.assertIsNotNone(params_retry[2])

            # Attempt 5 -> terminal failed
            conn_failed = FakeConnection(lambda q, p: None)
            res_failed = await mv.process_row(
                session,
                "memory_agent",
                {"id": 10, "document": "valid text", "embedding_attempts": 5},
                conn_failed,
                db_lock,
            )
            self.assertFalse(res_failed)
            self.assertEqual(conn_failed.commit_count, 1)
            _, params_failed = conn_failed.executed[0]
            self.assertEqual(params_failed[0], "failed")
            self.assertIsNone(params_failed[2])

    async def test_process_row_db_error_rolls_back_on_success_and_failure_paths(self):
        db_lock = asyncio.Lock()

        def raise_db_error(query, params):
            raise RuntimeError("deadlock detected")

        # Success embedding path DB error
        conn_ok_path = FakeConnection(raise_db_error)
        session_ok = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embedding": [0.5, 0.5]}))
        result_ok = await mv.process_row(
            session_ok,
            "memory_agent",
            {"id": 1, "document": "hello world", "embedding_attempts": 1},
            conn_ok_path,
            db_lock,
        )
        self.assertFalse(result_ok)
        self.assertEqual(conn_ok_path.commit_count, 0)
        self.assertEqual(conn_ok_path.rollback_count, 1)

        # Retry/failed path DB error
        conn_fail_path = FakeConnection(raise_db_error)
        session_fail = FakeHTTPSession(FakeHTTPResponse(status=500, text_data="ollama down"))
        result_fail = await mv.process_row(
            session_fail,
            "memory_agent",
            {"id": 2, "document": "hello world", "embedding_attempts": 1},
            conn_fail_path,
            db_lock,
        )
        self.assertFalse(result_fail)
        self.assertEqual(conn_fail_path.commit_count, 0)
        self.assertEqual(conn_fail_path.rollback_count, 1)

    async def test_process_row_does_not_rollback_closed_connection(self):
        db_lock = asyncio.Lock()
        conn = None

        def drop_connection(query, params):
            conn.closed = 2
            raise RuntimeError("server closed the connection unexpectedly")

        conn = FakeConnection(drop_connection)
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embedding": [0.1, 0.2]}))

        result = await mv.process_row(
            session,
            "memory_agent",
            {"id": 3, "document": "hello world", "embedding_attempts": 1},
            conn,
            db_lock,
        )
        self.assertFalse(result)
        self.assertEqual(conn.rollback_count, 0)

    async def test_migrate_table_isolates_row_exceptions_and_excludes_failed_rows(self):
        claimed_rows = [
            {"id": 1, "document": "row one", "embedding_source_text": None, "embedding_attempts": 1},
            {"id": 2, "document": "row two", "embedding_source_text": None, "embedding_attempts": 1},
            {"id": 3, "document": "row three", "embedding_source_text": None, "embedding_attempts": 1},
        ]

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None  # no needs_enrichment column
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": 3}
            if "WITH claimed AS" in query:
                return claimed_rows
            return None

        conn = FakeConnection(db_handler)

        async def fake_process_row(session, table_name, row, c, db_lock):
            if row["id"] == 1:
                return True
            if row["id"] == 2:
                raise RuntimeError("unexpected row exception")
            return False

        saved_statuses = []

        with (
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "process_row", side_effect=fake_process_row),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=FakeHTTPSession(FakeHTTPResponse())),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 1)
        self.assertEqual(conn.close_count, 1)
        # Verify both count and claim queries exclude failed rows and omit needs_enrichment
        count_queries = [q for q, _ in conn.executed if "SELECT COUNT(*) as count" in q]
        claim_queries = [q for q, _ in conn.executed if "WITH claimed AS" in q]
        self.assertEqual(len(count_queries), 1)
        self.assertEqual(len(claim_queries), 1)
        for sql in count_queries + claim_queries:
            self.assertIn("COALESCE(LOWER(embedding_status), 'pending') != 'failed'", sql)
            self.assertNotIn("needs_enrichment", sql)

    async def test_migrate_table_outer_except_rolls_back_before_close(self):
        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query:
                raise RuntimeError("permission denied")
            return None

        conn = FakeConnection(db_handler)
        saved_statuses = []

        with (
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
        ):
            result = await mv.migrate_table("agent")

        self.assertEqual(result, 0)
        self.assertEqual(conn.events[-2:], ["rollback", "close"])
        self.assertEqual(saved_statuses[-1]["status"], "error")

    async def test_main_cycle_end_handles_missing_needs_enrichment_and_drains_failed_rows(self):
        # Synthetic table without needs_enrichment; only failed rows remain so counts are 0
        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query:
                return None  # needs_enrichment does not exist
            if "AS total_count" in query:
                if "needs_enrichment" in query:
                    raise RuntimeError("column needs_enrichment does not exist")
                return {"total_count": 0, "due_count": 0}
            return None

        conn = FakeConnection(db_handler)
        saved_statuses = []

        class _StopLoop(Exception):
            pass

        with (
            patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent"}),
            patch.object(mv, "migrate_table", AsyncMock(return_value=0)),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.asyncio, "sleep", AsyncMock(side_effect=_StopLoop)),
        ):
            with self.assertRaises(_StopLoop):
                await mv.main()

        self.assertEqual(conn.rollback_count, 0)
        self.assertEqual(conn.close_count, 1)
        self.assertEqual(saved_statuses[-1]["status"], "idle")
        cycle_queries = [q for q, _ in conn.executed if "AS total_count" in q]
        self.assertEqual(len(cycle_queries), 1)
        self.assertNotIn("needs_enrichment", cycle_queries[0])
        self.assertIn("COALESCE(LOWER(embedding_status), 'pending') != 'failed'", cycle_queries[0])

    async def test_main_cycle_end_rolls_back_per_table_error_and_continues(self):
        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": params[0]}
            if "information_schema.columns" in query:
                if params[0] == "memory_broken":
                    raise RuntimeError("simulated table error")
                return {"column_name": "needs_enrichment"}
            if "AS total_count" in query:
                return {"total_count": 2, "due_count": 1}
            return None

        conn = FakeConnection(db_handler)
        saved_statuses = []

        class _StopLoop(Exception):
            pass

        sleep_mock = AsyncMock(side_effect=_StopLoop)
        with (
            patch.dict(os.environ, {"MEMORY_CATEGORIES": "broken,healthy"}),
            patch.object(mv, "migrate_table", AsyncMock(return_value=0)),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.asyncio, "sleep", sleep_mock),
        ):
            with self.assertRaises(_StopLoop):
                await mv.main()

        self.assertEqual(conn.rollback_count, 1)
        self.assertEqual(conn.close_count, 1)
        # Healthy table had due_count=1 so sleep was called with 5s, not 60s idle
        sleep_mock.assert_awaited_once_with(5)
        self.assertEqual(saved_statuses[-1]["status"], "running")

    async def test_get_embedding_mid_document_overflow_averages_all_chunks(self):
        chunks = ["A" * 30, "B" * 30, "C" * 30]
        sub_chunks = ["B" * 15, "b" * 15]
        original_split = mv.split_embedding_text

        def fake_split(text, chunk_size=mv.EMBED_CHUNK_SIZE, overlap=mv.EMBED_CHUNK_OVERLAP):
            if text == "full-document":
                return list(chunks)
            if text == chunks[1]:
                self.assertLess(overlap, chunk_size)
                return list(sub_chunks)
            return original_split(text, chunk_size, overlap)

        def responder(url, payload, timeout):
            prompt = payload["prompt"]
            if prompt == chunks[0]:
                return FakeHTTPResponse(status=200, json_data={"embedding": [1.0, 0.0]})
            if prompt == chunks[1]:
                return FakeHTTPResponse(status=400, text_data="input exceeds context length")
            if prompt == sub_chunks[0]:
                return FakeHTTPResponse(status=200, json_data={"embedding": [0.0, 1.0]})
            if prompt == sub_chunks[1]:
                return FakeHTTPResponse(status=200, json_data={"embedding": [0.0, 1.0]})
            if prompt == chunks[2]:
                return FakeHTTPResponse(status=200, json_data={"embedding": [1.0, 0.0]})
            raise AssertionError(f"Unexpected prompt: {prompt}")

        session = FakeHTTPSession(responder)
        with (
            patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 10),
            patch.object(mv, "split_embedding_text", side_effect=fake_split),
        ):
            result = await mv.get_embedding(session, "full-document")

        requested_prompts = [payload["prompt"] for _, payload, _ in session.calls]
        self.assertEqual(requested_prompts, [chunks[0], chunks[1], sub_chunks[0], sub_chunks[1], chunks[2]])
        expected_chunk2 = mv.average_embeddings([[0.0, 1.0], [0.0, 1.0]])
        expected = mv.average_embeddings([[1.0, 0.0], expected_chunk2, [1.0, 0.0]])
        self.assertEqual(result, expected)

    async def test_get_embedding_failed_sub_chunk_returns_none(self):
        chunks = ["A" * 30, "B" * 30, "C" * 30]
        sub_chunks = ["B" * 15, "b" * 15]

        def fake_split(text, chunk_size=mv.EMBED_CHUNK_SIZE, overlap=mv.EMBED_CHUNK_OVERLAP):
            if text == "full-document":
                return list(chunks)
            if text == chunks[1]:
                return list(sub_chunks)
            return [text]

        def responder(url, payload, timeout):
            prompt = payload["prompt"]
            if prompt == chunks[0]:
                return FakeHTTPResponse(status=200, json_data={"embedding": [1.0, 0.0]})
            if prompt == chunks[1]:
                return FakeHTTPResponse(status=400, text_data="context length exceeded")
            if prompt == sub_chunks[0]:
                return FakeHTTPResponse(status=200, json_data={"embedding": [0.0, 1.0]})
            if prompt == sub_chunks[1]:
                return FakeHTTPResponse(status=500, text_data="ollama error")
            raise AssertionError(f"Should not request remaining chunks after failure: {prompt}")

        session = FakeHTTPSession(responder)
        with (
            patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 10),
            patch.object(mv, "split_embedding_text", side_effect=fake_split),
        ):
            result = await mv.get_embedding(session, "full-document")

        self.assertIsNone(result)
        requested_prompts = [payload["prompt"] for _, payload, _ in session.calls]
        self.assertEqual(requested_prompts, [chunks[0], chunks[1], sub_chunks[0], sub_chunks[1]])

    async def test_get_embedding_empty_or_invalid_http_200_returns_none(self):
        chunks = ["chunk-one", "chunk-two"]
        invalid_payloads = [
            {"embedding": []},
            {"embedding": None},
            {"embedding": "not-a-list"},
            {},
            ["not-a-dict"],
        ]

        for bad_payload in invalid_payloads:
            with self.subTest(bad_payload=bad_payload):
                def responder(url, payload, timeout, bad=bad_payload):
                    if payload["prompt"] == chunks[0]:
                        return FakeHTTPResponse(status=200, json_data={"embedding": [1.0, 0.0]})
                    return FakeHTTPResponse(status=200, json_data=bad)

                session = FakeHTTPSession(responder)
                with patch.object(mv, "split_embedding_text", return_value=list(chunks)):
                    result = await mv.get_embedding(session, "two-chunk-doc")

                self.assertIsNone(result)
                self.assertEqual(len(session.calls), 2)

    async def test_get_embedding_stops_recursion_when_chunk_cannot_shrink(self):
        chunk = "X" * 30

        def non_shrinking_split(text, chunk_size=mv.EMBED_CHUNK_SIZE, overlap=mv.EMBED_CHUNK_OVERLAP):
            return [chunk]

        session = FakeHTTPSession(FakeHTTPResponse(status=400, text_data="context length exceeded"))
        with (
            patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 10),
            patch.object(mv, "split_embedding_text", side_effect=non_shrinking_split),
        ):
            result = await mv.get_embedding(session, chunk)

        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 1)

    async def test_get_embedding_clamps_sub_overlap_for_small_chunks(self):
        # Exercises real split_embedding_text with small EMBED_RETRY_MIN_CHUNK < default overlap (50)
        chunk = " ".join(["word"] * 12)  # length 59

        def responder(url, payload, timeout):
            if len(payload["prompt"]) > 35:
                return FakeHTTPResponse(status=400, text_data="context length exceeded")
            return FakeHTTPResponse(status=200, json_data={"embedding": [0.6, 0.8]})

        session = FakeHTTPSession(responder)
        with (
            patch.object(mv, "EMBED_CHUNK_SIZE", 100),
            patch.object(mv, "EMBED_CHUNK_OVERLAP", 150),
            patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 20),
        ):
            result = await mv.get_embedding(session, chunk)

        self.assertIsNotNone(result)
        self.assertGreater(len(session.calls), 1)
        for _, payload, _ in session.calls[1:]:
            self.assertLess(len(payload["prompt"]), len(chunk))

    async def test_process_row_retries_on_partial_chunk_or_empty_embedding(self):
        chunks = ["chunk-1", "chunk-2"]
        db_lock = asyncio.Lock()

        scenarios = [
            (
                "empty_200_second_chunk",
                lambda url, payload, timeout: (
                    FakeHTTPResponse(status=200, json_data={"embedding": [1.0, 0.0]})
                    if payload["prompt"] == chunks[0]
                    else FakeHTTPResponse(status=200, json_data={"embedding": []})
                ),
            ),
            (
                "failed_sub_chunk_overflow",
                lambda url, payload, timeout: (
                    FakeHTTPResponse(status=200, json_data={"embedding": [1.0, 0.0]})
                    if payload["prompt"] == chunks[0]
                    else FakeHTTPResponse(status=400, text_data="context length exceeded")
                ),
            ),
        ]

        for name, responder in scenarios:
            with self.subTest(scenario=name):
                conn = FakeConnection(lambda q, p: None)
                session = FakeHTTPSession(responder)
                with (
                    patch.object(mv, "EMBEDDING_MAX_ATTEMPTS", 5),
                    patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 100),
                    patch.object(mv, "split_embedding_text", return_value=list(chunks)),
                ):
                    result = await mv.process_row(
                        session,
                        "memory_agent",
                        {"id": 99, "document": "multi-chunk document", "embedding_attempts": 1},
                        conn,
                        db_lock,
                    )

                self.assertFalse(result)
                self.assertEqual(conn.commit_count, 1)
                self.assertEqual(conn.rollback_count, 0)
                query, params = conn.executed[0]
                self.assertIn("SET embedding_status = %s", query)
                self.assertNotIn("embedding_status = 'done'", query)
                self.assertEqual(params[0], "retry")
                self.assertIsNotNone(params[2])
                self.assertEqual(params[4], 99)

if __name__ == "__main__":
    unittest.main()

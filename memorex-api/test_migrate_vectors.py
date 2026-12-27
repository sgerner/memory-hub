import asyncio
import importlib.util
import math
import os
import signal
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

            class _Psycopg2Error(Exception):
                pass

            class _Psycopg2DatabaseError(_Psycopg2Error):
                pass

            class _Psycopg2DataError(_Psycopg2DatabaseError):
                pass

            class _Psycopg2OperationalError(_Psycopg2DatabaseError):
                pass

            class _Psycopg2InterfaceError(_Psycopg2Error):
                pass

            psycopg2_stub.Error = _Psycopg2Error
            psycopg2_stub.DatabaseError = _Psycopg2DatabaseError
            psycopg2_stub.DataError = _Psycopg2DataError
            psycopg2_stub.OperationalError = _Psycopg2OperationalError
            psycopg2_stub.InterfaceError = _Psycopg2InterfaceError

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


def _is_bulk_embedding_update(query) -> bool:
    q = str(query)
    return "SET embedding = v.embedding" in q and "FROM unnest(" in q


def _is_single_embedding_update(query) -> bool:
    return "SET embedding = %s" in str(query)


def _embedding_update_row_ids(query, params):
    if _is_bulk_embedding_update(query):
        return list(params[2])
    if _is_single_embedding_update(query):
        return [params[2]]
    return None


class FakeCursor:
    rowcount = 1
    def __init__(self, handler, conn=None):
        self.handler = handler
        self.conn = conn
        self.executed = []
        self._result = None
        self._local_savepoints = []
        self._local_savepoint_events = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def _savepoint_state(self):
        if self.conn is not None:
            return self.conn.savepoints, self.conn.savepoint_events
        return self._local_savepoints, self._local_savepoint_events

    def execute(self, query, params=None):
        self.executed.append((query, params))
        normalized = " ".join(str(query).strip().split())
        upper = normalized.upper()
        savepoints, savepoint_events = self._savepoint_state()
        if upper.startswith("SAVEPOINT "):
            name = normalized.split(None, 1)[1].strip()
            self._result = self.handler(query, params)
            savepoints.append(name)
            savepoint_events.append(("savepoint", name))
            return
        if upper.startswith("ROLLBACK TO SAVEPOINT "):
            name = normalized.split(None, 3)[3].strip()
            if name not in savepoints:
                raise RuntimeError(f"savepoint {name!r} does not exist")
            self._result = self.handler(query, params)
            idx = len(savepoints) - 1 - savepoints[::-1].index(name)
            del savepoints[idx + 1 :]
            savepoint_events.append(("rollback_to", name))
            return
        if upper.startswith("RELEASE SAVEPOINT "):
            name = normalized.split(None, 2)[2].strip()
            if name not in savepoints:
                raise RuntimeError(f"savepoint {name!r} does not exist")
            self._result = self.handler(query, params)
            idx = len(savepoints) - 1 - savepoints[::-1].index(name)
            del savepoints[idx:]
            savepoint_events.append(("release", name))
            return
        self._result = self.handler(query, params)
        if _is_bulk_embedding_update(query) and params and isinstance(params[2], (list, tuple)):
            self.rowcount = len(params[2])
        else:
            self.rowcount = 1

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
        self.savepoints = []
        self.savepoint_events = []

    def cursor(self):
        def _wrapped(query, params):
            self.executed.append((query, params))
            return self.handler(query, params)

        return FakeCursor(_wrapped, conn=self)

    def commit(self):
        self.commit_count += 1
        self.savepoints.clear()
        self.events.append("commit")

    def rollback(self):
        self.rollback_count += 1
        self.savepoints.clear()
        self.events.append("rollback")

    def close(self):
        self.close_count += 1
        self.closed = 1
        self.savepoints.clear()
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
    def setUp(self):
        mv._clear_table_schema_cache()
        mv._clear_ollama_embed_capability_cache()

    def tearDown(self):
        mv._clear_table_schema_cache()
        mv._clear_ollama_embed_capability_cache()

    def test_enrichment_filter_sql_guards_missing_column(self):
        cur_missing = FakeCursor(lambda q, p: None)
        self.assertEqual(mv.enrichment_filter_sql(cur_missing, "memory_agent"), "")
        self.assertIn("information_schema.columns", cur_missing.executed[0][0])
        self.assertEqual(cur_missing.executed[0][1], ("memory_agent", "needs_enrichment"))

        cur_present = FakeCursor(lambda q, p: {"column_name": "needs_enrichment"})
        filter_sql = mv.enrichment_filter_sql(cur_present, "memory_emails")
        self.assertEqual(
            filter_sql,
            "AND (needs_enrichment IS NULL OR LOWER(needs_enrichment) NOT IN ('true', '1', 'yes'))",
        )
        self.assertNotIn("COALESCE(LOWER(needs_enrichment)", filter_sql)

    async def test_process_row_empty_text_marks_failed_immediately(self):
        for doc in ["", "   \n\t ", None]:
            with self.subTest(doc=doc):
                conn = FakeConnection(lambda q, p: None)
                session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))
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

            # Attempt 5 -> transient failed with cooldown scheduled for self-healing
            conn_failed = FakeConnection(lambda q, p: None)
            with patch.object(mv, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0):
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
            self.assertIsNotNone(params_failed[2])
            self.assertGreater(float(params_failed[2]), 0.0)

            # Provider HTTP 400 (non-context-length) -> failed with cooldown scheduled for self-healing
            provider_400_session = FakeHTTPSession(FakeHTTPResponse(status=400, text_data="invalid request"))
            conn_400 = FakeConnection(lambda q, p: None)
            with patch.object(mv, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0):
                res_400 = await mv.process_row(
                    provider_400_session,
                    "memory_agent",
                    {"id": 11, "document": "valid text", "embedding_attempts": 1},
                    conn_400,
                    db_lock,
                )
            self.assertFalse(res_400)
            self.assertEqual(conn_400.commit_count, 1)
            _, params_400 = conn_400.executed[0]
            self.assertEqual(params_400[0], "failed")
            self.assertIsNotNone(params_400[2])
            self.assertGreater(float(params_400[2]), 0.0)

            # HTTP 404 (e.g. model not yet pulled) -> transient retry with backoff on attempt 1
            session_404 = FakeHTTPSession(FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'))
            conn_404 = FakeConnection(lambda q, p: None)
            res_404 = await mv.process_row(
                session_404,
                "memory_agent",
                {"id": 12, "document": "valid text", "embedding_attempts": 1},
                conn_404,
                db_lock,
            )
            self.assertFalse(res_404)
            self.assertEqual(conn_404.commit_count, 1)
            _, params_404 = conn_404.executed[0]
            self.assertEqual(params_404[0], "retry")
            self.assertIsNotNone(params_404[2])

            # Unshrinkable context-length HTTP 400 -> permanent failed with NULL embedding_available_at
            ctx_session = FakeHTTPSession(FakeHTTPResponse(status=400, text_data="input exceeds context length"))
            conn_ctx = FakeConnection(lambda q, p: None)
            with patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 256):
                res_ctx = await mv.process_row(
                    ctx_session,
                    "memory_agent",
                    {"id": 13, "document": "short unshrinkable text", "embedding_attempts": 1},
                    conn_ctx,
                    db_lock,
                )
            self.assertFalse(res_ctx)
            self.assertEqual(conn_ctx.commit_count, 1)
            _, params_ctx = conn_ctx.executed[0]
            self.assertEqual(params_ctx[0], "failed")
            self.assertIsNone(params_ctx[2])

    async def test_process_row_db_error_rolls_back_on_success_and_failure_paths(self):
        db_lock = asyncio.Lock()

        def raise_db_error(query, params):
            raise RuntimeError("deadlock detected")

        # Success embedding path DB error
        conn_ok_path = FakeConnection(raise_db_error)
        session_ok = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.5, 0.5]]}))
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
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))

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
            self.assertIn("LOWER(embedding_status) NOT IN ('processing', 'failed')", sql)
            self.assertIn("LOWER(embedding_status) IN ('pending', 'retry')", sql)
            self.assertIn("LOWER(embedding_status) IS NULL", sql)
            self.assertIn("LOWER(embedding_status) = 'processing'", sql)
            self.assertIn("LOWER(embedding_status) = 'failed'", sql)
            self.assertNotIn("COALESCE(embedding_status", sql)
            self.assertNotIn("COALESCE(LOWER(embedding_status)", sql)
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

        # End-of-cycle cleanup rolls back unknown/open transaction state before sleeping.
        self.assertEqual(conn.rollback_count, 1)
        self.assertEqual(conn.close_count, 1)
        self.assertEqual(saved_statuses[-1]["status"], "idle")
        cycle_queries = [q for q, _ in conn.executed if "AS total_count" in q]
        self.assertEqual(len(cycle_queries), 1)
        self.assertNotIn("needs_enrichment", cycle_queries[0])
        self.assertIn("LOWER(embedding_status) NOT IN ('processing', 'failed')", cycle_queries[0])
        self.assertIn("LOWER(embedding_status) IN ('pending', 'retry')", cycle_queries[0])
        self.assertIn("LOWER(embedding_status) IS NULL", cycle_queries[0])
        self.assertIn("LOWER(embedding_status) = 'failed'", cycle_queries[0])
        self.assertNotIn("COALESCE(embedding_status", cycle_queries[0])
        self.assertNotIn("COALESCE(LOWER(embedding_status)", cycle_queries[0])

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

        # 1 rollback from the per-table error + 1 end-of-cycle cleanup before sleeping.
        self.assertEqual(conn.rollback_count, 2)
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

        vector_by_chunk = {
            chunks[0]: [1.0, 0.0],
            sub_chunks[0]: [0.0, 1.0],
            sub_chunks[1]: [0.0, 1.0],
            chunks[2]: [1.0, 0.0],
        }

        def responder(url, payload, timeout):
            self.assertTrue(url.endswith("/api/embed"))
            inputs = payload["input"]
            if chunks[1] in inputs:
                return FakeHTTPResponse(status=400, text_data="input exceeds context length")
            return FakeHTTPResponse(status=200, json_data={"embeddings": [vector_by_chunk[item] for item in inputs]})

        session = FakeHTTPSession(responder)
        with (
            patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 10),
            patch.object(mv, "split_embedding_text", side_effect=fake_split),
        ):
            result = await mv.get_embedding(session, "full-document")

        requested_batches = [payload["input"] for _, payload, _ in session.calls]
        self.assertEqual(requested_batches[0], chunks)
        self.assertIn(sub_chunks, requested_batches)
        expected_chunk2 = mv.average_embeddings([[0.0, 1.0], [0.0, 1.0]])
        expected = mv.average_embeddings([[1.0, 0.0], expected_chunk2, [1.0, 0.0]])
        self.assertEqual(result, expected)

    async def test_get_embedding_failed_sub_chunk_raises_transient(self):
        chunks = ["A" * 30, "B" * 30, "C" * 30]
        sub_chunks = ["B" * 15, "b" * 15]

        def fake_split(text, chunk_size=mv.EMBED_CHUNK_SIZE, overlap=mv.EMBED_CHUNK_OVERLAP):
            if text == "full-document":
                return list(chunks)
            if text == chunks[1]:
                return list(sub_chunks)
            return [text]

        def responder(url, payload, timeout):
            inputs = payload["input"]
            if chunks[1] in inputs:
                return FakeHTTPResponse(status=400, text_data="context length exceeded")
            if sub_chunks[1] in inputs:
                return FakeHTTPResponse(status=500, text_data="ollama error")
            if inputs == [chunks[0]]:
                return FakeHTTPResponse(status=200, json_data={"embeddings": [[1.0, 0.0]]})
            raise AssertionError(f"Should not request remaining chunks after failure: {inputs}")

        session = FakeHTTPSession(responder)
        with (
            patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 10),
            patch.object(mv, "split_embedding_text", side_effect=fake_split),
        ):
            with self.assertRaises(mv.TransientEmbeddingError):
                await mv.get_embedding(session, "full-document")

        self.assertFalse(any(payload["input"] == [chunks[2]] for _, payload, _ in session.calls))

    async def test_get_embedding_empty_or_invalid_http_200_raises_transient(self):
        chunks = ["chunk-one", "chunk-two"]
        invalid_payloads = [
            {"embeddings": []},
            {"embeddings": [[1.0, 0.0]]},
            {"embeddings": [[1.0, 0.0], []]},
            {"embeddings": None},
            {"embeddings": "not-a-list"},
            {},
            ["not-a-dict"],
        ]

        for bad_payload in invalid_payloads:
            with self.subTest(bad_payload=bad_payload):
                session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data=bad_payload))
                with patch.object(mv, "split_embedding_text", return_value=list(chunks)):
                    with self.assertRaises(mv.TransientEmbeddingError):
                        await mv.get_embedding(session, "two-chunk-doc")

                self.assertEqual(len(session.calls), 1)

    async def test_get_embedding_stops_recursion_when_chunk_cannot_shrink(self):
        # Cannot-shrink overflow is permanent: retrying the same chunk cannot succeed.
        chunk = "X" * 30

        def non_shrinking_split(text, chunk_size=mv.EMBED_CHUNK_SIZE, overlap=mv.EMBED_CHUNK_OVERLAP):
            return [chunk]

        session = FakeHTTPSession(FakeHTTPResponse(status=400, text_data="context length exceeded"))
        with (
            patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 10),
            patch.object(mv, "split_embedding_text", side_effect=non_shrinking_split),
        ):
            with self.assertRaises(mv.PermanentEmbeddingError):
                await mv.get_embedding(session, chunk)

        self.assertEqual(len(session.calls), 1)

    async def test_get_embedding_clamps_sub_overlap_for_small_chunks(self):
        # Exercises real split_embedding_text with small EMBED_RETRY_MIN_CHUNK < default overlap (50)
        chunk = " ".join(["word"] * 12)  # length 59

        def responder(url, payload, timeout):
            inputs = payload["input"]
            if any(len(item) > 35 for item in inputs):
                return FakeHTTPResponse(status=400, text_data="context length exceeded")
            return FakeHTTPResponse(status=200, json_data={"embeddings": [[0.6, 0.8] for _ in inputs]})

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
            for item in payload["input"]:
                self.assertLess(len(item), len(chunk))

    async def test_process_row_retries_on_partial_chunk_or_empty_embedding(self):
        chunks = ["chunk-1", "chunk-2"]
        db_lock = asyncio.Lock()

        scenarios = [
            (
                "partial_200_missing_second_chunk",
                lambda url, payload, timeout: FakeHTTPResponse(
                    status=200,
                    json_data={"embeddings": [[1.0, 0.0]]},
                ),
            ),
            (
                "empty_200_second_chunk",
                lambda url, payload, timeout: FakeHTTPResponse(
                    status=200,
                    json_data={"embeddings": [[1.0, 0.0], []]},
                ),
            ),
            (
                "failed_batch",
                lambda url, payload, timeout: FakeHTTPResponse(status=500, text_data="ollama error"),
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

    async def test_main_reuses_single_connection_per_cycle_and_skips_warm_catalog_checks(self):
        cycle_conns = []

        def make_conn():
            def db_handler(query, params):
                if "to_regclass" in query:
                    return {"to_regclass": params[0].split(".", 1)[-1]}
                if "information_schema.columns" in query and "column_name=%s" in query:
                    return {"column_name": "needs_enrichment"}
                if "information_schema.columns" in query:
                    cols = list(mv.INTERNAL_CONTROL_COLUMNS) + ["needs_enrichment"]
                    return [{"column_name": c} for c in cols]
                if "SELECT COUNT(*) as count" in query:
                    return {"count": 0}
                if "AS total_count" in query:
                    return {"total_count": 0, "due_count": 0}
                return None

            conn = FakeConnection(db_handler)
            cycle_conns.append(conn)
            return conn

        async def fake_connect():
            return make_conn()

        sleep_calls = 0

        class _StopLoop(Exception):
            pass

        async def fake_sleep(seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 2:
                raise _StopLoop()

        with (
            patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent,emails,documents,obsidian,code"}),
            patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
            patch.object(mv, "save_status", side_effect=lambda status: None),
            patch.object(mv.asyncio, "sleep", side_effect=fake_sleep),
        ):
            with self.assertRaises(_StopLoop):
                await mv.main()

        # Single connection reused across cold and warm cycles, closed on exit.
        self.assertEqual(len(cycle_conns), 1)
        shared_conn = cycle_conns[0]
        self.assertEqual(shared_conn.close_count, 1)

        # Cold cycle runs catalog checks; warm cycle runs zero catalog queries and zero non-sargable COALESCE predicates.
        info_schema = [q for q, _ in shared_conn.executed if "information_schema.columns" in q]
        regclass = [q for q, _ in shared_conn.executed if "to_regclass" in q]
        self.assertEqual(len(regclass), 5)
        self.assertEqual(len(info_schema), 5)
        for q, _ in shared_conn.executed:
            self.assertNotIn("COALESCE(embedding_status", q)
            self.assertNotIn("COALESCE(LOWER(embedding_status)", q)
            self.assertNotIn("COALESCE(LOWER(needs_enrichment)", q)

    async def test_missing_table_is_not_cached_and_appears_on_next_cycle(self):
        table_created = False

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_newcat" if table_created else None}
            if "information_schema.columns" in query:
                return [{"column_name": c} for c in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": 0}
            return None

        conn1 = FakeConnection(db_handler)
        conn2 = FakeConnection(db_handler)

        with patch.object(mv, "save_status", side_effect=lambda status: None):
            # First call: table missing -> not cached
            res1 = await mv.migrate_table("newcat", conn=conn1)
            self.assertEqual(res1, 0)
            self.assertNotIn("memory_newcat", mv._TABLE_SCHEMA_CACHE)
            self.assertEqual(conn1.close_count, 0)

            # Second call: table now exists -> discovered and cached
            table_created = True
            res2 = await mv.migrate_table("newcat", conn=conn2)
            self.assertEqual(res2, 0)
            self.assertIn("memory_newcat", mv._TABLE_SCHEMA_CACHE)
            self.assertTrue(any("SELECT COUNT(*) as count" in q for q, _ in conn2.executed))

    async def test_schema_error_evicts_table_cache_entry(self):
        fail_count_query = False

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query:
                return [{"column_name": c} for c in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                if fail_count_query:
                    raise RuntimeError('relation "memory_agent" does not exist')
                return {"count": 0}
            return None

        with patch.object(mv, "save_status", side_effect=lambda status: None):
            # Warm cache
            conn1 = FakeConnection(db_handler)
            await mv.migrate_table("agent", conn=conn1)
            self.assertIn("memory_agent", mv._TABLE_SCHEMA_CACHE)

            # Schema error evicts cache entry
            fail_count_query = True
            conn2 = FakeConnection(db_handler)
            res2 = await mv.migrate_table("agent", conn=conn2)
            self.assertEqual(res2, 0)
            self.assertEqual(conn2.rollback_count, 1)
            self.assertNotIn("memory_agent", mv._TABLE_SCHEMA_CACHE)

            # Next cycle re-checks to_regclass and information_schema.columns
            fail_count_query = False
            conn3 = FakeConnection(db_handler)
            await mv.migrate_table("agent", conn=conn3)
            self.assertTrue(any("to_regclass" in q for q, _ in conn3.executed))
            self.assertTrue(any("information_schema.columns" in q for q, _ in conn3.executed))

    async def test_get_embedding_error_classification(self):
        # Transient HTTP statuses: 404 (missing/loading model), 408, 429, 500, 503
        for status in (404, 408, 429, 500, 503):
            with self.subTest(transient_status=status):
                session = FakeHTTPSession(FakeHTTPResponse(status=status, text_data="temporary failure"))
                with self.assertRaises(mv.TransientEmbeddingError) as ctx:
                    await mv.get_embedding(session, "valid text")
                self.assertEqual(ctx.exception.status_code, status)
                self.assertTrue(ctx.exception.transient)
                self.assertFalse(ctx.exception.cooldown)

        # Network / timeout exceptions -> transient
        class _RaisingSession:
            def __init__(self, exc):
                self._exc = exc

            def post(self, url, json=None, timeout=None):
                raise self._exc

        for exc in (asyncio.TimeoutError("timed out"), ConnectionError("reset by peer")):
            with self.subTest(exc=type(exc).__name__):
                with self.assertRaises(mv.TransientEmbeddingError):
                    await mv.get_embedding(_RaisingSession(exc), "valid text")

        # Row-content permanent errors: empty text and unshrinkable context-length chunk
        with self.assertRaises(mv.PermanentEmbeddingError) as empty_ctx:
            await mv.get_embedding(FakeHTTPSession(FakeHTTPResponse(status=200)), "   ")
        self.assertFalse(empty_ctx.exception.transient)
        self.assertFalse(empty_ctx.exception.cooldown)

        with patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 256):
            ctx_session = FakeHTTPSession(FakeHTTPResponse(status=400, text_data="context length exceeded"))
            with self.assertRaises(mv.PermanentEmbeddingError) as ctx_err:
                await mv.get_embedding(ctx_session, "short chunk")
            self.assertFalse(ctx_err.exception.transient)
            self.assertFalse(ctx_err.exception.cooldown)

        # Provider HTTP 4xx errors (non-context-length 400, 401, 403, 422) -> cooldown-eligible
        for status in (400, 401, 403, 422):
            with self.subTest(provider_4xx_status=status):
                session = FakeHTTPSession(FakeHTTPResponse(status=status, text_data="provider client error"))
                with self.assertRaises(mv.ProviderClientEmbeddingError) as ctx:
                    await mv.get_embedding(session, "valid text")
                self.assertNotIsInstance(ctx.exception, mv.PermanentEmbeddingError)
                self.assertEqual(ctx.exception.status_code, status)
                self.assertFalse(ctx.exception.transient)
                self.assertTrue(ctx.exception.cooldown)

    def test_compute_retry_delay_exponential_backoff_and_jitter(self):
        with (
            patch.object(mv, "EMBEDDING_BACKOFF_BASE_SECONDS", 30.0),
            patch.object(mv, "EMBEDDING_BACKOFF_MAX_SECONDS", 3600.0),
            patch.object(mv, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.0),
        ):
            delays = [mv._compute_retry_delay(a) for a in range(1, 10)]
            self.assertEqual(delays, [30.0, 60.0, 120.0, 240.0, 480.0, 960.0, 1920.0, 3600.0, 3600.0])
            # Total default retry budget spans multiple hours (well over 5.5 minutes)
            total_budget = sum(mv._compute_retry_delay(a) for a in range(1, mv.EMBEDDING_MAX_ATTEMPTS))
            self.assertGreater(total_budget, 3600.0)

        with (
            patch.object(mv, "EMBEDDING_BACKOFF_BASE_SECONDS", 100.0),
            patch.object(mv, "EMBEDDING_BACKOFF_MAX_SECONDS", 3600.0),
            patch.object(mv, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.2),
        ):
            samples = [mv._compute_retry_delay(1) for _ in range(30)]
            self.assertTrue(all(80.0 <= s <= 120.0 for s in samples))

    async def test_migrate_table_mid_batch_db_drop_reconnects_and_persists_all_rows(self):
        claimed_rows = [
            {"id": i, "document": f"row {i}", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1}
            for i in range(1, 6)
        ]
        persisted_ids = []

        def conn1_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": 5}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                row_id = row_ids[0]
                if row_id == 1:
                    persisted_ids.append(row_id)
                    # Connection drops immediately after row 1 is persisted
                    conn1.closed = 2
                    return None
                raise RuntimeError("connection already closed")
            return None

        def conn2_handler(query, params):
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                persisted_ids.extend(row_ids)
                return None
            return None

        conn1 = FakeConnection(conn1_handler)
        conn2 = FakeConnection(conn2_handler)
        connect_mock = AsyncMock(side_effect=[conn1, conn2])
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))
        saved_statuses = []

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 1),
            patch.object(mv, "connect_db_with_retry", connect_mock),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 5)
        self.assertEqual(persisted_ids, [1, 2, 3, 4, 5])
        self.assertEqual(len(session.calls), 5)
        self.assertEqual(connect_mock.await_count, 2)
        self.assertEqual(conn2.close_count, 1)

    async def test_migrate_table_mid_write_db_drop_reconnects_and_retries_persist_once(self):
        claimed_rows = [
            {"id": 1, "document": "row 1", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 2, "document": "row 2", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
        ]
        persisted_ids = []

        def conn1_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": 2}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                row_id = row_ids[0]
                if row_id == 1:
                    persisted_ids.append(row_id)
                    return None
                # Connection drops mid-write on row 2
                conn1.closed = 2
                raise RuntimeError("server closed the connection unexpectedly")
            return None

        def conn2_handler(query, params):
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                persisted_ids.extend(row_ids)
                return None
            return None

        conn1 = FakeConnection(conn1_handler)
        conn2 = FakeConnection(conn2_handler)
        connect_mock = AsyncMock(side_effect=[conn1, conn2])
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 1),
            patch.object(mv, "connect_db_with_retry", connect_mock),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 2)
        self.assertEqual(persisted_ids, [1, 2])
        # Row 2 did not need a second Ollama call; persistence retried once on new connection
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(connect_mock.await_count, 2)
        self.assertEqual(conn2.close_count, 1)

    async def test_migrate_table_mid_batch_db_drop_aborts_without_wasting_ollama_calls(self):
        claimed_rows = [
            {"id": i, "document": f"row {i}", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1}
            for i in range(1, 6)
        ]
        persisted_ids = []

        def conn1_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": 5}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                persisted_ids.extend(row_ids)
                # Drop connection after row 1 finishes
                conn1.closed = 2
                return None
            return None

        conn1 = FakeConnection(conn1_handler)

        async def connect_then_fail(max_attempts=None):
            if connect_then_fail.calls == 0:
                connect_then_fail.calls += 1
                return conn1
            connect_then_fail.calls += 1
            raise RuntimeError("postgres unreachable")

        connect_then_fail.calls = 0
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))
        saved_statuses = []

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 1),
            patch.object(mv, "DB_RECONNECT_MAX_ATTEMPTS", 2),
            patch.object(mv, "connect_db_with_retry", side_effect=connect_then_fail),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 1)
        self.assertEqual(persisted_ids, [1])
        # Only row 1 called Ollama; zero remaining rows made wasted Ollama calls
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(saved_statuses[-1]["status"], "error")
        self.assertTrue(saved_statuses[-1]["details"]["aborted"])

    async def test_main_cycle_end_reports_degraded_when_failed_rows_remain(self):
        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query:
                return None
            if "AS total_count" in query:
                return {"total_count": 0, "due_count": 0, "failed_count": 3}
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

        self.assertEqual(saved_statuses[-1]["status"], "degraded")
        self.assertEqual(saved_statuses[-1]["details"]["failed_items"], 3)
        self.assertEqual(saved_statuses[-1]["items_remaining"], 0)

    async def test_migrate_table_circuit_breaker_trips_on_consecutive_404_and_writes_degraded(self):
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 7)
        ]
        released_rows = []
        retried_rows = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            if "SET embedding_status = 'retry'" in query and "embedding_attempts = %s" in query:
                released_rows.append((params[4], params[3]))  # (row_id, restored_attempts)
                return None
            if "SET embedding_status = %s" in query:
                retried_rows.append((params[4], params[0]))  # (row_id, next_status)
                return None
            return None

        conn = FakeConnection(db_handler)
        session = FakeHTTPSession(FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'))
        saved_statuses = []

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 1),
            patch.object(mv, "EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD", 3),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 0)
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(retried_rows, [(1, "retry"), (2, "retry"), (3, "retry")])
        self.assertEqual(released_rows, [(4, 0), (5, 0), (6, 0)])
        self.assertEqual(saved_statuses[-1]["status"], "degraded")
        self.assertIn("404", saved_statuses[-1]["last_error"])
        self.assertTrue(saved_statuses[-1]["details"]["circuit_breaker_tripped"])
        self.assertEqual(saved_statuses[-1]["details"]["released_in_batch"], 3)

    async def test_migrate_table_circuit_breaker_resets_on_success_and_ignores_empty_text(self):
        claimed_rows = [
            {"id": 1, "document": "row 1", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 2, "document": "row 2", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 3, "document": "   ", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 4, "document": "row 4", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 5, "document": "row 5", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 6, "document": "row 6", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
        ]

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            return None

        # Row 1 -> 404, Row 2 -> 404, Row 3 -> empty (no Ollama call), Row 4 -> 200 (resets counter),
        # Row 5 -> 404, Row 6 -> 404 (counter=2 < 3, does not trip)
        responses = iter([
            FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'),
            FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'),
            FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.9]]}),
            FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'),
            FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'),
        ])

        conn = FakeConnection(db_handler)
        session = FakeHTTPSession(lambda url, payload, timeout: next(responses))
        saved_statuses = []

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 1),
            patch.object(mv, "EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD", 3),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 1)
        self.assertEqual(len(session.calls), 5)
        self.assertEqual(saved_statuses[-1]["status"], "running")

    async def test_migrate_table_batches_commits_and_coalesces_redis_invalidation(self):
        for commit_batch_size, expected_embedding_commits in ((50, 2), (30, 4)):
            with self.subTest(commit_batch_size=commit_batch_size):
                mv._clear_table_schema_cache()
                mv._reset_redis_cooldown()
                mv.pending_dirty_search_categories.clear()
                claimed_rows = [
                    {
                        "id": i,
                        "document": f"row {i}",
                        "embedding_source_text": None,
                        "embedding_started_at": "100.0",
                        "embedding_attempts": 1,
                    }
                    for i in range(1, 101)
                ]

                def db_handler(query, params, rows=claimed_rows):
                    if "to_regclass" in query:
                        return {"to_regclass": "memory_agent"}
                    if "information_schema.columns" in query and "column_name=%s" in query:
                        return None
                    if "information_schema.columns" in query:
                        return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
                    if "SELECT COUNT(*) as count" in query:
                        return {"count": len(rows)}
                    if "WITH claimed AS" in query:
                        return rows
                    return None

                class _FakeRedis:
                    def __init__(self):
                        self.set_calls = []

                    def set(self, key, value):
                        self.set_calls.append((key, value))

                conn = FakeConnection(db_handler)
                fake_redis = _FakeRedis()
                session = FakeHTTPSession(
                    lambda url, payload, timeout: FakeHTTPResponse(
                        status=200,
                        json_data={"embeddings": [[0.1, 0.2] for _ in payload["input"]]},
                    )
                )

                with (
                    patch.object(mv, "CONCURRENCY", 4),
                    patch.object(mv, "COMMIT_BATCH_SIZE", commit_batch_size),
                    patch.object(mv, "redis_client", fake_redis),
                    patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
                    patch.object(mv, "save_status", side_effect=lambda s: None),
                    patch.object(mv.aiohttp, "ClientSession", return_value=session),
                ):
                    success_count = await mv.migrate_table("agent")

                self.assertEqual(success_count, 100)
                # 2 setup commits (ensure_tracking_columns + _claim_batch) + ceil(100 / commit_batch_size)
                self.assertEqual(conn.commit_count, 2 + expected_embedding_commits)
                self.assertEqual(len(fake_redis.set_calls), 1)
                self.assertEqual(fake_redis.set_calls[0][0], "memorex:search:gen:agent")

    async def test_migrate_table_skips_redis_invalidation_when_all_cas_checks_fail(self):
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"stale row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 11)
        ]

        class _ZeroRowcountCursor(FakeCursor):
            def execute(self, query, params=None):
                super().execute(query, params)
                self.rowcount = 0 if _embedding_update_row_ids(query, params) is not None else 1

        class _ZeroRowcountConnection(FakeConnection):
            def cursor(self):
                def _wrapped(query, params):
                    self.executed.append((query, params))
                    return self.handler(query, params)

                return _ZeroRowcountCursor(_wrapped)

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            return None

        class _FakeRedis:
            def __init__(self):
                self.set_calls = []

            def set(self, key, value):
                self.set_calls.append((key, value))

        conn = _ZeroRowcountConnection(db_handler)
        fake_redis = _FakeRedis()
        session = FakeHTTPSession(
            lambda url, payload, timeout: FakeHTTPResponse(
                status=200,
                json_data={"embeddings": [[0.1, 0.2] for _ in payload["input"]]},
            )
        )

        with (
            patch.object(mv, "CONCURRENCY", 2),
            patch.object(mv, "COMMIT_BATCH_SIZE", 50),
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 0)
        self.assertEqual(conn.commit_count, 3)  # ensure_tracking_columns + _claim_batch + 1 batch flush
        self.assertEqual(fake_redis.set_calls, [])

    async def test_migrate_table_preserves_stale_lease_fencing_in_batched_chunk(self):
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 11)
        ]
        stale_ids = {2, 5, 9}

        class _SelectiveRowcountCursor(FakeCursor):
            def execute(self, query, params=None):
                super().execute(query, params)
                row_ids = _embedding_update_row_ids(query, params)
                if row_ids is not None:
                    self.rowcount = sum(1 for rid in row_ids if rid not in stale_ids)
                else:
                    self.rowcount = 1

        class _SelectiveConnection(FakeConnection):
            def cursor(self):
                def _wrapped(query, params):
                    self.executed.append((query, params))
                    return self.handler(query, params)

                return _SelectiveRowcountCursor(_wrapped)

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            return None

        class _FakeRedis:
            def __init__(self):
                self.set_calls = []

            def set(self, key, value):
                self.set_calls.append((key, value))

        conn = _SelectiveConnection(db_handler)
        fake_redis = _FakeRedis()
        saved_statuses = []
        session = FakeHTTPSession(
            lambda url, payload, timeout: FakeHTTPResponse(
                status=200,
                json_data={"embeddings": [[0.1, 0.2] for _ in payload["input"]]},
            )
        )

        with (
            patch.object(mv, "CONCURRENCY", 2),
            patch.object(mv, "COMMIT_BATCH_SIZE", 50),
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 7)
        self.assertEqual(saved_statuses[-1]["items_processed"], 7)
        self.assertEqual(len(fake_redis.set_calls), 1)
        self.assertEqual(fake_redis.set_calls[0][0], "memorex:search:gen:agent")

    async def test_migrate_table_mid_chunk_db_drop_reconnects_and_retries_chunk(self):
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 7)
        ]
        conn1_attempted = []
        conn2_committed = []

        def conn1_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                conn1_attempted.extend(row_ids)
                if 3 in row_ids:
                    conn1.closed = 2
                    raise RuntimeError("server closed the connection unexpectedly")
                return None
            return None

        def conn2_handler(query, params):
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                conn2_committed.extend(row_ids)
                return None
            return None

        class _FakeRedis:
            def __init__(self):
                self.set_calls = []

            def set(self, key, value):
                self.set_calls.append((key, value))

        conn1 = FakeConnection(conn1_handler)
        conn2 = FakeConnection(conn2_handler)
        fake_redis = _FakeRedis()
        connect_mock = AsyncMock(side_effect=[conn1, conn2])
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 4),
            patch.object(mv, "EMBED_BATCH_SIZE", 1),
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "connect_db_with_retry", connect_mock),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 6)
        self.assertEqual(conn1_attempted, [1, 2, 3, 4])
        self.assertEqual(conn1.savepoint_events, [])
        self.assertEqual(conn2_committed, [1, 2, 3, 4, 5, 6])
        self.assertEqual(conn2.commit_count, 2)  # chunk 1 (4 rows) + chunk 2 (2 rows)
        self.assertEqual(connect_mock.await_count, 2)
        self.assertEqual(len(session.calls), 6)
        self.assertEqual(len(fake_redis.set_calls), 1)
        self.assertEqual(fake_redis.set_calls[0][0], "memorex:search:gen:agent")

    async def test_migrate_table_circuit_breaker_flushes_buffered_rows_and_invalidates_once(self):
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 7)
        ]

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            return None

        class _FakeRedis:
            def __init__(self):
                self.set_calls = []

            def set(self, key, value):
                self.set_calls.append((key, value))

        # Rows 1-2 succeed (buffered, < COMMIT_BATCH_SIZE=50), rows 3-5 fail with 404 (trip circuit breaker),
        # row 6 is released without calling Ollama.
        responses = iter([
            FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}),
            FakeHTTPResponse(status=200, json_data={"embeddings": [[0.3, 0.4]]}),
            FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'),
            FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'),
            FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'),
        ])

        conn = FakeConnection(db_handler)
        fake_redis = _FakeRedis()
        saved_statuses = []
        session = FakeHTTPSession(lambda url, payload, timeout: next(responses))

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 50),
            patch.object(mv, "EMBED_BATCH_SIZE", 1),
            patch.object(mv, "EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD", 3),
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 2)
        self.assertEqual(len(session.calls), 5)
        self.assertEqual(saved_statuses[-1]["status"], "degraded")
        self.assertTrue(saved_statuses[-1]["details"]["circuit_breaker_tripped"])
        self.assertEqual(len(fake_redis.set_calls), 1)
        self.assertEqual(fake_redis.set_calls[0][0], "memorex:search:gen:agent")

    async def test_migrate_table_savepoint_isolates_single_row_data_error_in_50_row_batch(self):
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 51)
        ]
        row_states = {row["id"]: "processing" for row in claimed_rows}
        staged_updates = {}
        update_attempts_per_row = {}
        retry_transitions = []
        batch_commits = 0

        def db_handler(query, params):
            nonlocal batch_commits
            normalized = " ".join(query.strip().split())
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            if _is_bulk_embedding_update(query):
                if 25 in params[2]:
                    raise mv.psycopg2.DataError("invalid input syntax for type vector")
                for rid in params[2]:
                    staged_updates[rid] = "done"
                return None
            if _is_single_embedding_update(query):
                row_id = params[2]
                update_attempts_per_row[row_id] = update_attempts_per_row.get(row_id, 0) + 1
                if row_id == 25:
                    raise mv.psycopg2.DataError("invalid input syntax for type vector")
                staged_updates[row_id] = "done"
                return None
            if normalized.upper().startswith("ROLLBACK TO SAVEPOINT"):
                staged_updates.pop(25, None)
                return None
            if "SET embedding_status = %s" in query:
                next_status, err_msg, retry_after, _now_str, row_id, _started, _attempts = params
                retry_transitions.append((row_id, next_status, err_msg, retry_after))
                row_states[row_id] = next_status
                return None
            return None

        class _TrackingConnection(FakeConnection):
            def commit(self):
                nonlocal batch_commits
                if staged_updates:
                    batch_commits += 1
                    row_states.update(staged_updates)
                    staged_updates.clear()
                super().commit()

        class _FakeRedis:
            def __init__(self):
                self.set_calls = []

            def set(self, key, value):
                self.set_calls.append((key, value))

        conn = _TrackingConnection(db_handler)
        fake_redis = _FakeRedis()
        session = FakeHTTPSession(
            lambda url, payload, timeout: FakeHTTPResponse(
                status=200,
                json_data={"embeddings": [[0.1, 0.2] for _ in payload["input"]]},
            )
        )

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 50),
            patch.object(mv, "EMBEDDING_MAX_ATTEMPTS", 12),
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 49)
        self.assertEqual(batch_commits, 1)
        # Bulk UPDATE failed and rolled back once before per-row savepoint fallback.
        self.assertEqual(conn.rollback_count, 1)
        # Rows 1..24 were executed exactly once (never rolled back or re-executed).
        self.assertEqual(update_attempts_per_row, {i: 1 for i in range(1, 51)})
        # Only row 25's savepoint (index 24) was rolled back.
        rolled_back = [name for action, name in conn.savepoint_events if action == "rollback_to"]
        self.assertEqual(rolled_back, ["embed_row_24"])
        self.assertEqual(conn.savepoints, [])
        # Row 25 transitioned via _update_row_retry to retry with backoff; zero rows remain in processing.
        self.assertEqual(len(retry_transitions), 1)
        row_id, next_status, err_msg, retry_after = retry_transitions[0]
        self.assertEqual(row_id, 25)
        self.assertEqual(next_status, "retry")
        self.assertIn("invalid input syntax for type vector", err_msg)
        self.assertIsNotNone(retry_after)
        self.assertEqual(sum(1 for st in row_states.values() if st == "processing"), 0)
        self.assertEqual(sum(1 for st in row_states.values() if st == "done"), 49)
        self.assertEqual(row_states[25], "retry")
        self.assertEqual(len(fake_redis.set_calls), 1)

    async def test_batch_write_buffer_marks_failed_with_cooldown_at_max_attempts(self):
        retry_transitions = []

        def db_handler(query, params):
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None and 2 in row_ids:
                raise mv.psycopg2.DataError("vector dimension mismatch")
            if "SET embedding_status = %s" in query:
                retry_transitions.append(params)
            return None

        conn = FakeConnection(db_handler)
        db_lock = asyncio.Lock()
        buf = mv._BatchWriteBuffer("memory_agent", 2)

        with (
            patch.object(mv, "EMBEDDING_MAX_ATTEMPTS", 5),
            patch.object(mv, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0),
        ):
            await buf.enqueue(conn, db_lock, ("[0.1,0.2]", "100.0", 1, "90.0", 1))
            await buf.enqueue(conn, db_lock, ("[0.1,0.2]", "100.0", 2, "90.0", 5))

        self.assertEqual(buf.committed_count, 1)
        self.assertEqual(len(retry_transitions), 1)
        next_status, err_msg, retry_after, _now_str, row_id, _started, attempts = retry_transitions[0]
        self.assertEqual(row_id, 2)
        self.assertEqual(attempts, 5)
        self.assertEqual(next_status, "failed")
        self.assertIn("vector dimension mismatch", err_msg)
        self.assertGreater(float(retry_after), 0.0)

    async def test_migrate_table_mid_chunk_operational_error_aborts_and_reconnects(self):
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 5)
        ]
        conn1_attempted = []
        conn2_committed = []

        def conn1_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                conn1_attempted.extend(row_ids)
                if 3 in row_ids:
                    raise mv.psycopg2.OperationalError("SSL connection has been closed unexpectedly")
            return None

        def conn2_handler(query, params):
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                conn2_committed.extend(row_ids)
            return None

        conn1 = FakeConnection(conn1_handler)
        conn2 = FakeConnection(conn2_handler)
        connect_mock = AsyncMock(side_effect=[conn1, conn2])
        session = FakeHTTPSession(
            lambda url, payload, timeout: FakeHTTPResponse(
                status=200,
                json_data={"embeddings": [[0.1, 0.2] for _ in payload["input"]]},
            )
        )

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 4),
            patch.object(mv, "connect_db_with_retry", connect_mock),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 4)
        self.assertEqual(conn1_attempted, [1, 2, 3, 4])
        self.assertEqual(conn1.rollback_count, 1)
        # OperationalError aborted the chunk immediately without entering per-row savepoint fallback.
        self.assertEqual(conn1.savepoint_events, [])
        self.assertEqual(conn2_committed, [1, 2, 3, 4])
        self.assertEqual(conn2.commit_count, 1)
        self.assertEqual(connect_mock.await_count, 2)

    def test_write_row_embeddings_batch_rollback_to_savepoint_error_aborts_transaction(self):
        def handler(query, params):
            if _embedding_update_row_ids(query, params) is not None:
                raise mv.psycopg2.DataError("bad data")
            if "ROLLBACK TO SAVEPOINT" in query:
                raise RuntimeError("savepoint rollback failed")
            return None

        conn = FakeConnection(handler)
        updates = [("[0.1]", "100.0", 1, "90.0", 1)]
        with self.assertRaises(RuntimeError):
            mv._write_row_embeddings_batch(conn, "memory_agent", updates)

        self.assertEqual(conn.commit_count, 0)
        # 1 rollback from failed bulk UPDATE + 1 rollback when savepoint rollback fails in fallback.
        self.assertEqual(conn.rollback_count, 2)

    async def test_write_row_embeddings_batch_happy_path_single_bulk_update_zero_savepoints(self):
        conn = FakeConnection(lambda query, params: None)
        updates = [
            (f"[0.{i},0.1]", "200.0", i, "100.0", 1)
            for i in range(1, 51)
        ]

        updated_count, failed_rows = mv._write_row_embeddings_batch(conn, "memory_agent", updates)

        self.assertEqual(updated_count, 50)
        self.assertEqual(failed_rows, [])
        # Regression check: happy-path 50-row flush must issue exactly 1 UPDATE, 0 savepoints, 1 commit.
        self.assertEqual(len(conn.executed), 1)
        self.assertEqual(conn.savepoint_events, [])
        self.assertEqual(conn.commit_count, 1)
        self.assertEqual(conn.rollback_count, 0)

        query, params = conn.executed[0]
        self.assertTrue(_is_bulk_embedding_update(query))
        self.assertIn("%s::vector[]", query)
        self.assertIn("%s::text[]", query)
        self.assertIn("%s::integer[]", query)
        self.assertIn("t.id = v.id", query)
        self.assertIn("t.embedding_status = 'processing'", query)
        self.assertIn("t.embedding_started_at = v.embedding_started_at", query)
        self.assertIn("t.embedding_attempts = v.embedding_attempts", query)
        self.assertEqual(len(params), 5)
        self.assertEqual(params[2], list(range(1, 51)))

        # Full 1,000-row claim buffered in 50-row chunks issues exactly 20 UPDATE statements and 0 savepoints.
        conn_1k = FakeConnection(lambda query, params: None)
        db_lock = asyncio.Lock()
        buf = mv._BatchWriteBuffer("memory_agent", 50)
        for i in range(1, 1001):
            await buf.enqueue(conn_1k, db_lock, (f"[0.{i}]", "200.0", i, "100.0", 1))
        await buf.flush(conn_1k, db_lock)
        self.assertEqual(buf.committed_count, 1000)
        self.assertEqual(len(conn_1k.executed), 20)
        self.assertEqual(conn_1k.savepoint_events, [])
        self.assertEqual(conn_1k.commit_count, 20)

    def test_write_row_embeddings_batch_empty_and_over_64_rows(self):
        empty_conn = FakeConnection(lambda query, params: None)
        self.assertEqual(mv._write_row_embeddings_batch(empty_conn, "memory_agent", []), (0, []))
        self.assertEqual(empty_conn.executed, [])
        self.assertEqual(empty_conn.commit_count, 0)
        self.assertEqual(empty_conn.rollback_count, 0)

        large_conn = FakeConnection(lambda query, params: None)
        updates = [(f"[0.{i}]", "200.0", i, "100.0", 1) for i in range(1, 81)]
        updated_count, failed_rows = mv._write_row_embeddings_batch(large_conn, "memory_agent", updates)
        self.assertEqual(updated_count, 80)
        self.assertEqual(failed_rows, [])
        self.assertEqual(len(large_conn.executed), 1)
        self.assertEqual(large_conn.savepoint_events, [])
        self.assertEqual(large_conn.commit_count, 1)

    def test_write_row_embeddings_batch_connection_error_skips_per_row_fallback(self):
        for err_cls in (mv.psycopg2.OperationalError, mv.psycopg2.InterfaceError):
            with self.subTest(err_cls=err_cls.__name__):
                def handler(query, params, cls=err_cls):
                    if _is_bulk_embedding_update(query):
                        raise cls("connection lost")
                    return None

                conn = FakeConnection(handler)
                updates = [("[0.1]", "200.0", 1, "100.0", 1), ("[0.2]", "200.0", 2, "100.0", 1)]
                with self.assertRaises(err_cls):
                    mv._write_row_embeddings_batch(conn, "memory_agent", updates)

                self.assertEqual(len(conn.executed), 1)
                self.assertEqual(conn.savepoint_events, [])
                self.assertEqual(conn.commit_count, 0)
                self.assertEqual(conn.rollback_count, 1)

    async def test_migrate_table_cancelled_error_flushes_buffered_embeddings_and_invalidates_cache(self):
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 6)
        ]
        committed_ids = []
        staged_ids = []
        row3_entered = asyncio.Event()

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                staged_ids.extend(row_ids)
            return None

        class _TrackingConn(FakeConnection):
            def commit(self):
                committed_ids.extend(staged_ids)
                staged_ids.clear()
                super().commit()

        class _FakeRedis:
            def __init__(self):
                self.set_calls = []

            def set(self, key, value):
                self.set_calls.append((key, value))

        async def slow_get_embedding(session, text):
            if text == "row 3":
                row3_entered.set()
                await asyncio.sleep(10)
            return [0.1, 0.2]

        conn = _TrackingConn(db_handler)
        fake_redis = _FakeRedis()
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 50),
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "get_embedding", side_effect=slow_get_embedding),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            task = asyncio.create_task(mv.migrate_table("agent"))
            await asyncio.wait_for(row3_entered.wait(), timeout=2.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        # Rows 1 and 2 were buffered before cancellation and flushed in finally.
        self.assertEqual(committed_ids, [1, 2])
        self.assertEqual(len(fake_redis.set_calls), 1)
        self.assertEqual(fake_redis.set_calls[0][0], "memorex:search:gen:agent")
        self.assertEqual(conn.close_count, 1)

    async def test_migrate_table_shutdown_flush_respects_bounded_timeout(self):
        claimed_rows = [
            {
                "id": 1,
                "document": "row 1",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            },
            {
                "id": 2,
                "document": "row 2",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            },
        ]
        row2_entered = asyncio.Event()

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            return None

        async def slow_get_embedding(session, text):
            if text == "row 2":
                row2_entered.set()
                await asyncio.sleep(10)
            return [0.1, 0.2]

        async def stalled_flush(self, conn, db_lock):
            await asyncio.sleep(10)
            return 0

        conn = FakeConnection(db_handler)
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 50),
            patch.object(mv, "SHUTDOWN_FLUSH_TIMEOUT_SECONDS", 0.05),
            patch.object(mv, "get_embedding", side_effect=slow_get_embedding),
            patch.object(mv._BatchWriteBuffer, "flush", stalled_flush),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            task = asyncio.create_task(mv.migrate_table("agent"))
            await asyncio.wait_for(row2_entered.wait(), timeout=2.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2.0)

        self.assertEqual(conn.close_count, 1)

    async def test_main_sigterm_and_sigint_drain_release_flush_and_exit_cleanly(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig.name):
                mv._clear_table_schema_cache()
                mv._reset_redis_cooldown()
                mv.pending_dirty_search_categories.clear()
                claimed_rows = [
                    {
                        "id": i,
                        "document": f"row {i}",
                        "embedding_source_text": None,
                        "embedding_started_at": "100.0",
                        "embedding_attempts": 1,
                    }
                    for i in range(1, 6)
                ]
                committed_ids = []
                staged_ids = []
                released_rows = []
                embedded_docs = []

                def db_handler(query, params, rows=claimed_rows):
                    if "to_regclass" in query:
                        return {"to_regclass": "memory_agent"}
                    if "information_schema.columns" in query and "column_name=%s" in query:
                        return None
                    if "information_schema.columns" in query:
                        return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
                    if "SELECT COUNT(*) as count" in query:
                        return {"count": len(rows)}
                    if "WITH claimed AS" in query:
                        return rows
                    row_ids = _embedding_update_row_ids(query, params)
                    if row_ids is not None:
                        staged_ids.extend(row_ids)
                    if "SET embedding_status = 'retry'" in query and "embedding_attempts = %s" in query:
                        released_rows.append((params[4], params[3]))  # (row_id, restored_attempts)
                    return None

                class _TrackingConn(FakeConnection):
                    def commit(self):
                        committed_ids.extend(staged_ids)
                        staged_ids.clear()
                        super().commit()

                class _FakeRedis:
                    def __init__(self):
                        self.set_calls = []

                    def set(self, key, value):
                        self.set_calls.append((key, value))

                async def trigger_signal_on_row_2(session, text):
                    embedded_docs.append(text)
                    if text == "row 2":
                        signal.raise_signal(sig)
                        await asyncio.sleep(0.01)
                    return [0.1, 0.2]

                conn = _TrackingConn(db_handler)
                fake_redis = _FakeRedis()
                session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))

                with (
                    patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent,emails"}),
                    patch.object(mv, "CONCURRENCY", 1),
                    patch.object(mv, "COMMIT_BATCH_SIZE", 50),
                    patch.object(mv, "redis_client", fake_redis),
                    patch.object(mv, "get_embedding", side_effect=trigger_signal_on_row_2),
                    patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
                    patch.object(mv, "save_status", side_effect=lambda s: None),
                    patch.object(mv.aiohttp, "ClientSession", return_value=session),
                ):
                    await asyncio.wait_for(mv.main(), timeout=5.0)

                # Rows 1 and 2 completed in-flight and were flushed; rows 3..5 were released without embedding.
                self.assertEqual(embedded_docs, ["row 1", "row 2"])
                self.assertEqual(committed_ids, [1, 2])
                self.assertEqual(released_rows, [(3, 0), (4, 0), (5, 0)])
                self.assertEqual(len(fake_redis.set_calls), 1)
                self.assertEqual(fake_redis.set_calls[0][0], "memorex:search:gen:agent")
                self.assertEqual(conn.close_count, 1)

    def test_polling_queries_include_partial_index_predicate_guard(self):
        expected_guard = "(embedding IS NULL OR embedding_status IS NULL OR LOWER(embedding_status) <> 'done')"

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query:
                return {"column_name": "needs_enrichment"}
            if "SELECT COUNT(*) as count" in query:
                return {"count": 0, "total_count": 0, "due_count": 0, "failed_count": 0}
            if "WITH claimed AS" in query:
                return []
            if "AS total_count" in query:
                return {"total_count": 0, "due_count": 0, "failed_count": 0}
            return None

        conn = FakeConnection(db_handler)
        enrichment_filter = "AND (needs_enrichment IS NULL OR LOWER(needs_enrichment) NOT IN ('true', '1', 'yes'))"

        mv._count_todo(conn, "memory_agent", enrichment_filter)
        mv._claim_batch(conn, "memory_agent", enrichment_filter, 10, "1000.0")
        mv._check_remaining_work(conn, ["agent"])

        count_sqls = [q for q, _ in conn.executed if "SELECT COUNT(*) as count" in q]
        claim_sqls = [q for q, _ in conn.executed if "WITH claimed AS" in q]
        remaining_sqls = [q for q, _ in conn.executed if "AS total_count" in q and "SELECT COUNT(*) as count" not in q]

        self.assertEqual(len(count_sqls), 1)
        self.assertEqual(len(claim_sqls), 1)
        self.assertEqual(len(remaining_sqls), 1)

        for sql in count_sqls + claim_sqls + remaining_sqls:
            self.assertIn(expected_guard, sql)
            self.assertIn("LOWER(embedding_status) NOT IN ('processing', 'failed')", sql)
            self.assertIn("LOWER(embedding_status) IN ('pending', 'retry')", sql)
            self.assertIn("LOWER(embedding_status) IS NULL", sql)
            self.assertIn("LOWER(embedding_status) = 'processing'", sql)
            self.assertIn("LOWER(embedding_status) = 'failed'", sql)
            self.assertIn(mv._AVAILABLE_DUE_SQL, sql)

    async def test_idle_cycle_runs_at_most_one_queue_query_per_table(self):
        cycle_conns = []
        saved_statuses = []
        sleep_calls = []

        def make_conn():
            def db_handler(query, params):
                if "to_regclass" in query:
                    return {"to_regclass": params[0].split(".", 1)[-1]}
                if "information_schema.columns" in query and "column_name=%s" in query:
                    return {"column_name": "needs_enrichment"}
                if "information_schema.columns" in query:
                    cols = list(mv.INTERNAL_CONTROL_COLUMNS) + ["needs_enrichment"]
                    return [{"column_name": c} for c in cols]
                if "SELECT COUNT(*) as count" in query:
                    return {"count": 0, "total_count": 0, "due_count": 0, "failed_count": 0}
                if "AS total_count" in query:
                    raise AssertionError("Idle cycle must not run redundant _check_remaining_work query")
                return None

            conn = FakeConnection(db_handler)
            cycle_conns.append(conn)
            return conn

        class _StopLoop(Exception):
            pass

        cold_query_count = 0

        async def fake_sleep(seconds):
            nonlocal cold_query_count
            sleep_calls.append(seconds)
            if len(sleep_calls) == 1:
                cold_query_count = len(cycle_conns[0].executed)
            if len(sleep_calls) >= 2:
                raise _StopLoop()

        async def fake_connect():
            return make_conn()

        with (
            patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent,emails,documents,obsidian,code"}),
            patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.asyncio, "sleep", side_effect=fake_sleep),
        ):
            with self.assertRaises(_StopLoop):
                await mv.main()

        self.assertEqual(len(cycle_conns), 1)
        shared_conn = cycle_conns[0]
        self.assertEqual(shared_conn.close_count, 1)
        warm_queries = shared_conn.executed[cold_query_count:]
        # Warm idle cycle over 5 tables executes exactly 5 indexed queue queries total (1 per table).
        self.assertEqual(len(warm_queries), 5)
        self.assertTrue(all("SELECT COUNT(*) as count" in q for q, _ in warm_queries))
        self.assertTrue(all(mv._QUEUE_INDEX_PREDICATE_SQL in q for q, _ in warm_queries))
        self.assertEqual(sleep_calls, [60, 60])
        self.assertEqual(saved_statuses[-1]["status"], "idle")

    async def test_mixed_cycle_rechecks_only_active_tables_and_preserves_non_due_status(self):
        rechecked_tables = []
        saved_statuses = []
        sleep_calls = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": params[0].split(".", 1)[-1]}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return {"column_name": "needs_enrichment"}
            if "information_schema.columns" in query:
                cols = list(mv.INTERNAL_CONTROL_COLUMNS) + ["needs_enrichment"]
                return [{"column_name": c} for c in cols]
            if "SELECT COUNT(*) as count" in query:
                if "FROM memory_agent" in query:
                    return {"count": 1, "total_count": 1, "due_count": 0, "failed_count": 0}
                if "FROM memory_emails" in query:
                    return {"count": 2, "total_count": 0, "due_count": 0, "failed_count": 2}
                if "FROM memory_documents" in query:
                    return {"count": 1, "total_count": 1, "due_count": 1, "failed_count": 0}
                return {"count": 0, "total_count": 0, "due_count": 0, "failed_count": 0}
            if "WITH claimed AS" in query:
                return [
                    {
                        "id": 7,
                        "document": "doc to embed",
                        "embedding_source_text": None,
                        "embedding_started_at": "100.0",
                        "embedding_attempts": 1,
                    }
                ]
            if "AS total_count" in query:
                for cat in ("agent", "emails", "documents", "obsidian", "code"):
                    if f"FROM memory_{cat}" in query:
                        rechecked_tables.append(f"memory_{cat}")
                return {"total_count": 0, "due_count": 0, "failed_count": 0}
            return None

        conn = FakeConnection(db_handler)
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embedding": [0.1, 0.2]}))

        class _StopLoop(Exception):
            pass

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)
            raise _StopLoop()

        with (
            patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent,emails,documents,obsidian,code"}),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
            patch.object(mv.asyncio, "sleep", side_effect=fake_sleep),
        ):
            with self.assertRaises(_StopLoop):
                await mv.main()

        # Only memory_documents had due work, so only it is re-checked in _check_remaining_work.
        self.assertEqual(rechecked_tables, ["memory_documents"])
        # Active processing in agent (any_left=True, due_left=False) + 2 failed in emails -> degraded + 30s sleep.
        self.assertEqual(sleep_calls, [30])
        self.assertEqual(saved_statuses[-1]["status"], "degraded")
        self.assertEqual(saved_statuses[-1]["details"]["failed_items"], 2)

    async def test_migrate_table_1000_row_shutdown_flushes_before_bulk_release(self):
        mv._clear_table_schema_cache()
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1 + (i % 3),
            }
            for i in range(1, 1001)
        ]
        shutdown_event = asyncio.Event()
        staged_embed_ids = []
        staged_releases = []
        committed_embed_ids = []
        committed_releases = []
        timeline = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                staged_embed_ids.extend(row_ids)
            if "SET embedding_status = 'retry'" in query and "embedding_attempts = %s" in query:
                # params: (failure_message, retry_after, now_str, restored_attempts, row_id, started, attempts)
                staged_releases.append((params[4], params[3], params[0], params[1], params[2]))
            return None

        class _TimelineConn(FakeConnection):
            def commit(self):
                if staged_embed_ids:
                    committed_embed_ids.extend(staged_embed_ids)
                    timeline.append(("embed_commit", len(staged_embed_ids)))
                    staged_embed_ids.clear()
                if staged_releases:
                    committed_releases.extend(staged_releases)
                    timeline.append(("release_commit", len(staged_releases)))
                    staged_releases.clear()
                super().commit()

        class _FakeRedis:
            def set(self, key, value):
                timeline.append(("cache_invalidate", key))

        async def embed_until_row_49(session, text):
            if text == "row 49":
                shutdown_event.set()
            return [0.1, 0.2]

        conn = _TimelineConn(db_handler)
        fake_redis = _FakeRedis()
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}))

        with (
            patch.object(mv, "BATCH_SIZE", 1000),
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 50),
            patch.object(mv, "RELEASE_BATCH_SIZE", 1000),
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "get_embedding", side_effect=embed_until_row_49),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent", shutdown_event=shutdown_event)

        self.assertEqual(success_count, 49)
        self.assertEqual(committed_embed_ids, list(range(1, 50)))
        self.assertEqual(len(committed_releases), 951)
        expected_released = [(i, (1 + (i % 3)) - 1) for i in range(50, 1001)]
        self.assertEqual([(r[0], r[1]) for r in committed_releases], expected_released)
        for _, _, msg, retry_after, finished_at in committed_releases:
            self.assertEqual(msg, "Worker shutdown requested")
            self.assertAlmostEqual(float(retry_after) - float(finished_at), 0.0, places=6)

        # Flush + cache invalidation must occur strictly before bulk release, and release must be O(1) commits.
        self.assertEqual(
            timeline,
            [
                ("embed_commit", 49),
                ("cache_invalidate", "memorex:search:gen:agent"),
                ("release_commit", 951),
            ],
        )

    async def test_migrate_table_1000_row_circuit_breaker_flushes_before_bulk_release(self):
        mv._clear_table_schema_cache()
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1 + (i % 4),
            }
            for i in range(1, 1001)
        ]
        staged_embed_ids = []
        staged_releases = []
        committed_embed_ids = []
        committed_releases = []
        timeline = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                staged_embed_ids.extend(row_ids)
            if "SET embedding_status = 'retry'" in query and "embedding_attempts = %s" in query:
                staged_releases.append((params[4], params[3], params[0], params[1], params[2]))
            return None

        class _TimelineConn(FakeConnection):
            def commit(self):
                if staged_embed_ids:
                    committed_embed_ids.extend(staged_embed_ids)
                    timeline.append(("embed_commit", len(staged_embed_ids)))
                    staged_embed_ids.clear()
                if staged_releases:
                    committed_releases.extend(staged_releases)
                    timeline.append(("release_commit", len(staged_releases)))
                    staged_releases.clear()
                super().commit()

        class _FakeRedis:
            def set(self, key, value):
                timeline.append(("cache_invalidate", key))

        responses = iter(
            [FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2]]}) for _ in range(10)]
            + [FakeHTTPResponse(status=404, text_data='{"error":"model not found"}') for _ in range(3)]
        )
        conn = _TimelineConn(db_handler)
        fake_redis = _FakeRedis()
        saved_statuses = []
        session = FakeHTTPSession(lambda url, payload, timeout: next(responses))

        with (
            patch.object(mv, "BATCH_SIZE", 1000),
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "COMMIT_BATCH_SIZE", 50),
            patch.object(mv, "RELEASE_BATCH_SIZE", 1000),
            patch.object(mv, "EMBED_BATCH_SIZE", 1),
            patch.object(mv, "EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD", 3),
            patch.object(mv, "EMBEDDING_CIRCUIT_BREAKER_RELEASE_DELAY_SECONDS", 30.0),
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 10)
        self.assertEqual(len(session.calls), 13)
        self.assertEqual(committed_embed_ids, list(range(1, 11)))
        self.assertEqual(len(committed_releases), 987)
        expected_released = [(i, (1 + (i % 4)) - 1) for i in range(14, 1001)]
        self.assertEqual([(r[0], r[1]) for r in committed_releases], expected_released)
        for _, _, msg, retry_after, finished_at in committed_releases:
            self.assertIn("404", msg)
            self.assertAlmostEqual(float(retry_after) - float(finished_at), 30.0, places=6)

        self.assertEqual(
            timeline,
            [
                ("embed_commit", 10),
                ("cache_invalidate", "memorex:search:gen:agent"),
                ("release_commit", 987),
            ],
        )
        self.assertEqual(saved_statuses[-1]["status"], "degraded")
        self.assertTrue(saved_statuses[-1]["details"]["circuit_breaker_tripped"])
        self.assertEqual(saved_statuses[-1]["details"]["released_in_batch"], 987)

    async def test_release_unprocessed_rows_respects_chunk_size_and_lease_guard(self):
        rows = [
            {"id": 1, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 2, "embedding_started_at": "100.0", "embedding_attempts": 3},
            {"id": 3, "embedding_started_at": "100.0", "embedding_attempts": 2},  # stale lease -> rowcount 0
            {"id": 4, "embedding_started_at": "100.0", "embedding_attempts": 0},
            {"id": 5, "embedding_started_at": "100.0", "embedding_attempts": 5},
        ]
        seen_params = []

        class _LeaseAwareCursor(FakeCursor):
            def execute(self, query, params=None):
                super().execute(query, params)
                if "SET embedding_status = 'retry'" in query:
                    seen_params.append(params)
                    self.rowcount = 0 if params[4] == 3 else 1

        class _LeaseAwareConn(FakeConnection):
            def cursor(self):
                def _wrapped(query, params):
                    self.executed.append((query, params))
                    return self.handler(query, params)

                return _LeaseAwareCursor(_wrapped, conn=self)

        conn = _LeaseAwareConn(lambda query, params: None)
        holder = mv._ConnectionHolder(conn)
        breaker = mv._BatchCircuitBreaker(3)
        breaker.tripped = True
        breaker.trigger_error = "provider 404"

        released = await mv._release_unprocessed_rows(
            "memory_agent",
            rows,
            holder,
            asyncio.Lock(),
            breaker,
            chunk_size=2,
        )

        self.assertEqual(released, 4)
        self.assertEqual(breaker.released_count, 4)
        self.assertEqual(conn.commit_count, 3)  # chunks of 2, 2, 1
        self.assertEqual([(p[4], p[3], p[6]) for p in seen_params], [(1, 0, 1), (2, 2, 3), (3, 1, 2), (4, 0, 0), (5, 4, 5)])

    def test_average_embeddings_rejects_zero_norm_and_non_finite(self):
        self.assertEqual(mv.average_embeddings([]), [])
        self.assertEqual(mv.average_embeddings([[]]), [])
        self.assertEqual(mv.average_embeddings([[0.0, 0.0, 0.0]]), [])
        self.assertEqual(mv.average_embeddings([[1.0, 0.0], [-1.0, 0.0]]), [])
        self.assertEqual(mv.average_embeddings([[float("nan"), 1.0]]), [])
        self.assertEqual(mv.average_embeddings([[float("inf"), 1.0]]), [])
        self.assertEqual(mv.average_embeddings([[float("-inf"), 1.0]]), [])
        self.assertEqual(mv.average_embeddings([[1.0, 0.0], [float("nan"), 0.0]]), [])
        self.assertEqual(mv.average_embeddings([[1e200, 1e200]]), [])
        self.assertEqual(mv.average_embeddings([[1e308, 0.0], [1e308, 0.0]]), [])

        self.assertEqual(mv.average_embeddings([[3.0, 4.0]]), [3.0, 4.0])
        avg = mv.average_embeddings([[1.0, 0.0], [0.0, 1.0]])
        self.assertEqual(len(avg), 2)
        self.assertAlmostEqual(avg[0], math.sqrt(0.5), places=6)
        self.assertAlmostEqual(avg[1], math.sqrt(0.5), places=6)

    async def test_get_embedding_rejects_zero_norm_and_non_finite_provider_vectors(self):
        for bad_embedding in ([0.0, 0.0], [float("nan"), 1.0], [float("inf"), 0.0]):
            session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embeddings": [bad_embedding]}))
            with self.assertRaises(mv.TransientEmbeddingError):
                await mv.get_embedding(session, "hello world")

    async def test_migrate_table_packs_100_single_chunk_rows_into_bounded_embed_requests(self):
        for embed_batch_size in (64, 16):
            with self.subTest(embed_batch_size=embed_batch_size):
                mv._clear_table_schema_cache()
                mv._clear_ollama_embed_capability_cache()
                claimed_rows = [
                    {
                        "id": i,
                        "document": f"short doc {i}",
                        "embedding_source_text": None,
                        "embedding_started_at": "100.0",
                        "embedding_attempts": 1,
                    }
                    for i in range(1, 101)
                ]
                persisted_embeddings = {}

                def db_handler(query, params, rows=claimed_rows, persisted=persisted_embeddings):
                    if "to_regclass" in query:
                        return {"to_regclass": "memory_agent"}
                    if "information_schema.columns" in query and "column_name=%s" in query:
                        return None
                    if "information_schema.columns" in query:
                        return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
                    if "SELECT COUNT(*) as count" in query:
                        return {"count": len(rows)}
                    if "WITH claimed AS" in query:
                        return rows
                    if _is_bulk_embedding_update(query):
                        for emb_str, row_id in zip(params[0], params[2]):
                            persisted[row_id] = emb_str
                    elif _is_single_embedding_update(query):
                        persisted[params[2]] = params[0]
                    return None

                def embed_handler(url, payload, timeout):
                    self.assertTrue(url.endswith("/api/embed"))
                    inputs = payload["input"]
                    self.assertLessEqual(len(inputs), embed_batch_size)
                    embeddings = []
                    for text in inputs:
                        idx = int(text.rsplit(" ", 1)[1])
                        embeddings.append([float(idx), 1.0])
                    return FakeHTTPResponse(status=200, json_data={"embeddings": embeddings})

                conn = FakeConnection(db_handler)
                session = FakeHTTPSession(embed_handler)
                saved_statuses = []

                with (
                    patch.object(mv, "BATCH_SIZE", 1000),
                    patch.object(mv, "CONCURRENCY", 1),
                    patch.object(mv, "EMBED_BATCH_SIZE", embed_batch_size),
                    patch.object(mv, "COMMIT_BATCH_SIZE", 50),
                    patch.object(mv, "STATUS_UPDATE_EVERY", 25),
                    patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
                    patch.object(mv, "save_status", side_effect=saved_statuses.append),
                    patch.object(mv.aiohttp, "ClientSession", return_value=session),
                ):
                    success_count = await mv.migrate_table("agent")

                expected_requests = math.ceil(100 / embed_batch_size)
                self.assertEqual(success_count, 100)
                # Regression assertion: must pack into ceil(100 / EMBED_BATCH_SIZE) requests, not 100.
                self.assertEqual(len(session.calls), expected_requests)
                self.assertEqual(len(persisted_embeddings), 100)
                for i in range(1, 101):
                    self.assertEqual(persisted_embeddings[i], f"[{float(i)},1.0]")

                progress_completed = [
                    s["details"]["completed_in_batch"]
                    for s in saved_statuses
                    if isinstance(s.get("details"), dict) and "completed_in_batch" in s["details"]
                ]
                self.assertIn(100, progress_completed)
                self.assertTrue(any(0 < c < 100 for c in progress_completed))

    async def test_migrate_table_mixed_single_multi_chunk_oversized_and_empty_rows(self):
        claimed_rows = [
            {"id": 1, "document": "single-1", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 2, "document": "multi-2", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 3, "document": "   ", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 4, "document": "single-4", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 5, "document": "oversized-5", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 6, "document": "multi-6", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
            {"id": 7, "document": "single-7", "embedding_source_text": None, "embedding_started_at": "100.0", "embedding_attempts": 1},
        ]
        chunk_map = {
            "single-1": ["r1c0"],
            "multi-2": ["r2c0", "r2c1", "r2c2"],
            "   ": [],
            "single-4": ["r4c0"],
            "oversized-5": ["r5c0", "r5c1", "r5c2", "r5c3", "r5c4", "r5c5"],
            "multi-6": ["r6c0", "r6c1"],
            "single-7": ["r7c0"],
        }
        vec_map = {
            "r1c0": [1.0, 0.0],
            "r2c0": [1.0, 0.0],
            "r2c1": [0.0, 1.0],
            "r2c2": [0.6, 0.8],
            "r4c0": [0.0, 1.0],
            "r5c0": [1.0, 0.0],
            "r5c1": [0.8, 0.6],
            "r5c2": [0.6, 0.8],
            "r5c3": [0.0, 1.0],
            "r5c4": [0.5, 0.5],
            "r5c5": [0.2, 0.8],
            "r6c0": [0.3, 0.4],
            "r6c1": [0.4, 0.3],
            "r7c0": [0.9, 0.1],
        }
        persisted_embeddings = {}
        failed_rows = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            if _is_bulk_embedding_update(query):
                for emb_str, row_id in zip(params[0], params[2]):
                    persisted_embeddings[row_id] = emb_str
            elif "SET embedding_status = %s" in query:
                failed_rows.append((params[4], params[0], params[1], params[2]))
            return None

        def embed_handler(url, payload, timeout):
            inputs = payload["input"]
            self.assertLessEqual(len(inputs), 4)
            return FakeHTTPResponse(status=200, json_data={"embeddings": [vec_map[c] for c in inputs]})

        conn = FakeConnection(db_handler)
        session = FakeHTTPSession(embed_handler)

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 4),
            patch.object(mv, "split_embedding_text", side_effect=lambda text, *a, **kw: list(chunk_map[text])),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 6)
        # Expected request packing with EMBED_BATCH_SIZE=4:
        # 1) [r1c0, r2c0, r2c1, r2c2] (rows 1+2 = 4 chunks, empty row 3 takes 0 chunks)
        # 2) [r4c0] (flushed before oversized row 5)
        # 3) [r5c0, r5c1, r5c2, r5c3] (oversized row 5 slice 1)
        # 4) [r5c4, r5c5] (oversized row 5 slice 2)
        # 5) [r6c0, r6c1, r7c0] (rows 6+7 = 3 chunks)
        self.assertEqual(
            [payload["input"] for _, payload, _ in session.calls],
            [
                ["r1c0", "r2c0", "r2c1", "r2c2"],
                ["r4c0"],
                ["r5c0", "r5c1", "r5c2", "r5c3"],
                ["r5c4", "r5c5"],
                ["r6c0", "r6c1", "r7c0"],
            ],
        )
        # Verify exact average_embeddings match for every row.
        for row_id, doc in ((1, "single-1"), (2, "multi-2"), (4, "single-4"), (5, "oversized-5"), (6, "multi-6"), (7, "single-7")):
            expected = mv.average_embeddings([vec_map[c] for c in chunk_map[doc]])
            self.assertEqual(persisted_embeddings[row_id], f"[{','.join(map(str, expected))}]")
        # Empty row 3 marked permanently failed with retry_after=None.
        self.assertEqual(len(failed_rows), 1)
        self.assertEqual(failed_rows[0][0], 3)
        self.assertEqual(failed_rows[0][1], "failed")
        self.assertIsNone(failed_rows[0][3])

    async def test_migrate_table_isolates_single_permanent_error_row_in_shared_micro_batch(self):
        claimed_rows = [
            {
                "id": i,
                "document": f"bad-unshrinkable-row-{i}" if i == 3 else f"healthy row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 7)
        ]
        persisted_ids = []
        failed_rows = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                persisted_ids.extend(row_ids)
            if "SET embedding_status = %s" in query:
                failed_rows.append((params[4], params[0], params[1], params[2]))
            return None

        def embed_handler(url, payload, timeout):
            inputs = payload["input"]
            if any("bad-unshrinkable" in item for item in inputs):
                return FakeHTTPResponse(status=400, text_data="input exceeds context length")
            return FakeHTTPResponse(status=200, json_data={"embeddings": [[0.4, 0.6] for _ in inputs]})

        conn = FakeConnection(db_handler)
        session = FakeHTTPSession(embed_handler)
        saved_statuses = []

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 64),
            patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 256),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 5)
        self.assertEqual(sorted(persisted_ids), [1, 2, 4, 5, 6])
        self.assertEqual(len(failed_rows), 1)
        row_id, next_status, err_msg, retry_after = failed_rows[0]
        self.assertEqual(row_id, 3)
        self.assertEqual(next_status, "failed")
        self.assertIn("context length", err_msg.lower())
        self.assertIsNone(retry_after)
        self.assertEqual(saved_statuses[-1]["status"], "running")

    async def test_migrate_table_cross_row_legacy_api_embeddings_fallback(self):
        mv._clear_ollama_embed_capability_cache()
        claimed_rows = [
            {
                "id": i,
                "document": f"legacy row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 6)
        ]
        persisted_ids = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                persisted_ids.extend(row_ids)
            return None

        def embed_handler(url, payload, timeout):
            if url.endswith("/api/embed"):
                return FakeHTTPResponse(status=404, text_data="404 page not found")
            if url.endswith("/api/embeddings"):
                return FakeHTTPResponse(status=200, json_data={"embedding": [0.25, 0.75]})
            raise AssertionError(f"Unexpected URL: {url}")

        conn = FakeConnection(db_handler)
        session = FakeHTTPSession(embed_handler)

        with (
            patch.object(mv, "OLLAMA_HOST", "http://legacy-ollama-host:11434"),
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 64),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 5)
        self.assertEqual(persisted_ids, [1, 2, 3, 4, 5])
        self.assertIn("http://legacy-ollama-host:11434", mv._ollama_embed_unsupported_hosts)
        paths = [url.split(":11434", 1)[1] for url, _, _ in session.calls]
        self.assertEqual(paths, ["/api/embed"] + ["/api/embeddings"] * 5)

    async def test_migrate_table_cross_row_graceful_shutdown_flushes_before_releasing_remaining_groups(self):
        mv._clear_table_schema_cache()
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 21)
        ]
        shutdown_event = asyncio.Event()
        staged_embed_ids = []
        staged_releases = []
        committed_embed_ids = []
        committed_releases = []
        timeline = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                staged_embed_ids.extend(row_ids)
            if "SET embedding_status = 'retry'" in query and "embedding_attempts = %s" in query:
                staged_releases.append((params[4], params[3], params[0]))
            return None

        class _TimelineConn(FakeConnection):
            def commit(self):
                if staged_embed_ids:
                    committed_embed_ids.extend(staged_embed_ids)
                    timeline.append(("embed_commit", len(staged_embed_ids)))
                    staged_embed_ids.clear()
                if staged_releases:
                    committed_releases.extend(staged_releases)
                    timeline.append(("release_commit", len(staged_releases)))
                    staged_releases.clear()
                super().commit()

        class _FakeRedis:
            def set(self, key, value):
                timeline.append(("cache_invalidate", key))

        def embed_handler(url, payload, timeout):
            # Trigger shutdown during the first micro-batch (rows 1..8)
            shutdown_event.set()
            return FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.9] for _ in payload["input"]]})

        conn = _TimelineConn(db_handler)
        fake_redis = _FakeRedis()
        session = FakeHTTPSession(embed_handler)

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 8),
            patch.object(mv, "COMMIT_BATCH_SIZE", 50),
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent", shutdown_event=shutdown_event)

        self.assertEqual(success_count, 8)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(committed_embed_ids, list(range(1, 9)))
        self.assertEqual(
            committed_releases,
            [(i, 0, "Worker shutdown requested") for i in range(9, 21)],
        )
        self.assertEqual(
            timeline,
            [
                ("embed_commit", 8),
                ("cache_invalidate", "memorex:search:gen:agent"),
                ("release_commit", 12),
            ],
        )

    async def test_migrate_table_cross_row_circuit_breaker_counts_once_per_group_and_releases_remaining(self):
        claimed_rows = [
            {
                "id": i,
                "document": f"row {i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 21)
        ]
        retried_rows = []
        released_rows = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            if "SET embedding_status = 'retry'" in query and "embedding_attempts = %s" in query:
                released_rows.append((params[4], params[3]))
            elif "SET embedding_status = %s" in query:
                retried_rows.append((params[4], params[0]))
            return None

        conn = FakeConnection(db_handler)
        session = FakeHTTPSession(FakeHTTPResponse(status=404, text_data='{"error":"model not found"}'))
        saved_statuses = []

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 4),
            patch.object(mv, "EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD", 3),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        # 20 rows packed into 5 groups of 4.
        # Groups 1, 2, 3 fail with 404 (1 provider failure recorded per group -> trips breaker at 3).
        # Groups 4, 5 (rows 13..20) are skipped and released with attempts restored to 0.
        self.assertEqual(success_count, 0)
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(retried_rows, [(i, "retry") for i in range(1, 13)])
        self.assertEqual(released_rows, [(i, 0) for i in range(13, 21)])
        self.assertEqual(saved_statuses[-1]["status"], "degraded")
        self.assertTrue(saved_statuses[-1]["details"]["circuit_breaker_tripped"])
        self.assertEqual(saved_statuses[-1]["details"]["consecutive_provider_4xx_failures"], 3)
        self.assertEqual(saved_statuses[-1]["details"]["released_in_batch"], 8)

    async def test_migrate_table_64_row_http_400_poison_row_recovers_siblings_on_second_cycle(self):
        mv._clear_table_schema_cache()
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        poison_id = 37

        def make_rows(attempts):
            return [
                {
                    "id": i,
                    "document": "poison-400" if i == poison_id else f"healthy-{i}",
                    "embedding_source_text": None,
                    "embedding_started_at": "100.0",
                    "embedding_attempts": attempts,
                }
                for i in range(1, 65)
            ]

        def make_embed_handler():
            def handler(url, payload, timeout):
                inputs = payload["input"]
                if "poison-400" in inputs:
                    return FakeHTTPResponse(status=400, text_data="invalid input payload")
                return FakeHTTPResponse(
                    status=200,
                    json_data={"embeddings": [[0.2, 0.8] for _ in inputs]},
                )
            return handler

        # Cycle 1: 64 fresh rows packed together -> 1 HTTP 400 -> all 64 schedule retry (not 1800s failed cooldown)
        cycle1_rows = make_rows(attempts=1)
        cycle1_updates = {}

        def db_handler_cycle1(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(cycle1_rows)}
            if "WITH claimed AS" in query:
                return cycle1_rows
            if "SET embedding_status = %s" in query:
                next_status, _msg, retry_after, _now, row_id, _started, _attempts = params
                cycle1_updates[row_id] = (next_status, float(retry_after))
            return None

        conn1 = FakeConnection(db_handler_cycle1)
        session1 = FakeHTTPSession(make_embed_handler())
        fixed_now = 10000.0

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 64),
            patch.object(mv, "EMBEDDING_BACKOFF_BASE_SECONDS", 30.0),
            patch.object(mv, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.2),
            patch.object(mv, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0),
            patch.object(mv.time, "time", return_value=fixed_now),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn1)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session1),
        ):
            success_cycle1 = await mv.migrate_table("agent")

        self.assertEqual(success_cycle1, 0)
        self.assertEqual(len(session1.calls), 1)
        self.assertEqual(len(session1.calls[0][1]["input"]), 64)
        self.assertEqual(len(cycle1_updates), 64)
        for row_id, (status, avail_at) in cycle1_updates.items():
            self.assertEqual(status, "retry", f"row {row_id} should retry after first multi-row 400")
            self.assertGreaterEqual(avail_at, fixed_now + 24.0)
            self.assertLessEqual(avail_at, fixed_now + 36.0)

        # Cycle 2: all 64 retried rows (embedding_attempts=2) run standalone -> 63 healthy commit, only poison fails with jittered 1800s cooldown
        cycle2_rows = make_rows(attempts=2)
        cycle2_committed = []
        cycle2_updates = {}

        def db_handler_cycle2(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(cycle2_rows)}
            if "WITH claimed AS" in query:
                return cycle2_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                cycle2_committed.extend(row_ids)
                return None
            if "SET embedding_status = %s" in query:
                next_status, _msg, retry_after, _now, row_id, _started, _attempts = params
                cycle2_updates[row_id] = (next_status, float(retry_after))
            return None

        conn2 = FakeConnection(db_handler_cycle2)
        session2 = FakeHTTPSession(make_embed_handler())

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 64),
            patch.object(mv, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.2),
            patch.object(mv, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0),
            patch.object(mv.time, "time", return_value=fixed_now),
            patch.object(mv.random, "uniform", return_value=0.5),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn2)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session2),
        ):
            success_cycle2 = await mv.migrate_table("agent")

        self.assertEqual(success_cycle2, 63)
        self.assertEqual(len(session2.calls), 64)
        self.assertTrue(all(len(call[1]["input"]) == 1 for call in session2.calls))
        expected_healthy = [i for i in range(1, 65) if i != poison_id]
        self.assertEqual(sorted(cycle2_committed), expected_healthy)
        self.assertEqual(list(cycle2_updates.keys()), [poison_id])
        poison_status, poison_avail_at = cycle2_updates[poison_id]
        self.assertEqual(poison_status, "failed")
        # 1800.0 + 1800.0 * 0.2 * 0.5 = 1980.0
        self.assertAlmostEqual(poison_avail_at, fixed_now + 1980.0)

    async def test_migrate_table_10_row_http_200_partial_empty_vector_salvages_siblings(self):
        mv._clear_table_schema_cache()
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        claimed_rows = [
            {
                "id": i,
                "document": f"doc-{i}",
                "embedding_source_text": None,
                "embedding_started_at": "100.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 11)
        ]
        committed_ids = []
        retry_updates = {}

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(claimed_rows)}
            if "WITH claimed AS" in query:
                return claimed_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                committed_ids.extend(row_ids)
                return None
            if "SET embedding_status = %s" in query:
                next_status, _msg, retry_after, _now, row_id, _started, _attempts = params
                retry_updates[row_id] = (next_status, float(retry_after))
            return None

        def embed_handler(url, payload, timeout):
            embeddings = [[] if text == "doc-5" else [0.3, 0.7] for text in payload["input"]]
            return FakeHTTPResponse(status=200, json_data={"embeddings": embeddings})

        conn = FakeConnection(db_handler)
        session = FakeHTTPSession(embed_handler)

        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 10),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session),
        ):
            success_count = await mv.migrate_table("agent")

        self.assertEqual(success_count, 9)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(sorted(committed_ids), [1, 2, 3, 4, 6, 7, 8, 9, 10])
        self.assertEqual(list(retry_updates.keys()), [5])
        self.assertEqual(retry_updates[5][0], "retry")

    async def test_migrate_table_http_500_poison_row_isolates_and_recovers_siblings_on_second_cycle(self):
        mv._clear_table_schema_cache()
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        poison_id = 4

        def make_rows(attempts):
            return [
                {
                    "id": i,
                    "document": "poison-500" if i == poison_id else f"ok-{i}",
                    "embedding_source_text": None,
                    "embedding_started_at": "100.0",
                    "embedding_attempts": attempts,
                }
                for i in range(1, 11)
            ]

        def make_embed_handler():
            def handler(url, payload, timeout):
                inputs = payload["input"]
                if "poison-500" in inputs:
                    return FakeHTTPResponse(status=500, text_data="internal server error")
                return FakeHTTPResponse(
                    status=200,
                    json_data={"embeddings": [[0.4, 0.6] for _ in inputs]},
                )
            return handler

        # Cycle 1: 10 fresh rows packed -> 1 HTTP 500 -> all 10 retry
        cycle1_rows = make_rows(attempts=1)
        cycle1_statuses = {}

        def db_handler_cycle1(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(cycle1_rows)}
            if "WITH claimed AS" in query:
                return cycle1_rows
            if "SET embedding_status = %s" in query:
                cycle1_statuses[params[4]] = params[0]
            return None

        conn1 = FakeConnection(db_handler_cycle1)
        session1 = FakeHTTPSession(make_embed_handler())
        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 10),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn1)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session1),
        ):
            success1 = await mv.migrate_table("agent")

        self.assertEqual(success1, 0)
        self.assertEqual(len(session1.calls), 1)
        self.assertEqual(cycle1_statuses, {i: "retry" for i in range(1, 11)})

        # Cycle 2: retried rows isolated -> 9 healthy commit, only poison retries
        cycle2_rows = make_rows(attempts=2)
        cycle2_committed = []
        cycle2_statuses = {}

        def db_handler_cycle2(query, params):
            if "to_regclass" in query:
                return {"to_regclass": "memory_agent"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                return {"count": len(cycle2_rows)}
            if "WITH claimed AS" in query:
                return cycle2_rows
            row_ids = _embedding_update_row_ids(query, params)
            if row_ids is not None:
                cycle2_committed.extend(row_ids)
                return None
            if "SET embedding_status = %s" in query:
                cycle2_statuses[params[4]] = params[0]
            return None

        conn2 = FakeConnection(db_handler_cycle2)
        session2 = FakeHTTPSession(make_embed_handler())
        with (
            patch.object(mv, "CONCURRENCY", 1),
            patch.object(mv, "EMBED_BATCH_SIZE", 10),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn2)),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.aiohttp, "ClientSession", return_value=session2),
        ):
            success2 = await mv.migrate_table("agent")

        self.assertEqual(success2, 9)
        self.assertEqual(len(session2.calls), 10)
        self.assertTrue(all(len(call[1]["input"]) == 1 for call in session2.calls))
        self.assertEqual(sorted(cycle2_committed), [i for i in range(1, 11) if i != poison_id])
        self.assertEqual(cycle2_statuses, {poison_id: "retry"})

    async def test_failed_cooldown_timestamps_apply_jitter_in_process_row_and_write_row_outcome(self):
        db_lock = asyncio.Lock()
        fixed_now = 5000.0

        # Standalone process_row with ProviderClientEmbeddingError uses jittered cooldown
        conn1 = FakeConnection(lambda q, p: None)
        session_400 = FakeHTTPSession(FakeHTTPResponse(status=400, text_data="bad request"))
        with (
            patch.object(mv, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0),
            patch.object(mv, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.2),
            patch.object(mv.time, "time", return_value=fixed_now),
            patch.object(mv.random, "uniform", return_value=-0.5),
        ):
            await mv.process_row(
                session_400,
                "memory_agent",
                {"id": 1, "document": "text", "embedding_attempts": 1},
                conn1,
                db_lock,
            )
        _, params1 = conn1.executed[0]
        self.assertEqual(params1[0], "failed")
        # 1800.0 + 1800.0 * 0.2 * -0.5 = 1620.0
        self.assertAlmostEqual(float(params1[2]), fixed_now + 1620.0)

        # Standalone _write_row_outcome with max attempts uses jittered cooldown
        conn2 = FakeConnection(lambda q, p: None)
        with (
            patch.object(mv, "EMBEDDING_MAX_ATTEMPTS", 5),
            patch.object(mv, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0),
            patch.object(mv, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.2),
            patch.object(mv.time, "time", return_value=fixed_now),
            patch.object(mv.random, "uniform", return_value=0.75),
        ):
            await mv._write_row_outcome(
                "memory_agent",
                {"id": 2, "document": "text", "embedding_attempts": 5},
                conn2,
                db_lock,
                emb=None,
                embed_error=mv.TransientEmbeddingError("boom", status_code=500),
                is_empty_text=False,
                in_multi_row_group=False,
            )
        _, params2 = conn2.executed[0]
        self.assertEqual(params2[0], "failed")
        # 1800.0 + 1800.0 * 0.2 * 0.75 = 2070.0
        self.assertAlmostEqual(float(params2[2]), fixed_now + 2070.0)

if __name__ == "__main__":
    unittest.main()


class WarmupTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_warm_missing_model(self):
        session = MagicMock()
        listing = session.get.return_value.__aenter__.return_value
        listing.json = AsyncMock(side_effect=[{"models": [{"name": mv.DEFAULT_MODEL}]}, {"models": []}])
        listing.raise_for_status = MagicMock()
        session.post.return_value.__aenter__.return_value.raise_for_status = MagicMock()
        await mv._warm_if_unloaded(session)
        session.post.assert_not_called()
        await mv._warm_if_unloaded(session)
        session.post.assert_called_once()
        self.assertEqual(session.post.call_args.kwargs["json"]["model"], mv.DEFAULT_MODEL)

    async def test_keep_model_warm_skips_while_embedding_batch_active(self):
        class _StopWarm(Exception):
            pass

        calls = 0

        async def fake_warm(session):
            nonlocal calls
            calls += 1

        sleep_count = 0

        async def fake_sleep(seconds):
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count == 1:
                mv._exit_embedding_batch()
            else:
                raise _StopWarm()

        mv._enter_embedding_batch()
        try:
            with (
                patch.object(mv.aiohttp, "ClientSession", return_value=FakeHTTPSession(FakeHTTPResponse())),
                patch.object(mv, "_warm_if_unloaded", side_effect=fake_warm),
                patch.object(mv.asyncio, "sleep", side_effect=fake_sleep),
            ):
                with self.assertRaises(_StopWarm):
                    await mv._keep_model_warm()
        finally:
            while mv._embedding_batch_active.is_set():
                mv._exit_embedding_batch()

        self.assertEqual(calls, 1)


class SearchGenDebounceAndReuseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        mv._clear_table_schema_cache()
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        mv._pending_dirty_search_versions.clear()

    def tearDown(self):
        mv._reset_redis_cooldown()
        mv.pending_dirty_search_categories.clear()
        mv._pending_dirty_search_versions.clear()

    def test_search_gen_debounce_coalesces_within_window_and_flushes_on_force_or_expiry(self):
        class _FakeRedis:
            def __init__(self):
                self.set_calls = []

            def set(self, key, value):
                self.set_calls.append((key, value))

        fake_redis = _FakeRedis()
        clock = [100.0]

        with (
            patch.object(mv, "redis_client", fake_redis),
            patch.object(mv, "SEARCH_GEN_DEBOUNCE_SECONDS", 15.0),
            patch.object(mv.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            mv.invalidate_search_cache_category("agent")
            self.assertEqual(len(fake_redis.set_calls), 1)

            clock[0] = 105.0
            mv.invalidate_search_cache_category("agent")
            mv.invalidate_search_cache_category("agent")
            self.assertEqual(len(fake_redis.set_calls), 1)
            self.assertIn("agent", mv.pending_dirty_search_categories)

            # Different category is not blocked by agent debounce
            mv.invalidate_search_cache_category("emails")
            self.assertEqual(len(fake_redis.set_calls), 2)
            self.assertEqual(fake_redis.set_calls[1][0], "memorex:search:gen:emails")

            # Forced flush immediately emits pending agent bump
            self.assertTrue(mv.flush_pending_dirty_search_categories(force=True))
            self.assertEqual(len(fake_redis.set_calls), 3)
            self.assertEqual(fake_redis.set_calls[2][0], "memorex:search:gen:agent")
            self.assertNotIn("agent", mv.pending_dirty_search_categories)

            # After debounce window expires, next bump executes immediately
            clock[0] = 121.0
            mv.invalidate_search_cache_category("agent")
            self.assertEqual(len(fake_redis.set_calls), 4)

    async def test_main_reconnects_only_when_reused_connection_closes(self):
        conns = []

        def make_conn():
            def db_handler(query, params):
                if "to_regclass" in query:
                    return {"to_regclass": params[0].split(".", 1)[-1]}
                if "information_schema.columns" in query and "column_name=%s" in query:
                    return {"column_name": "needs_enrichment"}
                if "information_schema.columns" in query:
                    cols = list(mv.INTERNAL_CONTROL_COLUMNS) + ["needs_enrichment"]
                    return [{"column_name": c} for c in cols]
                if "SELECT COUNT(*) as count" in query:
                    return {"count": 0, "total_count": 0, "due_count": 0, "failed_count": 0}
                return None

            conn = FakeConnection(db_handler)
            conns.append(conn)
            return conn

        async def fake_connect():
            return make_conn()

        sleep_calls = 0

        class _StopLoop(Exception):
            pass

        async def fake_sleep(seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 2:
                # Simulate dropped connection before cycle 3
                conns[0].closed = 1
            if sleep_calls >= 3:
                raise _StopLoop()

        with (
            patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent"}),
            patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.asyncio, "sleep", side_effect=fake_sleep),
        ):
            with self.assertRaises(_StopLoop):
                await mv.main()

        # Cycle 1 & 2 share conns[0]; cycle 3 reconnects to conns[1].
        self.assertEqual(len(conns), 2)
        self.assertEqual(conns[1].close_count, 1)

    async def test_main_ends_idle_read_transaction_before_sleep(self):
        from types import SimpleNamespace

        statuses = [
            mv.psycopg2.extensions.TRANSACTION_STATUS_INTRANS,
            mv.psycopg2.extensions.TRANSACTION_STATUS_IDLE,
        ]
        rollback_counts = []
        created = []

        def db_handler(query, params):
            if "to_regclass" in query:
                return {"to_regclass": params[0].split(".", 1)[-1]}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return {"column_name": "needs_enrichment"}
            if "information_schema.columns" in query:
                cols = list(mv.INTERNAL_CONTROL_COLUMNS) + ["needs_enrichment"]
                return [{"column_name": c} for c in cols]
            if "SELECT COUNT(*) as count" in query:
                return {"count": 0, "total_count": 0, "due_count": 0, "failed_count": 0}
            return None

        async def fake_connect():
            conn = FakeConnection(db_handler)
            conn.info = SimpleNamespace(transaction_status=statuses[0])
            created.append(conn)
            return conn

        sleep_calls = 0

        class _StopLoop(Exception):
            pass

        async def fake_sleep(seconds):
            nonlocal sleep_calls
            rollback_counts.append(created[0].rollback_count)
            sleep_calls += 1
            if sleep_calls == 1:
                created[0].info.transaction_status = statuses[1]
            else:
                raise _StopLoop()

        with (
            patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent"}),
            patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
            patch.object(mv, "save_status", side_effect=lambda s: None),
            patch.object(mv.asyncio, "sleep", side_effect=fake_sleep),
        ):
            with self.assertRaises(_StopLoop):
                await mv.main()

        # Cycle 1 was INTRANS -> rolled back before sleep.
        # Cycle 2 was already IDLE -> no extra rollback.
        self.assertEqual(rollback_counts, [1, 1])


class CategoryValidationAndComposeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        mv._clear_table_schema_cache()
        mv._clear_ollama_embed_capability_cache()

    def tearDown(self):
        mv._clear_table_schema_cache()
        mv._clear_ollama_embed_capability_cache()

    def test_parse_memory_categories_filters_invalid_and_deduplicates(self):
        with self.assertLogs(mv.logger, level="WARNING") as logs:
            categories = mv._parse_memory_categories(
                " agent , notes, bad-name;DROP, notes, 123invalid, UpperCase, , custom_2 "
            )

        self.assertEqual(categories, ["agent", "notes", "custom_2"])
        joined = "\n".join(logs.output)
        self.assertIn("bad-name;DROP", joined)
        self.assertIn("123invalid", joined)
        self.assertIn("UpperCase", joined)

    def test_parse_memory_categories_only_invalid_logs_warning_and_returns_empty(self):
        with self.assertLogs(mv.logger, level="WARNING") as logs:
            categories = mv._parse_memory_categories("bad-name;DROP, 123bad, ")

        self.assertEqual(categories, [])
        joined = "\n".join(logs.output)
        self.assertIn("bad-name;DROP", joined)
        self.assertIn("No valid categories configured", joined)

    async def test_migrate_table_rejects_invalid_category_without_db_queries(self):
        conn = FakeConnection(lambda q, p: (_ for _ in ()).throw(AssertionError(f"Unexpected SQL: {q}")))
        saved_statuses = []

        with (
            patch.object(mv, "connect_db_with_retry", AsyncMock(side_effect=AssertionError("Should not connect"))),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            self.assertLogs(mv.logger, level="WARNING") as logs,
        ):
            result_none_conn = await mv.migrate_table("bad-name;DROP")
            result_with_conn = await mv.migrate_table("BadName", conn=conn)

        self.assertEqual(result_none_conn, 0)
        self.assertEqual(result_with_conn, 0)
        self.assertEqual(conn.executed, [])
        self.assertEqual(saved_statuses, [])
        joined = "\n".join(logs.output)
        self.assertIn("bad-name;DROP", joined)
        self.assertIn("BadName", joined)

    def test_check_remaining_work_skips_invalid_categories_before_to_regclass(self):
        def db_handler(query, params):
            if "to_regclass" in query:
                self.assertEqual(params, ("public.memory_notes",))
                return {"to_regclass": "memory_notes"}
            if "information_schema.columns" in query:
                return None
            if "AS total_count" in query:
                self.assertIn("FROM memory_notes", query)
                return {"total_count": 2, "due_count": 2, "failed_count": 0}
            return None

        conn = FakeConnection(db_handler)
        with self.assertLogs(mv.logger, level="WARNING") as logs:
            any_left, due_left, failed_count = mv._check_remaining_work(
                conn, ["bad-name;DROP", "notes", "123bad"]
            )

        self.assertTrue(any_left)
        self.assertTrue(due_left)
        self.assertEqual(failed_count, 0)
        to_regclass_params = [p for q, p in conn.executed if "to_regclass" in q]
        self.assertEqual(to_regclass_params, [("public.memory_notes",)])
        joined = "\n".join(logs.output)
        self.assertIn("bad-name;DROP", joined)
        self.assertIn("123bad", joined)

    async def test_main_drains_custom_category_and_skips_invalid_entries(self):
        pending_rows = [
            {
                "id": 101,
                "document": "first note",
                "embedding_source_text": None,
                "embedding_started_at": "1000.0",
                "embedding_attempts": 1,
            },
            {
                "id": 102,
                "document": "second note",
                "embedding_source_text": None,
                "embedding_started_at": "1000.0",
                "embedding_attempts": 1,
            },
        ]
        claimed = False

        def db_handler(query, params):
            nonlocal claimed
            if "to_regclass" in query:
                self.assertEqual(params, ("public.memory_notes",))
                return {"to_regclass": "memory_notes"}
            if "information_schema.columns" in query and "column_name=%s" in query:
                return None
            if "information_schema.columns" in query:
                return [{"column_name": col} for col in mv.INTERNAL_CONTROL_COLUMNS]
            if "SELECT COUNT(*) as count" in query:
                self.assertIn("FROM memory_notes", query)
                remaining = 0 if claimed else len(pending_rows)
                return {"count": remaining, "total_count": remaining, "due_count": remaining, "failed_count": 0}
            if "WITH claimed AS" in query:
                self.assertIn("FROM memory_notes", query)
                if claimed:
                    return []
                claimed = True
                return list(pending_rows)
            if "AS total_count" in query:
                return {"total_count": 0, "due_count": 0, "failed_count": 0}
            return None

        def embed_responder(url, payload, timeout):
            inputs = payload["input"]
            return FakeHTTPResponse(status=200, json_data={"embeddings": [[0.1, 0.2] for _ in inputs]})

        conn = FakeConnection(db_handler)
        saved_statuses = []

        class _StopLoop(Exception):
            pass

        with (
            patch.dict(os.environ, {"MEMORY_CATEGORIES": "bad-name;DROP,notes,notes"}),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.aiohttp, "ClientSession", return_value=FakeHTTPSession(embed_responder)),
            patch.object(mv.asyncio, "sleep", AsyncMock(side_effect=_StopLoop)),
            self.assertLogs(mv.logger, level="WARNING") as logs,
        ):
            with self.assertRaises(_StopLoop):
                await mv.main()

        to_regclass_params = [p for q, p in conn.executed if "to_regclass" in q]
        self.assertEqual(to_regclass_params, [("public.memory_notes",)])
        self.assertEqual(saved_statuses[-1]["status"], "idle")
        self.assertEqual(saved_statuses[-1]["items_processed"], 2)
        self.assertIn("bad-name;DROP", "\n".join(logs.output))

    async def test_main_only_invalid_categories_reports_idle_without_db_queries(self):
        conn = FakeConnection(lambda q, p: (_ for _ in ()).throw(AssertionError(f"Unexpected SQL: {q}")))
        saved_statuses = []

        class _StopLoop(Exception):
            pass

        with (
            patch.dict(os.environ, {"MEMORY_CATEGORIES": "bad-name;DROP,123bad"}),
            patch.object(mv, "connect_db_with_retry", AsyncMock(return_value=conn)),
            patch.object(mv, "save_status", side_effect=saved_statuses.append),
            patch.object(mv.asyncio, "sleep", AsyncMock(side_effect=_StopLoop)),
            self.assertLogs(mv.logger, level="WARNING") as logs,
        ):
            with self.assertRaises(_StopLoop):
                await mv.main()

        self.assertEqual(conn.executed, [])
        self.assertEqual(saved_statuses[-1]["status"], "idle")
        self.assertEqual(saved_statuses[-1]["items_processed"], 0)
        joined = "\n".join(logs.output)
        self.assertIn("bad-name;DROP", joined)
        self.assertIn("No valid categories configured", joined)

    def test_compose_files_forward_memory_categories_parity(self):
        def _extract_service_env(compose_path: Path) -> dict[str, dict[str, str]]:
            lines = compose_path.read_text(encoding="utf-8").splitlines()
            services: dict[str, dict[str, str]] = {}
            in_services = False
            current_service = None
            in_env = False
            env_indent = None

            for raw_line in lines:
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                indent = len(raw_line) - len(raw_line.lstrip(" "))
                if indent == 0:
                    in_services = stripped == "services:"
                    current_service = None
                    in_env = False
                    env_indent = None
                    continue
                if not in_services:
                    continue
                if indent == 2 and stripped.endswith(":"):
                    current_service = stripped[:-1].strip()
                    services.setdefault(current_service, {})
                    in_env = False
                    env_indent = None
                    continue
                if current_service is None:
                    continue
                if indent == 4:
                    in_env = stripped == "environment:"
                    env_indent = None
                    continue
                if in_env and indent > 4:
                    if env_indent is None:
                        env_indent = indent
                    if indent != env_indent:
                        continue
                    if stripped.startswith("- "):
                        entry = stripped[2:].strip()
                        if "=" in entry:
                            key, val = entry.split("=", 1)
                            services[current_service][key.strip()] = val.strip()
                    elif ":" in stripped:
                        key, val = stripped.split(":", 1)
                        services[current_service][key.strip()] = val.strip()
            return services

        repo_root = Path(__file__).resolve().parent.parent
        expected = "${MEMORY_CATEGORIES:-agent,emails,obsidian,documents,code}"

        root_compose_env = _extract_service_env(repo_root / "compose.yml")
        for service in ("agentmemory", "embedding-worker", "embedding-worker-remote"):
            self.assertIn(service, root_compose_env)
            self.assertEqual(root_compose_env[service].get("MEMORY_CATEGORIES"), expected)

        api_compose_env = _extract_service_env(repo_root / "memorex-api" / "compose.yml")
        for service in ("agentmemory", "embedding-worker"):
            self.assertIn(service, api_compose_env)
            self.assertEqual(api_compose_env[service].get("MEMORY_CATEGORIES"), expected)


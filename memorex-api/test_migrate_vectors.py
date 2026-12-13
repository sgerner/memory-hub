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

            # Permanent HTTP 400 -> immediately failed with NULL embedding_available_at
            perm_session = FakeHTTPSession(FakeHTTPResponse(status=400, text_data="invalid request"))
            conn_perm = FakeConnection(lambda q, p: None)
            res_perm = await mv.process_row(
                perm_session,
                "memory_agent",
                {"id": 11, "document": "valid text", "embedding_attempts": 1},
                conn_perm,
                db_lock,
            )
            self.assertFalse(res_perm)
            self.assertEqual(conn_perm.commit_count, 1)
            _, params_perm = conn_perm.executed[0]
            self.assertEqual(params_perm[0], "failed")
            self.assertIsNone(params_perm[2])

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

    async def test_get_embedding_error_classification(self):
        # Transient HTTP statuses: 408, 429, 500, 503
        for status in (408, 429, 500, 503):
            with self.subTest(transient_status=status):
                session = FakeHTTPSession(FakeHTTPResponse(status=status, text_data="temporary failure"))
                with self.assertRaises(mv.TransientEmbeddingError):
                    await mv.get_embedding(session, "valid text")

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

        # Permanent errors: empty text and non-retryable 4xx
        with self.assertRaises(mv.PermanentEmbeddingError):
            await mv.get_embedding(FakeHTTPSession(FakeHTTPResponse(status=200)), "   ")

        for status in (400, 401, 403, 404, 422):
            with self.subTest(permanent_status=status):
                session = FakeHTTPSession(FakeHTTPResponse(status=status, text_data="bad request"))
                with self.assertRaises(mv.PermanentEmbeddingError):
                    await mv.get_embedding(session, "valid text")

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
            if "SET embedding = %s" in query:
                row_id = params[2]
                if row_id == 1:
                    persisted_ids.append(row_id)
                    # Connection drops immediately after row 1 is persisted
                    conn1.closed = 2
                    return None
                raise RuntimeError("connection already closed")
            return None

        def conn2_handler(query, params):
            if "SET embedding = %s" in query:
                persisted_ids.append(params[2])
                return None
            return None

        conn1 = FakeConnection(conn1_handler)
        conn2 = FakeConnection(conn2_handler)
        connect_mock = AsyncMock(side_effect=[conn1, conn2])
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embedding": [0.1, 0.2]}))
        saved_statuses = []

        with (
            patch.object(mv, "CONCURRENCY", 1),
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
            if "SET embedding = %s" in query:
                row_id = params[2]
                if row_id == 1:
                    persisted_ids.append(row_id)
                    return None
                # Connection drops mid-write on row 2
                conn1.closed = 2
                raise RuntimeError("server closed the connection unexpectedly")
            return None

        def conn2_handler(query, params):
            if "SET embedding = %s" in query:
                persisted_ids.append(params[2])
                return None
            return None

        conn1 = FakeConnection(conn1_handler)
        conn2 = FakeConnection(conn2_handler)
        connect_mock = AsyncMock(side_effect=[conn1, conn2])
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embedding": [0.1, 0.2]}))

        with (
            patch.object(mv, "CONCURRENCY", 1),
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
            if "SET embedding = %s" in query:
                row_id = params[2]
                persisted_ids.append(row_id)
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
        session = FakeHTTPSession(FakeHTTPResponse(status=200, json_data={"embedding": [0.1, 0.2]}))
        saved_statuses = []

        with (
            patch.object(mv, "CONCURRENCY", 1),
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

if __name__ == "__main__":
    unittest.main()

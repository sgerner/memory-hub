import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock


def _ensure_dependency_stubs():
    if "aiohttp" not in sys.modules:
        try:
            import aiohttp  # noqa: F401
        except ModuleNotFoundError:
            aiohttp_stub = types.ModuleType("aiohttp")

            class _StubClientSession:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return False

            aiohttp_stub.ClientSession = _StubClientSession
            sys.modules["aiohttp"] = aiohttp_stub

    if "psycopg2" not in sys.modules:
        try:
            import psycopg2  # noqa: F401
        except ModuleNotFoundError:
            psycopg2_stub = types.ModuleType("psycopg2")
            psycopg2_extras = types.ModuleType("psycopg2.extras")
            psycopg2_extras.RealDictCursor = object
            psycopg2_stub.extras = psycopg2_extras
            psycopg2_stub.connect = lambda **kwargs: None
            sys.modules["psycopg2"] = psycopg2_stub
            sys.modules["psycopg2.extras"] = psycopg2_extras


def _load_migrate_vectors(env_overrides=None, module_name="migrate_vectors_test"):
    _ensure_dependency_stubs()
    module_path = Path(__file__).with_name("migrate_vectors.py")
    env_patch = {"POSTGRES_PASSWORD": "test"}
    if env_overrides:
        env_patch.update(env_overrides)

    with mock.patch.dict(os.environ, env_patch, clear=False):
        if env_overrides and "MIGRATION_STATUS_UPDATE_EVERY" not in env_overrides:
            os.environ.pop("MIGRATION_STATUS_UPDATE_EVERY", None)
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module


class _FakeClientSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._last = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.conn._enter_db_op()
        try:
            normalized = " ".join(sql.split())
            self.conn.executed.append((normalized, params))
            self.rowcount = 0
            if normalized.startswith("SAVEPOINT "):
                self.conn._savepoint(normalized.split()[1])
                self._last = None
                return
            if normalized.startswith("ROLLBACK TO SAVEPOINT "):
                self.conn._rollback_to_savepoint(normalized.split()[3])
                self._last = None
                return
            if normalized.startswith("RELEASE SAVEPOINT "):
                self.conn._release_savepoint(normalized.split()[2])
                self._last = None
                return
            if self.conn.fail_on_update and normalized.startswith("UPDATE"):
                raise RuntimeError("simulated database write failure")
            if "to_regclass" in normalized:
                self._last = {"to_regclass": "memory_agent"}
                self.rowcount = 1
            elif "information_schema.columns" in normalized and "needs_enrichment" in normalized:
                self._last = None
                self.rowcount = 0
            elif "information_schema.columns" in normalized:
                self._last = [{"column_name": c} for c in self.conn.control_columns]
                self.rowcount = len(self._last)
            elif "SELECT COUNT(*) as count" in normalized:
                self._last = {"count": len(self.conn.rows)}
                self.rowcount = 1
            elif "WITH claimed AS" in normalized:
                self._last = list(self.conn.rows)
                self.rowcount = len(self._last)
            elif normalized.startswith("UPDATE"):
                self._last = None
                self.rowcount = self.conn._apply_update(normalized, params)
        finally:
            self.conn._exit_db_op()

    def fetchone(self):
        return self._last

    def fetchall(self):
        return self._last if isinstance(self._last, list) else []


class _FakeConn:
    def __init__(self, rows, control_columns, commit_delay=0.0, fail_on_update=False, fail_row_ids=None):
        self.rows = rows
        self.control_columns = control_columns
        self.commit_delay = commit_delay
        self.fail_on_update = fail_on_update
        self.fail_row_ids = set(fail_row_ids or ())
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.commit_threads = set()
        self._active_lock = threading.Lock()
        self._active_ops = 0
        self.max_concurrent_ops = 0
        self._row_state = {
            row["id"]: {
                "embedding_status": row.get("embedding_status", "processing"),
                "embedding_started_at": row.get("embedding_started_at"),
                "embedding_attempts": row.get("embedding_attempts"),
                "embedding": row.get("embedding"),
                "embedding_error": row.get("embedding_error"),
            }
            for row in rows
        }
        self._tx_state = None
        self._tx_updated_ids = []
        self._savepoints = {}
        self.updated_ids = []

    def _enter_db_op(self):
        with self._active_lock:
            self._active_ops += 1
            if self._active_ops > self.max_concurrent_ops:
                self.max_concurrent_ops = self._active_ops

    def _exit_db_op(self):
        with self._active_lock:
            self._active_ops -= 1

    def _ensure_tx_state(self):
        if self._tx_state is None:
            self._tx_state = {row_id: dict(state) for row_id, state in self._row_state.items()}
        return self._tx_state

    def _savepoint(self, name):
        tx_state = self._ensure_tx_state()
        self._savepoints[name] = (
            {row_id: dict(state) for row_id, state in tx_state.items()},
            list(self._tx_updated_ids),
        )

    def _rollback_to_savepoint(self, name):
        snapshot_state, snapshot_ids = self._savepoints[name]
        self._tx_state = {row_id: dict(state) for row_id, state in snapshot_state.items()}
        self._tx_updated_ids = list(snapshot_ids)

    def _release_savepoint(self, name):
        self._savepoints.pop(name, None)

    def _lease_matches(self, state, started, attempts):
        return (
            state is not None
            and state["embedding_status"] == "processing"
            and state["embedding_started_at"] == started
            and state["embedding_attempts"] == attempts
        )

    def _apply_update(self, normalized, params):
        tx_state = self._ensure_tx_state()
        if "FROM unnest(" in normalized and "SET embedding = v.embedding" in normalized:
            embeddings, finished_ats, row_ids, started_ats, attempts_list = params
            for row_id in row_ids:
                if row_id in self.fail_row_ids:
                    raise RuntimeError(f"simulated invalid vector data error for row {row_id}")
            affected_ids = []
            for emb, _finished_at, row_id, started, attempts in zip(
                embeddings, finished_ats, row_ids, started_ats, attempts_list
            ):
                state = tx_state.get(row_id)
                if self._lease_matches(state, started, attempts):
                    state["embedding"] = emb
                    state["embedding_status"] = "done"
                    state["embedding_error"] = None
                    affected_ids.append(row_id)
            self._tx_updated_ids.extend(affected_ids)
            return len(affected_ids)

        if "SET embedding = %s" in normalized:
            emb, _finished_at, row_id, started, attempts = params
            if row_id in self.fail_row_ids:
                raise RuntimeError(f"simulated invalid vector data error for row {row_id}")
            state = tx_state.get(row_id)
            if self._lease_matches(state, started, attempts):
                state["embedding"] = emb
                state["embedding_status"] = "done"
                state["embedding_error"] = None
                self._tx_updated_ids.append(row_id)
                return 1
            return 0

        if params and len(params) >= 7:
            row_id, started, attempts = params[4], params[5], params[6]
            state = tx_state.get(row_id)
            if self._lease_matches(state, started, attempts):
                if "SET embedding_status = %s" in normalized:
                    state["embedding_status"] = params[0]
                    state["embedding_error"] = params[1]
                elif "SET embedding_status = 'retry'" in normalized:
                    state["embedding_status"] = "retry"
                    state["embedding_error"] = params[0]
                return 1
            return 0

        return 1

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self._enter_db_op()
        try:
            self.commit_threads.add(threading.get_ident())
            if self._tx_state is not None:
                self._row_state = self._tx_state
                self._tx_state = None
            if self._tx_updated_ids:
                self.updated_ids.extend(self._tx_updated_ids)
                self._tx_updated_ids = []
            self._savepoints.clear()
            self.commits += 1
            if self.commit_delay > 0:
                time.sleep(self.commit_delay)
        finally:
            self._exit_db_op()

    def rollback(self):
        self._tx_state = None
        self._tx_updated_ids = []
        self._savepoints.clear()
        self.rollbacks += 1

    def close(self):
        self.closed = True


async def run_batch_benchmark(
    row_count=200,
    concurrency=4,
    embed_delay=0.015,
    commit_delay=0.008,
    status_write_delay=0.005,
    heartbeat_interval=0.002,
):
    mv = _load_migrate_vectors(
        env_overrides={"MIGRATION_CONCURRENCY": str(concurrency)},
        module_name="migrate_vectors_bench",
    )
    rows = [
        {"id": i, "document": f"doc {i}", "embedding_source_text": None, "embedding_attempts": 1}
        for i in range(1, row_count + 1)
    ]
    conn = _FakeConn(rows, mv.INTERNAL_CONTROL_COLUMNS, commit_delay=commit_delay)

    with tempfile.TemporaryDirectory() as tmpdir:
        mv.STATUS_PATH = os.path.join(tmpdir, "embedding-worker.json")
        orig_save = mv.save_status
        status_writes = 0

        def slow_save(status):
            nonlocal status_writes
            status_writes += 1
            if status_write_delay > 0:
                time.sleep(status_write_delay)
            return orig_save(status)

        async def fake_connect():
            return conn

        async def fake_embed(session, text):
            if embed_delay > 0:
                await asyncio.sleep(embed_delay)
            return [0.1, 0.2, 0.3]

        stalls = []
        stop = False

        async def heartbeat():
            last = time.perf_counter()
            while not stop:
                await asyncio.sleep(heartbeat_interval)
                now = time.perf_counter()
                stalls.append(max(0.0, (now - last) - heartbeat_interval))
                last = now

        with (
            mock.patch.object(mv, "save_status", side_effect=slow_save),
            mock.patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
            mock.patch.object(mv, "get_embedding", side_effect=fake_embed),
            mock.patch.object(mv.aiohttp, "ClientSession", _FakeClientSession),
        ):
            hb = asyncio.create_task(heartbeat())
            started = time.perf_counter()
            processed = await mv.migrate_table("agent")
            runtime = time.perf_counter() - started
            stop = True
            await hb

    sorted_stalls = sorted(stalls) or [0.0]
    p95_index = min(len(sorted_stalls) - 1, int(len(sorted_stalls) * 0.95))

    return {
        "processed": processed,
        "runtime_s": runtime,
        "max_stall_ms": sorted_stalls[-1] * 1000.0,
        "p95_stall_ms": sorted_stalls[p95_index] * 1000.0,
        "ticks": len(stalls),
        "status_writes": status_writes,
        "status_update_every": mv.STATUS_UPDATE_EVERY,
        "max_concurrent_db_ops": conn.max_concurrent_ops,
        "closed": conn.closed,
    }


class MigrateVectorsAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_loop_unblocked_during_slow_db_and_status_writes(self):
        mv = _load_migrate_vectors(
            env_overrides={"MIGRATION_CONCURRENCY": "4", "MIGRATION_STATUS_UPDATE_EVERY": "2"},
            module_name="migrate_vectors_lag_test",
        )
        rows = [
            {"id": i, "document": f"doc {i}", "embedding_source_text": None, "embedding_attempts": 1}
            for i in range(1, 9)
        ]
        conn = _FakeConn(rows, mv.INTERNAL_CONTROL_COLUMNS, commit_delay=0.06)
        main_thread_id = threading.get_ident()
        save_threads = set()

        with tempfile.TemporaryDirectory() as tmpdir:
            mv.STATUS_PATH = os.path.join(tmpdir, "embedding-worker.json")
            orig_save = mv.save_status

            def slow_save(status):
                save_threads.add(threading.get_ident())
                time.sleep(0.05)
                return orig_save(status)

            async def fake_connect():
                return conn

            async def fake_embed(session, text):
                await asyncio.sleep(0.01)
                return [0.25, 0.75]

            max_lag = 0.0
            stop = False

            async def heartbeat():
                nonlocal max_lag
                interval = 0.005
                last = time.perf_counter()
                while not stop:
                    await asyncio.sleep(interval)
                    now = time.perf_counter()
                    lag = (now - last) - interval
                    if lag > max_lag:
                        max_lag = lag
                    last = now

            with (
                mock.patch.object(mv, "save_status", side_effect=slow_save),
                mock.patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
                mock.patch.object(mv, "get_embedding", side_effect=fake_embed),
                mock.patch.object(mv.aiohttp, "ClientSession", _FakeClientSession),
            ):
                hb = asyncio.create_task(heartbeat())
                processed = await mv.migrate_table("agent")
                stop = True
                await hb

        self.assertEqual(processed, 8)
        self.assertTrue(conn.closed)
        self.assertEqual(conn.max_concurrent_ops, 1)
        self.assertNotIn(main_thread_id, conn.commit_threads)
        self.assertNotIn(main_thread_id, save_threads)
        # Blocking DB commit is 60ms and blocking status write is 50ms; offloaded loop lag stays below both.
        self.assertLess(max_lag, 0.045, f"Event loop stalled for {max_lag * 1000:.2f}ms")

    async def test_100_row_batch_writes_status_4_times_at_default_interval_and_keeps_schema(self):
        mv = _load_migrate_vectors(
            env_overrides={"MIGRATION_CONCURRENCY": "4"},
            module_name="migrate_vectors_100_test",
        )
        self.assertEqual(mv.STATUS_UPDATE_EVERY, 25)

        rows = [
            {"id": i, "document": f"doc {i}", "embedding_source_text": None, "embedding_attempts": 1}
            for i in range(1, 101)
        ]
        conn = _FakeConn(rows, mv.INTERNAL_CONTROL_COLUMNS)
        recorded_statuses = []

        with tempfile.TemporaryDirectory() as tmpdir:
            mv.STATUS_PATH = os.path.join(tmpdir, "embedding-worker.json")
            orig_save = mv.save_status

            def record_save(status):
                recorded_statuses.append(json.loads(json.dumps(status)))
                return orig_save(status)

            async def fake_connect():
                return conn

            async def fake_embed(session, text):
                return [0.1, 0.2]

            with (
                mock.patch.object(mv, "save_status", side_effect=record_save),
                mock.patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
                mock.patch.object(mv, "get_embedding", side_effect=fake_embed),
                mock.patch.object(mv.aiohttp, "ClientSession", _FakeClientSession),
            ):
                processed = await mv.migrate_table("agent")

            with open(mv.STATUS_PATH, "r", encoding="utf-8") as handle:
                final_disk_status = json.load(handle)

            leftover_tmp = [name for name in os.listdir(tmpdir) if name.endswith(".tmp")]

        self.assertEqual(processed, 100)
        self.assertEqual(len(conn.updated_ids), 100)
        self.assertEqual(set(conn.updated_ids), set(range(1, 101)))
        self.assertEqual(leftover_tmp, [])

        in_batch_progress = [
            s for s in recorded_statuses if s.get("details", {}).get("completed_in_batch", 0) > 0
        ]
        self.assertEqual(len(in_batch_progress), 4)
        self.assertEqual(
            [s["details"]["completed_in_batch"] for s in in_batch_progress],
            [25, 50, 75, 100],
        )

        # Verify WorkerStatus JSON shape expected by dashboard/src/lib/server/observability.ts
        for payload in (in_batch_progress[-1], final_disk_status):
            self.assertEqual(payload["service"], "embedding-worker")
            self.assertEqual(payload["status"], "running")
            self.assertEqual(payload["current_table"], "memory_agent")
            self.assertEqual(payload["items_total"], 100)
            self.assertEqual(payload["items_processed"], 100)
            self.assertEqual(payload["items_remaining"], 0)
            self.assertIsInstance(payload["updated_at"], str)
            self.assertIsInstance(payload["last_success_at"], str)
            self.assertIsInstance(payload["details"], dict)
            self.assertEqual(payload["details"]["batch_size"], 100)
            self.assertEqual(payload["details"]["concurrency"], 4)

    async def test_status_update_every_zero_and_negative_clamped_to_one(self):
        mv_zero = _load_migrate_vectors(
            env_overrides={"MIGRATION_STATUS_UPDATE_EVERY": "0"},
            module_name="migrate_vectors_zero_test",
        )
        self.assertEqual(mv_zero.STATUS_UPDATE_EVERY, 1)

        mv_neg = _load_migrate_vectors(
            env_overrides={"MIGRATION_STATUS_UPDATE_EVERY": "-10"},
            module_name="migrate_vectors_neg_test",
        )
        self.assertEqual(mv_neg.STATUS_UPDATE_EVERY, 1)

        # Even if monkeypatched to 0 at runtime, migrate_table must not raise ZeroDivisionError.
        mv_zero.STATUS_UPDATE_EVERY = 0
        rows = [
            {"id": i, "document": f"doc {i}", "embedding_source_text": None, "embedding_attempts": 1}
            for i in range(1, 4)
        ]
        conn = _FakeConn(rows, mv_zero.INTERNAL_CONTROL_COLUMNS)
        recorded = []

        with tempfile.TemporaryDirectory() as tmpdir:
            mv_zero.STATUS_PATH = os.path.join(tmpdir, "embedding-worker.json")
            orig_save = mv_zero.save_status

            def record_save(status):
                recorded.append(status)
                return orig_save(status)

            async def fake_connect():
                return conn

            async def fake_embed(session, text):
                return [1.0]

            with (
                mock.patch.object(mv_zero, "save_status", side_effect=record_save),
                mock.patch.object(mv_zero, "connect_db_with_retry", side_effect=fake_connect),
                mock.patch.object(mv_zero, "get_embedding", side_effect=fake_embed),
                mock.patch.object(mv_zero.aiohttp, "ClientSession", _FakeClientSession),
            ):
                processed = await mv_zero.migrate_table("agent")

        self.assertEqual(processed, 3)
        in_batch = [s for s in recorded if s.get("details", {}).get("completed_in_batch", 0) > 0]
        self.assertEqual([s["details"]["completed_in_batch"] for s in in_batch], [1, 2, 3])

    async def test_batch_smaller_than_status_update_every_still_flushes_progress(self):
        mv = _load_migrate_vectors(
            env_overrides={"MIGRATION_CONCURRENCY": "2"},
            module_name="migrate_vectors_small_batch_test",
        )
        self.assertEqual(mv.STATUS_UPDATE_EVERY, 25)
        rows = [
            {"id": i, "document": f"doc {i}", "embedding_source_text": None, "embedding_attempts": 1}
            for i in range(1, 8)
        ]
        conn = _FakeConn(rows, mv.INTERNAL_CONTROL_COLUMNS)
        recorded = []

        with tempfile.TemporaryDirectory() as tmpdir:
            mv.STATUS_PATH = os.path.join(tmpdir, "embedding-worker.json")
            orig_save = mv.save_status

            def record_save(status):
                recorded.append(status)
                return orig_save(status)

            async def fake_connect():
                return conn

            async def fake_embed(session, text):
                return [0.5, 0.5]

            with (
                mock.patch.object(mv, "save_status", side_effect=record_save),
                mock.patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
                mock.patch.object(mv, "get_embedding", side_effect=fake_embed),
                mock.patch.object(mv.aiohttp, "ClientSession", _FakeClientSession),
            ):
                processed = await mv.migrate_table("agent")

        self.assertEqual(processed, 7)
        in_batch = [s for s in recorded if s.get("details", {}).get("completed_in_batch", 0) > 0]
        self.assertEqual(len(in_batch), 1)
        self.assertEqual(in_batch[0]["details"]["completed_in_batch"], 7)
        self.assertEqual(in_batch[0]["details"]["successful_in_batch"], 7)

    async def test_retry_update_path_on_embedding_failure(self):
        mv = _load_migrate_vectors(module_name="migrate_vectors_retry_test")
        row = {"id": 42, "document": "failing doc", "embedding_source_text": None, "embedding_attempts": 2}
        conn = _FakeConn([row], mv.INTERNAL_CONTROL_COLUMNS)
        db_lock = asyncio.Lock()
        main_thread_id = threading.get_ident()

        async def fail_embed(session, text):
            return None

        with mock.patch.object(mv, "get_embedding", side_effect=fail_embed):
            result = await mv.process_row(None, "memory_agent", row, conn, db_lock)

        self.assertFalse(result)
        self.assertEqual(conn.commits, 1)
        self.assertEqual(conn.rollbacks, 0)
        self.assertNotIn(main_thread_id, conn.commit_threads)
        self.assertEqual(len(conn.executed), 1)
        sql, params = conn.executed[0]
        self.assertIn("SET embedding_status = %s", sql)
        self.assertEqual(params[1], "Failed to generate embedding.")
        self.assertEqual(params[4], 42)

    async def test_db_write_error_rolls_back_connection(self):
        mv = _load_migrate_vectors(module_name="migrate_vectors_rollback_test")
        row = {"id": 99, "document": "doc", "embedding_source_text": None, "embedding_attempts": 1}
        conn = _FakeConn([row], mv.INTERNAL_CONTROL_COLUMNS, fail_on_update=True)
        db_lock = asyncio.Lock()

        async def ok_embed(session, text):
            return [0.1, 0.2]

        with mock.patch.object(mv, "get_embedding", side_effect=ok_embed):
            self.assertFalse(await mv.process_row(None, "memory_agent", row, conn, db_lock))

        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(conn.commits, 0)

    async def test_concurrent_save_status_async_writes_without_collision(self):
        mv = _load_migrate_vectors(module_name="migrate_vectors_concurrent_status_test")
        with tempfile.TemporaryDirectory() as tmpdir:
            mv.STATUS_PATH = os.path.join(tmpdir, "embedding-worker.json")
            payloads = [
                {"service": "embedding-worker", "status": "running", "items_processed": i}
                for i in range(1, 21)
            ]
            await asyncio.gather(*(mv.save_status_async(p) for p in payloads))

            with open(mv.STATUS_PATH, "r", encoding="utf-8") as handle:
                final_payload = json.load(handle)
            leftover_tmp = [name for name in os.listdir(tmpdir) if name.endswith(".tmp")]

        self.assertEqual(final_payload["service"], "embedding-worker")
        self.assertIn(final_payload["items_processed"], range(1, 21))
        self.assertEqual(leftover_tmp, [])

    async def test_repeatable_200_row_benchmark(self):
        metrics = await run_batch_benchmark(
            row_count=200,
            concurrency=4,
            embed_delay=0.005,
            commit_delay=0.004,
            status_write_delay=0.003,
            heartbeat_interval=0.002,
        )
        self.assertEqual(metrics["processed"], 200)
        self.assertEqual(metrics["status_update_every"], 25)
        # 1 initial + 8 in-batch progress (25..200) + 1 batch complete = 10 status writes (<= 10 if coalesced)
        self.assertLessEqual(metrics["status_writes"], 10)
        self.assertEqual(metrics["max_concurrent_db_ops"], 1)
        self.assertTrue(metrics["closed"])
        self.assertLess(metrics["p95_stall_ms"], 15.0)

    async def test_bulk_update_per_row_fallback_isolates_failing_row_and_preserves_progress(self):
        mv = _load_migrate_vectors(
            env_overrides={"MIGRATION_CONCURRENCY": "2", "MIGRATION_STATUS_UPDATE_EVERY": "5"},
            module_name="migrate_vectors_fallback_progress_test",
        )
        rows = [
            {"id": i, "document": f"doc {i}", "embedding_source_text": None, "embedding_attempts": 1}
            for i in range(1, 11)
        ]
        conn = _FakeConn(rows, mv.INTERNAL_CONTROL_COLUMNS, fail_row_ids={5})
        recorded_statuses = []

        with tempfile.TemporaryDirectory() as tmpdir:
            mv.STATUS_PATH = os.path.join(tmpdir, "embedding-worker.json")
            orig_save = mv.save_status

            def record_save(status):
                recorded_statuses.append(json.loads(json.dumps(status)))
                return orig_save(status)

            async def fake_connect():
                return conn

            async def fake_embed(session, text):
                return [0.1, 0.2, 0.3]

            with (
                mock.patch.object(mv, "save_status", side_effect=record_save),
                mock.patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
                mock.patch.object(mv, "get_embedding", side_effect=fake_embed),
                mock.patch.object(mv.aiohttp, "ClientSession", _FakeClientSession),
            ):
                processed = await mv.migrate_table("agent")

        self.assertEqual(processed, 9)
        self.assertEqual(set(conn.updated_ids), {1, 2, 3, 4, 6, 7, 8, 9, 10})
        self.assertNotIn(5, conn.updated_ids)
        self.assertEqual(conn._row_state[5]["embedding_status"], "retry")
        self.assertIn("simulated invalid vector data error", conn._row_state[5]["embedding_error"])
        self.assertGreaterEqual(conn.rollbacks, 1)

        bulk_updates = [
            sql for sql, _ in conn.executed
            if sql.startswith("UPDATE") and "FROM unnest(" in sql
        ]
        savepoints = [sql for sql, _ in conn.executed if sql.startswith("SAVEPOINT ")]
        rollbacks_to_sp = [sql for sql, _ in conn.executed if sql.startswith("ROLLBACK TO SAVEPOINT ")]
        self.assertEqual(len(bulk_updates), 1)
        self.assertEqual(len(savepoints), 10)
        self.assertEqual(len(rollbacks_to_sp), 1)

        in_batch = [s for s in recorded_statuses if s.get("details", {}).get("completed_in_batch", 0) > 0]
        self.assertEqual([s["details"]["completed_in_batch"] for s in in_batch], [5, 10])
        self.assertEqual(in_batch[-1]["details"]["successful_in_batch"], 9)
        self.assertEqual(in_batch[-1]["items_processed"], 9)
        self.assertEqual(in_batch[-1]["items_remaining"], 1)

    async def test_bulk_update_stale_lease_excludes_mismatched_id_without_fallback(self):
        mv = _load_migrate_vectors(
            env_overrides={"MIGRATION_CONCURRENCY": "2", "MIGRATION_STATUS_UPDATE_EVERY": "5"},
            module_name="migrate_vectors_stale_lease_test",
        )
        rows = [
            {"id": i, "document": f"doc {i}", "embedding_source_text": None, "embedding_attempts": 1}
            for i in range(1, 6)
        ]
        conn = _FakeConn(rows, mv.INTERNAL_CONTROL_COLUMNS)
        # Simulate another worker reclaiming row 3 before flush.
        conn._row_state[3]["embedding_attempts"] = 2
        recorded_statuses = []

        with tempfile.TemporaryDirectory() as tmpdir:
            mv.STATUS_PATH = os.path.join(tmpdir, "embedding-worker.json")
            orig_save = mv.save_status

            def record_save(status):
                recorded_statuses.append(json.loads(json.dumps(status)))
                return orig_save(status)

            async def fake_connect():
                return conn

            async def fake_embed(session, text):
                return [0.4, 0.6]

            with (
                mock.patch.object(mv, "save_status", side_effect=record_save),
                mock.patch.object(mv, "connect_db_with_retry", side_effect=fake_connect),
                mock.patch.object(mv, "get_embedding", side_effect=fake_embed),
                mock.patch.object(mv.aiohttp, "ClientSession", _FakeClientSession),
            ):
                processed = await mv.migrate_table("agent")

        self.assertEqual(processed, 4)
        self.assertEqual(set(conn.updated_ids), {1, 2, 4, 5})
        self.assertNotIn(3, conn.updated_ids)
        self.assertEqual(conn.rollbacks, 0)
        savepoints = [sql for sql, _ in conn.executed if sql.startswith("SAVEPOINT ")]
        self.assertEqual(savepoints, [])
        in_batch = [s for s in recorded_statuses if s.get("details", {}).get("completed_in_batch", 0) > 0]
        self.assertEqual(len(in_batch), 1)
        self.assertEqual(in_batch[0]["details"]["completed_in_batch"], 5)
        self.assertEqual(in_batch[0]["details"]["successful_in_batch"], 4)
        self.assertEqual(in_batch[0]["items_processed"], 4)
        self.assertEqual(in_batch[0]["items_remaining"], 1)


if __name__ == "__main__":
    if "--benchmark" in sys.argv:
        result = asyncio.run(run_batch_benchmark())
        print(
            "POST-FIX: "
            f"processed={result['processed']} "
            f"runtime={result['runtime_s']:.3f}s "
            f"max_stall_ms={result['max_stall_ms']:.2f}ms "
            f"p95_stall_ms={result['p95_stall_ms']:.2f}ms "
            f"ticks={result['ticks']} "
            f"status_writes={result['status_writes']} "
            f"STATUS_UPDATE_EVERY={result['status_update_every']}"
        )
    else:
        unittest.main()

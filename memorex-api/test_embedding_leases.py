import asyncio
import importlib.util
import os
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


def _ensure_worker_dependencies():
    """Provide lightweight stubs when psycopg2 or aiohttp are not installed."""
    if "aiohttp" not in sys.modules:
        try:
            import aiohttp  # noqa: F401
        except ImportError:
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
        except ImportError:
            psycopg2_stub = types.ModuleType("psycopg2")
            psycopg2_stub.connect = lambda *args, **kwargs: None
            extras_stub = types.ModuleType("psycopg2.extras")
            extras_stub.RealDictCursor = object
            psycopg2_stub.extras = extras_stub
            sys.modules["psycopg2"] = psycopg2_stub
            sys.modules["psycopg2.extras"] = extras_stub


_ensure_worker_dependencies()
os.environ.setdefault("POSTGRES_PASSWORD", "test")

_spec = importlib.util.spec_from_file_location(
    "migrate_vectors_under_test",
    Path(__file__).with_name("migrate_vectors.py"),
)
migrate_vectors = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = migrate_vectors
_spec.loader.exec_module(migrate_vectors)


class _SQLiteCompatCursor:
    """Executes migrate_vectors PostgreSQL queries against an isolated SQLite DB."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._cur = conn.cursor()
        self.rowcount = -1
        self._override_rows = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._cur.close()
        return False

    def execute(self, sql: str, params=None):
        self._override_rows = None
        params = tuple(params) if params is not None else ()
        normalized = " ".join(sql.strip().split())

        if normalized.startswith("SELECT to_regclass("):
            table_name = params[0].split(".", 1)[-1]
            self._cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
                (table_name,),
            )
            found = self._cur.fetchone()
            self._override_rows = [{"to_regclass": found["name"] if found else None}]
            self.rowcount = 1
            return

        if "FROM information_schema.columns" in normalized:
            table_name = params[0]
            self._cur.execute(f"PRAGMA table_info({table_name})")
            cols = [row["name"] for row in self._cur.fetchall()]
            if "column_name='needs_enrichment'" in normalized:
                cols = [c for c in cols if c == "needs_enrichment"]
            self._override_rows = [{"column_name": c} for c in cols]
            self.rowcount = len(self._override_rows)
            return

        translated = sql.replace("%s", "?")
        translated = translated.replace("EXTRACT(EPOCH FROM NOW())", "now_epoch()")
        translated = re.sub(r"\bFOR\s+UPDATE\s+SKIP\s+LOCKED\b", "", translated, flags=re.IGNORECASE)
        translated = re.sub(r"\bUPDATE\s+(\w+)\s+(t)\b", r"UPDATE \1 AS \2", translated)

        if "RETURNING" in translated:
            head, returning = translated.split("RETURNING", 1)
            # SQLite RETURNING only allows unqualified target-table column names.
            returning = re.sub(r"\b(?:t|claimed)\.(\w+)", r"\1", returning)
            translated = f"{head}RETURNING{returning}"

        self._cur.execute(translated, params)
        self.rowcount = self._cur.rowcount

    def fetchone(self):
        if self._override_rows is not None:
            return self._override_rows[0] if self._override_rows else None
        row = self._cur.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        if self._override_rows is not None:
            return list(self._override_rows)
        return [dict(row) for row in self._cur.fetchall()]


class _SQLiteCompatConnection:
    """Thin psycopg2-like wrapper around an isolated in-memory SQLite database."""

    def __init__(self, now_fn):
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("now_epoch", 0, now_fn)
        self._init_schema()

    def _init_schema(self):
        self._conn.execute(
            """
            CREATE TABLE memory_agent (
                id INTEGER PRIMARY KEY,
                document TEXT,
                embedding TEXT,
                embedding_source_text TEXT,
                embedding_status TEXT,
                embedding_queued_at TEXT,
                embedding_started_at TEXT,
                embedding_finished_at TEXT,
                embedding_available_at TEXT,
                embedding_attempts INTEGER DEFAULT 0,
                embedding_error TEXT,
                needs_enrichment TEXT
            )
            """
        )
        self._conn.commit()

    def cursor(self):
        return _SQLiteCompatCursor(self._conn)

    def commit(self):
        self._conn.commit()

    def close(self):
        # Keep in-memory DB open across multiple migrate_table calls in a test.
        pass

    def destroy(self):
        self._conn.close()

    def insert_row(self, **fields):
        defaults = {
            "id": 1,
            "document": "hello world",
            "embedding": None,
            "embedding_source_text": None,
            "embedding_status": "pending",
            "embedding_queued_at": "1000.0",
            "embedding_started_at": None,
            "embedding_finished_at": None,
            "embedding_available_at": "1000.0",
            "embedding_attempts": 0,
            "embedding_error": None,
            "needs_enrichment": "false",
        }
        defaults.update(fields)
        columns = ", ".join(defaults.keys())
        placeholders = ", ".join("?" for _ in defaults)
        self._conn.execute(
            f"INSERT INTO memory_agent ({columns}) VALUES ({placeholders})",
            tuple(defaults.values()),
        )
        self._conn.commit()

    def get_row(self, row_id: int):
        cur = self._conn.execute("SELECT * FROM memory_agent WHERE id = ?", (row_id,))
        row = cur.fetchone()
        return dict(row) if row is not None else None


class EmbeddingLeaseTests(unittest.TestCase):
    def setUp(self):
        self.now = 10_000.0
        self.db = _SQLiteCompatConnection(lambda: self.now)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.status_path = os.path.join(self.tmpdir.name, "embedding-worker.json")

    def tearDown(self):
        self.db.destroy()
        self.tmpdir.cleanup()

    def _patch_env(self):
        return patch.multiple(
            migrate_vectors,
            STATUS_PATH=self.status_path,
            PROCESSING_STALE_AFTER_SECONDS=900,
            CONCURRENCY=1,
            BATCH_SIZE=100,
        )

    def test_active_processing_row_resists_reclaim_by_concurrent_worker(self):
        self.db.insert_row(
            id=101,
            document="active lease doc",
            embedding=None,
            embedding_status="pending",
            embedding_available_at=str(self.now - 10),
        )

        worker1_entered = asyncio.Event()
        release_worker1 = asyncio.Event()
        embed_calls = []

        async def fake_get_embedding(session, text):
            embed_calls.append(text)
            worker1_entered.set()
            await release_worker1.wait()
            return [0.25, 0.75]

        async def fake_connect():
            return self.db

        async def scenario():
            with self._patch_env(), \
                 patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
                 patch.object(migrate_vectors, "get_embedding", side_effect=fake_get_embedding), \
                 patch.object(migrate_vectors.time, "time", side_effect=lambda: self.now):
                task1 = asyncio.create_task(migrate_vectors.migrate_table("agent"))
                await asyncio.wait_for(worker1_entered.wait(), timeout=2.0)

                # Row is now committed with embedding IS NULL and active processing lease.
                in_flight = self.db.get_row(101)
                self.assertEqual(in_flight["embedding_status"], "processing")
                self.assertIsNone(in_flight["embedding"])
                self.assertEqual(in_flight["embedding_attempts"], 1)

                # Second concurrent worker runs while lease is fresh (only 30s elapsed).
                self.now += 30.0
                worker2_result = await migrate_vectors.migrate_table("agent")
                self.assertEqual(worker2_result, 0)
                self.assertEqual(len(embed_calls), 1)
                self.assertEqual(self.db.get_row(101)["embedding_attempts"], 1)

                release_worker1.set()
                worker1_result = await task1
                self.assertEqual(worker1_result, 1)

        asyncio.run(scenario())
        final_row = self.db.get_row(101)
        self.assertEqual(final_row["embedding_status"], "done")
        self.assertEqual(final_row["embedding"], "[0.25,0.75]")
        self.assertEqual(final_row["embedding_attempts"], 1)

    def test_stale_and_empty_started_at_leases_reclaim_after_timeout(self):
        # Row 1: fresh active lease (should NOT be reclaimed)
        self.db.insert_row(
            id=1,
            document="fresh lease",
            embedding=None,
            embedding_status="processing",
            embedding_started_at=str(self.now - 100),
            embedding_attempts=1,
            embedding_available_at=None,
        )
        # Row 2: stale lease older than 900s (SHOULD be reclaimed)
        self.db.insert_row(
            id=2,
            document="stale lease",
            embedding=None,
            embedding_status="processing",
            embedding_started_at=str(self.now - 901),
            embedding_attempts=1,
            embedding_available_at=None,
        )
        # Row 3: processing with empty started_at (SHOULD be reclaimed immediately)
        self.db.insert_row(
            id=3,
            document="empty started_at lease",
            embedding=None,
            embedding_status="processing",
            embedding_started_at="",
            embedding_attempts=1,
            embedding_available_at=None,
        )
        # Row 4: processing with NULL started_at (SHOULD be reclaimed immediately)
        self.db.insert_row(
            id=4,
            document="null started_at lease",
            embedding=None,
            embedding_status="processing",
            embedding_started_at=None,
            embedding_attempts=1,
            embedding_available_at=None,
        )

        claimed_docs = []

        async def fake_get_embedding(session, text):
            claimed_docs.append(text)
            return [1.0, 0.0]

        async def fake_connect():
            return self.db

        with self._patch_env(), \
             patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
             patch.object(migrate_vectors, "get_embedding", side_effect=fake_get_embedding), \
             patch.object(migrate_vectors.time, "time", side_effect=lambda: self.now):
            processed = asyncio.run(migrate_vectors.migrate_table("agent"))

        self.assertEqual(processed, 3)
        self.assertEqual(
            set(claimed_docs),
            {"stale lease", "empty started_at lease", "null started_at lease"},
        )
        # Fresh lease untouched
        self.assertEqual(self.db.get_row(1)["embedding_status"], "processing")
        self.assertEqual(self.db.get_row(1)["embedding_attempts"], 1)
        # Reclaimed rows completed with incremented attempts
        for row_id in (2, 3, 4):
            row = self.db.get_row(row_id)
            self.assertEqual(row["embedding_status"], "done")
            self.assertEqual(row["embedding_attempts"], 2)

    def test_legacy_null_embedding_rows_with_null_or_done_status_still_qualify(self):
        self.db.insert_row(
            id=10,
            document="legacy null status",
            embedding=None,
            embedding_status=None,
            embedding_available_at=None,
        )
        self.db.insert_row(
            id=11,
            document="legacy done status without vector",
            embedding=None,
            embedding_status="done",
            embedding_available_at=None,
        )

        async def fake_get_embedding(session, text):
            return [0.5, 0.5]

        async def fake_connect():
            return self.db

        with self._patch_env(), \
             patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
             patch.object(migrate_vectors, "get_embedding", side_effect=fake_get_embedding), \
             patch.object(migrate_vectors.time, "time", side_effect=lambda: self.now):
            processed = asyncio.run(migrate_vectors.migrate_table("agent"))

        self.assertEqual(processed, 2)
        self.assertEqual(self.db.get_row(10)["embedding_status"], "done")
        self.assertEqual(self.db.get_row(11)["embedding_status"], "done")

    def test_process_row_skips_stale_done_write_after_update_reset(self):
        self.db.insert_row(
            id=20,
            document="updated content",
            embedding=None,
            embedding_status="pending",
            embedding_started_at=None,
            embedding_attempts=0,
            embedding_available_at=str(self.now),
        )
        stale_claimed_row = {
            "id": 20,
            "document": "old content",
            "embedding_source_text": None,
            "embedding_started_at": "9900.0",
            "embedding_attempts": 1,
        }

        async def fake_get_embedding(session, text):
            return [0.1, 0.2]

        with patch.object(migrate_vectors, "get_embedding", side_effect=fake_get_embedding):
            result = asyncio.run(
                migrate_vectors.process_row(None, "memory_agent", stale_claimed_row, self.db, asyncio.Lock())
            )

        self.assertFalse(result)
        row = self.db.get_row(20)
        self.assertEqual(row["embedding_status"], "pending")
        self.assertIsNone(row["embedding"])
        self.assertIsNone(row["embedding_started_at"])
        self.assertEqual(row["embedding_attempts"], 0)

    def test_process_row_skips_stale_done_write_after_reclaim(self):
        self.db.insert_row(
            id=21,
            document="reclaimed doc",
            embedding=None,
            embedding_status="processing",
            embedding_started_at="10500.0",
            embedding_attempts=2,
            embedding_available_at=None,
        )
        stale_claimed_row = {
            "id": 21,
            "document": "reclaimed doc",
            "embedding_source_text": None,
            "embedding_started_at": "9000.0",
            "embedding_attempts": 1,
        }

        async def fake_get_embedding(session, text):
            return [0.3, 0.4]

        with patch.object(migrate_vectors, "get_embedding", side_effect=fake_get_embedding):
            result = asyncio.run(
                migrate_vectors.process_row(None, "memory_agent", stale_claimed_row, self.db, asyncio.Lock())
            )

        self.assertFalse(result)
        row = self.db.get_row(21)
        self.assertEqual(row["embedding_status"], "processing")
        self.assertEqual(row["embedding_started_at"], "10500.0")
        self.assertEqual(row["embedding_attempts"], 2)
        self.assertIsNone(row["embedding"])

    def test_process_row_skips_stale_retry_write_after_update_or_reclaim(self):
        # Case A: reset to pending by /update
        self.db.insert_row(
            id=30,
            document="new content",
            embedding=None,
            embedding_status="pending",
            embedding_started_at=None,
            embedding_attempts=0,
            embedding_available_at=str(self.now),
        )
        # Case B: reclaimed by another worker
        self.db.insert_row(
            id=31,
            document="reclaimed doc",
            embedding=None,
            embedding_status="processing",
            embedding_started_at="10500.0",
            embedding_attempts=2,
            embedding_available_at=None,
        )
        # Case C: worker still holds valid lease -> retry write should apply
        self.db.insert_row(
            id=32,
            document="still owned doc",
            embedding=None,
            embedding_status="processing",
            embedding_started_at="9950.0",
            embedding_attempts=1,
            embedding_available_at=None,
        )

        async def fake_get_embedding_fail(session, text):
            return None

        async def run_all():
            lock = asyncio.Lock()
            with patch.object(migrate_vectors, "get_embedding", side_effect=fake_get_embedding_fail):
                res_a = await migrate_vectors.process_row(
                    None,
                    "memory_agent",
                    {"id": 30, "document": "old", "embedding_source_text": None, "embedding_started_at": "9900.0", "embedding_attempts": 1},
                    self.db,
                    lock,
                )
                res_b = await migrate_vectors.process_row(
                    None,
                    "memory_agent",
                    {"id": 31, "document": "old", "embedding_source_text": None, "embedding_started_at": "9000.0", "embedding_attempts": 1},
                    self.db,
                    lock,
                )
                res_c = await migrate_vectors.process_row(
                    None,
                    "memory_agent",
                    {"id": 32, "document": "still owned doc", "embedding_source_text": None, "embedding_started_at": "9950.0", "embedding_attempts": 1},
                    self.db,
                    lock,
                )
            return res_a, res_b, res_c

        res_a, res_b, res_c = asyncio.run(run_all())
        self.assertEqual((res_a, res_b, res_c), (False, False, False))

        row_a = self.db.get_row(30)
        self.assertEqual(row_a["embedding_status"], "pending")
        self.assertIsNone(row_a["embedding_error"])
        self.assertEqual(row_a["embedding_attempts"], 0)

        row_b = self.db.get_row(31)
        self.assertEqual(row_b["embedding_status"], "processing")
        self.assertEqual(row_b["embedding_started_at"], "10500.0")
        self.assertEqual(row_b["embedding_attempts"], 2)
        self.assertIsNone(row_b["embedding_error"])

        row_c = self.db.get_row(32)
        self.assertEqual(row_c["embedding_status"], "retry")
        self.assertEqual(row_c["embedding_error"], "Failed to generate embedding.")

    def test_main_due_count_avoids_busy_polling_on_active_leases(self):
        # Only an active processing row exists; embedding_available_at is in the past.
        self.db.insert_row(
            id=40,
            document="in flight",
            embedding=None,
            embedding_status="processing",
            embedding_started_at=str(self.now - 30),
            embedding_attempts=1,
            embedding_available_at=str(self.now - 60),
        )

        sleep_durations = []

        class _StopLoop(Exception):
            pass

        async def fake_sleep(seconds):
            sleep_durations.append(seconds)
            raise _StopLoop()

        async def fake_migrate_table(category, conn=None):
            return 0

        async def fake_connect():
            return self.db

        with self._patch_env(), \
             patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent"}), \
             patch.object(migrate_vectors, "migrate_table", side_effect=fake_migrate_table), \
             patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
             patch.object(migrate_vectors.asyncio, "sleep", side_effect=fake_sleep):
            with self.assertRaises(_StopLoop):
                asyncio.run(migrate_vectors.main())

        # Active lease is not due, so main() sleeps 30s instead of busy-polling at 5s.
        self.assertEqual(sleep_durations, [30])

        # Once the lease becomes stale, due_count > 0 so main() sleeps 5s.
        self.now += 1000.0
        sleep_durations.clear()
        with self._patch_env(), \
             patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent"}), \
             patch.object(migrate_vectors, "migrate_table", side_effect=fake_migrate_table), \
             patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
             patch.object(migrate_vectors.asyncio, "sleep", side_effect=fake_sleep):
            with self.assertRaises(_StopLoop):
                asyncio.run(migrate_vectors.main())

        self.assertEqual(sleep_durations, [5])

    def test_ten_minute_ollama_outage_recovers_without_stranding_and_empty_text_stays_failed(self):
        self.db.insert_row(
            id=50,
            document="first valid memory",
            embedding=None,
            embedding_status="pending",
            embedding_available_at=str(self.now - 1),
        )
        self.db.insert_row(
            id=51,
            document="second valid memory",
            embedding=None,
            embedding_status="pending",
            embedding_available_at=str(self.now - 1),
        )
        self.db.insert_row(
            id=52,
            document="   ",
            embedding=None,
            embedding_status="pending",
            embedding_available_at=str(self.now - 1),
        )

        ollama_healthy = False

        class _OutageResponse:
            def __init__(self, healthy, count=1):
                self.status = 200 if healthy else 503
                self._count = count

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self):
                return {"embeddings": [[0.2, 0.8] for _ in range(self._count)]}

            async def text(self):
                return "service unavailable"

        class _OutageSession:
            def post(self, url, json=None, timeout=None):
                count = len(json["input"]) if isinstance(json, dict) and isinstance(json.get("input"), list) else 1
                return _OutageResponse(ollama_healthy, count=count)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        async def fake_connect():
            return self.db

        with self._patch_env(), \
             patch.object(migrate_vectors, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.0), \
             patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
             patch.object(migrate_vectors.aiohttp, "ClientSession", return_value=_OutageSession()), \
             patch.object(migrate_vectors.time, "time", side_effect=lambda: self.now):
            # Simulate a 10-minute (600s) Ollama outage in 30s ticks
            for _ in range(21):
                asyncio.run(migrate_vectors.migrate_table("agent"))
                self.now += 30.0

            # Empty text row failed on attempt 1 with NULL embedding_available_at and was never re-claimed
            empty_row = self.db.get_row(52)
            self.assertEqual(empty_row["embedding_status"], "failed")
            self.assertIsNone(empty_row["embedding_available_at"])
            self.assertEqual(empty_row["embedding_attempts"], 1)

            # Valid rows are still in retry (not stranded in permanent failed)
            for row_id in (50, 51):
                row = self.db.get_row(row_id)
                self.assertEqual(row["embedding_status"], "retry")
                self.assertIsNotNone(row["embedding_available_at"])

            # Ollama recovers -> advance past next backoff window and run worker
            ollama_healthy = True
            max_avail = max(
                float(self.db.get_row(50)["embedding_available_at"]),
                float(self.db.get_row(51)["embedding_available_at"]),
            )
            self.now = max_avail + 1.0
            processed = asyncio.run(migrate_vectors.migrate_table("agent"))

        self.assertEqual(processed, 2)
        for row_id in (50, 51):
            row = self.db.get_row(row_id)
            self.assertEqual(row["embedding_status"], "done")
            self.assertEqual(row["embedding"], "[0.2,0.8]")
            self.assertIsNone(row["embedding_available_at"])
        # Empty text row still never re-claimed
        self.assertEqual(self.db.get_row(52)["embedding_attempts"], 1)

    def test_cooldown_self_healing_reclaims_transient_failed_row_and_reports_degraded(self):
        self.db.insert_row(
            id=60,
            document="transiently failing doc",
            embedding=None,
            embedding_status="pending",
            embedding_available_at=str(self.now - 1),
        )

        ollama_healthy = False

        class _ToggleResponse:
            def __init__(self, healthy):
                self.status = 200 if healthy else 503

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self):
                return {"embeddings": [[0.6, 0.4]]}

            async def text(self):
                return "upstream 503"

        class _ToggleSession:
            def post(self, url, json=None, timeout=None):
                return _ToggleResponse(ollama_healthy)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        async def fake_connect():
            return self.db

        saved_statuses = []

        class _StopLoop(Exception):
            pass

        async def fake_sleep(seconds):
            raise _StopLoop()

        with self._patch_env(), \
             patch.object(migrate_vectors, "EMBEDDING_MAX_ATTEMPTS", 2), \
             patch.object(migrate_vectors, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.0), \
             patch.object(migrate_vectors, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0), \
             patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
             patch.object(migrate_vectors.aiohttp, "ClientSession", return_value=_ToggleSession()), \
             patch.object(migrate_vectors.time, "time", side_effect=lambda: self.now):
            # Attempt 1 -> retry
            asyncio.run(migrate_vectors.migrate_table("agent"))
            row = self.db.get_row(60)
            self.assertEqual(row["embedding_status"], "retry")
            self.assertEqual(row["embedding_attempts"], 1)

            # Attempt 2 -> failed with 1800s cooldown scheduled
            self.now = float(row["embedding_available_at"]) + 1.0
            asyncio.run(migrate_vectors.migrate_table("agent"))
            row = self.db.get_row(60)
            self.assertEqual(row["embedding_status"], "failed")
            self.assertEqual(row["embedding_attempts"], 2)
            self.assertIsNotNone(row["embedding_available_at"])
            cooldown_until = float(row["embedding_available_at"])
            self.assertAlmostEqual(cooldown_until, self.now + 1800.0, delta=1.0)

            # Before cooldown expires: not claimed, and main() reports degraded with failed_items=1
            self.now += 600.0
            self.assertEqual(asyncio.run(migrate_vectors.migrate_table("agent")), 0)
            self.assertEqual(self.db.get_row(60)["embedding_attempts"], 2)

            with patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent"}), \
                 patch.object(migrate_vectors, "save_status", side_effect=saved_statuses.append), \
                 patch.object(migrate_vectors.asyncio, "sleep", side_effect=fake_sleep):
                with self.assertRaises(_StopLoop):
                    asyncio.run(migrate_vectors.main())

            self.assertEqual(saved_statuses[-1]["status"], "degraded")
            self.assertEqual(saved_statuses[-1]["details"]["failed_items"], 1)

            # After cooldown expires and Ollama recovers: row self-heals to done
            ollama_healthy = True
            self.now = cooldown_until + 1.0
            any_left, due_left, failed_count = migrate_vectors._check_remaining_work(self.db, ["agent"])
            self.assertTrue(any_left)
            self.assertTrue(due_left)
            self.assertEqual(failed_count, 1)

            processed = asyncio.run(migrate_vectors.migrate_table("agent"))
            self.assertEqual(processed, 1)
            healed = self.db.get_row(60)
            self.assertEqual(healed["embedding_status"], "done")
            self.assertEqual(healed["embedding"], "[0.6,0.4]")
            self.assertIsNone(healed["embedding_available_at"])
            self.assertEqual(healed["embedding_attempts"], 3)

            # Once healed, main() reports idle again
            saved_statuses.clear()
            with patch.dict(os.environ, {"MEMORY_CATEGORIES": "agent"}), \
                 patch.object(migrate_vectors, "save_status", side_effect=saved_statuses.append), \
                 patch.object(migrate_vectors.asyncio, "sleep", side_effect=fake_sleep):
                with self.assertRaises(_StopLoop):
                    asyncio.run(migrate_vectors.main())
            self.assertEqual(saved_statuses[-1]["status"], "idle")

    def test_ollama_404_outage_recovers_all_rows_to_done_without_stranding(self):
        for row_id in range(70, 75):
            self.db.insert_row(
                id=row_id,
                document=f"cold-start memory {row_id}",
                embedding=None,
                embedding_status="pending",
                embedding_available_at=str(self.now - 1),
            )

        ollama_ready = False

        class _ColdStartResponse:
            def __init__(self, ready, count=1):
                self.status = 200 if ready else 404
                self._count = count

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self):
                return {"embeddings": [[0.3, 0.7] for _ in range(self._count)]}

            async def text(self):
                return '{"error":"model \'qwen3-embedding:4b\' not found, try pulling it first"}'

        class _ColdStartSession:
            def __init__(self):
                self.calls = 0

            def post(self, url, json=None, timeout=None):
                self.calls += 1
                count = len(json["input"]) if isinstance(json, dict) and isinstance(json.get("input"), list) else 1
                return _ColdStartResponse(ollama_ready, count=count)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        async def fake_connect():
            return self.db

        session = _ColdStartSession()
        with self._patch_env(), \
             patch.object(migrate_vectors, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.0), \
             patch.object(migrate_vectors, "EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD", 3), \
             patch.object(migrate_vectors, "EMBEDDING_CIRCUIT_BREAKER_RELEASE_DELAY_SECONDS", 30.0), \
             patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
             patch.object(migrate_vectors.aiohttp, "ClientSession", return_value=session), \
             patch.object(migrate_vectors.time, "time", side_effect=lambda: self.now):
            # Batch hits HTTP 404 before model finishes pulling.
            processed_during_outage = asyncio.run(migrate_vectors.migrate_table("agent"))
            self.assertEqual(processed_during_outage, 0)

            # Zero rows are stranded with NULL embedding_available_at.
            max_avail = 0.0
            for row_id in range(70, 75):
                row = self.db.get_row(row_id)
                self.assertEqual(row["embedding_status"], "retry")
                self.assertIsNotNone(row["embedding_available_at"])
                max_avail = max(max_avail, float(row["embedding_available_at"]))

            # Model finishes loading -> Ollama returns HTTP 200 and clock advances.
            ollama_ready = True
            self.now = max_avail + 1.0
            processed_after_recovery = asyncio.run(migrate_vectors.migrate_table("agent"))

        self.assertEqual(processed_after_recovery, 5)
        for row_id in range(70, 75):
            row = self.db.get_row(row_id)
            self.assertEqual(row["embedding_status"], "done")
            self.assertEqual(row["embedding"], "[0.3,0.7]")
            self.assertIsNone(row["embedding_available_at"])

    def test_batch_circuit_breaker_stops_after_three_404_requests_and_releases_remaining_seven(self):
        for row_id in range(80, 90):
            self.db.insert_row(
                id=row_id,
                document=f"queued memory {row_id}",
                embedding=None,
                embedding_status="pending",
                embedding_available_at=str(self.now - 1),
                embedding_attempts=0,
            )

        ollama_ready = False

        class _BreakerResponse:
            def __init__(self, ready):
                self.status = 200 if ready else 404

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self):
                return {"embeddings": [[0.5, 0.5]]}

            async def text(self):
                return '{"error":"model not found"}'

        class _BreakerSession:
            def __init__(self):
                self.calls = 0

            def post(self, url, json=None, timeout=None):
                self.calls += 1
                return _BreakerResponse(ollama_ready)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        async def fake_connect():
            return self.db

        session = _BreakerSession()
        saved_statuses = []
        with self._patch_env(), \
             patch.object(migrate_vectors, "EMBED_BATCH_SIZE", 1), \
             patch.object(migrate_vectors, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.0), \
             patch.object(migrate_vectors, "EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD", 3), \
             patch.object(migrate_vectors, "EMBEDDING_CIRCUIT_BREAKER_RELEASE_DELAY_SECONDS", 30.0), \
             patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
             patch.object(migrate_vectors, "save_status", side_effect=saved_statuses.append), \
             patch.object(migrate_vectors.aiohttp, "ClientSession", return_value=session), \
             patch.object(migrate_vectors.time, "time", side_effect=lambda: self.now):
            processed = asyncio.run(migrate_vectors.migrate_table("agent"))
            self.assertEqual(processed, 0)
            self.assertEqual(session.calls, 3)

            # Degraded status snapshot records the triggering 404 error.
            self.assertEqual(saved_statuses[-1]["status"], "degraded")
            self.assertIn("404", saved_statuses[-1]["last_error"])
            self.assertTrue(saved_statuses[-1]["details"]["circuit_breaker_tripped"])
            self.assertEqual(saved_statuses[-1]["details"]["released_in_batch"], 7)

            # Verify 3 attempted rows (attempts=1) and 7 released rows (attempts=0), all in retry with non-null delay.
            attempted_rows = []
            released_rows = []
            max_avail = 0.0
            for row_id in range(80, 90):
                row = self.db.get_row(row_id)
                self.assertEqual(row["embedding_status"], "retry")
                self.assertIsNotNone(row["embedding_available_at"])
                max_avail = max(max_avail, float(row["embedding_available_at"]))
                if row["embedding_attempts"] == 1:
                    attempted_rows.append(row_id)
                elif row["embedding_attempts"] == 0:
                    released_rows.append(row_id)
                else:
                    self.fail(f"Unexpected embedding_attempts={row['embedding_attempts']} for row {row_id}")

            self.assertEqual(len(attempted_rows), 3)
            self.assertEqual(len(released_rows), 7)

            # After Ollama recovers and retry delay elapses, all 10 rows embed to done.
            ollama_ready = True
            self.now = max_avail + 1.0
            recovered = asyncio.run(migrate_vectors.migrate_table("agent"))

        self.assertEqual(recovered, 10)
        for row_id in range(80, 90):
            row = self.db.get_row(row_id)
            self.assertEqual(row["embedding_status"], "done")
            self.assertEqual(row["embedding"], "[0.5,0.5]")
            self.assertIsNone(row["embedding_available_at"])

    def test_provider_401_and_403_schedule_cooldown_and_recover_after_expiry(self):
        for idx, status_code in enumerate((401, 403)):
            with self.subTest(status_code=status_code):
                self.db.destroy()
                self.now = 20_000.0 + idx * 10_000.0
                self.db = _SQLiteCompatConnection(lambda: self.now)

                for row_id in range(1, 6):
                    self.db.insert_row(
                        id=row_id,
                        document=f"auth-protected memory {row_id}",
                        embedding=None,
                        embedding_status="pending",
                        embedding_available_at=str(self.now - 1),
                        embedding_attempts=0,
                    )

                ollama_healthy = False

                class _AuthResponse:
                    def __init__(self, healthy, code):
                        self.status = 200 if healthy else code

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, exc_type, exc, tb):
                        return False

                    async def json(self):
                        return {"embeddings": [[0.9, 0.1]]}

                    async def text(self):
                        return f"http {status_code} proxy auth error"

                class _AuthSession:
                    def __init__(self):
                        self.calls = 0

                    def post(self, url, json=None, timeout=None):
                        self.calls += 1
                        return _AuthResponse(ollama_healthy, status_code)

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, exc_type, exc, tb):
                        return False

                async def fake_connect():
                    return self.db

                session = _AuthSession()
                saved_statuses = []
                with self._patch_env(), \
                     patch.object(migrate_vectors, "EMBED_BATCH_SIZE", 1), \
                     patch.object(migrate_vectors, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0), \
                     patch.object(migrate_vectors, "EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD", 3), \
                     patch.object(migrate_vectors, "EMBEDDING_CIRCUIT_BREAKER_RELEASE_DELAY_SECONDS", 30.0), \
                     patch.object(migrate_vectors, "connect_db_with_retry", side_effect=fake_connect), \
                     patch.object(migrate_vectors, "save_status", side_effect=saved_statuses.append), \
                     patch.object(migrate_vectors.aiohttp, "ClientSession", return_value=session), \
                     patch.object(migrate_vectors.time, "time", side_effect=lambda: self.now):
                    processed = asyncio.run(migrate_vectors.migrate_table("agent"))
                    self.assertEqual(processed, 0)
                    self.assertEqual(session.calls, 3)
                    self.assertEqual(saved_statuses[-1]["status"], "degraded")
                    self.assertIn(str(status_code), saved_statuses[-1]["last_error"])

                    failed_rows = []
                    released_rows = []
                    max_cooldown = 0.0
                    for row_id in range(1, 6):
                        row = self.db.get_row(row_id)
                        self.assertIsNotNone(row["embedding_available_at"])
                        avail = float(row["embedding_available_at"])
                        if row["embedding_status"] == "failed":
                            failed_rows.append(row_id)
                            max_jitter = 1800.0 * migrate_vectors.EMBEDDING_BACKOFF_JITTER_RATIO
                            self.assertAlmostEqual(avail, self.now + 1800.0, delta=max_jitter + 1.0)
                            max_cooldown = max(max_cooldown, avail)
                        elif row["embedding_status"] == "retry":
                            released_rows.append(row_id)
                            self.assertEqual(row["embedding_attempts"], 0)
                        else:
                            self.fail(f"Unexpected status {row['embedding_status']} for row {row_id}")

                    self.assertEqual(len(failed_rows), 3)
                    self.assertEqual(len(released_rows), 2)

                    # Before cooldown expires, failed rows are not reclaimed; once Ollama returns 200
                    # and cooldown expires, all 5 rows recover to done.
                    ollama_healthy = True
                    self.now = max_cooldown + 1.0
                    recovered = asyncio.run(migrate_vectors.migrate_table("agent"))

                self.assertEqual(recovered, 5)
                for row_id in range(1, 6):
                    row = self.db.get_row(row_id)
                    self.assertEqual(row["embedding_status"], "done")
                    self.assertEqual(row["embedding"], "[0.9,0.1]")
                    self.assertIsNone(row["embedding_available_at"])


if __name__ == "__main__":
    unittest.main()

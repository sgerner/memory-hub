import importlib.util
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2
from fastapi import HTTPException

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("api_schema_cache_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


BASE_AND_CONTROL_COLS = set(api.BASE_TABLE_COLUMNS) | set(api.CONTROL_COLUMNS.keys())


def _make_mock_conn(cursor=None):
    cur = cursor or MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    return conn, cur


class SchemaCacheWriteTests(unittest.TestCase):
    def setUp(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def tearDown(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def test_steady_state_remember_skips_ddl_and_preserves_cache(self):
        initial_cols = BASE_AND_CONTROL_COLS | {"source", "topic"}
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (set(initial_cols), True)

        conn, cursor = _make_mock_conn()
        cursor.fetchone.return_value = {"id": 101}

        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(
                api.MemoryCreate(
                    content="steady state memory",
                    category="agent",
                    metadata={"source": "chat", "topic": "cache"},
                )
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["memory"]["id"], 101)
        self.assertEqual(cursor.execute.call_count, 1)
        executed_sql = cursor.execute.call_args.args[0]
        self.assertTrue(executed_sql.strip().startswith("INSERT INTO memory_agent"))
        self.assertEqual(conn.commit.call_count, 1)
        with api.schema_cache_lock:
            cached = api.schema_cache.get("memory_agent")
        self.assertIsNotNone(cached)
        self.assertEqual(cached[0], initial_cols)
        self.assertTrue(cached[1])

    def test_steady_state_update_skips_ddl_and_preserves_cache(self):
        initial_cols = BASE_AND_CONTROL_COLS | {"source", "priority"}
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (set(initial_cols), True)

        conn, cursor = _make_mock_conn()

        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.update(
                api.MemoryUpdate(
                    id="101",
                    category="agent",
                    content="updated content",
                    metadata={"source": "chat", "priority": "high"},
                )
            )

        self.assertTrue(result["success"])
        self.assertTrue(result["embedding_queued"])
        self.assertEqual(cursor.execute.call_count, 1)
        executed_sql = cursor.execute.call_args.args[0]
        self.assertTrue(executed_sql.strip().startswith("UPDATE memory_agent SET"))
        self.assertEqual(conn.commit.call_count, 1)
        with api.schema_cache_lock:
            cached = api.schema_cache.get("memory_agent")
        self.assertIsNotNone(cached)
        self.assertEqual(cached[0], initial_cols)
        self.assertTrue(cached[1])

    def test_new_metadata_column_updates_cache_in_place_and_preserves_lexical_ready(self):
        initial_cols = BASE_AND_CONTROL_COLS | {"source"}
        original_set = set(initial_cols)
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (original_set, True)

        conn, cursor = _make_mock_conn()
        cursor.fetchall.return_value = [{"column_name": col} for col in initial_cols]
        cursor.fetchone.return_value = {"id": 202}

        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(
                api.MemoryCreate(
                    content="memory with new column",
                    category="agent",
                    metadata={"source": "chat", "priority": "urgent"},
                )
            )

        self.assertTrue(result["success"])
        executed_sqls = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS memory_agent" in sql for sql in executed_sqls))
        self.assertEqual(executed_sqls[0], "SET LOCAL lock_timeout = '1s'")
        self.assertTrue(any("ALTER TABLE memory_agent ADD COLUMN IF NOT EXISTS priority TEXT" in sql for sql in executed_sqls))
        self.assertEqual(conn.commit.call_count, 2)  # slow-path DDL commit + INSERT commit

        with api.schema_cache_lock:
            cached_cols, lexical_ready = api.schema_cache["memory_agent"]
        self.assertTrue(lexical_ready)
        self.assertIn("priority", cached_cols)
        self.assertIsNot(cached_cols, original_set)

        # Next write with the newly added column takes the fast path.
        cursor.reset_mock()
        conn.reset_mock()
        conn.cursor.return_value.__enter__.return_value = cursor
        cursor.fetchone.return_value = {"id": 203}

        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            api.remember(
                api.MemoryCreate(
                    content="second write",
                    category="agent",
                    metadata={"source": "chat", "priority": "normal"},
                )
            )
        self.assertEqual(cursor.execute.call_count, 1)
        self.assertEqual(conn.commit.call_count, 1)

    def test_table_search_metadata_hits_cache_after_steady_and_slow_writes(self):
        initial_cols = BASE_AND_CONTROL_COLS | {"source"}
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (set(initial_cols), True)

        conn, write_cur = _make_mock_conn()
        write_cur.fetchone.return_value = {"id": 1}

        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            api.remember(api.MemoryCreate(content="steady", category="agent", metadata={"source": "chat"}))

        search_cur = MagicMock()
        cols, lexical_ready = api.table_search_metadata(search_cur, "memory_agent")
        self.assertEqual(search_cur.execute.call_count, 0)
        self.assertEqual(cols, initial_cols)
        self.assertTrue(lexical_ready)

        # Slow-path update adding a new column preserves lexical_ready so search still hits cache.
        write_cur.reset_mock()
        write_cur.fetchall.return_value = [{"column_name": col} for col in initial_cols]
        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            api.update(api.MemoryUpdate(id="1", category="agent", metadata={"new_tag": "v1"}))

        search_cur.reset_mock()
        cols_after, lexical_after = api.table_search_metadata(search_cur, "memory_agent")
        self.assertEqual(search_cur.execute.call_count, 0)
        self.assertIn("new_tag", cols_after)
        self.assertTrue(lexical_after)

    def test_empty_schema_cache_entry_falls_through_to_table_creation(self):
        # Simulate existing_columns() caching (set(), False) for a non-existent table.
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (set(), False)

        conn, cursor = _make_mock_conn()
        cursor.fetchall.return_value = [{"column_name": col} for col in api.BASE_TABLE_COLUMNS]

        api._ensure_table(conn, "agent", {"source": "cli"})

        executed_sqls = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS memory_agent" in sql for sql in executed_sqls))
        for control_col in api.CONTROL_COLUMNS:
            self.assertTrue(
                any(f"ALTER TABLE memory_agent ADD COLUMN IF NOT EXISTS {control_col}" in sql for sql in executed_sqls)
            )
        self.assertTrue(any("ALTER TABLE memory_agent ADD COLUMN IF NOT EXISTS source TEXT" in sql for sql in executed_sqls))
        self.assertEqual(conn.commit.call_count, 1)

        with api.schema_cache_lock:
            cached_cols, lexical_ready = api.schema_cache["memory_agent"]
        self.assertTrue((BASE_AND_CONTROL_COLS | {"source"}).issubset(cached_cols))
        self.assertFalse(lexical_ready)

    def test_concurrent_new_columns_merge_into_fresh_set(self):
        # Prior cache has col_a added by a concurrent request while this request's
        # information_schema snapshot only saw BASE_AND_CONTROL_COLS.
        prior_cols = BASE_AND_CONTROL_COLS | {"col_a"}
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (prior_cols, True)

        conn, cursor = _make_mock_conn()
        cursor.fetchall.return_value = [{"column_name": col} for col in BASE_AND_CONTROL_COLS]

        api._ensure_table(conn, "agent", {"col_b": "value"})

        with api.schema_cache_lock:
            merged_cols, lexical_ready = api.schema_cache["memory_agent"]
        self.assertIsNot(merged_cols, prior_cols)
        self.assertIn("col_a", merged_cols)
        self.assertIn("col_b", merged_cols)
        self.assertTrue(lexical_ready)

    def test_remember_recovers_from_stale_cache_errors(self):
        for exc_cls in (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
            with self.subTest(error=exc_cls.__name__):
                stale_cols = BASE_AND_CONTROL_COLS | {"source"}
                with api.schema_cache_lock:
                    api.schema_cache["memory_agent"] = (set(stale_cols), True)

                conn, cursor = _make_mock_conn()
                insert_attempts = {"count": 0}

                def execute_side_effect(sql, params=None):
                    if sql.strip().startswith("INSERT INTO memory_agent"):
                        insert_attempts["count"] += 1
                        if insert_attempts["count"] == 1:
                            raise exc_cls("stale schema")

                cursor.execute.side_effect = execute_side_effect
                cursor.fetchall.return_value = [{"column_name": col} for col in BASE_AND_CONTROL_COLS]
                cursor.fetchone.return_value = {"id": 55}

                with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
                    db.return_value.__enter__.return_value = conn
                    result = api.remember(
                        api.MemoryCreate(content="recover me", category="agent", metadata={"source": "chat"})
                    )

                self.assertTrue(result["success"])
                self.assertEqual(result["memory"]["id"], 55)
                self.assertEqual(insert_attempts["count"], 2)
                self.assertEqual(conn.rollback.call_count, 1)
                self.assertEqual(conn.commit.call_count, 2)  # slow-path _ensure_table + retried INSERT
                with api.schema_cache_lock:
                    recovered_cols, recovered_lexical = api.schema_cache["memory_agent"]
                self.assertIn("source", recovered_cols)
                self.assertFalse(recovered_lexical)

    def test_remember_does_not_retry_indefinitely_on_persistent_schema_error(self):
        stale_cols = BASE_AND_CONTROL_COLS | {"source"}
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (set(stale_cols), True)

        conn, cursor = _make_mock_conn()

        def execute_side_effect(sql, params=None):
            if sql.strip().startswith("INSERT INTO memory_agent"):
                raise psycopg2.errors.UndefinedColumn("still missing")

        cursor.execute.side_effect = execute_side_effect
        cursor.fetchall.return_value = [{"column_name": col} for col in stale_cols]

        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.remember(api.MemoryCreate(content="fail", category="agent", metadata={"source": "chat"}))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(conn.rollback.call_count, 1)

    def test_update_recovers_from_stale_cache_errors(self):
        for exc_cls in (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
            with self.subTest(error=exc_cls.__name__):
                stale_cols = BASE_AND_CONTROL_COLS | {"source"}
                with api.schema_cache_lock:
                    api.schema_cache["memory_agent"] = (set(stale_cols), True)

                conn, cursor = _make_mock_conn()
                update_attempts = {"count": 0}

                def execute_side_effect(sql, params=None):
                    if sql.strip().startswith("UPDATE memory_agent SET"):
                        update_attempts["count"] += 1
                        if update_attempts["count"] == 1:
                            raise exc_cls("stale schema")

                cursor.execute.side_effect = execute_side_effect
                cursor.fetchall.return_value = [{"column_name": col} for col in BASE_AND_CONTROL_COLS]

                with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
                    db.return_value.__enter__.return_value = conn
                    result = api.update(
                        api.MemoryUpdate(id="99", category="agent", content="updated", metadata={"source": "chat"})
                    )

                self.assertTrue(result["success"])
                self.assertEqual(update_attempts["count"], 2)
                self.assertEqual(conn.rollback.call_count, 1)
                self.assertEqual(conn.commit.call_count, 2)  # slow-path _ensure_table + retried UPDATE
                with api.schema_cache_lock:
                    recovered_cols, recovered_lexical = api.schema_cache["memory_agent"]
                self.assertIn("source", recovered_cols)
                self.assertFalse(recovered_lexical)

    def test_regression_steady_state_write_budget(self):
        """Fail if a steady-state write runs >1 SQL statement, commits >1 time, or clears schema_cache."""
        warm_cols = BASE_AND_CONTROL_COLS | {"source"}
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (set(warm_cols), True)

        # Steady-state remember
        remember_conn, remember_cur = _make_mock_conn()
        remember_cur.fetchone.return_value = {"id": 1}
        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = remember_conn
            api.remember(api.MemoryCreate(content="budget check", category="agent", metadata={"source": "chat"}))

        self.assertLessEqual(remember_cur.execute.call_count, 1)
        self.assertLessEqual(remember_conn.commit.call_count, 1)
        self.assertIn("memory_agent", api.schema_cache)

        # Steady-state update
        update_conn, update_cur = _make_mock_conn()
        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = update_conn
            api.update(api.MemoryUpdate(id="1", category="agent", content="budget update", metadata={"source": "chat"}))

        self.assertLessEqual(update_cur.execute.call_count, 1)
        self.assertLessEqual(update_conn.commit.call_count, 1)
        self.assertIn("memory_agent", api.schema_cache)

    def test_benchmark_1000_steady_state_writes_and_interleaved_search_metadata(self):
        metrics = run_benchmark(iterations=1000)
        before = metrics["before"]
        after = metrics["after"]

        # Before: each write ran CREATE TABLE + information_schema + INSERT/UPDATE (3 SQL, 2 commits)
        # and evicted schema_cache. Content updates then re-check existing_columns() for the
        # supersession guard (+500 write SQL, which warms the column cache and avoids 500
        # information_schema queries in the following table_search_metadata call; total stays 6000).
        self.assertEqual(before["write_sql_count"], 3500)
        self.assertEqual(before["search_metadata_sql_count"], 2500)
        self.assertEqual(before["total_sql_count"], 6000)
        self.assertEqual(before["commit_count"], 2000)

        # After: each steady-state write runs 1 SQL + 1 commit, and interleaved table_search_metadata runs 0 SQL.
        self.assertEqual(after["write_sql_count"], 1000)
        self.assertEqual(after["search_metadata_sql_count"], 0)
        self.assertEqual(after["total_sql_count"], 1000)
        self.assertEqual(after["commit_count"], 1000)

    def test_late_table_creation_attaches_outbox_trigger_before_first_insert(self):
        conn, cursor = _make_mock_conn()
        executed = []
        last_sql = {"text": ""}

        def execute_side_effect(sql, params=None):
            executed.append((sql, params))
            last_sql["text"] = sql

        def fetchone_side_effect():
            sql = last_sql["text"]
            if "FROM pg_proc" in sql:
                return {"schema_name": "public"}
            if "FROM pg_trigger" in sql:
                return None
            if sql.strip().startswith("INSERT INTO memory_documents"):
                return {"id": 303}
            return None

        cursor.execute.side_effect = execute_side_effect
        cursor.fetchall.return_value = [{"column_name": col} for col in api.BASE_TABLE_COLUMNS]
        cursor.fetchone.side_effect = fetchone_side_effect

        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(
                api.MemoryCreate(
                    content="first document memory",
                    category="documents",
                    metadata={"title": "Design Spec"},
                )
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["memory"]["id"], 303)
        sqls = [sql for sql, _ in executed]
        self.assertEqual(sqls[0], "SET LOCAL lock_timeout = '1s'")
        row_trigger_indices = [
            i for i, sql in enumerate(sqls) if "CREATE OR REPLACE TRIGGER hub_change_event " in sql
        ]
        update_trigger_indices = [
            i for i, sql in enumerate(sqls) if "CREATE OR REPLACE TRIGGER hub_change_event_update " in sql
        ]
        insert_indices = [i for i, sql in enumerate(sqls) if sql.strip().startswith("INSERT INTO memory_documents")]
        self.assertEqual(len(row_trigger_indices), 1)
        self.assertEqual(len(update_trigger_indices), 1)
        self.assertEqual(len(insert_indices), 1)
        self.assertLess(row_trigger_indices[0], insert_indices[0])
        self.assertLess(update_trigger_indices[0], insert_indices[0])
        self.assertIn(
            'AFTER INSERT OR DELETE ON "public".memory_documents FOR EACH ROW EXECUTE FUNCTION "public".hub_notify(\'documents\')',
            sqls[row_trigger_indices[0]],
        )
        self.assertIn(
            'AFTER UPDATE ON "public".memory_documents REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "public".hub_notify_update(\'documents\')',
            sqls[update_trigger_indices[0]],
        )
        self.assertEqual(conn.commit.call_count, 2)

    def test_ensure_table_skips_trigger_ddl_when_trigger_already_exists(self):
        conn, cursor = _make_mock_conn()
        last_sql = {"text": ""}

        def execute_side_effect(sql, params=None):
            last_sql["text"] = sql

        def fetchone_side_effect():
            sql = last_sql["text"]
            if "FROM pg_proc" in sql:
                return {"schema_name": "public"}
            if "FROM pg_trigger" in sql:
                return {"exists": 1}
            return None

        cursor.execute.side_effect = execute_side_effect
        cursor.fetchall.return_value = [{"column_name": col} for col in BASE_AND_CONTROL_COLS]
        cursor.fetchone.side_effect = fetchone_side_effect

        api._ensure_table(conn, "documents", {"title": "Spec"})

        sqls = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("FROM pg_proc" in sql for sql in sqls))
        self.assertTrue(any("FROM pg_trigger" in sql for sql in sqls))
        self.assertFalse(any("CREATE OR REPLACE TRIGGER" in sql for sql in sqls))

    def test_ensure_table_skips_trigger_when_hub_notify_absent(self):
        conn, cursor = _make_mock_conn()
        cursor.fetchall.return_value = [{"column_name": col} for col in BASE_AND_CONTROL_COLS]
        cursor.fetchone.return_value = None

        with patch.object(api.logger, "warning") as mock_warning:
            api._ensure_table(conn, "documents", {"title": "Standalone"})

        sqls = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("FROM pg_proc" in sql for sql in sqls))
        self.assertFalse(any("FROM pg_trigger" in sql for sql in sqls))
        self.assertFalse(any("CREATE OR REPLACE TRIGGER" in sql for sql in sqls))
        self.assertEqual(conn.commit.call_count, 1)
        mock_warning.assert_not_called()

    def test_late_table_write_warns_non_blocking_on_partial_outbox_schema(self):
        cases = [
            (
                {"schema_name": "public", "has_notify": True, "has_notify_update": False},
                "hub_notify_update()",
            ),
            (
                {"schema_name": "public", "has_notify": False, "has_notify_update": True},
                "hub_notify()",
            ),
        ]
        cases.append((
            {"schema_name": "public", "has_notify": True, "has_notify_update": True, "has_pending": False},
            "hub_pending",
        ))
        for proc_row, missing_fn in cases:
            with self.subTest(missing=missing_fn):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                conn, cursor = _make_mock_conn()
                last_sql = {"text": ""}

                def execute_side_effect(sql, params=None):
                    last_sql["text"] = sql

                def fetchone_side_effect(row=proc_row):
                    sql = last_sql["text"]
                    if "FROM pg_proc" in sql:
                        return row
                    if sql.strip().startswith("INSERT INTO memory_documents"):
                        return {"id": 404}
                    return None

                cursor.execute.side_effect = execute_side_effect
                cursor.fetchall.return_value = [
                    {"column_name": col} for col in api.BASE_TABLE_COLUMNS
                ]
                cursor.fetchone.side_effect = fetchone_side_effect

                with patch.object(api, "get_db_connection") as db, patch.object(
                    api, "invalidate_search_cache"
                ), self.assertLogs(api.logger, level="WARNING") as cm:
                    db.return_value.__enter__.return_value = conn
                    result = api.remember(
                        api.MemoryCreate(
                            content="document written during pending outbox upgrade",
                            category="documents",
                            metadata={"title": "Upgrade Note"},
                        )
                    )

                self.assertTrue(result["success"])
                self.assertEqual(result["memory"]["id"], 404)
                sqls = [call.args[0] for call in cursor.execute.call_args_list]
                self.assertTrue(any("FROM pg_proc" in sql for sql in sqls))
                self.assertFalse(any("FROM pg_trigger" in sql for sql in sqls))
                self.assertFalse(any("CREATE OR REPLACE TRIGGER" in sql for sql in sqls))
                warning_text = "\n".join(cm.output)
                self.assertIn("memory_documents", warning_text)
                self.assertIn(missing_fn, warning_text)
                self.assertIn("python3 scripts/hub-pump.py --install", warning_text)

    def test_ensure_table_attaches_triggers_and_backfills_custom_category(self):
        conn, cursor = _make_mock_conn()
        cursor.fetchall.return_value = [{"column_name": col} for col in BASE_AND_CONTROL_COLS]
        cursor.fetchone.side_effect = [{"schema_name": "public"}, None]

        with patch.object(api, "ALLOWED_CATEGORIES", api.ALLOWED_CATEGORIES | {"custom_notes"}):
            api._ensure_table(conn, "custom_notes", {"source": "cli"})

        sqls = [call.args[0] for call in cursor.execute.call_args_list]
        triggers = [i for i, sql in enumerate(sqls) if "CREATE OR REPLACE TRIGGER" in sql]
        backfill = [i for i, sql in enumerate(sqls) if "INSERT INTO" in sql and "hub_pending" in sql]
        self.assertEqual(len(triggers), 2)
        self.assertTrue(all("'custom_notes'" in sqls[i] for i in triggers))
        self.assertEqual(len(backfill), 1)
        self.assertGreater(backfill[0], triggers[-1])


class TableExistsSchemaCacheTests(unittest.TestCase):
    EMAIL_COLS = BASE_AND_CONTROL_COLS | {
        "account",
        "message_id",
        "in_reply_to",
        "references_ids",
        "date",
        "folder",
        "uid",
        "uidvalidity",
        "lifecycle_status",
        "thread_headers_version",
    }
    AGENT_COLS = BASE_AND_CONTROL_COLS | {
        "source",
        "lifecycle_status",
        "supersedes_category",
        "supersedes_id",
        "superseded_by_category",
        "superseded_by_id",
        "project",
        "related_to",
    }

    def setUp(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()
            api.lexical_index_mode_cache.clear()

    def tearDown(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()
            api.lexical_index_mode_cache.clear()

    def _warm_cache(self):
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (set(self.AGENT_COLS), True)
            api.schema_cache["memory_documents"] = (set(self.AGENT_COLS), True)
            api.schema_cache["memory_emails"] = (set(self.EMAIL_COLS), True)

    @staticmethod
    def _regclass_sqls(cursor):
        return [
            call.args[0]
            for call in cursor.execute.call_args_list
            if "to_regclass" in str(call.args[0])
        ]

    def test_empty_column_cache_entry_falls_through_to_to_regclass(self):
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (set(), False)

        conn, cursor = _make_mock_conn()
        cursor.fetchone.return_value = {"to_regclass": None}
        self.assertFalse(api._table_exists(cursor, "memory_agent"))
        self.assertEqual(len(self._regclass_sqls(cursor)), 1)

        # update() also falls through on empty-column cache entries and returns 404.
        conn2, cursor2 = _make_mock_conn()
        cursor2.fetchone.return_value = {"to_regclass": None}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn2
            with self.assertRaises(HTTPException) as ctx:
                api.update(api.MemoryUpdate(id="1", category="agent", content="updated"), token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(self._regclass_sqls(cursor2)), 1)

    def test_regression_warm_cache_zero_to_regclass_all_eight_endpoints(self):
        """Fail if any of the eight endpoints or /update runs to_regclass on a warm schema_cache."""
        self._warm_cache()

        # 1. GET /memories/{category}
        conn, cur = _make_mock_conn()
        cur.fetchall.return_value = [{"id": 1, "document": "doc", "metadata": {}}]
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.get_memories_endpoint("agent", token="test")
        self.assertTrue(res["success"])
        self.assertEqual(self._regclass_sqls(cur), [])

        # 2. GET /memories/{category}/{memory_id}
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"id": 1, "document": "doc", "metadata": {}}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.get_memory_endpoint("agent", "1", token="test")
        self.assertTrue(res["success"])
        self.assertEqual(self._regclass_sqls(cur), [])

        # 3. GET /memories/{category}/{memory_id}/history
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"id": 1, "document": "doc", "metadata": {}}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.get_memory_history_endpoint("agent", "1", token="test")
        self.assertTrue(res["success"])
        self.assertEqual(self._regclass_sqls(cur), [])

        # 4. GET /memories/emails/{memory_id}/thread
        conn, cur = _make_mock_conn()
        cur.fetchall.return_value = [
            {
                "id": 1,
                "document": "hello",
                "depth": 0,
                "thread_total": 1,
                "metadata": {
                    "account": "a@x",
                    "message_id": "<m1@x>",
                    "in_reply_to": "",
                    "references_ids": "",
                    "date": "2026-01-01T00:00:00Z",
                    "thread_headers_version": "1",
                },
            }
        ]
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.get_email_thread_endpoint("1", token="test")
        self.assertEqual(res["total"], 1)
        self.assertEqual(self._regclass_sqls(cur), [])

        # 5. POST /supersede (both ddl_conn and write conn)
        ddl_conn, ddl_cur = _make_mock_conn()
        ddl_cur.fetchone.return_value = {"project": "proj", "related_to": None}
        write_conn, write_cur = _make_mock_conn()
        write_cur.rowcount = 1
        write_cur.fetchone.side_effect = [
            {"superseded_by_category": None, "superseded_by_id": None},
            {"id": 2},
        ]
        conns = [ddl_conn, write_conn]

        def next_conn():
            cm = MagicMock()
            cm.__enter__.return_value = conns.pop(0)
            return cm

        with patch.object(api, "get_db_connection", side_effect=next_conn), patch.object(
            api, "invalidate_search_cache"
        ):
            res = api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="1",
                    content="replacement",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                    previous_metadata={"lifecycle_status": "archived"},
                ),
                token="test",
            )
        self.assertTrue(res["success"])
        self.assertEqual(self._regclass_sqls(ddl_cur), [])
        self.assertEqual(self._regclass_sqls(write_cur), [])

        # 6. POST /delete (target + cross-category neighbor)
        conn, cur = _make_mock_conn()
        cur.rowcount = 1
        cur.fetchone.side_effect = [
            {
                "supersedes_category": "documents",
                "supersedes_id": "5",
                "superseded_by_category": None,
                "superseded_by_id": None,
            },
            {
                "id": 5,
                "supersedes_category": None,
                "supersedes_id": None,
                "superseded_by_category": "agent",
                "superseded_by_id": "1",
            },
        ]
        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            res = api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test")
        self.assertTrue(res["success"])
        self.assertEqual(self._regclass_sqls(cur), [])

        # 7. POST /mail/lookup
        conn, cur = _make_mock_conn()
        cur.fetchall.return_value = [{"id": 10, "message_id": "<m1@x>", "msg_key": "m1@x"}]
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.mail_lookup(
                api.MailLookupRequest(
                    account="a@x",
                    messages=[{"message_id": "<m1@x>", "folder": "INBOX", "uid": 1, "uidvalidity": "1"}],
                ),
                token="test",
            )
        self.assertEqual(res, {"ids": ["10"]})
        self.assertEqual(self._regclass_sqls(cur), [])

        # 8. POST /mail/relocate
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {
            "account": "a@x",
            "message_id": "<m1@x>",
            "folder": "INBOX",
            "uid": "1",
            "uidvalidity": "1",
        }
        cur.fetchall.return_value = []
        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            res = api.mail_relocate(
                api.MailRelocateRequest(
                    account="a@x",
                    memory_id="10",
                    message_id="m1@x",
                    folder="Archive",
                    uid=2,
                    uidvalidity="2",
                ),
                token="test",
            )
        self.assertEqual(res["status"], "relocated")
        self.assertEqual(self._regclass_sqls(cur), [])

        # 9. POST /update
        conn, cur = _make_mock_conn()
        cur.rowcount = 1
        cur.fetchone.return_value = {"superseded_by_category": None, "superseded_by_id": None}
        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            res = api.update(
                api.MemoryUpdate(id="1", category="agent", content="updated", metadata={"source": "chat"}),
                token="test",
            )
        self.assertTrue(res["success"])
        self.assertEqual(self._regclass_sqls(cur), [])

    def test_cold_cache_missing_table_behavior_and_no_negative_caching(self):
        # 1. GET /memories/{category} -> []
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"to_regclass": None}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.get_memories_endpoint("agent", token="test")
        self.assertEqual(res, {"success": True, "memories": []})
        self.assertEqual(len(self._regclass_sqls(cur)), 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 2. GET /memories/{category}/{memory_id} -> 404
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"to_regclass": None}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.get_memory_endpoint("agent", "1", token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(self._regclass_sqls(cur)), 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 3. GET /memories/{category}/{memory_id}/history -> 404
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"to_regclass": None}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.get_memory_history_endpoint("agent", "1", token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(self._regclass_sqls(cur)), 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 4. GET /memories/emails/{memory_id}/thread -> 404
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"to_regclass": None}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.get_email_thread_endpoint("1", token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(self._regclass_sqls(cur)), 1)
        self.assertNotIn("memory_emails", api.schema_cache)

        # 5. POST /supersede -> 404
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"to_regclass": None}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="1",
                        content="replacement",
                        category="agent",
                    ),
                    token="test",
                )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(self._regclass_sqls(cur)), 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 6. POST /delete -> 404
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"to_regclass": None}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(self._regclass_sqls(cur)), 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 7. POST /mail/lookup -> {"ids": [None]}
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"to_regclass": None}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.mail_lookup(
                api.MailLookupRequest(
                    account="a@x",
                    messages=[{"message_id": "<m1@x>", "folder": "INBOX", "uid": 1, "uidvalidity": "1"}],
                ),
                token="test",
            )
        self.assertEqual(res, {"ids": [None]})
        self.assertEqual(len(self._regclass_sqls(cur)), 1)
        self.assertNotIn("memory_emails", api.schema_cache)

        # 8. POST /mail/relocate -> 404
        conn, cur = _make_mock_conn()
        cur.fetchone.return_value = {"to_regclass": None}
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.mail_relocate(
                    api.MailRelocateRequest(
                        account="a@x",
                        memory_id="1",
                        message_id="m1@x",
                        folder="Archive",
                        uid=2,
                        uidvalidity="2",
                    ),
                    token="test",
                )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(self._regclass_sqls(cur)), 1)
        self.assertNotIn("memory_emails", api.schema_cache)

    def test_stale_cache_undefined_table_recovery_all_handlers(self):
        # 1. GET /memories/{category} -> rollback, evict, return []
        self._warm_cache()
        conn, cur = _make_mock_conn()
        cur.execute.side_effect = psycopg2.errors.UndefinedTable('relation "memory_agent" does not exist')
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.get_memories_endpoint("agent", token="test")
        self.assertEqual(res, {"success": True, "memories": []})
        self.assertEqual(conn.rollback.call_count, 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 2. GET /memories/{category}/{memory_id} -> rollback, evict, 404
        self._warm_cache()
        conn, cur = _make_mock_conn()
        cur.execute.side_effect = psycopg2.errors.UndefinedTable('relation "memory_agent" does not exist')
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.get_memory_endpoint("agent", "1", token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(conn.rollback.call_count, 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 3a. GET /memories/{category}/{memory_id}/history (start table dropped) -> rollback, evict, 404
        self._warm_cache()
        conn, cur = _make_mock_conn()

        def history_start_exec(sql, params=None):
            if "FROM memory_agent" in sql:
                raise psycopg2.errors.UndefinedTable('relation "memory_agent" does not exist')

        cur.execute.side_effect = history_start_exec
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.get_memory_history_endpoint("agent", "1", token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(conn.rollback.call_count, 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 3b. GET /memories/{category}/{memory_id}/history (linked neighbor dropped mid-chain)
        self._warm_cache()
        conn, cur = _make_mock_conn()
        last_sql = {"text": ""}

        def history_neighbor_exec(sql, params=None):
            last_sql["text"] = sql
            if "FROM memory_documents" in sql:
                raise psycopg2.errors.UndefinedTable('relation "memory_documents" does not exist')

        def history_neighbor_fetchone():
            if "FROM memory_agent" in last_sql["text"]:
                if last_sql.get("count", 0) == 0:
                    last_sql["count"] = 1
                    return {
                        "id": 2,
                        "document": "start",
                        "metadata": {
                            "superseded_by_category": "documents",
                            "superseded_by_id": "3",
                            "supersedes_category": "agent",
                            "supersedes_id": "1",
                        },
                    }
                return {"id": 1, "document": "prev", "metadata": {}}
            return None

        cur.execute.side_effect = history_neighbor_exec
        cur.fetchone.side_effect = history_neighbor_fetchone
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.get_memory_history_endpoint("agent", "2", token="test")
        self.assertTrue(res["success"])
        self.assertTrue(res["broken_link"])
        self.assertEqual([item["id"] for item in res["items"]], ["1", "2"])
        self.assertEqual(conn.rollback.call_count, 1)
        self.assertNotIn("memory_documents", api.schema_cache)
        self.assertIn("memory_agent", api.schema_cache)
        timeout_calls = [c for c in cur.execute.call_args_list if c.args[0] == "SET LOCAL statement_timeout = '4s'"]
        self.assertEqual(len(timeout_calls), 2)

        # 4. GET /memories/emails/{memory_id}/thread -> rollback, evict, 404
        self._warm_cache()
        conn, cur = _make_mock_conn()

        def thread_exec(sql, params=None):
            if "memory_emails" in sql:
                raise psycopg2.errors.UndefinedTable('relation "memory_emails" does not exist')

        cur.execute.side_effect = thread_exec
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.get_email_thread_endpoint("1", token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(conn.rollback.call_count, 1)
        self.assertNotIn("memory_emails", api.schema_cache)

        # 5a. POST /supersede (ddl_conn SELECT raises UndefinedTable) -> rollback, evict, 404
        self._warm_cache()
        ddl_conn, ddl_cur = _make_mock_conn()
        ddl_cur.execute.side_effect = psycopg2.errors.UndefinedTable('relation "memory_agent" does not exist')
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = ddl_conn
            with self.assertRaises(HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="1",
                        content="replacement",
                        category="agent",
                    ),
                    token="test",
                )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ddl_conn.rollback.call_count, 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 5b. POST /supersede (write conn FOR UPDATE raises UndefinedTable) -> rollback, evict, 404
        self._warm_cache()
        ddl_conn, ddl_cur = _make_mock_conn()
        write_conn, write_cur = _make_mock_conn()
        write_cur.execute.side_effect = psycopg2.errors.UndefinedTable('relation "memory_agent" does not exist')
        conns = [ddl_conn, write_conn]

        def next_conn():
            cm = MagicMock()
            cm.__enter__.return_value = conns.pop(0)
            return cm

        with patch.object(api, "get_db_connection", side_effect=next_conn):
            with self.assertRaises(HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="1",
                        content="replacement",
                        category="agent",
                        inherit_project_scope=False,
                        related_to=[],
                    ),
                    token="test",
                )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(write_conn.rollback.call_count, 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 6a. POST /delete (target table dropped) -> rollback, evict, 404
        self._warm_cache()
        conn, cur = _make_mock_conn()

        def delete_target_exec(sql, params=None):
            if "FROM memory_agent" in sql:
                raise psycopg2.errors.UndefinedTable('relation "memory_agent" does not exist')

        cur.execute.side_effect = delete_target_exec
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(conn.rollback.call_count, 1)
        self.assertNotIn("memory_agent", api.schema_cache)

        # 6b. POST /delete (cross-category neighbor table dropped) -> rollback, evict neighbor, retry succeeds
        self._warm_cache()
        conn, cur = _make_mock_conn()
        cur.rowcount = 1
        last_sql = {"text": ""}

        def delete_neighbor_exec(sql, params=None):
            last_sql["text"] = sql
            if "FROM memory_documents" in sql:
                raise psycopg2.errors.UndefinedTable('relation "memory_documents" does not exist')

        def delete_neighbor_fetchone():
            sql = last_sql["text"]
            if "to_regclass" in sql:
                return {"to_regclass": None}
            if "FROM memory_agent" in sql:
                return {
                    "supersedes_category": "documents",
                    "supersedes_id": "5",
                    "superseded_by_category": None,
                    "superseded_by_id": None,
                }
            return None

        cur.execute.side_effect = delete_neighbor_exec
        cur.fetchone.side_effect = delete_neighbor_fetchone
        with patch.object(api, "get_db_connection") as db, patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            res = api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test")
        self.assertTrue(res["success"])
        self.assertEqual(conn.rollback.call_count, 1)
        self.assertEqual(conn.commit.call_count, 1)
        self.assertNotIn("memory_documents", api.schema_cache)
        self.assertIn("memory_agent", api.schema_cache)

        # 7. POST /mail/lookup -> rollback, evict, return [None]
        self._warm_cache()
        conn, cur = _make_mock_conn()

        def lookup_exec(sql, params=None):
            if "FROM memory_emails" in sql:
                raise psycopg2.errors.UndefinedTable('relation "memory_emails" does not exist')

        cur.execute.side_effect = lookup_exec
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            res = api.mail_lookup(
                api.MailLookupRequest(
                    account="a@x",
                    messages=[{"message_id": "<m1@x>", "folder": "INBOX", "uid": 1, "uidvalidity": "1"}],
                ),
                token="test",
            )
        self.assertEqual(res, {"ids": [None]})
        self.assertEqual(conn.rollback.call_count, 1)
        self.assertNotIn("memory_emails", api.schema_cache)

        # 8. POST /mail/relocate -> rollback, evict, 404
        self._warm_cache()
        conn, cur = _make_mock_conn()
        cur.execute.side_effect = psycopg2.errors.UndefinedTable('relation "memory_emails" does not exist')
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(HTTPException) as ctx:
                api.mail_relocate(
                    api.MailRelocateRequest(
                        account="a@x",
                        memory_id="1",
                        message_id="m1@x",
                        folder="Archive",
                        uid=2,
                        uidvalidity="2",
                    ),
                    token="test",
                )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(conn.rollback.call_count, 1)
        self.assertNotIn("memory_emails", api.schema_cache)


def _legacy_ensure_table(conn, category: str, metadata):
    """Pre-optimization _ensure_table behavior used as the benchmark baseline."""
    table_name = api.table_for(category)
    with conn.cursor() as cur:
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {table_name} (
                id SERIAL PRIMARY KEY,
                document TEXT NOT NULL,
                embedding vector({api.EMBEDDING_DIMS}),
                created_at TEXT,
                updated_at TEXT
            )
        """
        )
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s", (table_name,))
        existing_cols = {row["column_name"] for row in cur.fetchall()}
        for column_name, column_type in api.CONTROL_COLUMNS.items():
            if column_name not in existing_cols:
                cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")
                existing_cols.add(column_name)
        for key in (metadata or {}).keys():
            safe_key = api.safe_metadata_key(key)
            if safe_key and safe_key not in existing_cols:
                cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {safe_key} TEXT")
                existing_cols.add(safe_key)
    conn.commit()
    with api.schema_cache_lock:
        api.schema_cache.pop(table_name, None)


class _CountingCursor:
    rowcount = 1
    def __init__(self, columns):
        self._columns = columns
        self.execute_count = 0
        self._last_sql = ""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.execute_count += 1
        self._last_sql = sql

    def fetchone(self):
        if "to_regclass" in self._last_sql:
            return {"table_ref": "memory_agent"}
        if "pg_index" in self._last_sql:
            return {"ready": True}
        return {"id": 1}

    def fetchall(self):
        return [{"column_name": col} for col in self._columns]


class _CountingConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commit_count = 0
        self.rollback_count = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commit_count += 1

    def rollback(self):
        self.rollback_count += 1


def _run_workload(iterations: int, use_legacy: bool):
    warm_cols = BASE_AND_CONTROL_COLS | {"source"}
    with api.schema_cache_lock:
        api.schema_cache.clear()
        api.schema_cache["memory_agent"] = (set(warm_cols), True)

    write_cur = _CountingCursor(warm_cols)
    write_conn = _CountingConn(write_cur)
    search_cur = _CountingCursor(warm_cols)

    remember_payload = api.MemoryCreate(content="bench memory", category="agent", metadata={"source": "bench"})
    update_payload = api.MemoryUpdate(id="1", category="agent", content="bench updated", metadata={"source": "bench"})

    ensure_patch = patch.object(api, "_ensure_table", side_effect=_legacy_ensure_table) if use_legacy else patch.object(
        api, "_ensure_table", wraps=api._ensure_table
    )

    started = time.perf_counter()
    with patch.object(api, "get_db_connection", return_value=write_conn), patch.object(
        api, "invalidate_search_cache"
    ), ensure_patch:
        for idx in range(iterations):
            if idx % 2 == 0:
                api.remember(remember_payload)
            else:
                api.update(update_payload)
            api.table_search_metadata(search_cur, "memory_agent")
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    return {
        "iterations": iterations,
        "write_sql_count": write_cur.execute_count,
        "search_metadata_sql_count": search_cur.execute_count,
        "total_sql_count": write_cur.execute_count + search_cur.execute_count,
        "commit_count": write_conn.commit_count,
        "elapsed_ms": round(elapsed_ms, 2),
    }


def run_benchmark(iterations: int = 1000):
    before = _run_workload(iterations=iterations, use_legacy=True)
    after = _run_workload(iterations=iterations, use_legacy=False)
    return {"before": before, "after": after}


if __name__ == "__main__":
    if "--benchmark" in sys.argv:
        report = run_benchmark(iterations=1000)
        b = report["before"]
        a = report["after"]
        print(f"Benchmark ({b['iterations']} steady-state writes + {b['iterations']} interleaved table_search_metadata calls):")
        print(
            f"  Before: write_sql={b['write_sql_count']}, search_meta_sql={b['search_metadata_sql_count']}, "
            f"total_sql={b['total_sql_count']}, commits={b['commit_count']}, runtime={b['elapsed_ms']:.2f} ms"
        )
        print(
            f"  After : write_sql={a['write_sql_count']}, search_meta_sql={a['search_metadata_sql_count']}, "
            f"total_sql={a['total_sql_count']}, commits={a['commit_count']}, runtime={a['elapsed_ms']:.2f} ms"
        )
    else:
        unittest.main()

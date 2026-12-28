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
            api.lexical_index_mode_cache.clear()

    def tearDown(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()
            api.lexical_index_mode_cache.clear()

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

    def test_new_lexical_category_table_creates_gin_index_and_marks_cache_ready(self):
        conn, cursor = _make_mock_conn()
        executed = []
        last_sql = {"text": ""}

        def execute_side_effect(sql, params=None):
            executed.append((sql, params))
            last_sql["text"] = sql

        def fetchone_side_effect():
            sql = last_sql["text"]
            if "to_regclass" in sql:
                return {"table_ref": None}
            return None

        cursor.execute.side_effect = execute_side_effect
        cursor.fetchone.side_effect = fetchone_side_effect
        cursor.fetchall.return_value = [
            {"column_name": col} for col in (api.BASE_TABLE_COLUMNS | {"document_tsv"})
        ]

        api._ensure_table(conn, "agent", {"source": "cli"})

        sqls = [sql for sql, _ in executed]
        self.assertEqual(sqls[0], "SET LOCAL lock_timeout = '1s'")
        self.assertIn("to_regclass", sqls[1])
        self.assertTrue(
            any(
                "CREATE INDEX IF NOT EXISTS memory_agent_document_tsv_gin_idx ON memory_agent USING gin (document_tsv)"
                in sql
                for sql in sqls
            )
        )
        self.assertEqual(conn.commit.call_count, 1)

        with api.schema_cache_lock:
            cached_cols, lexical_ready = api.schema_cache["memory_agent"]
            lexical_mode = api.lexical_index_mode_cache.get("memory_agent")
        self.assertIn("document_tsv", cached_cols)
        self.assertTrue(lexical_ready)
        self.assertEqual(lexical_mode, "document_tsv")

        search_cur = MagicMock()
        meta_cols, meta_lexical_ready = api.table_search_metadata(search_cur, "memory_agent")
        self.assertEqual(search_cur.execute.call_count, 0)
        self.assertTrue(meta_lexical_ready)
        self.assertTrue(api._use_document_tsv_lexical_query("memory_agent", meta_cols))

        plan = api._build_category_search_plan(
            category="agent",
            table_name="memory_agent",
            existing_cols=meta_cols,
            lexical_ready=meta_lexical_ready,
            query_text="deployment rollback",
            emb_str="",
            limit=10,
            metadata=None,
        )
        self.assertTrue(plan.run_lexical)
        self.assertIsNotNone(plan.lexical_query)
        self.assertIn("t.document_tsv @@ q", plan.lexical_query)

    def test_new_non_lexical_category_skips_gin_index_and_keeps_lexical_not_ready(self):
        conn, cursor = _make_mock_conn()
        cursor.fetchall.return_value = [{"column_name": col} for col in api.BASE_TABLE_COLUMNS]
        cursor.fetchone.return_value = None

        with patch.object(api, "LEXICAL_INDEX_CATEGORIES", api.LEXICAL_INDEX_CATEGORIES - {"agent"}):
            api._ensure_table(conn, "agent", {"source": "cli"})

        sqls = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertFalse(any("SELECT to_regclass" in sql for sql in sqls))
        self.assertFalse(any("CREATE INDEX" in sql for sql in sqls))
        self.assertFalse(any("document_tsv" in sql for sql in sqls))
        self.assertEqual(conn.commit.call_count, 1)

        with api.schema_cache_lock:
            cached_cols, lexical_ready = api.schema_cache["memory_agent"]
            lexical_mode = api.lexical_index_mode_cache.get("memory_agent")
        self.assertNotIn("document_tsv", cached_cols)
        self.assertFalse(lexical_ready)
        self.assertIsNone(lexical_mode)

    def test_existing_lexical_table_column_addition_skips_synchronous_gin_index(self):
        initial_cols = BASE_AND_CONTROL_COLS | {"document_tsv", "source"}
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (set(initial_cols), False)

        conn, cursor = _make_mock_conn()
        last_sql = {"text": ""}

        def execute_side_effect(sql, params=None):
            last_sql["text"] = sql

        def fetchone_side_effect():
            if "to_regclass" in last_sql["text"]:
                return {"table_ref": "memory_agent"}
            return None

        cursor.execute.side_effect = execute_side_effect
        cursor.fetchone.side_effect = fetchone_side_effect
        cursor.fetchall.return_value = [{"column_name": col} for col in initial_cols]

        api._ensure_table(conn, "agent", {"source": "cli", "priority": "high"})

        sqls = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("to_regclass" in sql for sql in sqls))
        self.assertTrue(any("ALTER TABLE memory_agent ADD COLUMN IF NOT EXISTS priority TEXT" in sql for sql in sqls))
        self.assertFalse(any("CREATE INDEX" in sql for sql in sqls))
        self.assertEqual(conn.commit.call_count, 1)

        with api.schema_cache_lock:
            cached_cols, lexical_ready = api.schema_cache["memory_agent"]
            lexical_mode = api.lexical_index_mode_cache.get("memory_agent")
        self.assertIn("priority", cached_cols)
        self.assertFalse(lexical_ready)
        self.assertIsNone(lexical_mode)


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

from contextlib import contextmanager
import copy
import importlib.util
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("api_supersede_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class FakeTransactionalDB:
    """In-memory transactional store emulating get_db_connection() commit/rollback."""

    def __init__(
        self,
        tables: dict[str, dict[int, dict]],
        fail_on: str | None = None,
        on_row_locked=None,
    ):
        self.committed_tables = copy.deepcopy(tables)
        self.next_id = 100
        self.fail_on = fail_on
        self.on_row_locked = on_row_locked
        self.connections: list["FakeConnection"] = []
        self.ensured_tables: list[tuple[str, dict]] = []
        self._meta_lock = threading.Lock()
        self._row_locks: dict[tuple[str, int], threading.Lock] = {}

    def row_lock(self, table_name: str, row_id: int) -> threading.Lock:
        with self._meta_lock:
            key = (table_name, row_id)
            lock = self._row_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._row_locks[key] = lock
            return lock

    @contextmanager
    def connection(self):
        conn = FakeConnection(self)
        self.connections.append(conn)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def ensure_table(self, conn, category: str, metadata: dict):
        table_name = api.table_for(category)
        self.ensured_tables.append((category, dict(metadata)))
        conn.working_tables.setdefault(table_name, {})
        conn.commit()


class FakeConnection:
    def __init__(self, db: FakeTransactionalDB):
        self.db = db
        self.working_tables = copy.deepcopy(db.committed_tables)
        self.working_next_id = db.next_id
        self.statements: list[tuple[str, list]] = []
        self.tx_events: list[tuple[str, object]] = []
        self.commit_count = 0
        self.rollback_count = 0
        self._held_locks: list[threading.Lock] = []

    def cursor(self):
        return FakeCursor(self)

    def _release_locks(self):
        while self._held_locks:
            self._held_locks.pop().release()

    def commit(self):
        self.commit_count += 1
        self.tx_events.append(("COMMIT", None))
        with self.db._meta_lock:
            self.db.committed_tables = copy.deepcopy(self.working_tables)
            self.db.next_id = self.working_next_id
        self._release_locks()

    def rollback(self):
        self.rollback_count += 1
        self.tx_events.append(("ROLLBACK", None))
        with self.db._meta_lock:
            self.working_tables = copy.deepcopy(self.db.committed_tables)
            self.working_next_id = self.db.next_id
        self._release_locks()


class FakeCursor:
    def __init__(self, conn: FakeConnection):
        self.conn = conn
        self.rowcount = 0
        self._result = None
        self._results: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql: str, params=None):
        normalized = " ".join(sql.split())
        values = list(params) if params is not None else []
        self.conn.statements.append((normalized, values))
        self.rowcount = 0
        self._result = None
        self._results = []

        if normalized.startswith("SELECT to_regclass"):
            table_name = values[0]
            exists = table_name if table_name in self.conn.working_tables else None
            self._result = {"to_regclass": exists}
            return

        if normalized.startswith("SELECT pg_advisory_xact_lock"):
            return

        if normalized.startswith("SELECT column_name FROM information_schema.columns"):
            table_name = values[0]
            table = self.conn.working_tables.get(table_name, {})
            cols: set[str] = set()
            for row in table.values():
                cols.update(row.keys())
            self._results = [{"column_name": col} for col in sorted(cols)]
            return

        if normalized.startswith("SELECT ") and " FROM " in normalized and " WHERE " in normalized:
            select_part = normalized[len("SELECT "):normalized.index(" FROM ")]
            cols = [c.strip() for c in select_part.split(",")]
            after_from = normalized[normalized.index(" FROM ") + len(" FROM "):]
            table_name, where_part = after_from.split(" WHERE ", 1)
            table_name = table_name.strip()
            for_update = where_part.endswith(" FOR UPDATE")
            where_sql = where_part[:-len(" FOR UPDATE")].strip() if for_update else where_part.strip()

            def _eval_and_clauses(clause_sql: str, val_iter) -> bool:
                matched = True
                for clause in clause_sql.split(" AND "):
                    clause = clause.strip()
                    if clause == "lower(btrim(coalesce(message_id, ''), ' <>')) = %s":
                        expected = next(val_iter)
                        if api._mail_message_key(row_ref["row"].get("message_id")) != expected:
                            matched = False
                    elif clause == "btrim(coalesce(message_id, ''), ' <>') = ''":
                        if api._mail_message_key(row_ref["row"].get("message_id")) != "":
                            matched = False
                    elif clause == "btrim(coalesce(message_id, ''), ' <>') <> ''":
                        if api._mail_message_key(row_ref["row"].get("message_id")) == "":
                            matched = False
                    else:
                        field = clause.split(" = ", 1)[0].strip()
                        expected = next(val_iter)
                        if row_ref["row"].get(field) != expected:
                            matched = False
                return matched

            def _row_matches(row: dict, expr_sql: str = where_sql, expr_values=values) -> bool:
                row_ref["row"] = row
                sql_expr = expr_sql.strip()
                if sql_expr.startswith("(") and sql_expr.endswith(")"):
                    sql_expr = sql_expr[1:-1].strip()
                val_iter = iter(expr_values)
                if ") OR (" in sql_expr:
                    branches = sql_expr.split(") OR (")
                    any_match = False
                    for idx, branch in enumerate(branches):
                        b = branch.strip()
                        if idx == 0 and b.startswith("("):
                            b = b[1:].strip()
                        if idx == len(branches) - 1 and b.endswith(")"):
                            b = b[:-1].strip()
                        if _eval_and_clauses(b, val_iter):
                            any_match = True
                    return any_match
                return _eval_and_clauses(sql_expr, val_iter)

            row_ref: dict = {"row": {}}

            if where_sql == "id = %s" or where_sql.startswith("id = %s AND "):
                row_id = values[0]
                extra_sql = where_sql[len("id = %s AND "):].strip() if where_sql.startswith("id = %s AND ") else None
                extra_values = values[1:] if extra_sql else ()
                if for_update:
                    lock = self.conn.db.row_lock(table_name, row_id)
                    lock.acquire()
                    self.conn._held_locks.append(lock)
                    self.conn.tx_events.append(("LOCK", (table_name, row_id)))
                    # Emulate PostgreSQL READ COMMITTED visibility after acquiring FOR UPDATE.
                    with self.conn.db._meta_lock:
                        self.conn.working_tables = copy.deepcopy(self.conn.db.committed_tables)
                        self.conn.working_next_id = self.conn.db.next_id
                    if self.conn.db.on_row_locked is not None:
                        self.conn.db.on_row_locked(table_name, row_id)
                table = self.conn.working_tables.get(table_name, {})
                row = table.get(row_id)
                if row is not None and (extra_sql is None or _row_matches(row, extra_sql, extra_values)):
                    self._result = {col: row.get(col) for col in cols}
                    self.rowcount = 1
                else:
                    self._result = None
                    self.rowcount = 0
                return

            table = self.conn.working_tables.get(table_name, {})
            candidate_ids = [rid for rid, row in sorted(table.items()) if _row_matches(row)]
            matched_results: list[dict] = []
            for row_id in candidate_ids:
                if for_update:
                    lock = self.conn.db.row_lock(table_name, row_id)
                    if lock not in self.conn._held_locks:
                        lock.acquire()
                        self.conn._held_locks.append(lock)
                    self.conn.tx_events.append(("LOCK", (table_name, row_id)))
                    with self.conn.db._meta_lock:
                        self.conn.working_tables = copy.deepcopy(self.conn.db.committed_tables)
                        self.conn.working_next_id = self.conn.db.next_id
                    if self.conn.db.on_row_locked is not None:
                        self.conn.db.on_row_locked(table_name, row_id)
                refreshed = self.conn.working_tables.get(table_name, {}).get(row_id)
                if refreshed is not None and _row_matches(refreshed):
                    matched_results.append({col: refreshed.get(col) for col in cols})
            self._results = matched_results
            self._result = matched_results[0] if matched_results else None
            self.rowcount = len(matched_results)
            return

        if normalized.startswith("UPDATE "):
            if self.conn.db.fail_on == "UPDATE":
                raise RuntimeError("Simulated UPDATE failure")
            table_name = normalized.split()[1]
            set_part = normalized.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
            columns = [clause.split(" = ")[0].strip() for clause in set_part.split(",")]
            row_id = values[-1]
            table = self.conn.working_tables.get(table_name, {})
            if row_id in table:
                for col, val in zip(columns, values[:-1]):
                    table[row_id][col] = val
                self.rowcount = 1
            else:
                self.rowcount = 0
            return

        if normalized.startswith("INSERT INTO "):
            if self.conn.db.fail_on == "INSERT":
                raise RuntimeError("Simulated INSERT failure")
            table_name = normalized.split()[2]
            col_str = normalized.split("(", 1)[1].split(")", 1)[0]
            columns = [c.strip() for c in col_str.split(",")]
            row = dict(zip(columns, values))
            new_id = self.conn.working_next_id
            self.conn.working_next_id += 1
            row["id"] = new_id
            self.conn.working_tables.setdefault(table_name, {})[new_id] = row
            self.rowcount = 1
            self._result = {"id": new_id}
            return

        if normalized.startswith("DELETE FROM "):
            if self.conn.db.fail_on == "DELETE":
                raise RuntimeError("Simulated DELETE failure")
            table_name = normalized.split()[2]
            row_id = values[0]
            table = self.conn.working_tables.get(table_name, {})
            if row_id in table:
                del table[row_id]
                self.rowcount = 1
            else:
                self.rowcount = 0
            return

        raise AssertionError(f"Unexpected SQL: {normalized}")

    def fetchone(self):
        return self._result

    def fetchall(self):
        return list(self._results)


class UpdateRowCountTests(unittest.TestCase):
    def test_update_returns_404_when_table_missing(self):
        db = FakeTransactionalDB(tables={})
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(
                    api.MemoryUpdate(
                        id="1",
                        category="agent",
                        metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(db.ensured_tables, [])
        self.assertEqual(db.committed_tables, {})
        invalidate.assert_not_called()

    def test_update_returns_404_when_zero_rows_matched(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {1: {"id": 1, "document": "existing", "lifecycle_status": "active"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(
                    api.MemoryUpdate(
                        id="999",
                        category="agent",
                        metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(db.committed_tables["memory_agent"][1]["lifecycle_status"], "active")
        self.assertEqual(db.connections[0].rollback_count, 1)
        invalidate.assert_not_called()

    def test_update_returns_404_on_non_numeric_id(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {1: {"id": 1, "document": "existing", "lifecycle_status": "active"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(
                    api.MemoryUpdate(
                        id="not-a-number",
                        category="agent",
                        metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(db.connections), 0)
        invalidate.assert_not_called()

    def test_update_succeeds_when_row_matched(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {1: {"id": 1, "document": "existing", "lifecycle_status": "active"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.update(
                api.MemoryUpdate(
                    id="1",
                    category="agent",
                    metadata={"lifecycle_status": "archived"},
                ),
                token="test",
            )
        self.assertEqual(result, {"success": True, "embedding_queued": False})
        self.assertEqual(db.committed_tables["memory_agent"][1]["lifecycle_status"], "archived")
        invalidate.assert_called_once()


class UpdateSupersessionGuardTests(unittest.TestCase):
    def setUp(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def tearDown(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def test_update_rejects_reactivating_superseded_memory_with_409(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "old fact",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "42",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(
                    api.MemoryUpdate(
                        id="7",
                        category="agent",
                        metadata={"lifecycle_status": "active", "restore_reason": "retry"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("agent/42", str(ctx.exception.detail))
        conn = db.connections[0]
        self.assertEqual(conn.rollback_count, 1)
        self.assertTrue(any("FOR UPDATE" in sql for sql, _ in conn.statements))
        self.assertFalse(any(sql.startswith("UPDATE ") for sql, _ in conn.statements))
        self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], "archived")
        self.assertNotIn("restore_reason", db.committed_tables["memory_agent"][7])
        invalidate.assert_not_called()

    def test_update_rejects_clearing_lifecycle_status_on_superseded_memory(self):
        for cleared in (None, "", "   "):
            with self.subTest(cleared=cleared):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={
                        "memory_documents": {
                            5: {
                                "id": 5,
                                "document": "old doc",
                                "lifecycle_status": "archived",
                                "superseded_by_category": "agent",
                                "superseded_by_id": "99",
                            }
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.update(
                            api.MemoryUpdate(
                                id="5",
                                category="documents",
                                metadata={"lifecycle_status": cleared},
                            ),
                            token="test",
                        )
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertIn("agent/99", str(ctx.exception.detail))
                self.assertEqual(db.committed_tables["memory_documents"][5]["lifecycle_status"], "archived")
                invalidate.assert_not_called()

    def test_update_allows_restoring_non_superseded_archived_or_forgotten_memory(self):
        for initial_status in ("archived", "forgotten"):
            for superseded_val in (None, "", "   "):
                with self.subTest(initial_status=initial_status, superseded_val=superseded_val):
                    with api.schema_cache_lock:
                        api.schema_cache.clear()
                    row = {
                        "id": 11,
                        "document": "non-superseded",
                        "lifecycle_status": initial_status,
                    }
                    if superseded_val is not None:
                        row["superseded_by_id"] = superseded_val
                        row["superseded_by_category"] = ""
                    db = FakeTransactionalDB(tables={"memory_agent": {11: row}})
                    with (
                        patch.object(api, "get_db_connection", side_effect=db.connection),
                        patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                        patch.object(api, "invalidate_search_cache") as invalidate,
                    ):
                        result = api.update(
                            api.MemoryUpdate(
                                id="11",
                                category="agent",
                                metadata={"lifecycle_status": "active", "restore_reason": "needed"},
                            ),
                            token="test",
                        )
                    self.assertEqual(result, {"success": True, "embedding_queued": False})
                    self.assertEqual(db.committed_tables["memory_agent"][11]["lifecycle_status"], "active")
                    self.assertEqual(db.committed_tables["memory_agent"][11]["restore_reason"], "needed")
                    invalidate.assert_called_once()

    def test_update_allows_non_reactivating_metadata_on_superseded_memory(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "old fact",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "42",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.update(
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    metadata={"lifecycle_status": "forgotten", "forget_reason": "cleanup"},
                ),
                token="test",
            )
        self.assertEqual(result, {"success": True, "embedding_queued": False})
        self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], "forgotten")
        invalidate.assert_called_once()

    def test_concurrent_supersede_and_restore_rejects_restore_with_409(self):
        supersede_locked = threading.Event()
        release_supersede = threading.Event()
        lock_calls = 0

        def on_row_locked(table_name, row_id):
            nonlocal lock_calls
            lock_calls += 1
            if lock_calls == 1:
                supersede_locked.set()
                release_supersede.wait(timeout=5)

        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "active fact",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "",
                        "superseded_by_id": "",
                    }
                }
            },
            on_row_locked=on_row_locked,
        )
        restore_outcome: list[tuple[str, object]] = []

        def run_supersede():
            api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="7",
                    content="new head",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                    previous_metadata={"lifecycle_status": "archived"},
                ),
                token="test",
            )

        def run_restore():
            try:
                res = api.update(
                    api.MemoryUpdate(
                        id="7",
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                    ),
                    token="test",
                )
                restore_outcome.append(("ok", res))
            except api.HTTPException as exc:
                restore_outcome.append(("err", exc))

        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            t1 = threading.Thread(target=run_supersede)
            t2 = threading.Thread(target=run_restore)
            t1.start()
            self.assertTrue(supersede_locked.wait(timeout=5))
            t2.start()
            t2.join(timeout=0.05)
            self.assertTrue(t2.is_alive())
            release_supersede.set()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(len(restore_outcome), 1)
        self.assertEqual(restore_outcome[0][0], "err")
        exc = restore_outcome[0][1]
        self.assertEqual(exc.status_code, 409)
        self.assertIn("agent/100", str(exc.detail))
        self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], "archived")
        self.assertEqual(db.committed_tables["memory_agent"][7]["superseded_by_id"], "100")

    def test_update_rejects_content_edit_on_superseded_memory_with_409(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "original fact",
                        "embedding_status": "ready",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "42",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(
                    api.MemoryUpdate(
                        id="7",
                        category="agent",
                        content="rewritten fact",
                        metadata={"needs_enrichment": True, "modified_by": "bob"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("agent/42", str(ctx.exception.detail))
        self.assertIn("content", str(ctx.exception.detail).lower())
        conn = db.connections[0]
        self.assertEqual(conn.rollback_count, 1)
        self.assertTrue(any("FOR UPDATE" in sql for sql, _ in conn.statements))
        self.assertFalse(any(sql.startswith("UPDATE ") for sql, _ in conn.statements))
        row = db.committed_tables["memory_agent"][7]
        self.assertEqual(row["document"], "original fact")
        self.assertEqual(row["embedding_status"], "ready")
        self.assertNotIn("needs_enrichment", row)
        invalidate.assert_not_called()

    def test_update_rejects_embedding_text_edit_on_superseded_memory_with_409(self):
        db = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    5: {
                        "id": 5,
                        "document": "original doc",
                        "embedding_status": "ready",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "99",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(
                    api.MemoryUpdate(
                        id="5",
                        category="documents",
                        embedding_text="custom override text",
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("agent/99", str(ctx.exception.detail))
        self.assertIn("content", str(ctx.exception.detail).lower())
        conn = db.connections[0]
        self.assertEqual(conn.rollback_count, 1)
        self.assertTrue(any("FOR UPDATE" in sql for sql, _ in conn.statements))
        self.assertFalse(any(sql.startswith("UPDATE ") for sql, _ in conn.statements))
        row = db.committed_tables["memory_documents"][5]
        self.assertEqual(row["embedding_status"], "ready")
        self.assertNotIn("embedding_source_text", row)
        invalidate.assert_not_called()

    def test_update_rejects_rearchiving_superseded_memory_with_409(self):
        for archived_val in ("archived", "ARCHIVED", "  archived  "):
            with self.subTest(archived_val=archived_val):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            7: {
                                "id": 7,
                                "document": "original fact",
                                "lifecycle_status": "archived",
                                "archive_reason": "superseded by newer policy",
                                "archived_by": "alice",
                                "archived_at": "2026-01-01T00:00:00Z",
                                "superseded_by_category": "agent",
                                "superseded_by_id": "42",
                            }
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.update(
                            api.MemoryUpdate(
                                id="7",
                                category="agent",
                                metadata={
                                    "lifecycle_status": archived_val,
                                    "archive_reason": "overwritten reason",
                                    "archived_by": "mallory",
                                    "archived_at": "2026-02-02T00:00:00Z",
                                },
                            ),
                            token="test",
                        )

                self.assertEqual(ctx.exception.status_code, 409)
                self.assertIn("agent/42", str(ctx.exception.detail))
                self.assertIn("re-archived", str(ctx.exception.detail).lower())
                conn = db.connections[0]
                self.assertEqual(conn.rollback_count, 1)
                self.assertTrue(any("FOR UPDATE" in sql for sql, _ in conn.statements))
                self.assertFalse(any(sql.startswith("UPDATE ") for sql, _ in conn.statements))
                row = db.committed_tables["memory_agent"][7]
                self.assertEqual(row["archive_reason"], "superseded by newer policy")
                self.assertEqual(row["archived_by"], "alice")
                self.assertEqual(row["archived_at"], "2026-01-01T00:00:00Z")
                invalidate.assert_not_called()

    def test_update_blocked_mutation_precedence_on_superseded_memory(self):
        cases = [
            (
                "restore_over_content",
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    content="rewritten",
                    metadata={"lifecycle_status": "active"},
                ),
                "cannot be restored",
            ),
            (
                "content_over_rearchive",
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    content="rewritten",
                    metadata={"lifecycle_status": "archived"},
                ),
                "cannot have its content edited",
            ),
        ]
        for label, payload, expected_phrase in cases:
            with self.subTest(label=label):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            7: {
                                "id": 7,
                                "document": "old fact",
                                "lifecycle_status": "archived",
                                "superseded_by_category": "agent",
                                "superseded_by_id": "42",
                            }
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.update(payload, token="test")
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertIn("agent/42", str(ctx.exception.detail))
                self.assertIn(expected_phrase, str(ctx.exception.detail))
                invalidate.assert_not_called()

    def test_update_allows_metadata_only_patch_on_superseded_memory(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "old fact",
                        "lifecycle_status": "archived",
                        "archive_reason": "superseded",
                        "archived_by": "alice",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "42",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.update(
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    metadata={"tag": "cataloged", "modified_by": "bob"},
                ),
                token="test",
            )
        self.assertEqual(result, {"success": True, "embedding_queued": False})
        row = db.committed_tables["memory_agent"][7]
        self.assertEqual(row["tag"], "cataloged")
        self.assertEqual(row["modified_by"], "bob")
        self.assertEqual(row["document"], "old fact")
        self.assertEqual(row["archive_reason"], "superseded")
        self.assertEqual(row["archived_by"], "alice")
        invalidate.assert_called_once()

    def test_update_allows_content_edit_and_archive_on_non_superseded_memory(self):
        for superseded_val in (None, "", "   "):
            with self.subTest(superseded_val=superseded_val):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                row = {
                    "id": 11,
                    "document": "editable fact",
                    "lifecycle_status": "active",
                }
                if superseded_val is not None:
                    row["superseded_by_id"] = superseded_val
                    row["superseded_by_category"] = ""
                db = FakeTransactionalDB(tables={"memory_agent": {11: row}})
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    edit_res = api.update(
                        api.MemoryUpdate(
                            id="11",
                            category="agent",
                            content="updated fact",
                        ),
                        token="test",
                    )
                    archive_res = api.update(
                        api.MemoryUpdate(
                            id="11",
                            category="agent",
                            metadata={"lifecycle_status": "archived", "archive_reason": "done"},
                        ),
                        token="test",
                    )
                self.assertEqual(edit_res, {"success": True, "embedding_queued": True})
                self.assertEqual(archive_res, {"success": True, "embedding_queued": False})
                committed = db.committed_tables["memory_agent"][11]
                self.assertEqual(committed["document"], "updated fact")
                self.assertEqual(committed["lifecycle_status"], "archived")
                self.assertEqual(committed["archive_reason"], "done")
                self.assertEqual(invalidate.call_count, 2)

    def test_concurrent_supersede_and_content_edit_rejects_edit_with_409(self):
        supersede_locked = threading.Event()
        release_supersede = threading.Event()
        lock_calls = 0

        def on_row_locked(table_name, row_id):
            nonlocal lock_calls
            lock_calls += 1
            if lock_calls == 1:
                supersede_locked.set()
                release_supersede.wait(timeout=5)

        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "active fact",
                        "embedding_status": "ready",
                        "lifecycle_status": "active",
                        "superseded_by_category": "",
                        "superseded_by_id": "",
                    }
                }
            },
            on_row_locked=on_row_locked,
        )
        edit_outcome: list[tuple[str, object]] = []

        def run_supersede():
            api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="7",
                    content="new head",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                    previous_metadata={"lifecycle_status": "archived"},
                ),
                token="test",
            )

        def run_content_edit():
            try:
                res = api.update(
                    api.MemoryUpdate(
                        id="7",
                        category="agent",
                        content="stale concurrent edit",
                        metadata={"needs_enrichment": True},
                    ),
                    token="test",
                )
                edit_outcome.append(("ok", res))
            except api.HTTPException as exc:
                edit_outcome.append(("err", exc))

        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            t1 = threading.Thread(target=run_supersede)
            t2 = threading.Thread(target=run_content_edit)
            t1.start()
            self.assertTrue(supersede_locked.wait(timeout=5))
            t2.start()
            t2.join(timeout=0.05)
            self.assertTrue(t2.is_alive())
            release_supersede.set()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(len(edit_outcome), 1)
        self.assertEqual(edit_outcome[0][0], "err")
        exc = edit_outcome[0][1]
        self.assertEqual(exc.status_code, 409)
        self.assertIn("agent/100", str(exc.detail))
        self.assertIn("content", str(exc.detail).lower())
        row = db.committed_tables["memory_agent"][7]
        self.assertEqual(row["document"], "active fact")
        self.assertEqual(row["embedding_status"], "ready")
        self.assertEqual(row["superseded_by_id"], "100")
        self.assertNotIn("needs_enrichment", row)

    def test_update_rejects_blocked_mutations_when_lifecycle_status_is_superseded_without_successor_id(self):
        mutations = [
            (
                "restore",
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    metadata={"lifecycle_status": "active", "restore_reason": "retry"},
                ),
                "cannot be restored",
            ),
            (
                "clear_lifecycle_status",
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    metadata={"lifecycle_status": ""},
                ),
                "cannot be restored",
            ),
            (
                "edit_content",
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    content="rewritten fact",
                ),
                "cannot have its content edited",
            ),
            (
                "edit_embedding_text",
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    embedding_text="custom override",
                ),
                "cannot have its content edited",
            ),
            (
                "rearchive",
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    metadata={"lifecycle_status": "archived", "archive_reason": "overwrite"},
                ),
                "cannot be re-archived",
            ),
        ]
        for status_val in ("superseded", " Superseded ", "SUPERSEDED"):
            for superseded_by_id in (None, "", "   "):
                for label, payload, expected_phrase in mutations:
                    with self.subTest(
                        status_val=status_val,
                        superseded_by_id=superseded_by_id,
                        mutation=label,
                    ):
                        with api.schema_cache_lock:
                            api.schema_cache.clear()
                        db = FakeTransactionalDB(
                            tables={
                                "memory_agent": {
                                    7: {
                                        "id": 7,
                                        "document": "old fact",
                                        "lifecycle_status": status_val,
                                        "superseded_by_category": "agent",
                                        "superseded_by_id": superseded_by_id,
                                    }
                                }
                            }
                        )
                        with (
                            patch.object(api, "get_db_connection", side_effect=db.connection),
                            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                            patch.object(api, "invalidate_search_cache") as invalidate,
                        ):
                            with self.assertRaises(api.HTTPException) as ctx:
                                api.update(payload, token="test")

                        self.assertEqual(ctx.exception.status_code, 409)
                        self.assertEqual(
                            ctx.exception.detail,
                            f"Memory agent/7 has already been superseded and {expected_phrase}",
                        )
                        self.assertNotIn("superseded by", str(ctx.exception.detail))
                        conn = db.connections[0]
                        self.assertEqual(conn.rollback_count, 1)
                        self.assertTrue(any("FOR UPDATE" in sql for sql, _ in conn.statements))
                        self.assertFalse(any(sql.startswith("UPDATE ") for sql, _ in conn.statements))
                        row = db.committed_tables["memory_agent"][7]
                        self.assertEqual(row["document"], "old fact")
                        self.assertEqual(row["lifecycle_status"], status_val)
                        invalidate.assert_not_called()

    def test_update_rejects_blocked_mutation_on_table_with_only_lifecycle_status_column(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "old fact",
                        "lifecycle_status": " Superseded ",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(
                    api.MemoryUpdate(
                        id="7",
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(
            ctx.exception.detail,
            "Memory agent/7 has already been superseded and cannot be restored",
        )
        conn = db.connections[0]
        for_update_stmts = [sql for sql, _ in conn.statements if "FOR UPDATE" in sql]
        self.assertEqual(
            for_update_stmts,
            ["SELECT lifecycle_status FROM memory_agent WHERE id = %s FOR UPDATE"],
        )
        self.assertFalse(any(sql.startswith("UPDATE ") for sql, _ in conn.statements))
        self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], " Superseded ")
        invalidate.assert_not_called()

    def test_update_allows_mutation_on_legacy_table_without_lifecycle_or_supersession_columns(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {7: {"id": 7, "document": "legacy fact"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.update(
                api.MemoryUpdate(
                    id="7",
                    category="agent",
                    content="updated legacy fact",
                ),
                token="test",
            )

        self.assertEqual(result, {"success": True, "embedding_queued": True})
        conn = db.connections[0]
        self.assertFalse(any("FOR UPDATE" in sql for sql, _ in conn.statements))
        self.assertEqual(db.committed_tables["memory_agent"][7]["document"], "updated legacy fact")
        invalidate.assert_called_once()

    def test_update_allows_non_blocked_metadata_patch_when_lifecycle_status_is_superseded_without_successor_id(self):
        for patch_meta in (
            {"tag": "cataloged", "modified_by": "bob"},
            {"lifecycle_status": "forgotten", "forget_reason": "cleanup"},
        ):
            with self.subTest(patch_meta=patch_meta):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            7: {
                                "id": 7,
                                "document": "old fact",
                                "lifecycle_status": "superseded",
                                "superseded_by_id": "",
                            }
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    result = api.update(
                        api.MemoryUpdate(
                            id="7",
                            category="agent",
                            metadata=patch_meta,
                        ),
                        token="test",
                    )
                self.assertEqual(result, {"success": True, "embedding_queued": False})
                for key, val in patch_meta.items():
                    self.assertEqual(db.committed_tables["memory_agent"][7][key], val)
                invalidate.assert_called_once()

    def test_update_expected_mail_missing_row_still_returns_409_with_lifecycle_status_column(self):
        expected = dict.fromkeys(api.MAIL_GUARD_FIELDS)
        expected.update(account="work", uid="4", folder="Inbox")
        row = {"id": 1, "document": "existing email", "lifecycle_status": "active", **expected}
        db = FakeTransactionalDB(tables={"memory_emails": {1: row}})
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(
                    api.MemoryUpdate(
                        id="999",
                        category="emails",
                        content="updated email body",
                        expected_mail=expected,
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "Mailbox identity changed")
        invalidate.assert_not_called()

    def test_update_rejects_supersession_link_metadata_writes_on_superseded_and_active_rows(self):
        from fastapi.testclient import TestClient

        superseded_row = {
            "id": 7,
            "document": "old fact",
            "lifecycle_status": "archived",
            "supersedes_category": "agent",
            "supersedes_id": "1",
            "superseded_by_category": "agent",
            "superseded_by_id": "42",
        }
        active_row = {
            "id": 8,
            "document": "active fact",
            "lifecycle_status": "active",
        }
        link_keys = (
            "supersedes_id",
            "supersedes_category",
            "superseded_by_id",
            "superseded_by_category",
        )
        test_values = (None, "", "   ", "999", "documents")

        for row_label, row_id, tables in (
            ("superseded", "7", {"memory_agent": {7: copy.deepcopy(superseded_row)}}),
            ("active", "8", {"memory_agent": {8: copy.deepcopy(active_row)}}),
            ("missing_row", "999", {"memory_agent": {8: copy.deepcopy(active_row)}}),
        ):
            for key in link_keys:
                for value in test_values:
                    with self.subTest(row=row_label, key=key, value=value):
                        db = FakeTransactionalDB(tables=tables)
                        with (
                            patch.object(api, "get_db_connection", side_effect=db.connection) as get_conn,
                            patch.object(api, "_ensure_table", side_effect=db.ensure_table) as ensure_table,
                            patch.object(api, "invalidate_search_cache") as invalidate,
                        ):
                            with self.assertRaises(api.HTTPException) as ctx:
                                api.update(
                                    api.MemoryUpdate(
                                        id=row_id,
                                        category="agent",
                                        metadata={key: value, "tag": "unrelated"},
                                    ),
                                    token="test",
                                )

                        self.assertEqual(ctx.exception.status_code, 422)
                        detail = str(ctx.exception.detail)
                        self.assertIn(key, detail)
                        self.assertIn("/supersede", detail)
                        self.assertIn("/delete", detail)
                        get_conn.assert_not_called()
                        ensure_table.assert_not_called()
                        self.assertEqual(db.connections, [])
                        self.assertEqual(db.ensured_tables, [])
                        invalidate.assert_not_called()
                        if row_label == "superseded":
                            self.assertEqual(db.committed_tables["memory_agent"][7], superseded_row)
                        elif row_label == "active":
                            self.assertEqual(db.committed_tables["memory_agent"][8], active_row)

        # Verify both /update and /cascade-update HTTP routes return 422 before DB access.
        client = TestClient(api.app)
        for path in ("/update", "/cascade-update"):
            with self.subTest(path=path):
                db = FakeTransactionalDB(tables={"memory_agent": {7: copy.deepcopy(superseded_row)}})
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection) as get_conn,
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table) as ensure_table,
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    resp = client.post(
                        path,
                        headers={"Authorization": "Bearer test"},
                        json={
                            "id": "7",
                            "category": "agent",
                            "metadata": {"superseded_by_id": None, "superseded_by_category": ""},
                        },
                    )
                self.assertEqual(resp.status_code, 422)
                detail = str(resp.json().get("detail", ""))
                self.assertIn("superseded_by_id", detail)
                self.assertIn("superseded_by_category", detail)
                get_conn.assert_not_called()
                ensure_table.assert_not_called()
                invalidate.assert_not_called()

    def test_update_rejects_case_and_punctuation_variants_of_supersession_link_keys(self):
        variants = [
            ("SUPERSEDED_BY_ID", "superseded_by_id"),
            ("superseded-by-id", "superseded_by_id"),
            ("superseded_by_id!", "superseded_by_id"),
            ("s-u-p-e-r-s-e-d-e-d_by_id", "superseded_by_id"),
            ("Superseded-By-Category", "superseded_by_category"),
            ("SUPERSEDES_ID", "supersedes_id"),
            ("supersedes-id", "supersedes_id"),
            ("Supersedes.Category", "supersedes_category"),
        ]
        superseded_row = {
            "id": 7,
            "document": "old fact",
            "lifecycle_status": "archived",
            "superseded_by_category": "agent",
            "superseded_by_id": "42",
        }
        for raw_key, canonical_key in variants:
            with self.subTest(raw_key=raw_key):
                db = FakeTransactionalDB(tables={"memory_agent": {7: copy.deepcopy(superseded_row)}})
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection) as get_conn,
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table) as ensure_table,
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.update(
                            api.MemoryUpdate(
                                id="7",
                                category="agent",
                                metadata={raw_key: ""},
                            ),
                            token="test",
                        )

                self.assertEqual(ctx.exception.status_code, 422)
                self.assertIn(canonical_key, str(ctx.exception.detail))
                get_conn.assert_not_called()
                ensure_table.assert_not_called()
                self.assertEqual(db.connections, [])
                self.assertEqual(db.ensured_tables, [])
                self.assertEqual(db.committed_tables["memory_agent"][7], superseded_row)
                invalidate.assert_not_called()


class SupersedeTests(unittest.TestCase):
    def setUp(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def tearDown(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def test_supersede_atomic_commit_same_category(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {7: {"id": 7, "document": "old fact", "lifecycle_status": "active"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="7",
                    content="new corrected fact",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                    previous_metadata={
                        "lifecycle_status": "archived",
                        "archive_reason": "outdated",
                        "modified_by": "tester",
                    },
                ),
                token="test",
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["memory"]["id"], 100)
        self.assertEqual(result["memory"]["category"], "agent")
        self.assertEqual(result["memory"]["document"], "new corrected fact")
        self.assertEqual(result["previous"]["id"], "7")
        self.assertEqual(result["previous"]["category"], "agent")
        self.assertEqual(result["previous"]["status"], "archived")
        self.assertTrue(result["previous"]["success"])

        # Committed state has old row archived and new row active.
        self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], "archived")
        self.assertEqual(db.committed_tables["memory_agent"][7]["archive_reason"], "outdated")
        self.assertEqual(db.committed_tables["memory_agent"][100]["document"], "new corrected fact")
        self.assertEqual(db.committed_tables["memory_agent"][100]["supersedes_id"], "7")
        self.assertEqual(db.committed_tables["memory_agent"][7]["superseded_by_id"], "100")

        # Write transaction ran FOR UPDATE lock, UPDATE, and INSERT in one connection after DDL prep.
        self.assertEqual(len(db.connections), 2)
        write_conn = db.connections[1]
        sql_ops = [stmt.split()[0] for stmt, _ in write_conn.statements]
        self.assertEqual(sql_ops, ["SELECT", "SELECT", "UPDATE", "INSERT", "UPDATE"])
        self.assertIn("FOR UPDATE", write_conn.statements[1][0])
        self.assertEqual(write_conn.rollback_count, 0)
        invalidate.assert_called_once()

    def test_supersede_cross_category_ensures_target_and_commits(self):
        db = FakeTransactionalDB(
            tables={"memory_documents": {5: {"id": 5, "document": "old doc", "lifecycle_status": "active"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="documents",
                    previous_id="5",
                    content="agent summary",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                    previous_metadata={"lifecycle_status": "archived"},
                ),
                token="test",
            )

        self.assertTrue(result["success"])
        self.assertEqual([cat for cat, _ in db.ensured_tables], ["documents", "agent"])
        self.assertEqual(db.committed_tables["memory_documents"][5]["lifecycle_status"], "archived")
        self.assertEqual(db.committed_tables["memory_agent"][100]["document"], "agent summary")
        invalidate.assert_called_once()

    def test_supersede_cross_category_missing_previous_table_returns_404_without_creating_tables(self):
        db = FakeTransactionalDB(tables={})
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="documents",
                        previous_id="5",
                        content="agent summary",
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                        previous_metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(db.ensured_tables, [])
        self.assertEqual(db.committed_tables, {})
        invalidate.assert_not_called()

    def test_remember_rejects_supersession_link_keys_and_variants(self):
        from fastapi.testclient import TestClient

        link_keys = (
            "supersedes_id",
            "supersedes_category",
            "superseded_by_id",
            "superseded_by_category",
        )
        test_values = (None, "", "   ", "999", "documents")

        for key in link_keys:
            for value in test_values:
                with self.subTest(key=key, value=value):
                    db = FakeTransactionalDB(tables={})
                    with (
                        patch.object(api, "get_db_connection", side_effect=db.connection) as get_conn,
                        patch.object(api, "_ensure_table", side_effect=db.ensure_table) as ensure_table,
                        patch.object(api, "invalidate_search_cache") as invalidate,
                    ):
                        with self.assertRaises(api.HTTPException) as ctx:
                            api.remember(
                                api.MemoryCreate(
                                    content="forged memory",
                                    category="agent",
                                    metadata={key: value, "tag": "unrelated"},
                                ),
                                token="test",
                            )

                    self.assertEqual(ctx.exception.status_code, 422)
                    self.assertIn(key, str(ctx.exception.detail))
                    get_conn.assert_not_called()
                    ensure_table.assert_not_called()
                    self.assertEqual(db.connections, [])
                    self.assertEqual(db.ensured_tables, [])
                    self.assertEqual(db.committed_tables, {})
                    invalidate.assert_not_called()

        variants = [
            ("SUPERSEDED_BY_ID", "superseded_by_id"),
            ("superseded-by-id", "superseded_by_id"),
            ("superseded_by_id!", "superseded_by_id"),
            ("Superseded-By-Category", "superseded_by_category"),
            ("SUPERSEDES_ID", "supersedes_id"),
            ("supersedes-id", "supersedes_id"),
            ("Supersedes.Category", "supersedes_category"),
        ]
        client = TestClient(api.app)
        for raw_key, canonical_key in variants:
            with self.subTest(raw_key=raw_key):
                db = FakeTransactionalDB(tables={})
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection) as get_conn,
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table) as ensure_table,
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    resp = client.post(
                        "/remember",
                        headers={"Authorization": "Bearer test"},
                        json={
                            "content": "forged memory",
                            "category": "agent",
                            "metadata": {raw_key: "42"},
                        },
                    )

                self.assertEqual(resp.status_code, 422)
                self.assertIn(canonical_key, str(resp.json().get("detail", "")))
                get_conn.assert_not_called()
                ensure_table.assert_not_called()
                self.assertEqual(db.committed_tables, {})
                invalidate.assert_not_called()

    def test_remember_preserves_http_422_on_invalid_category(self):
        from fastapi.testclient import TestClient

        client = TestClient(api.app)
        for invalid_category in ("nonexistent_category", "invalid;category"):
            with self.subTest(category=invalid_category):
                db = FakeTransactionalDB(tables={})
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection) as get_conn,
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table) as ensure_table,
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    resp = client.post(
                        "/remember",
                        headers={"Authorization": "Bearer test"},
                        json={"content": "hello", "category": invalid_category},
                    )

                self.assertEqual(resp.status_code, 422)
                self.assertIn("Category is not enabled", str(resp.json().get("detail", "")))
                get_conn.assert_not_called()
                ensure_table.assert_not_called()
                invalidate.assert_not_called()

    def test_supersede_rejects_supersession_link_keys_and_variants_in_both_metadata_payloads(self):
        from fastapi.testclient import TestClient

        active_row = {
            "id": 7,
            "document": "active fact",
            "lifecycle_status": "active",
            "supersedes_id": "1",
            "supersedes_category": "agent",
        }
        link_keys = (
            "supersedes_id",
            "supersedes_category",
            "superseded_by_id",
            "superseded_by_category",
        )
        test_values = (None, "", "   ", "999", "documents")

        for field_name in ("metadata", "previous_metadata"):
            for key in link_keys:
                for value in test_values:
                    with self.subTest(field=field_name, key=key, value=value):
                        db = FakeTransactionalDB(tables={"memory_agent": {7: copy.deepcopy(active_row)}})
                        kwargs = {
                            "previous_category": "agent",
                            "previous_id": "7",
                            "content": "replacement fact",
                            "category": "agent",
                            "metadata": {"lifecycle_status": "active"},
                            "previous_metadata": {"lifecycle_status": "archived"},
                        }
                        kwargs[field_name][key] = value
                        with (
                            patch.object(api, "get_db_connection", side_effect=db.connection) as get_conn,
                            patch.object(api, "_ensure_table", side_effect=db.ensure_table) as ensure_table,
                            patch.object(api, "invalidate_search_cache") as invalidate,
                        ):
                            with self.assertRaises(api.HTTPException) as ctx:
                                api.supersede(api.MemorySupersede(**kwargs), token="test")

                        self.assertEqual(ctx.exception.status_code, 422)
                        self.assertIn(key, str(ctx.exception.detail))
                        get_conn.assert_not_called()
                        ensure_table.assert_not_called()
                        self.assertEqual(db.connections, [])
                        self.assertEqual(db.ensured_tables, [])
                        self.assertEqual(db.committed_tables["memory_agent"][7], active_row)
                        invalidate.assert_not_called()

        variants = [
            ("SUPERSEDES_ID", "supersedes_id"),
            ("supersedes-id", "supersedes_id"),
            ("Supersedes.Category", "supersedes_category"),
            ("SUPERSEDED_BY_ID", "superseded_by_id"),
            ("superseded-by-id", "superseded_by_id"),
            ("Superseded-By-Category", "superseded_by_category"),
        ]
        client = TestClient(api.app)
        for field_name in ("metadata", "previous_metadata"):
            for raw_key, canonical_key in variants:
                with self.subTest(http_field=field_name, raw_key=raw_key):
                    db = FakeTransactionalDB(tables={"memory_agent": {7: copy.deepcopy(active_row)}})
                    body = {
                        "previous_category": "agent",
                        "previous_id": "7",
                        "content": "replacement fact",
                        "category": "agent",
                        "metadata": {"lifecycle_status": "active"},
                        "previous_metadata": {"lifecycle_status": "archived"},
                    }
                    body[field_name][raw_key] = None if field_name == "previous_metadata" else "999"
                    with (
                        patch.object(api, "get_db_connection", side_effect=db.connection) as get_conn,
                        patch.object(api, "_ensure_table", side_effect=db.ensure_table) as ensure_table,
                        patch.object(api, "invalidate_search_cache") as invalidate,
                    ):
                        resp = client.post(
                            "/supersede",
                            headers={"Authorization": "Bearer test"},
                            json=body,
                        )

                    self.assertEqual(resp.status_code, 422)
                    self.assertIn(canonical_key, str(resp.json().get("detail", "")))
                    get_conn.assert_not_called()
                    ensure_table.assert_not_called()
                    self.assertEqual(db.committed_tables["memory_agent"][7], active_row)
                    invalidate.assert_not_called()

    def test_supersede_missing_target_row_returns_404_and_skips_insert(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {1: {"id": 1, "document": "existing", "lifecycle_status": "active"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="999",
                        content="replacement",
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                        previous_metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 404)
        write_conn = db.connections[1]
        sql_ops = [stmt.split()[0] for stmt, _ in write_conn.statements]
        self.assertEqual(sql_ops, ["SELECT", "SELECT"])
        self.assertEqual(write_conn.commit_count, 0)
        self.assertEqual(write_conn.rollback_count, 1)
        self.assertEqual(set(db.committed_tables["memory_agent"].keys()), {1})
        invalidate.assert_not_called()

    def test_supersede_rolls_back_update_when_insert_fails(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {7: {"id": 7, "document": "old fact", "lifecycle_status": "active"}}},
            fail_on="INSERT",
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="7",
                        content="new fact",
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                        previous_metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 500)
        write_conn = db.connections[1]
        self.assertEqual(write_conn.commit_count, 0)
        self.assertEqual(write_conn.rollback_count, 1)
        # Old row must remain active and no new row committed.
        self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], "active")
        self.assertEqual(set(db.committed_tables["memory_agent"].keys()), {7})
        invalidate.assert_not_called()

    def test_supersede_rolls_back_when_update_fails(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {7: {"id": 7, "document": "old fact", "lifecycle_status": "active"}}},
            fail_on="UPDATE",
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="7",
                        content="new fact",
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                        previous_metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 500)
        write_conn = db.connections[1]
        sql_ops = [stmt.split()[0] for stmt, _ in write_conn.statements]
        self.assertEqual(sql_ops, ["SELECT", "SELECT", "UPDATE"])
        self.assertEqual(write_conn.commit_count, 0)
        self.assertEqual(write_conn.rollback_count, 1)
        self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], "active")
        invalidate.assert_not_called()

    def test_supersede_non_numeric_previous_id_returns_404_without_writes(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {7: {"id": 7, "document": "old fact", "lifecycle_status": "active"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="abc",
                        content="new fact",
                        category="agent",
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(db.connections), 0)
        self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], "active")
        invalidate.assert_not_called()

    def test_supersede_inherits_project_scope_same_category(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "old project fact",
                        "lifecycle_status": "active",
                        "project": "memory-hub",
                        "archived_at": "2026-01-01T00:00:00Z",
                        "supersedes_id": "2",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="7",
                    content="new project fact",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                    previous_metadata={"lifecycle_status": "archived"},
                ),
                token="test",
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["memory"]["metadata"]["project"], "memory-hub")
        new_row = db.committed_tables["memory_agent"][100]
        self.assertEqual(new_row["project"], "memory-hub")
        self.assertEqual(new_row["supersedes_id"], "7")
        self.assertNotIn("archived_at", new_row)
        self.assertNotIn("superseded_by_id", new_row)

        where_sql, where_vals = api.build_metadata_where(
            None, None, set(new_row.keys()), include_inactive=False, project="memory-hub"
        )
        self.assertIn("project", where_sql)
        self.assertEqual(where_vals, ["memory-hub"])
        invalidate.assert_called_once()

    def test_supersede_inherits_repo_and_repository_scope(self):
        for scope_key, scope_val in (("repo", "sgerner/memory-hub"), ("repository", "sgerner/memory-hub")):
            with self.subTest(scope_key=scope_key):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            9: {
                                "id": 9,
                                "document": "old repo fact",
                                "lifecycle_status": "active",
                                scope_key: scope_val,
                            }
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache"),
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_category="agent",
                            previous_id="9",
                            content="updated repo fact",
                            category="agent",
                            metadata={"lifecycle_status": "active"},
                        ),
                        token="test",
                    )
                new_row = db.committed_tables["memory_agent"][100]
                self.assertEqual(new_row[scope_key], scope_val)
                self.assertEqual(result["memory"]["metadata"][scope_key], scope_val)
                self.assertNotIn("project", new_row)

    def test_supersede_promotes_enrichment_project_when_no_explicit_scope(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    11: {
                        "id": 11,
                        "document": "enriched fact",
                        "lifecycle_status": "active",
                        "enrichment_project": "memory-hub",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="11",
                    content="corrected enriched fact",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                ),
                token="test",
            )
        new_row = db.committed_tables["memory_agent"][100]
        self.assertEqual(new_row["project"], "memory-hub")
        self.assertNotIn("enrichment_project", new_row)
        self.assertEqual(result["memory"]["metadata"]["project"], "memory-hub")

    def test_supersede_cross_category_inherits_project_and_ensures_target_column(self):
        db = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    5: {
                        "id": 5,
                        "document": "old doc",
                        "lifecycle_status": "active",
                        "project": "memory-hub",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="documents",
                    previous_id="5",
                    content="agent summary",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                    previous_metadata={"lifecycle_status": "archived"},
                ),
                token="test",
            )

        self.assertTrue(result["success"])
        ensured_by_cat = dict(db.ensured_tables)
        self.assertEqual(ensured_by_cat["agent"]["project"], "memory-hub")
        self.assertEqual(db.committed_tables["memory_agent"][100]["project"], "memory-hub")
        # Only existing scope column ("project") was queried on memory_documents.
        select_stmts = [sql for sql, _ in db.connections[0].statements if sql.startswith("SELECT project FROM memory_documents")]
        self.assertEqual(len(select_stmts), 1)

    def test_supersede_explicit_scope_overrides_inherited_scope(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    12: {
                        "id": 12,
                        "document": "old fact",
                        "lifecycle_status": "active",
                        "project": "memory-hub",
                        "repo": "sgerner/memory-hub",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="12",
                    content="moved fact",
                    category="agent",
                    metadata={"lifecycle_status": "active", "project": "other-repo"},
                ),
                token="test",
            )
        new_row = db.committed_tables["memory_agent"][100]
        self.assertEqual(new_row["project"], "other-repo")
        self.assertNotIn("repo", new_row)
        self.assertEqual(result["memory"]["metadata"]["project"], "other-repo")

    def test_supersede_opt_out_creates_unscoped_replacement(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    13: {
                        "id": 13,
                        "document": "old scoped fact",
                        "lifecycle_status": "active",
                        "project": "memory-hub",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="13",
                    content="global fact",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                    inherit_project_scope=False,
                ),
                token="test",
            )
        new_row = db.committed_tables["memory_agent"][100]
        self.assertNotIn("project", new_row)
        self.assertNotIn("project", result["memory"]["metadata"])

    def test_supersede_defaults_lifecycle_status_when_custom_previous_metadata_omits_it(self):
        for initial_status in ("active", None):
            with self.subTest(initial_status=initial_status):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                row = {"id": 21, "document": "old fact"}
                if initial_status is not None:
                    row["lifecycle_status"] = initial_status
                db = FakeTransactionalDB(tables={"memory_agent": {21: row}})
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_category="agent",
                            previous_id="21",
                            content="replacement fact",
                            category="agent",
                            previous_metadata={"archive_reason": "outdated", "modified_by": "tester"},
                        ),
                        token="test",
                    )

                self.assertEqual(result["previous"]["status"], "archived")
                self.assertEqual(db.committed_tables["memory_agent"][21]["lifecycle_status"], "archived")
                self.assertEqual(db.committed_tables["memory_agent"][21]["archive_reason"], "outdated")
                self.assertEqual(db.committed_tables["memory_agent"][21]["modified_by"], "tester")
                self.assertEqual(db.ensured_tables[0][1]["lifecycle_status"], "archived")
                invalidate.assert_called_once()

    def test_supersede_defaults_lifecycle_status_for_empty_dict_and_blank_values(self):
        cases = [
            ("empty_dict", {}),
            ("none_value", {"lifecycle_status": None, "archive_reason": "replaced"}),
            ("empty_string", {"lifecycle_status": ""}),
            ("whitespace_only", {"lifecycle_status": "   \t  "}),
            ("nul_only", {"lifecycle_status": "\x00  "}),
            ("non_canonical_blank", {"Lifecycle_Status": "   "}),
        ]
        for label, prev_meta in cases:
            with self.subTest(case=label):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={"memory_agent": {22: {"id": 22, "document": "old fact", "lifecycle_status": "active"}}}
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache"),
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_category="agent",
                            previous_id="22",
                            content="replacement fact",
                            category="agent",
                            previous_metadata=prev_meta,
                        ),
                        token="test",
                    )

                self.assertEqual(result["previous"]["status"], "archived")
                self.assertEqual(db.committed_tables["memory_agent"][22]["lifecycle_status"], "archived")
                write_conn = db.connections[1]
                update_sql = [sql for sql, _ in write_conn.statements if sql.startswith("UPDATE memory_agent SET ")][0]
                set_cols = [
                    clause.split(" = ")[0].strip()
                    for clause in update_sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0].split(",")
                ]
                self.assertEqual(set_cols.count("lifecycle_status"), 1)

    def test_supersede_normalizes_non_canonical_lifecycle_status_key_without_duplicate_assignment(self):
        cases = [
            ("single_mixed_case", {"Lifecycle_Status": "  forgotten  ", "archive_reason": "privacy"}, "forgotten"),
            ("duplicate_variants", {"Lifecycle_Status": "archived", "lifecycle_status": "forgotten"}, "forgotten"),
            ("non_blank_then_blank", {"lifecycle_status": "forgotten", "LIFECYCLE_STATUS": "   "}, "forgotten"),
        ]
        for label, prev_meta, expected_status in cases:
            with self.subTest(case=label):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={"memory_agent": {23: {"id": 23, "document": "old fact", "lifecycle_status": "active"}}}
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache"),
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_category="agent",
                            previous_id="23",
                            content="replacement fact",
                            category="agent",
                            previous_metadata=prev_meta,
                        ),
                        token="test",
                    )

                self.assertEqual(result["previous"]["status"], expected_status)
                self.assertEqual(db.committed_tables["memory_agent"][23]["lifecycle_status"], expected_status)
                write_conn = db.connections[1]
                update_sql = [sql for sql, _ in write_conn.statements if sql.startswith("UPDATE memory_agent SET ")][0]
                set_cols = [
                    clause.split(" = ")[0].strip()
                    for clause in update_sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0].split(",")
                ]
                self.assertEqual(set_cols.count("lifecycle_status"), 1)

    def test_supersede_preserves_explicit_non_default_lifecycle_status(self):
        db = FakeTransactionalDB(
            tables={"memory_documents": {24: {"id": 24, "document": "old doc", "lifecycle_status": "active"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="documents",
                    previous_id="24",
                    content="replacement note",
                    category="agent",
                    previous_metadata={"lifecycle_status": "forgotten", "archive_reason": "user_request"},
                ),
                token="test",
            )

        self.assertEqual(result["previous"]["status"], "forgotten")
        self.assertEqual(db.committed_tables["memory_documents"][24]["lifecycle_status"], "forgotten")
        self.assertEqual(db.committed_tables["memory_documents"][24]["archive_reason"], "user_request")
        ensured_by_cat = dict(db.ensured_tables)
        self.assertEqual(ensured_by_cat["documents"]["lifecycle_status"], "forgotten")

    def test_supersede_already_superseded_returns_409_and_preserves_state(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "old fact",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "42",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="7",
                        content="conflicting replacement",
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                        previous_metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("agent/42", str(ctx.exception.detail))
        write_conn = db.connections[1]
        self.assertEqual(write_conn.commit_count, 0)
        self.assertEqual(write_conn.rollback_count, 1)
        self.assertIn("FOR UPDATE", write_conn.statements[1][0])
        self.assertEqual(set(db.committed_tables["memory_agent"].keys()), {7})
        self.assertEqual(db.committed_tables["memory_agent"][7]["superseded_by_id"], "42")
        self.assertEqual(db.committed_tables["memory_agent"][7]["superseded_by_category"], "agent")
        invalidate.assert_not_called()

    def test_supersede_already_superseded_cross_category_names_category_in_409(self):
        db = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    5: {
                        "id": 5,
                        "document": "old doc",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "99",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="documents",
                        previous_id="5",
                        content="another replacement",
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                        previous_metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("agent/99", str(ctx.exception.detail))
        self.assertEqual(db.committed_tables["memory_documents"][5]["superseded_by_id"], "99")
        invalidate.assert_not_called()

    def test_supersede_concurrent_requests_allow_only_one_winner(self):
        first_locked = threading.Event()
        release_first = threading.Event()
        lock_calls = 0

        def on_row_locked(table_name, row_id):
            nonlocal lock_calls
            lock_calls += 1
            if lock_calls == 1:
                first_locked.set()
                release_first.wait(timeout=5)

        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {"id": 7, "document": "active fact", "lifecycle_status": "active"}
                }
            },
            on_row_locked=on_row_locked,
        )
        outcomes: list[tuple[str, object]] = []
        outcomes_lock = threading.Lock()

        def worker(content: str):
            try:
                res = api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="7",
                        content=content,
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                        previous_metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )
                with outcomes_lock:
                    outcomes.append(("ok", res))
            except api.HTTPException as exc:
                with outcomes_lock:
                    outcomes.append(("err", exc))

        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            t1 = threading.Thread(target=worker, args=("winner fact",))
            t2 = threading.Thread(target=worker, args=("loser fact",))
            t1.start()
            self.assertTrue(first_locked.wait(timeout=5))
            t2.start()
            # Give t2 a brief moment to block on FOR UPDATE before releasing t1.
            t2.join(timeout=0.05)
            self.assertTrue(t2.is_alive())
            release_first.set()
            t1.join(timeout=5)
            t2.join(timeout=5)

        ok_results = [payload for kind, payload in outcomes if kind == "ok"]
        err_results = [payload for kind, payload in outcomes if kind == "err"]
        self.assertEqual(len(ok_results), 1)
        self.assertEqual(len(err_results), 1)
        self.assertEqual(err_results[0].status_code, 409)
        winner_id = str(ok_results[0]["memory"]["id"])
        self.assertIn(f"agent/{winner_id}", str(err_results[0].detail))
        self.assertEqual(db.committed_tables["memory_agent"][7]["superseded_by_id"], winner_id)
        self.assertEqual(len(db.committed_tables["memory_agent"]), 2)

    def test_supersede_emails_normalizes_message_id_and_uidvalidity_on_both_rows(self):
        db = FakeTransactionalDB(
            tables={
                "memory_emails": {
                    7: {
                        "id": 7,
                        "document": "old email",
                        "lifecycle_status": "active",
                        "account": "mine",
                        "folder": "INBOX",
                        "uid": "10",
                        "uidvalidity": "11",
                        "message_id": "Old@Example.com",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="emails",
                    previous_id="7",
                    content="replacement email",
                    category="emails",
                    metadata={
                        "account": "mine",
                        "folder": "INBOX",
                        "uid": "11",
                        "uidvalidity": " 12 ",
                        "message_id": "  <New-Msg@Example.com>  ",
                        "lifecycle_status": "active",
                    },
                    previous_metadata={
                        "lifecycle_status": "archived",
                        "uidvalidity": "   ",
                        "message_id": "  <Old-Msg@Example.com>  ",
                    },
                ),
                token="test",
            )

        self.assertTrue(result["success"])
        prev_row = db.committed_tables["memory_emails"][7]
        new_row = db.committed_tables["memory_emails"][100]
        self.assertIsNone(prev_row["uidvalidity"])
        self.assertEqual(prev_row["message_id"], "Old-Msg@Example.com")
        self.assertEqual(new_row["uidvalidity"], "12")
        self.assertEqual(new_row["message_id"], "New-Msg@Example.com")

    def test_supersede_emails_blank_replacement_uidvalidity_normalizes_to_null(self):
        for blank_val in ("", "   ", "\x00", " \x00 \t "):
            with self.subTest(blank_val=blank_val):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={
                        "memory_emails": {
                            8: {
                                "id": 8,
                                "document": "old email",
                                "lifecycle_status": "active",
                                "account": "mine",
                            }
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache"),
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_category="emails",
                            previous_id="8",
                            content="replacement email",
                            category="emails",
                            metadata={
                                "account": "mine",
                                "folder": "INBOX",
                                "uid": "15",
                                "uidvalidity": blank_val,
                                "message_id": " <Blank-Epoch@Example.com> ",
                            },
                            previous_metadata={
                                "lifecycle_status": "archived",
                                "uidvalidity": " 11 ",
                            },
                        ),
                        token="test",
                    )

                self.assertTrue(result["success"])
                self.assertEqual(db.committed_tables["memory_emails"][8]["uidvalidity"], "11")
                self.assertIsNone(db.committed_tables["memory_emails"][100]["uidvalidity"])
                self.assertEqual(db.committed_tables["memory_emails"][100]["message_id"], "Blank-Epoch@Example.com")

    def test_supersede_cross_category_normalizes_each_side_by_its_own_category(self):
        # emails -> agent: previous_metadata uses emails normalization, metadata uses agent (raw).
        db_from_email = FakeTransactionalDB(
            tables={
                "memory_emails": {
                    5: {
                        "id": 5,
                        "document": "original email",
                        "lifecycle_status": "active",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_from_email.connection),
            patch.object(api, "_ensure_table", side_effect=db_from_email.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            api.supersede(
                api.MemorySupersede(
                    previous_category="emails",
                    previous_id="5",
                    content="agent summary of email",
                    category="agent",
                    metadata={
                        "message_id": "  <Keep-Raw@Example.com>  ",
                        "uidvalidity": " 11 ",
                    },
                    previous_metadata={
                        "lifecycle_status": "archived",
                        "message_id": "  <Normalized-Prev@Example.com>  ",
                        "uidvalidity": "   ",
                    },
                ),
                token="test",
            )

        self.assertEqual(
            db_from_email.committed_tables["memory_emails"][5]["message_id"],
            "Normalized-Prev@Example.com",
        )
        self.assertIsNone(db_from_email.committed_tables["memory_emails"][5]["uidvalidity"])
        self.assertEqual(
            db_from_email.committed_tables["memory_agent"][100]["message_id"],
            "  <Keep-Raw@Example.com>  ",
        )
        self.assertEqual(
            db_from_email.committed_tables["memory_agent"][100]["uidvalidity"],
            " 11 ",
        )

        # agent -> emails: previous_metadata uses agent (raw), metadata uses emails normalization.
        with api.schema_cache_lock:
            api.schema_cache.clear()
        db_to_email = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    6: {
                        "id": 6,
                        "document": "draft note",
                        "lifecycle_status": "active",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_to_email.connection),
            patch.object(api, "_ensure_table", side_effect=db_to_email.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="6",
                    content="sent email record",
                    category="emails",
                    metadata={
                        "account": "mine",
                        "folder": "Sent",
                        "uid": "44",
                        "message_id": "  <Normalized-New@Example.com>  ",
                        "uidvalidity": " 22 ",
                    },
                    previous_metadata={
                        "lifecycle_status": "archived",
                        "message_id": "  <Keep-Agent-Raw@Example.com>  ",
                        "uidvalidity": "   ",
                    },
                ),
                token="test",
            )

        self.assertEqual(
            db_to_email.committed_tables["memory_agent"][6]["message_id"],
            "  <Keep-Agent-Raw@Example.com>  ",
        )
        self.assertEqual(
            db_to_email.committed_tables["memory_agent"][6]["uidvalidity"],
            "   ",
        )
        self.assertEqual(
            db_to_email.committed_tables["memory_emails"][100]["message_id"],
            "Normalized-New@Example.com",
        )
        self.assertEqual(
            db_to_email.committed_tables["memory_emails"][100]["uidvalidity"],
            "22",
        )

    def test_supersede_inherits_related_to_when_omitted(self):
        for inherit_project_scope in (True, False):
            with self.subTest(inherit_project_scope=inherit_project_scope):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            31: {
                                "id": 31,
                                "document": "linked fact",
                                "lifecycle_status": "active",
                                "project": "memory-hub",
                                "related_to": '["mem-4102", "emails/e-99"]',
                            }
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache"),
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_category="agent",
                            previous_id="31",
                            content="updated linked fact",
                            category="agent",
                            metadata={"lifecycle_status": "active"},
                            inherit_project_scope=inherit_project_scope,
                        ),
                        token="test",
                    )

                new_row = db.committed_tables["memory_agent"][100]
                self.assertEqual(new_row["related_to"], '["mem-4102", "emails/e-99"]')
                self.assertEqual(result["memory"]["metadata"]["related_to"], '["mem-4102", "emails/e-99"]')
                if inherit_project_scope:
                    self.assertEqual(new_row["project"], "memory-hub")
                else:
                    self.assertNotIn("project", new_row)

    def test_supersede_cross_category_inherits_related_to_and_ensures_target_column(self):
        db = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    32: {
                        "id": 32,
                        "document": "linked doc",
                        "lifecycle_status": "active",
                        "related_to": '["doc-1", "agent/7"]',
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            result = api.supersede(
                api.MemorySupersede(
                    previous_category="documents",
                    previous_id="32",
                    content="agent summary with inherited links",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                ),
                token="test",
            )

        ensured_by_cat = dict(db.ensured_tables)
        self.assertEqual(ensured_by_cat["agent"]["related_to"], '["documents/doc-1", "agent/7"]')
        self.assertEqual(db.committed_tables["memory_agent"][100]["related_to"], '["documents/doc-1", "agent/7"]')
        self.assertEqual(result["memory"]["metadata"]["related_to"], '["documents/doc-1", "agent/7"]')

    def test_inherited_related_to_qualifies_bare_ids_only_across_categories(self):
        cases = [
            ('["5", 7, "agent/9"]', "code", "agent", '["code/5", "code/7", "agent/9"]'),
            ("5", "code", "agent", '["code/5"]'),
            ('["5", "agent/9"]', "agent", "agent", '["5", "agent/9"]'),
            ("[]", "code", "agent", None),
            (None, "code", "agent", None),
            ("  ", "agent", "agent", None),
        ]
        for value, previous, target, expected in cases:
            with self.subTest(value=value, previous=previous):
                self.assertEqual(api._inherited_related_to(value, previous, target), expected)

    def test_supersede_overrides_related_to_when_non_empty_and_clears_when_empty_list(self):
        # Override with non-empty list
        db_override = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    33: {
                        "id": 33,
                        "document": "old linked fact",
                        "lifecycle_status": "active",
                        "related_to": '["mem-1", "mem-2"]',
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_override.connection),
            patch.object(api, "_ensure_table", side_effect=db_override.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            override_result = api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="33",
                    content="replaced links fact",
                    category="agent",
                    metadata={"lifecycle_status": "active"},
                    related_to=["emails/e-55"],
                ),
                token="test",
            )
        self.assertEqual(db_override.committed_tables["memory_agent"][100]["related_to"], '["emails/e-55"]')
        self.assertEqual(override_result["memory"]["metadata"]["related_to"], '["emails/e-55"]')

        # Clear with explicit empty list (also clears any stale related_to in metadata)
        with api.schema_cache_lock:
            api.schema_cache.clear()
        db_clear = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    34: {
                        "id": 34,
                        "document": "old linked fact",
                        "lifecycle_status": "active",
                        "related_to": '["mem-1", "mem-2"]',
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_clear.connection),
            patch.object(api, "_ensure_table", side_effect=db_clear.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            clear_result = api.supersede(
                api.MemorySupersede(
                    previous_category="agent",
                    previous_id="34",
                    content="cleared links fact",
                    category="agent",
                    metadata={"lifecycle_status": "active", "related_to": '["stale"]'},
                    related_to=[],
                ),
                token="test",
            )
        new_row = db_clear.committed_tables["memory_agent"][100]
        self.assertNotIn("related_to", new_row)
        self.assertNotIn("related_to", clear_result["memory"]["metadata"])

    def test_supersede_skips_empty_or_absent_predecessor_related_to(self):
        for label, prev_related in (
            ("missing_column", None),
            ("none_value", "NONE"),
            ("blank_string", "   "),
            ("empty_json_array", "[]"),
        ):
            with self.subTest(case=label):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                row = {"id": 35, "document": "plain fact", "lifecycle_status": "active"}
                if prev_related == "NONE":
                    row["related_to"] = None
                elif prev_related is not None:
                    row["related_to"] = prev_related
                db = FakeTransactionalDB(tables={"memory_agent": {35: row}})
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache"),
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_category="agent",
                            previous_id="35",
                            content="replacement plain fact",
                            category="agent",
                            metadata={"lifecycle_status": "active"},
                        ),
                        token="test",
                    )
                new_row = db.committed_tables["memory_agent"][100]
                self.assertNotIn("related_to", new_row)
                self.assertNotIn("related_to", result["memory"]["metadata"])

    def test_supersede_rejects_active_previous_lifecycle_status_with_422(self):
        for raw_status in ("active", "ACTIVE", "  Active  ", "\tactive\n"):
            with self.subTest(raw_status=raw_status):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={"memory_agent": {7: {"id": 7, "document": "old fact", "lifecycle_status": "active"}}}
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.supersede(
                            api.MemorySupersede(
                                previous_category="agent",
                                previous_id="7",
                                content="replacement fact",
                                category="agent",
                                metadata={"lifecycle_status": "active"},
                                previous_metadata={"lifecycle_status": raw_status},
                            ),
                            token="test",
                        )

                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(len(db.connections), 0)
                self.assertEqual(db.ensured_tables, [])
                self.assertEqual(set(db.committed_tables["memory_agent"].keys()), {7})
                self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], "active")
                self.assertNotIn("superseded_by_id", db.committed_tables["memory_agent"][7])
                invalidate.assert_not_called()

    def test_supersede_preserves_non_active_and_defaults_omitted_previous_lifecycle_status(self):
        cases = [
            ("archived", {"lifecycle_status": "archived"}, "archived"),
            ("forgotten", {"lifecycle_status": "forgotten"}, "forgotten"),
            ("omitted", {}, "archived"),
            ("none_metadata", None, "archived"),
            ("empty_status", {"lifecycle_status": ""}, "archived"),
            ("whitespace_status", {"lifecycle_status": "   "}, "archived"),
            ("none_status", {"lifecycle_status": None}, "archived"),
        ]
        for label, prev_meta, expected_status in cases:
            with self.subTest(case=label):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                db = FakeTransactionalDB(
                    tables={"memory_agent": {7: {"id": 7, "document": "old fact", "lifecycle_status": "active"}}}
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_category="agent",
                            previous_id="7",
                            content="replacement fact",
                            category="agent",
                            metadata={"lifecycle_status": "active"},
                            previous_metadata=prev_meta,
                        ),
                        token="test",
                    )

                self.assertTrue(result["success"])
                self.assertEqual(result["previous"]["status"], expected_status)
                self.assertEqual(db.committed_tables["memory_agent"][7]["lifecycle_status"], expected_status)
                self.assertEqual(db.committed_tables["memory_agent"][7]["superseded_by_id"], "100")
                invalidate.assert_called_once()

    def test_supersede_rejects_lifecycle_status_superseded_without_successor_id(self):
        for status_val in ("superseded", " Superseded ", "SUPERSEDED"):
            for superseded_by_id in (None, "", "   "):
                with self.subTest(status_val=status_val, superseded_by_id=superseded_by_id):
                    with api.schema_cache_lock:
                        api.schema_cache.clear()
                    db = FakeTransactionalDB(
                        tables={
                            "memory_agent": {
                                7: {
                                    "id": 7,
                                    "document": "old fact",
                                    "lifecycle_status": status_val,
                                    "superseded_by_category": "agent",
                                    "superseded_by_id": superseded_by_id,
                                }
                            }
                        }
                    )
                    with (
                        patch.object(api, "get_db_connection", side_effect=db.connection),
                        patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                        patch.object(api, "invalidate_search_cache") as invalidate,
                    ):
                        with self.assertRaises(api.HTTPException) as ctx:
                            api.supersede(
                                api.MemorySupersede(
                                    previous_category="agent",
                                    previous_id="7",
                                    content="conflicting replacement",
                                    category="agent",
                                    metadata={"lifecycle_status": "active"},
                                    previous_metadata={"lifecycle_status": "archived"},
                                ),
                                token="test",
                            )

                    self.assertEqual(ctx.exception.status_code, 409)
                    self.assertEqual(
                        ctx.exception.detail,
                        "Memory agent/7 has already been superseded",
                    )
                    self.assertNotIn("superseded by", str(ctx.exception.detail))
                    write_conn = db.connections[1]
                    self.assertEqual(write_conn.commit_count, 0)
                    self.assertEqual(write_conn.rollback_count, 1)
                    self.assertIn("FOR UPDATE", write_conn.statements[1][0])
                    self.assertFalse(
                        any(sql.startswith(("UPDATE ", "INSERT ")) for sql, _ in write_conn.statements)
                    )
                    self.assertEqual(set(db.committed_tables["memory_agent"].keys()), {7})
                    self.assertEqual(
                        db.committed_tables["memory_agent"][7]["lifecycle_status"],
                        status_val,
                    )
                    invalidate.assert_not_called()

    def test_supersede_rejects_lifecycle_status_superseded_when_table_has_only_lifecycle_status(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "old fact",
                        "lifecycle_status": "superseded",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.supersede(
                    api.MemorySupersede(
                        previous_category="agent",
                        previous_id="7",
                        content="conflicting replacement",
                        category="agent",
                        metadata={"lifecycle_status": "active"},
                        previous_metadata={"lifecycle_status": "archived"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "Memory agent/7 has already been superseded")
        write_conn = db.connections[1]
        self.assertEqual(write_conn.commit_count, 0)
        self.assertEqual(write_conn.rollback_count, 1)
        self.assertEqual(set(db.committed_tables["memory_agent"].keys()), {7})
        invalidate.assert_not_called()

    def test_supersede_allows_archived_or_forgotten_row_with_empty_superseded_by_id(self):
        for initial_status in ("archived", "forgotten"):
            for superseded_by_id in (None, "", "   "):
                with self.subTest(initial_status=initial_status, superseded_by_id=superseded_by_id):
                    with api.schema_cache_lock:
                        api.schema_cache.clear()
                    row = {
                        "id": 7,
                        "document": "old fact",
                        "lifecycle_status": initial_status,
                    }
                    if superseded_by_id is not None:
                        row["superseded_by_id"] = superseded_by_id
                        row["superseded_by_category"] = ""
                    db = FakeTransactionalDB(tables={"memory_agent": {7: row}})
                    with (
                        patch.object(api, "get_db_connection", side_effect=db.connection),
                        patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                        patch.object(api, "invalidate_search_cache") as invalidate,
                    ):
                        result = api.supersede(
                            api.MemorySupersede(
                                previous_category="agent",
                                previous_id="7",
                                content="replacement fact",
                                category="agent",
                                metadata={"lifecycle_status": "active"},
                                previous_metadata={"lifecycle_status": "archived"},
                            ),
                            token="test",
                        )

                    self.assertTrue(result["success"])
                    self.assertEqual(db.committed_tables["memory_agent"][7]["superseded_by_id"], "100")
                    invalidate.assert_called_once()


class DeleteItemTests(unittest.TestCase):
    def setUp(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def tearDown(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def test_delete_returns_404_when_table_missing(self):
        db = FakeTransactionalDB(tables={})
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.detail, "Memory not found")
        self.assertEqual(db.connections[0].rollback_count, 1)
        invalidate.assert_not_called()

    def test_delete_returns_404_when_id_missing(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "existing",
                        "lifecycle_status": "active",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.delete_item(api.MemoryDelete(id="999", category="agent"), token="test")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.detail, "Memory not found")
        self.assertIn(1, db.committed_tables["memory_agent"])
        self.assertEqual(db.connections[0].rollback_count, 1)
        invalidate.assert_not_called()

    def test_delete_returns_404_on_invalid_id(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {1: {"id": 1, "document": "existing"}}}
        )
        for bad_id in ("not-a-number", "", "99999999999999999999"):
            with self.subTest(bad_id=bad_id):
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.delete_item(api.MemoryDelete(id=bad_id, category="agent"), token="test")
                self.assertEqual(ctx.exception.status_code, 404)
                self.assertEqual(ctx.exception.detail, "Memory not found")
                invalidate.assert_not_called()
        self.assertEqual(len(db.connections), 0)

    def test_delete_returns_422_on_invalid_category(self):
        db = FakeTransactionalDB(tables={})
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.delete_item(api.MemoryDelete(id="1", category="nonexistent_cat"), token="test")
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(len(db.connections), 0)
        invalidate.assert_not_called()

    def test_delete_keeps_neighbor_links_that_point_elsewhere(self):
        def row(row_id, sup=None, by=None):
            return {
                "id": row_id,
                "supersedes_category": "agent" if sup else None,
                "supersedes_id": sup,
                "superseded_by_category": "agent" if by else None,
                "superseded_by_id": by,
            }

        # Row 3 claims rows 1 and 4 as neighbours; both really link elsewhere.
        db = FakeTransactionalDB(
            tables={"memory_agent": {1: row(1, by="2"), 2: row(2, sup="1"), 3: row(3, sup="1", by="4"), 4: row(4, sup="5")}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache"),
        ):
            api.delete_item(api.MemoryDelete(id="3", category="agent"), token="test")
        self.assertEqual(db.committed_tables["memory_agent"][1]["superseded_by_id"], "2")
        self.assertEqual(db.committed_tables["memory_agent"][4]["supersedes_id"], "5")
        conn = db.connections[0]
        statements = [sql for sql, _ in conn.statements]
        self.assertFalse(any("pg_advisory_xact_lock" in sql for sql in statements))
        self.assertEqual(conn.rollback_count, 1)
        self.assertEqual(
            conn.tx_events[:5],
            [
                ("LOCK", ("memory_agent", 3)),
                ("ROLLBACK", None),
                ("LOCK", ("memory_agent", 1)),
                ("LOCK", ("memory_agent", 3)),
                ("LOCK", ("memory_agent", 4)),
            ],
        )

    def test_delete_legacy_table_without_supersession_columns(self):
        db = FakeTransactionalDB(
            tables={"memory_agent": {1: {"id": 1, "document": "legacy row", "lifecycle_status": "active"}}}
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test")
            self.assertEqual(result, {"success": True})
            self.assertNotIn(1, db.committed_tables["memory_agent"])
            invalidate.assert_called_once_with(["agent"])

            with self.assertRaises(api.HTTPException) as ctx:
                api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test")
            self.assertEqual(ctx.exception.status_code, 404)

    def test_delete_head_clears_predecessor_and_allows_restore(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "lifecycle_status": "archived",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "v2",
                        "lifecycle_status": "active",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    },
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
            self.assertEqual(result, {"success": True})
            self.assertNotIn(2, db.committed_tables["memory_agent"])
            pred = db.committed_tables["memory_agent"][1]
            self.assertIsNone(pred["superseded_by_id"])
            self.assertIsNone(pred["superseded_by_category"])
            # Predecessor lifecycle_status must remain unchanged on delete.
            self.assertEqual(pred["lifecycle_status"], "archived")
            invalidate.assert_called_once_with(["agent"])

            # Predecessor can now be restored without 409 Conflict.
            restore_result = api.update(
                api.MemoryUpdate(
                    id="1",
                    category="agent",
                    metadata={"lifecycle_status": "active", "restore_reason": "head purged"},
                ),
                token="test",
            )
            self.assertEqual(restore_result, {"success": True, "embedding_queued": False})
            self.assertEqual(db.committed_tables["memory_agent"][1]["lifecycle_status"], "active")

    def test_delete_head_demotes_superseded_predecessor_to_archived_and_allows_recovery(self):
        for raw_status in ("superseded", " SUPERSEDED "):
            with self.subTest(raw_status=raw_status):
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            1: {
                                "id": 1,
                                "document": "v1",
                                "lifecycle_status": raw_status,
                                "supersedes_category": None,
                                "supersedes_id": None,
                                "superseded_by_category": "agent",
                                "superseded_by_id": "2",
                            },
                            2: {
                                "id": 2,
                                "document": "v2",
                                "lifecycle_status": "active",
                                "supersedes_category": "agent",
                                "supersedes_id": "1",
                                "superseded_by_category": None,
                                "superseded_by_id": None,
                            },
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
                    self.assertEqual(result, {"success": True})
                    self.assertNotIn(2, db.committed_tables["memory_agent"])
                    pred = db.committed_tables["memory_agent"][1]
                    self.assertIsNone(pred["superseded_by_id"])
                    self.assertIsNone(pred["superseded_by_category"])
                    self.assertEqual(pred["lifecycle_status"], "archived")
                    invalidate.assert_called_once_with(["agent"])

                    # Restore succeeds without HTTP 409.
                    restore_res = api.update(
                        api.MemoryUpdate(
                            id="1",
                            category="agent",
                            metadata={"lifecycle_status": "active", "restore_reason": "head purged"},
                        ),
                        token="test",
                    )
                    self.assertEqual(restore_res, {"success": True, "embedding_queued": False})
                    self.assertEqual(db.committed_tables["memory_agent"][1]["lifecycle_status"], "active")

                    # Content edit succeeds without HTTP 409.
                    edit_res = api.update(
                        api.MemoryUpdate(
                            id="1",
                            category="agent",
                            content="v1 edited",
                        ),
                        token="test",
                    )
                    self.assertEqual(edit_res, {"success": True, "embedding_queued": True})
                    self.assertEqual(db.committed_tables["memory_agent"][1]["document"], "v1 edited")

                    # Re-archive succeeds without HTTP 409.
                    archive_res = api.update(
                        api.MemoryUpdate(
                            id="1",
                            category="agent",
                            metadata={"lifecycle_status": "archived"},
                        ),
                        token="test",
                    )
                    self.assertEqual(archive_res, {"success": True, "embedding_queued": False})
                    self.assertEqual(db.committed_tables["memory_agent"][1]["lifecycle_status"], "archived")

                    # Re-supersede succeeds without HTTP 409.
                    supersede_res = api.supersede(
                        api.MemorySupersede(
                            previous_id="1",
                            previous_category="agent",
                            category="agent",
                            content="v3",
                            previous_metadata={"lifecycle_status": "superseded"},
                        ),
                        token="test",
                    )
                    new_id = supersede_res["memory"]["id"]
                    self.assertEqual(db.committed_tables["memory_agent"][1]["superseded_by_id"], str(new_id))
                    self.assertEqual(db.committed_tables["memory_agent"][1]["lifecycle_status"], "superseded")

    def test_delete_head_preserves_non_superseded_predecessor_lifecycle_status(self):
        for status in ("archived", "forgotten", "active", None):
            with self.subTest(lifecycle_status=status):
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            1: {
                                "id": 1,
                                "document": "v1",
                                "lifecycle_status": status,
                                "supersedes_category": None,
                                "supersedes_id": None,
                                "superseded_by_category": "agent",
                                "superseded_by_id": "2",
                            },
                            2: {
                                "id": 2,
                                "document": "v2",
                                "lifecycle_status": "active",
                                "supersedes_category": "agent",
                                "supersedes_id": "1",
                                "superseded_by_category": None,
                                "superseded_by_id": None,
                            },
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "invalidate_search_cache"),
                ):
                    result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
                self.assertEqual(result, {"success": True})
                pred = db.committed_tables["memory_agent"][1]
                self.assertIsNone(pred["superseded_by_id"])
                self.assertIsNone(pred["superseded_by_category"])
                self.assertEqual(pred["lifecycle_status"], status)

    def test_delete_middle_splice_preserves_superseded_lifecycle_status(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "lifecycle_status": "superseded",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "v2",
                        "lifecycle_status": "superseded",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "3",
                    },
                    3: {
                        "id": 3,
                        "document": "v3",
                        "lifecycle_status": "active",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    },
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(2, db.committed_tables["memory_agent"])
        pred = db.committed_tables["memory_agent"][1]
        self.assertEqual(pred["superseded_by_id"], "3")
        self.assertEqual(pred["superseded_by_category"], "agent")
        self.assertEqual(pred["lifecycle_status"], "superseded")
        self.assertEqual(db.committed_tables["memory_agent"][3]["supersedes_id"], "1")
        invalidate.assert_called_once_with(["agent"])

    def test_delete_missing_successor_demotes_superseded_predecessor_to_archived(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "lifecycle_status": "superseded",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "v2",
                        "lifecycle_status": "superseded",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "code",
                        "superseded_by_id": "999",
                    },
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(2, db.committed_tables["memory_agent"])
        pred = db.committed_tables["memory_agent"][1]
        self.assertIsNone(pred["superseded_by_id"])
        self.assertIsNone(pred["superseded_by_category"])
        self.assertEqual(pred["lifecycle_status"], "archived")
        invalidate.assert_called_once_with(["agent"])

    def test_delete_two_cycle_demotes_superseded_predecessor_to_archived(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "node A",
                        "lifecycle_status": "superseded",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "node B",
                        "lifecycle_status": "superseded",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "1",
                    },
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(2, db.committed_tables["memory_agent"])
        node_a = db.committed_tables["memory_agent"][1]
        self.assertIsNone(node_a["superseded_by_id"])
        self.assertIsNone(node_a["superseded_by_category"])
        self.assertIsNone(node_a["supersedes_id"])
        self.assertIsNone(node_a["supersedes_category"])
        self.assertEqual(node_a["lifecycle_status"], "archived")
        invalidate.assert_called_once_with(["agent"])

    def test_delete_cross_category_head_demotes_superseded_predecessor_and_invalidates(self):
        db = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    1: {
                        "id": 1,
                        "document": "doc v1",
                        "lifecycle_status": "superseded",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    }
                },
                "memory_agent": {
                    2: {
                        "id": 2,
                        "document": "agent v2",
                        "lifecycle_status": "active",
                        "supersedes_category": "documents",
                        "supersedes_id": "1",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                },
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(2, db.committed_tables["memory_agent"])
        pred = db.committed_tables["memory_documents"][1]
        self.assertIsNone(pred["superseded_by_id"])
        self.assertIsNone(pred["superseded_by_category"])
        self.assertEqual(pred["lifecycle_status"], "archived")
        invalidate.assert_called_once()
        self.assertEqual(set(invalidate.call_args.args[0]), {"agent", "documents"})

    def test_delete_head_legacy_predecessor_without_lifecycle_status_column(self):
        db = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    1: {
                        "id": 1,
                        "document": "legacy doc v1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    }
                },
                "memory_agent": {
                    2: {
                        "id": 2,
                        "document": "agent v2",
                        "lifecycle_status": "active",
                        "supersedes_category": "documents",
                        "supersedes_id": "1",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                },
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        pred = db.committed_tables["memory_documents"][1]
        self.assertIsNone(pred["superseded_by_id"])
        self.assertIsNone(pred["superseded_by_category"])
        self.assertNotIn("lifecycle_status", pred)
        invalidate.assert_called_once()
        self.assertEqual(set(invalidate.call_args.args[0]), {"agent", "documents"})

    def test_delete_root_clears_successor_backward_link(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "lifecycle_status": "archived",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "v2",
                        "lifecycle_status": "active",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    },
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(1, db.committed_tables["memory_agent"])
        succ = db.committed_tables["memory_agent"][2]
        self.assertIsNone(succ["supersedes_id"])
        self.assertIsNone(succ["supersedes_category"])
        self.assertEqual(succ["lifecycle_status"], "active")
        invalidate.assert_called_once_with(["agent"])

    def test_delete_middle_splices_predecessor_and_successor(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "lifecycle_status": "archived",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "v2",
                        "lifecycle_status": "archived",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "3",
                    },
                    3: {
                        "id": 3,
                        "document": "v3",
                        "lifecycle_status": "active",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    },
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(2, db.committed_tables["memory_agent"])
        self.assertEqual(db.committed_tables["memory_agent"][1]["superseded_by_id"], "3")
        self.assertEqual(db.committed_tables["memory_agent"][1]["superseded_by_category"], "agent")
        self.assertEqual(db.committed_tables["memory_agent"][3]["supersedes_id"], "1")
        self.assertEqual(db.committed_tables["memory_agent"][3]["supersedes_category"], "agent")
        invalidate.assert_called_once_with(["agent"])

    def test_delete_cross_category_middle_splices_and_invalidates_all_categories(self):
        db = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    1: {
                        "id": 1,
                        "document": "doc v1",
                        "lifecycle_status": "archived",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    }
                },
                "memory_agent": {
                    2: {
                        "id": 2,
                        "document": "agent v2",
                        "lifecycle_status": "archived",
                        "supersedes_category": "documents",
                        "supersedes_id": "1",
                        "superseded_by_category": "code",
                        "superseded_by_id": "3",
                    }
                },
                "memory_code": {
                    3: {
                        "id": 3,
                        "document": "code v3",
                        "lifecycle_status": "active",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                },
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
            self.assertEqual(result, {"success": True})
            self.assertNotIn(2, db.committed_tables["memory_agent"])
            self.assertEqual(db.committed_tables["memory_documents"][1]["superseded_by_category"], "code")
            self.assertEqual(db.committed_tables["memory_documents"][1]["superseded_by_id"], "3")
            self.assertEqual(db.committed_tables["memory_code"][3]["supersedes_category"], "documents")
            self.assertEqual(db.committed_tables["memory_code"][3]["supersedes_id"], "1")
            invalidate.assert_called_once()
            invalidated = invalidate.call_args.args[0]
            self.assertEqual(set(invalidated), {"agent", "documents", "code"})

            # Now purge code/3 (new head) and verify documents/1 becomes restorable.
            api.delete_item(api.MemoryDelete(id="3", category="code"), token="test")
            self.assertIsNone(db.committed_tables["memory_documents"][1]["superseded_by_id"])
            self.assertIsNone(db.committed_tables["memory_documents"][1]["superseded_by_category"])
            restore_res = api.update(
                api.MemoryUpdate(
                    id="1",
                    category="documents",
                    metadata={"lifecycle_status": "active"},
                ),
                token="test",
            )
            self.assertEqual(restore_res, {"success": True, "embedding_queued": False})
            self.assertEqual(db.committed_tables["memory_documents"][1]["lifecycle_status"], "active")

    def test_delete_with_missing_neighbor_clears_surviving_pointer(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "lifecycle_status": "archived",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "v2",
                        "lifecycle_status": "archived",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "code",
                        "superseded_by_id": "999",
                    },
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(2, db.committed_tables["memory_agent"])
        self.assertIsNone(db.committed_tables["memory_agent"][1]["superseded_by_id"])
        self.assertIsNone(db.committed_tables["memory_agent"][1]["superseded_by_category"])
        invalidate.assert_called_once_with(["agent"])

    def test_delete_corrupted_two_cycle_clears_pointers_without_self_link(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "node A",
                        "lifecycle_status": "archived",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "node B",
                        "lifecycle_status": "archived",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "1",
                    },
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="2", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(2, db.committed_tables["memory_agent"])
        node_a = db.committed_tables["memory_agent"][1]
        self.assertIsNone(node_a["superseded_by_id"])
        self.assertIsNone(node_a["superseded_by_category"])
        self.assertIsNone(node_a["supersedes_id"])
        self.assertIsNone(node_a["supersedes_category"])
        invalidate.assert_called_once_with(["agent"])

    def test_delete_standalone_uses_single_row_lock_without_advisory_lock_or_rollback(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    7: {
                        "id": 7,
                        "document": "standalone memory",
                        "lifecycle_status": "active",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="7", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(7, db.committed_tables["memory_agent"])
        invalidate.assert_called_once_with(["agent"])

        conn = db.connections[0]
        statements = [sql for sql, _ in conn.statements]
        self.assertFalse(any("pg_advisory_xact_lock" in sql for sql in statements))
        for_update_stmts = [sql for sql in statements if sql.endswith("FOR UPDATE")]
        self.assertEqual(len(for_update_stmts), 1)
        self.assertEqual(conn.rollback_count, 0)
        self.assertEqual(
            [ev for ev in conn.tx_events if ev[0] in ("LOCK", "ROLLBACK")],
            [("LOCK", ("memory_agent", 7))],
        )

    def test_delete_linked_retries_when_target_links_change_before_canonical_lock(self):
        mutated = {"done": False}

        def on_row_locked(table_name: str, row_id: int):
            # After the initial target lock on row 3, simulate a concurrent splice
            # replacing predecessor 2 with predecessor 1 before canonical locking reads row 3.
            if not mutated["done"] and table_name == "memory_agent" and row_id == 2:
                mutated["done"] = True
                with db._meta_lock:
                    db.committed_tables["memory_agent"].pop(2, None)
                    db.committed_tables["memory_agent"][1]["superseded_by_id"] = "3"
                    db.committed_tables["memory_agent"][3]["supersedes_id"] = "1"

        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "lifecycle_status": "archived",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "v2",
                        "lifecycle_status": "archived",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "3",
                    },
                    3: {
                        "id": 3,
                        "document": "v3",
                        "lifecycle_status": "archived",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "4",
                    },
                    4: {
                        "id": 4,
                        "document": "v4",
                        "lifecycle_status": "active",
                        "supersedes_category": "agent",
                        "supersedes_id": "3",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    },
                }
            },
            on_row_locked=on_row_locked,
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            result = api.delete_item(api.MemoryDelete(id="3", category="agent"), token="test")
        self.assertEqual(result, {"success": True})
        self.assertNotIn(3, db.committed_tables["memory_agent"])
        self.assertEqual(db.committed_tables["memory_agent"][1]["superseded_by_id"], "4")
        self.assertEqual(db.committed_tables["memory_agent"][4]["supersedes_id"], "1")
        invalidate.assert_called_once_with(["agent"])

        conn = db.connections[0]
        # 1 rollback after initial lock + 1 rollback to retry with updated lock set [1, 3, 4].
        self.assertEqual(conn.rollback_count, 2)
        lock_and_rb = [ev for ev in conn.tx_events if ev[0] in ("LOCK", "ROLLBACK")]
        self.assertEqual(
            lock_and_rb,
            [
                ("LOCK", ("memory_agent", 3)),
                ("ROLLBACK", None),
                ("LOCK", ("memory_agent", 2)),
                ("LOCK", ("memory_agent", 3)),
                ("LOCK", ("memory_agent", 4)),
                ("ROLLBACK", None),
                ("LOCK", ("memory_agent", 1)),
                ("LOCK", ("memory_agent", 3)),
                ("LOCK", ("memory_agent", 4)),
            ],
        )

    def test_delete_linked_exhausts_retries_and_returns_500(self):
        next_pred = {"id": 10}

        def on_row_locked(table_name: str, row_id: int):
            if table_name == "memory_agent" and row_id == 1:
                next_pred["id"] += 1
                new_id = next_pred["id"]
                with db._meta_lock:
                    db.committed_tables["memory_agent"][1]["supersedes_id"] = str(new_id)

        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "lifecycle_status": "active",
                        "supersedes_category": "agent",
                        "supersedes_id": "10",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                }
            },
            on_row_locked=on_row_locked,
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            with self.assertRaises(api.HTTPException) as ctx:
                api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test")
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertIn(1, db.committed_tables["memory_agent"])
        invalidate.assert_not_called()
        # 5 canonical attempts + 1 rollback from get_db_connection exception handler.
        self.assertEqual(db.connections[0].rollback_count, api.DELETE_LINK_LOCK_MAX_ATTEMPTS + 1)

    def test_delete_concurrent_adjacent_nodes_no_deadlock_or_broken_pointers(self):
        def make_row(row_id, pred_cat=None, pred_id=None, succ_cat=None, succ_id=None):
            return {
                "id": row_id,
                "document": f"v{row_id}",
                "lifecycle_status": "archived" if succ_id else "active",
                "supersedes_category": pred_cat,
                "supersedes_id": str(pred_id) if pred_id is not None else None,
                "superseded_by_category": succ_cat,
                "superseded_by_id": str(succ_id) if succ_id is not None else None,
            }

        # Scenario 1: Two threads concurrently delete adjacent nodes 1 and 2 in a 2-node chain.
        initial_barrier = threading.Barrier(2, timeout=5.0)
        seen_initial: set[tuple[str, int]] = set()
        seen_lock = threading.Lock()

        def sync_initial_locks(table_name: str, row_id: int):
            key = (table_name, row_id)
            should_wait = False
            with seen_lock:
                if key not in seen_initial and len(seen_initial) < 2:
                    seen_initial.add(key)
                    should_wait = True
            if should_wait:
                initial_barrier.wait()

        db_pair = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: make_row(1, succ_cat="agent", succ_id=2),
                    2: make_row(2, pred_cat="agent", pred_id=1),
                }
            },
            on_row_locked=sync_initial_locks,
        )
        errors: list[Exception] = []

        def run_delete(db_obj, cat: str, row_id: int):
            try:
                api.delete_item(api.MemoryDelete(id=str(row_id), category=cat), token="test")
            except Exception as exc:
                errors.append(exc)

        with (
            patch.object(api, "get_db_connection", side_effect=db_pair.connection),
            patch.object(api, "invalidate_search_cache"),
        ):
            t1 = threading.Thread(target=run_delete, args=(db_pair, "agent", 1))
            t2 = threading.Thread(target=run_delete, args=(db_pair, "agent", 2))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(db_pair.committed_tables["memory_agent"], {})

        # Scenario 2: Four-node chain 1 <-> 2 <-> 3 <-> 4; concurrently delete middle nodes 2 and 3.
        barrier_4 = threading.Barrier(2, timeout=5.0)
        seen_4: set[tuple[str, int]] = set()
        seen_4_lock = threading.Lock()

        def sync_initial_4(table_name: str, row_id: int):
            key = (table_name, row_id)
            should_wait = False
            with seen_4_lock:
                if key in {("memory_agent", 2), ("memory_agent", 3)} and key not in seen_4:
                    seen_4.add(key)
                    should_wait = True
            if should_wait:
                barrier_4.wait()

        db_chain = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: make_row(1, succ_cat="agent", succ_id=2),
                    2: make_row(2, pred_cat="agent", pred_id=1, succ_cat="agent", succ_id=3),
                    3: make_row(3, pred_cat="agent", pred_id=2, succ_cat="agent", succ_id=4),
                    4: make_row(4, pred_cat="agent", pred_id=3),
                }
            },
            on_row_locked=sync_initial_4,
        )
        errors.clear()
        with (
            patch.object(api, "get_db_connection", side_effect=db_chain.connection),
            patch.object(api, "invalidate_search_cache"),
        ):
            t1 = threading.Thread(target=run_delete, args=(db_chain, "agent", 2))
            t2 = threading.Thread(target=run_delete, args=(db_chain, "agent", 3))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(set(db_chain.committed_tables["memory_agent"].keys()), {1, 4})
        self.assertEqual(db_chain.committed_tables["memory_agent"][1]["superseded_by_id"], "4")
        self.assertEqual(db_chain.committed_tables["memory_agent"][1]["superseded_by_category"], "agent")
        self.assertEqual(db_chain.committed_tables["memory_agent"][4]["supersedes_id"], "1")
        self.assertEqual(db_chain.committed_tables["memory_agent"][4]["supersedes_category"], "agent")

        # Scenario 3 (#580 + #583): 3-node chain 1(superseded) <-> 2(superseded) <-> 3(active);
        # concurrently deleting 2 and 3 must demote surviving root 1 from superseded to archived.
        barrier_3 = threading.Barrier(2, timeout=5.0)
        seen_3: set[tuple[str, int]] = set()
        seen_3_lock = threading.Lock()

        def sync_initial_3(table_name: str, row_id: int):
            key = (table_name, row_id)
            should_wait = False
            with seen_3_lock:
                if key in {("memory_agent", 2), ("memory_agent", 3)} and key not in seen_3:
                    seen_3.add(key)
                    should_wait = True
            if should_wait:
                barrier_3.wait()

        row1 = make_row(1, succ_cat="agent", succ_id=2)
        row1["lifecycle_status"] = "superseded"
        row2 = make_row(2, pred_cat="agent", pred_id=1, succ_cat="agent", succ_id=3)
        row2["lifecycle_status"] = "superseded"
        row3 = make_row(3, pred_cat="agent", pred_id=2)
        db_demote = FakeTransactionalDB(
            tables={"memory_agent": {1: row1, 2: row2, 3: row3}},
            on_row_locked=sync_initial_3,
        )
        errors.clear()
        with (
            patch.object(api, "get_db_connection", side_effect=db_demote.connection),
            patch.object(api, "invalidate_search_cache"),
        ):
            t1 = threading.Thread(target=run_delete, args=(db_demote, "agent", 2))
            t2 = threading.Thread(target=run_delete, args=(db_demote, "agent", 3))
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(set(db_demote.committed_tables["memory_agent"].keys()), {1})
        self.assertEqual(db_demote.committed_tables["memory_agent"][1]["lifecycle_status"], "archived")
        self.assertIsNone(db_demote.committed_tables["memory_agent"][1]["superseded_by_id"])
        self.assertIsNone(db_demote.committed_tables["memory_agent"][1]["superseded_by_category"])

    def test_delete_concurrent_standalone_and_supersede_on_same_row(self):
        # Ordering A: delete acquires FOR UPDATE first; supersede waits and gets 404.
        delete_locked = threading.Event()
        supersede_started = threading.Event()

        def on_lock_delete_first(table_name: str, row_id: int):
            if table_name == "memory_agent" and row_id == 5 and not delete_locked.is_set():
                delete_locked.set()
                supersede_started.wait(timeout=5.0)

        db_a = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    5: {
                        "id": 5,
                        "document": "standalone",
                        "lifecycle_status": "active",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                }
            },
            on_row_locked=on_lock_delete_first,
        )
        sup_outcome: dict[str, object] = {}

        def run_supersede(db_obj):
            delete_locked.wait(timeout=5.0)
            supersede_started.set()
            try:
                sup_outcome["result"] = api.supersede(
                    api.MemorySupersede(
                        previous_id="5",
                        previous_category="agent",
                        category="agent",
                        content="replacement",
                    ),
                    token="test",
                )
            except api.HTTPException as exc:
                sup_outcome["status_code"] = exc.status_code

        with (
            patch.object(api, "get_db_connection", side_effect=db_a.connection),
            patch.object(api, "_ensure_table", side_effect=db_a.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            t_sup = threading.Thread(target=run_supersede, args=(db_a,))
            t_sup.start()
            del_res = api.delete_item(api.MemoryDelete(id="5", category="agent"), token="test")
            t_sup.join(timeout=5.0)
        self.assertEqual(del_res, {"success": True})
        self.assertEqual(sup_outcome.get("status_code"), 404)
        self.assertNotIn(5, db_a.committed_tables["memory_agent"])

        # Ordering B: supersede acquires FOR UPDATE first and creates row 100;
        # delete wakes up, sees the new link to 100, and clears row 100's backward pointer.
        sup_locked = threading.Event()
        del_started = threading.Event()

        def on_lock_supersede_first(table_name: str, row_id: int):
            if table_name == "memory_agent" and row_id == 5 and not sup_locked.is_set():
                sup_locked.set()
                del_started.wait(timeout=5.0)

        db_b = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    5: {
                        "id": 5,
                        "document": "standalone",
                        "lifecycle_status": "active",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                }
            },
            on_row_locked=on_lock_supersede_first,
        )
        del_outcome: dict[str, object] = {}

        def run_delete_after_sup():
            sup_locked.wait(timeout=5.0)
            del_started.set()
            del_outcome["result"] = api.delete_item(
                api.MemoryDelete(id="5", category="agent"), token="test"
            )

        with (
            patch.object(api, "get_db_connection", side_effect=db_b.connection),
            patch.object(api, "_ensure_table", side_effect=db_b.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            t_del = threading.Thread(target=run_delete_after_sup)
            t_del.start()
            sup_res = api.supersede(
                api.MemorySupersede(
                    previous_id="5",
                    previous_category="agent",
                    category="agent",
                    content="replacement",
                ),
                token="test",
            )
            t_del.join(timeout=5.0)
        new_id = sup_res["memory"]["id"]
        self.assertEqual(del_outcome.get("result"), {"success": True})
        self.assertNotIn(5, db_b.committed_tables["memory_agent"])
        self.assertIn(new_id, db_b.committed_tables["memory_agent"])
        self.assertIsNone(db_b.committed_tables["memory_agent"][new_id]["supersedes_id"])
        self.assertIsNone(db_b.committed_tables["memory_agent"][new_id]["supersedes_category"])


class SupersedeLifecycleNormalizationTests(unittest.TestCase):
    def setUp(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def tearDown(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def test_supersede_normalizes_previous_and_new_lifecycle_status_and_responses(self):
        previous_cases = [
            ("", "archived"),
            ("   ", "archived"),
            ("Archived", "archived"),
            ("Forgotten", "forgotten"),
            ("SUPERSEDED", "superseded"),
        ]
        new_cases = [
            ("", None),
            ("   ", None),
            ("ACTIVE", "active"),
            (" active ", "active"),
            ("Archived", "archived"),
            ("Forgotten", "forgotten"),
            ("SUPERSEDED", "superseded"),
        ]

        for idx, (raw_prev, expected_prev) in enumerate(previous_cases, start=1):
            with self.subTest(previous_raw=raw_prev):
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            idx: {
                                "id": idx,
                                "document": f"old {idx}",
                                "lifecycle_status": "active",
                            }
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache"),
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_id=str(idx),
                            previous_category="agent",
                            category="agent",
                            content=f"new {idx}",
                            previous_metadata={"lifecycle_status": raw_prev},
                        ),
                        token="test",
                    )
                self.assertEqual(db.committed_tables["memory_agent"][idx]["lifecycle_status"], expected_prev)
                self.assertEqual(result["previous"]["status"], expected_prev)

        for idx, (raw_new, expected_new) in enumerate(new_cases, start=10):
            with self.subTest(new_raw=raw_new):
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            idx: {
                                "id": idx,
                                "document": f"old {idx}",
                                "lifecycle_status": "active",
                            }
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache"),
                ):
                    result = api.supersede(
                        api.MemorySupersede(
                            previous_id=str(idx),
                            previous_category="agent",
                            category="agent",
                            content=f"new {idx}",
                            metadata={"lifecycle_status": raw_new, "repo": "owner/my-app"},
                            previous_metadata={"Lifecycle_Status": " Archived "},
                        ),
                        token="test",
                    )
                new_id = result["memory"]["id"]
                self.assertEqual(db.committed_tables["memory_agent"][idx]["lifecycle_status"], "archived")
                self.assertEqual(result["previous"]["status"], "archived")
                self.assertEqual(db.committed_tables["memory_agent"][new_id]["lifecycle_status"], expected_new)
                if expected_new is None:
                    self.assertNotIn("lifecycle_status", result["memory"]["metadata"])
                else:
                    self.assertEqual(result["memory"]["metadata"]["lifecycle_status"], expected_new)
                self.assertEqual(result["memory"]["metadata"]["repo"], "owner/my-app")

    def test_supersede_rejects_unnormalized_active_previous_status(self):
        for raw_active in ("ACTIVE", " active ", " \x00Active "):
            with self.subTest(raw_active=raw_active):
                db = FakeTransactionalDB(
                    tables={
                        "memory_agent": {
                            1: {"id": 1, "document": "old", "lifecycle_status": "active"}
                        }
                    }
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "_ensure_table", side_effect=db.ensure_table),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.supersede(
                            api.MemorySupersede(
                                previous_id="1",
                                previous_category="agent",
                                category="agent",
                                content="new",
                                previous_metadata={"lifecycle_status": raw_active},
                            ),
                            token="test",
                        )
                self.assertEqual(ctx.exception.status_code, 422)
                invalidate.assert_not_called()

    def test_superseded_mutation_locks_preserve_blocking_and_normalize_forgotten(self):
        db = FakeTransactionalDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "superseded",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            for blocked_status in ("", "   ", None, "ACTIVE", " active ", "Archived"):
                with self.subTest(blocked_status=blocked_status):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.update(
                            api.MemoryUpdate(
                                id="1",
                                category="agent",
                                metadata={"lifecycle_status": blocked_status},
                            ),
                            token="test",
                        )
                    self.assertEqual(ctx.exception.status_code, 409)
            invalidate.assert_not_called()

            # Forgetting a superseded row is allowed and persists canonical lowercase "forgotten"
            res = api.update(
                api.MemoryUpdate(
                    id="1",
                    category="agent",
                    metadata={"lifecycle_status": "Forgotten"},
                ),
                token="test",
            )
            self.assertEqual(res, {"success": True, "embedding_queued": False})
            self.assertEqual(db.committed_tables["memory_agent"][1]["lifecycle_status"], "forgotten")
            invalidate.assert_called_once_with("agent")


class DeleteEmailSupersessionRepairTests(unittest.TestCase):
    def setUp(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    def tearDown(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()

    @staticmethod
    def _email_row(
        row_id: int,
        *,
        account: str = "mine",
        message_id: str | None = None,
        folder: str = "INBOX",
        uid: str | None = None,
        uidvalidity: str = "10",
        lifecycle_status: str = "active",
        pred_cat: str | None = None,
        pred_id: int | None = None,
        succ_cat: str | None = None,
        succ_id: int | None = None,
    ) -> dict:
        return {
            "id": row_id,
            "document": f"email {row_id}",
            "account": account,
            "message_id": message_id,
            "folder": folder,
            "uid": uid if uid is not None else str(100 + row_id),
            "uidvalidity": uidvalidity,
            "subject": f"Subject {row_id}",
            "sender": "sender@example.com",
            "receiver": "me@example.com",
            "date": "2026-03-01",
            "lifecycle_status": lifecycle_status,
            "supersedes_category": pred_cat,
            "supersedes_id": str(pred_id) if pred_id is not None else None,
            "superseded_by_category": succ_cat,
            "superseded_by_id": str(succ_id) if succ_id is not None else None,
        }

    def test_delete_email_head_demotes_superseded_predecessor_and_unblocks_mutations(self):
        db = FakeTransactionalDB(
            tables={
                "memory_emails": {
                    1: self._email_row(
                        1,
                        message_id="<v1@example.com>",
                        lifecycle_status="superseded",
                        succ_cat="emails",
                        succ_id=2,
                    ),
                    2: self._email_row(
                        2,
                        message_id="<v2@example.com>",
                        folder="Spam",
                        uid="202",
                        lifecycle_status="active",
                        pred_cat="emails",
                        pred_id=1,
                    ),
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            res = api.delete_email(
                api.EmailDelete(account="mine", message_id="<v2@example.com>"),
                token="test",
            )
            self.assertEqual(res, {"success": True, "deleted_count": 1, "deleted_ids": [2]})
            self.assertNotIn(2, db.committed_tables["memory_emails"])
            pred = db.committed_tables["memory_emails"][1]
            self.assertIsNone(pred["superseded_by_id"])
            self.assertIsNone(pred["superseded_by_category"])
            self.assertEqual(pred["lifecycle_status"], "archived")
            invalidate.assert_called_once_with(["emails"])

            # Predecessor is no longer stuck behind HTTP 409 on /update or /supersede.
            upd = api.update(
                api.MemoryUpdate(
                    id="1",
                    category="emails",
                    metadata={"lifecycle_status": "active"},
                ),
                token="test",
            )
            self.assertEqual(upd, {"success": True, "embedding_queued": False})
            self.assertEqual(db.committed_tables["memory_emails"][1]["lifecycle_status"], "active")

            sup = api.supersede(
                api.MemorySupersede(
                    previous_id="1",
                    previous_category="emails",
                    category="emails",
                    content="replacement email v3",
                ),
                token="test",
            )
            new_id = sup["memory"]["id"]
            self.assertEqual(db.committed_tables["memory_emails"][1]["superseded_by_id"], str(new_id))

    def test_delete_email_middle_splices_cross_category_chain_and_invalidates_all_categories(self):
        db = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    1: {
                        "id": 1,
                        "document": "doc v1",
                        "lifecycle_status": "superseded",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "emails",
                        "superseded_by_id": "2",
                    }
                },
                "memory_emails": {
                    2: self._email_row(
                        2,
                        message_id="<middle@example.com>",
                        folder="Spam",
                        uid="42",
                        uidvalidity="7",
                        lifecycle_status="superseded",
                        pred_cat="documents",
                        pred_id=1,
                        succ_cat="agent",
                        succ_id=3,
                    )
                },
                "memory_agent": {
                    3: {
                        "id": 3,
                        "document": "agent v3",
                        "lifecycle_status": "active",
                        "supersedes_category": "emails",
                        "supersedes_id": "2",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                },
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            res = api.delete_email(
                api.EmailDelete(account="mine", folder="Spam", uid="42", uidvalidity="7"),
                token="test",
            )

        self.assertEqual(res, {"success": True, "deleted_count": 1, "deleted_ids": [2]})
        self.assertNotIn(2, db.committed_tables["memory_emails"])
        doc = db.committed_tables["memory_documents"][1]
        self.assertEqual(doc["superseded_by_category"], "agent")
        self.assertEqual(doc["superseded_by_id"], "3")
        self.assertEqual(doc["lifecycle_status"], "superseded")
        agent = db.committed_tables["memory_agent"][3]
        self.assertEqual(agent["supersedes_category"], "documents")
        self.assertEqual(agent["supersedes_id"], "1")
        invalidate.assert_called_once()
        self.assertEqual(set(invalidate.call_args.args[0]), {"emails", "documents", "agent"})

    def test_delete_email_multi_row_adjacent_chain_locks_canonically_and_splices_both(self):
        # Sub-case 1: Delete adjacent middle emails 2 and 3 in one call, splicing documents/1 <-> agent/4.
        db_splice = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    1: {
                        "id": 1,
                        "document": "doc v1",
                        "lifecycle_status": "superseded",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "emails",
                        "superseded_by_id": "2",
                    }
                },
                "memory_emails": {
                    2: self._email_row(
                        2,
                        message_id="<hit@example.com>",
                        folder="INBOX",
                        uid="10",
                        uidvalidity="11",
                        lifecycle_status="superseded",
                        pred_cat="documents",
                        pred_id=1,
                        succ_cat="emails",
                        succ_id=3,
                    ),
                    3: self._email_row(
                        3,
                        message_id=None,
                        folder="Spam",
                        uid="42",
                        uidvalidity="12",
                        lifecycle_status="superseded",
                        pred_cat="emails",
                        pred_id=2,
                        succ_cat="agent",
                        succ_id=4,
                    ),
                },
                "memory_agent": {
                    4: {
                        "id": 4,
                        "document": "agent v4",
                        "lifecycle_status": "active",
                        "supersedes_category": "emails",
                        "supersedes_id": "3",
                        "superseded_by_category": None,
                        "superseded_by_id": None,
                    }
                },
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_splice.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            res = api.delete_email(
                api.EmailDelete(
                    account="mine",
                    message_id="<hit@example.com>",
                    folder="Spam",
                    uid="42",
                    uidvalidity="12",
                ),
                token="test",
            )
        self.assertEqual(res, {"success": True, "deleted_count": 2, "deleted_ids": [2, 3]})
        self.assertEqual(db_splice.committed_tables["memory_emails"], {})
        self.assertEqual(db_splice.committed_tables["memory_documents"][1]["superseded_by_category"], "agent")
        self.assertEqual(db_splice.committed_tables["memory_documents"][1]["superseded_by_id"], "4")
        self.assertEqual(db_splice.committed_tables["memory_agent"][4]["supersedes_category"], "documents")
        self.assertEqual(db_splice.committed_tables["memory_agent"][4]["supersedes_id"], "1")
        invalidate.assert_called_once()
        self.assertEqual(set(invalidate.call_args.args[0]), {"emails", "documents", "agent"})

        conn = db_splice.connections[0]
        lock_and_rb = [ev for ev in conn.tx_events if ev[0] in ("LOCK", "ROLLBACK")]
        rb_idx = lock_and_rb.index(("ROLLBACK", None))
        canonical_locks = [ev[1] for ev in lock_and_rb[rb_idx + 1:] if ev[0] == "LOCK"]
        self.assertEqual(
            canonical_locks,
            [
                ("memory_agent", 4),
                ("memory_documents", 1),
                ("memory_emails", 2),
                ("memory_emails", 3),
            ],
        )

        # Sub-case 2: Delete adjacent middle + head emails 2 and 3 in one call,
        # demoting surviving root documents/1 from superseded to archived.
        db_demote = FakeTransactionalDB(
            tables={
                "memory_documents": {
                    1: {
                        "id": 1,
                        "document": "doc v1",
                        "lifecycle_status": "superseded",
                        "supersedes_category": None,
                        "supersedes_id": None,
                        "superseded_by_category": "emails",
                        "superseded_by_id": "2",
                    }
                },
                "memory_emails": {
                    2: self._email_row(
                        2,
                        message_id="<hit@example.com>",
                        folder="INBOX",
                        uid="10",
                        uidvalidity="11",
                        lifecycle_status="superseded",
                        pred_cat="documents",
                        pred_id=1,
                        succ_cat="emails",
                        succ_id=3,
                    ),
                    3: self._email_row(
                        3,
                        message_id=None,
                        folder="Spam",
                        uid="42",
                        uidvalidity="12",
                        lifecycle_status="active",
                        pred_cat="emails",
                        pred_id=2,
                    ),
                },
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_demote.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            res2 = api.delete_email(
                api.EmailDelete(
                    account="mine",
                    message_id="<hit@example.com>",
                    folder="Spam",
                    uid="42",
                    uidvalidity="12",
                ),
                token="test",
            )
        self.assertEqual(res2, {"success": True, "deleted_count": 2, "deleted_ids": [2, 3]})
        self.assertEqual(db_demote.committed_tables["memory_emails"], {})
        doc = db_demote.committed_tables["memory_documents"][1]
        self.assertIsNone(doc["superseded_by_id"])
        self.assertIsNone(doc["superseded_by_category"])
        self.assertEqual(doc["lifecycle_status"], "archived")
        invalidate.assert_called_once()
        self.assertEqual(set(invalidate.call_args.args[0]), {"emails", "documents"})

        # Sub-case 3: Concurrent link mutation during multi-row /delete-email triggers retry
        # before any deletion runs, so neither row is lost and the final splice is consistent.
        mutated = {"done": False}

        def on_row_locked(table_name: str, row_id: int):
            if not mutated["done"] and table_name == "memory_emails" and row_id == 2:
                mutated["done"] = True
                with db_retry._meta_lock:
                    db_retry.committed_tables["memory_emails"].pop(2, None)
                    db_retry.committed_tables["memory_emails"][1]["superseded_by_id"] = "3"
                    db_retry.committed_tables["memory_emails"][3]["supersedes_id"] = "1"

        db_retry = FakeTransactionalDB(
            tables={
                "memory_emails": {
                    1: self._email_row(1, message_id="<v1@example.com>", lifecycle_status="superseded", succ_cat="emails", succ_id=2),
                    2: self._email_row(2, message_id="<v2@example.com>", lifecycle_status="superseded", pred_cat="emails", pred_id=1, succ_cat="emails", succ_id=3),
                    3: self._email_row(3, message_id="<target@example.com>", folder="INBOX", uid="30", uidvalidity="5", lifecycle_status="superseded", pred_cat="emails", pred_id=2, succ_cat="emails", succ_id=4),
                    4: self._email_row(4, message_id=None, folder="Spam", uid="40", uidvalidity="5", lifecycle_status="superseded", pred_cat="emails", pred_id=3, succ_cat="emails", succ_id=5),
                    5: self._email_row(5, message_id="<v5@example.com>", lifecycle_status="active", pred_cat="emails", pred_id=4),
                }
            },
            on_row_locked=on_row_locked,
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_retry.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            res3 = api.delete_email(
                api.EmailDelete(
                    account="mine",
                    message_id="<target@example.com>",
                    folder="Spam",
                    uid="40",
                    uidvalidity="5",
                ),
                token="test",
            )
        self.assertEqual(res3, {"success": True, "deleted_count": 2, "deleted_ids": [3, 4]})
        self.assertEqual(set(db_retry.committed_tables["memory_emails"].keys()), {1, 5})
        self.assertEqual(db_retry.committed_tables["memory_emails"][1]["superseded_by_id"], "5")
        self.assertEqual(db_retry.committed_tables["memory_emails"][5]["supersedes_id"], "1")
        self.assertEqual(db_retry.connections[0].rollback_count, 2)
        invalidate.assert_called_once_with(["emails"])

    def test_delete_email_omits_concurrently_deleted_target_without_404(self):
        # Sub-case 1: One of two matched targets disappears before canonical re-lock.
        vanished_one = {"done": False}

        def on_lock_partial(table_name: str, row_id: int):
            if not vanished_one["done"] and table_name == "memory_emails" and row_id == 1:
                vanished_one["done"] = True
                with db_partial._meta_lock:
                    db_partial.committed_tables["memory_emails"].pop(2, None)
                    db_partial.committed_tables["memory_emails"][1]["superseded_by_id"] = None
                    db_partial.committed_tables["memory_emails"][1]["superseded_by_category"] = None
                    db_partial.committed_tables["memory_emails"][1]["lifecycle_status"] = "archived"

        db_partial = FakeTransactionalDB(
            tables={
                "memory_emails": {
                    1: self._email_row(1, message_id="<v1@example.com>", lifecycle_status="superseded", succ_cat="emails", succ_id=2),
                    2: self._email_row(2, message_id="<hit@example.com>", folder="INBOX", uid="10", uidvalidity="11", lifecycle_status="active", pred_cat="emails", pred_id=1),
                    3: self._email_row(3, message_id=None, folder="Spam", uid="42", uidvalidity="12", lifecycle_status="active"),
                }
            },
            on_row_locked=on_lock_partial,
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_partial.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            res_partial = api.delete_email(
                api.EmailDelete(
                    account="mine",
                    message_id="<hit@example.com>",
                    folder="Spam",
                    uid="42",
                    uidvalidity="12",
                ),
                token="test",
            )
        self.assertEqual(res_partial, {"success": True, "deleted_count": 1, "deleted_ids": [3]})
        self.assertEqual(set(db_partial.committed_tables["memory_emails"].keys()), {1})
        invalidate.assert_called_once_with(["emails"])

        # Sub-case 2: All matched targets disappear before canonical re-lock -> zero deletes, no cache invalidation.
        vanished_all = {"done": False}

        def on_lock_all(table_name: str, row_id: int):
            if not vanished_all["done"] and table_name == "memory_emails" and row_id == 1:
                vanished_all["done"] = True
                with db_all._meta_lock:
                    db_all.committed_tables["memory_emails"].pop(2, None)
                    db_all.committed_tables["memory_emails"][1]["superseded_by_id"] = None
                    db_all.committed_tables["memory_emails"][1]["superseded_by_category"] = None
                    db_all.committed_tables["memory_emails"][1]["lifecycle_status"] = "archived"

        db_all = FakeTransactionalDB(
            tables={
                "memory_emails": {
                    1: self._email_row(1, message_id="<v1@example.com>", lifecycle_status="superseded", succ_cat="emails", succ_id=2),
                    2: self._email_row(2, message_id="<hit@example.com>", lifecycle_status="active", pred_cat="emails", pred_id=1),
                }
            },
            on_row_locked=on_lock_all,
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_all.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            res_all = api.delete_email(
                api.EmailDelete(account="mine", message_id="<hit@example.com>"),
                token="test",
            )
        self.assertEqual(res_all, {"success": True, "deleted_count": 0, "deleted_ids": []})
        invalidate.assert_not_called()

    def test_delete_email_revalidates_predicate_after_rollback_and_preserves_changed_row_and_neighbors(self):
        # Sub-case 1: Concurrent identity changes (account, uidvalidity, message_id) in the
        # rollback gap fail closed so neither the target email nor its neighbors are altered.
        cases = (
            (
                "account_changed",
                api.EmailDelete(account="mine", folder="Spam", uid="42", uidvalidity="7"),
                {"account": "other"},
            ),
            (
                "uidvalidity_changed",
                api.EmailDelete(account="mine", folder="Spam", uid="42", uidvalidity="7"),
                {"uidvalidity": "8"},
            ),
            (
                "message_id_changed",
                api.EmailDelete(account="mine", message_id="<target@example.com>"),
                {"message_id": "<rebound@example.com>"},
            ),
        )
        for label, payload, mutation in cases:
            with self.subTest(case=label):
                mutated = {"done": False}

                def on_row_locked(table_name: str, row_id: int, _mut=mutation, _flag=mutated):
                    # In canonical order, memory_documents/1 is locked before memory_emails/2.
                    if not _flag["done"] and table_name == "memory_documents" and row_id == 1:
                        _flag["done"] = True
                        with db._meta_lock:
                            db.committed_tables["memory_emails"][2].update(_mut)

                db = FakeTransactionalDB(
                    tables={
                        "memory_documents": {
                            1: {
                                "id": 1,
                                "document": "doc v1",
                                "lifecycle_status": "superseded",
                                "supersedes_category": None,
                                "supersedes_id": None,
                                "superseded_by_category": "emails",
                                "superseded_by_id": "2",
                            }
                        },
                        "memory_emails": {
                            2: self._email_row(
                                2,
                                account="mine",
                                message_id="<target@example.com>",
                                folder="Spam",
                                uid="42",
                                uidvalidity="7",
                                lifecycle_status="superseded",
                                pred_cat="documents",
                                pred_id=1,
                                succ_cat="agent",
                                succ_id=3,
                            )
                        },
                        "memory_agent": {
                            3: {
                                "id": 3,
                                "document": "agent v3",
                                "lifecycle_status": "active",
                                "supersedes_category": "emails",
                                "supersedes_id": "2",
                                "superseded_by_category": None,
                                "superseded_by_id": None,
                            }
                        },
                    },
                    on_row_locked=on_row_locked,
                )
                with (
                    patch.object(api, "get_db_connection", side_effect=db.connection),
                    patch.object(api, "invalidate_search_cache") as invalidate,
                ):
                    res = api.delete_email(payload, token="test")

                self.assertEqual(res, {"success": True, "deleted_count": 0, "deleted_ids": []})
                self.assertIn(2, db.committed_tables["memory_emails"])
                target = db.committed_tables["memory_emails"][2]
                for key, expected in mutation.items():
                    self.assertEqual(target[key], expected)
                self.assertEqual(target["supersedes_category"], "documents")
                self.assertEqual(target["supersedes_id"], "1")
                self.assertEqual(target["superseded_by_category"], "agent")
                self.assertEqual(target["superseded_by_id"], "3")
                pred = db.committed_tables["memory_documents"][1]
                self.assertEqual(pred["superseded_by_category"], "emails")
                self.assertEqual(pred["superseded_by_id"], "2")
                self.assertEqual(pred["lifecycle_status"], "superseded")
                succ = db.committed_tables["memory_agent"][3]
                self.assertEqual(succ["supersedes_category"], "emails")
                self.assertEqual(succ["supersedes_id"], "2")
                invalidate.assert_not_called()

        # Sub-case 2: Fallback purge fails closed if a concurrent legacy email binding sets
        # message_id after the rollback; both the legacy email and its predecessor survive.
        bound = {"done": False}

        def on_legacy_bind(table_name: str, row_id: int):
            if not bound["done"] and table_name == "memory_emails" and row_id == 1:
                bound["done"] = True
                with db_fallback._meta_lock:
                    db_fallback.committed_tables["memory_emails"][2]["message_id"] = "<bound@example.com>"

        db_fallback = FakeTransactionalDB(
            tables={
                "memory_emails": {
                    1: self._email_row(
                        1,
                        message_id="<v1@example.com>",
                        lifecycle_status="superseded",
                        succ_cat="emails",
                        succ_id=2,
                    ),
                    2: self._email_row(
                        2,
                        message_id=None,
                        lifecycle_status="active",
                        pred_cat="emails",
                        pred_id=1,
                    ),
                }
            },
            on_row_locked=on_legacy_bind,
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_fallback.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            res_fb = api.delete_email(
                api.EmailDelete(
                    account="mine",
                    subject="Subject 2",
                    sender="sender@example.com",
                ),
                token="test",
            )
        self.assertEqual(res_fb, {"success": True, "deleted_count": 0, "deleted_ids": []})
        self.assertIn(2, db_fallback.committed_tables["memory_emails"])
        self.assertEqual(
            db_fallback.committed_tables["memory_emails"][2]["message_id"],
            "<bound@example.com>",
        )
        pred_fb = db_fallback.committed_tables["memory_emails"][1]
        self.assertEqual(pred_fb["superseded_by_id"], "2")
        self.assertEqual(pred_fb["lifecycle_status"], "superseded")
        invalidate.assert_not_called()

        # Sub-case 3: Multi-row adjacent chain where target 2's identity changes concurrently
        # while target 3 still matches -> target 2 survives and is re-locked as a neighbor so
        # deleting target 3 repairs 2 <-> 4 cleanly without leaving a dangling link on 2.
        changed_one = {"done": False}

        def on_partial_change(table_name: str, row_id: int):
            if not changed_one["done"] and table_name == "memory_emails" and row_id == 1:
                changed_one["done"] = True
                with db_partial._meta_lock:
                    db_partial.committed_tables["memory_emails"][2]["message_id"] = "<other@example.com>"

        db_partial = FakeTransactionalDB(
            tables={
                "memory_emails": {
                    1: self._email_row(1, message_id="<v1@example.com>", lifecycle_status="superseded", succ_cat="emails", succ_id=2),
                    2: self._email_row(2, message_id="<hit@example.com>", folder="INBOX", uid="10", uidvalidity="11", lifecycle_status="superseded", pred_cat="emails", pred_id=1, succ_cat="emails", succ_id=3),
                    3: self._email_row(3, message_id=None, folder="Spam", uid="42", uidvalidity="12", lifecycle_status="superseded", pred_cat="emails", pred_id=2, succ_cat="emails", succ_id=4),
                    4: self._email_row(4, message_id="<v4@example.com>", lifecycle_status="active", pred_cat="emails", pred_id=3),
                }
            },
            on_row_locked=on_partial_change,
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db_partial.connection),
            patch.object(api, "invalidate_search_cache") as invalidate,
        ):
            res_partial = api.delete_email(
                api.EmailDelete(
                    account="mine",
                    message_id="<hit@example.com>",
                    folder="Spam",
                    uid="42",
                    uidvalidity="12",
                ),
                token="test",
            )
        self.assertEqual(res_partial, {"success": True, "deleted_count": 1, "deleted_ids": [3]})
        self.assertEqual(set(db_partial.committed_tables["memory_emails"].keys()), {1, 2, 4})
        self.assertEqual(db_partial.committed_tables["memory_emails"][2]["superseded_by_id"], "4")
        self.assertEqual(db_partial.committed_tables["memory_emails"][4]["supersedes_id"], "2")
        self.assertEqual(db_partial.committed_tables["memory_emails"][1]["superseded_by_id"], "2")
        invalidate.assert_called_once_with(["emails"])


if __name__ == "__main__":
    unittest.main()

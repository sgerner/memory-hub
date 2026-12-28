from contextlib import contextmanager
import importlib.util
import os
from pathlib import Path
import re
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""


def _ensure_optional_stubs():
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        psycopg2_mod = types.ModuleType("psycopg2")
        extras_mod = types.ModuleType("psycopg2.extras")
        extras_mod.RealDictCursor = object
        pool_mod = types.ModuleType("psycopg2.pool")
        pool_mod.ThreadedConnectionPool = MagicMock()
        errors_mod = types.ModuleType("psycopg2.errors")

        class _UndefinedTable(Exception):
            pass

        class _UndefinedColumn(Exception):
            pass

        class _QueryCanceled(Exception):
            pass

        class _SyntaxError(Exception):
            pass

        errors_mod.UndefinedTable = _UndefinedTable
        errors_mod.UndefinedColumn = _UndefinedColumn
        errors_mod.QueryCanceled = _QueryCanceled
        errors_mod.SyntaxError = _SyntaxError

        psycopg2_mod.extras = extras_mod
        psycopg2_mod.pool = pool_mod
        psycopg2_mod.errors = errors_mod
        sys.modules["psycopg2"] = psycopg2_mod
        sys.modules["psycopg2.extras"] = extras_mod
        sys.modules["psycopg2.pool"] = pool_mod
        sys.modules["psycopg2.errors"] = errors_mod

    try:
        import requests  # noqa: F401
    except ImportError:
        requests_mod = types.ModuleType("requests")
        requests_mod.Session = MagicMock
        sys.modules["requests"] = requests_mod


_ensure_optional_stubs()
spec = importlib.util.spec_from_file_location("memorex_api_reserved_keys_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


def _extract_insert_columns(sql: str) -> list[str]:
    match = re.search(r"INSERT INTO\s+\S+\s*\(([^)]+)\)\s*VALUES", sql)
    if not match:
        raise AssertionError(f"Could not parse INSERT columns from SQL: {sql}")
    return [col.strip() for col in match.group(1).split(",")]


def _extract_update_columns(sql: str) -> list[str]:
    match = re.search(r"UPDATE\s+\S+\s+SET\s+(.+?)\s+WHERE\b", sql)
    if not match:
        raise AssertionError(f"Could not parse UPDATE SET clauses from SQL: {sql}")
    return [clause.split("=", 1)[0].strip() for clause in match.group(1).split(",")]


class _StrictDuplicateColumnCursor:
    """Fake cursor that raises a PostgreSQL-style error on duplicate SQL column names."""

    def __init__(self, state: dict):
        self.state = state
        self.rowcount = 0
        self._result = None
        self._results = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql: str, params=None):
        normalized = " ".join(sql.split())
        values = list(params) if params is not None else []
        self.state["statements"].append((normalized, values))
        self.rowcount = 0
        self._result = None
        self._results = []

        if normalized.startswith("SELECT to_regclass"):
            self._result = {"to_regclass": values[0]}
            return

        if normalized.startswith("SELECT column_name FROM information_schema.columns"):
            self._results = [{"column_name": col} for col in sorted(self.state["columns"])]
            return

        if normalized.startswith("SELECT superseded_by_category, superseded_by_id"):
            self._result = {
                "superseded_by_category": None,
                "superseded_by_id": None,
                "lifecycle_status": None,
            }
            return

        if normalized.startswith("INSERT INTO "):
            cols = _extract_insert_columns(normalized)
            if len(cols) != len(set(cols)):
                dupes = [c for c in cols if cols.count(c) > 1]
                raise RuntimeError(f'column "{dupes[0]}" specified more than once')
            self.rowcount = 1
            self._result = {"id": 42}
            return

        if normalized.startswith("UPDATE "):
            cols = _extract_update_columns(normalized)
            if len(cols) != len(set(cols)):
                dupes = [c for c in cols if cols.count(c) > 1]
                raise RuntimeError(f'multiple assignments to same column "{dupes[0]}"')
            self.rowcount = 1
            return

        if normalized.startswith("ALTER TABLE "):
            parts = normalized.split()
            self.state["columns"].add(parts[8])
            return

    def fetchone(self):
        return self._result

    def fetchall(self):
        return list(self._results)


class _StrictFakeConnection:
    def __init__(self, state: dict):
        self.state = state

    def cursor(self):
        return _StrictDuplicateColumnCursor(self.state)

    def commit(self):
        pass

    def rollback(self):
        pass


class ReservedMetadataKeyTests(unittest.TestCase):
    def _make_db(self):
        state = {
            "statements": [],
            "columns": set(api.BASE_TABLE_COLUMNS) | set(api.CONTROL_COLUMNS.keys()),
        }

        @contextmanager
        def _conn():
            yield _StrictFakeConnection(state)

        return state, _conn

    def test_safe_metadata_key_rejects_base_table_columns_and_allows_github_updated_at(self):
        for col in ("id", "document", "document_tsv", "embedding", "created_at", "updated_at"):
            self.assertIsNone(api.safe_metadata_key(col))
            self.assertIsNone(api.safe_metadata_key(col.upper()))
        self.assertEqual(api.safe_metadata_key("github_updated_at"), "github_updated_at")
        self.assertEqual(api.safe_metadata_key("GitHub_Updated_At"), "github_updated_at")

    def test_created_at_and_updated_at_remain_readable_and_filterable(self):
        projection = api.metadata_projection_for_columns(
            {"id", "document", "embedding", "created_at", "updated_at", "github_updated_at"}
        )
        self.assertIn("'created_at'", projection)
        self.assertIn("'updated_at'", projection)
        self.assertIn("'github_updated_at'", projection)
        self.assertNotIn("created_at", api.DISALLOWED_FILTER_KEYS)
        self.assertNotIn("updated_at", api.DISALLOWED_FILTER_KEYS)

    def test_remember_ignores_reserved_columns_and_deduplicates_colliding_keys(self):
        state, conn_factory = self._make_db()
        with (
            patch.object(api, "get_db_connection", side_effect=conn_factory),
            patch.object(api, "_ensure_table"),
            patch.object(api, "invalidate_search_cache"),
        ):
            res = api.remember(
                api.MemoryCreate(
                    content="Issue #1: Fix duplicate column bug",
                    category="code",
                    metadata={
                        "updated_at": "2026-05-01T12:00:00Z",
                        "created_at": "2026-04-01T00:00:00Z",
                        "UPDATED_AT": "2026-05-02T00:00:00Z",
                        "github_updated_at": "2026-05-01T12:00:00Z",
                        "Foo": "first",
                        "foo": "second",
                    },
                ),
                token="test",
            )

        self.assertTrue(res["success"])
        inserts = [(sql, vals) for sql, vals in state["statements"] if sql.startswith("INSERT INTO ")]
        self.assertEqual(len(inserts), 1)
        sql, vals = inserts[0]
        cols = _extract_insert_columns(sql)
        self.assertEqual(len(cols), len(set(cols)))
        self.assertEqual(cols.count("updated_at"), 1)
        self.assertEqual(cols.count("created_at"), 1)
        self.assertEqual(cols.count("foo"), 1)
        self.assertEqual(cols.count("github_updated_at"), 1)
        self.assertEqual(vals[cols.index("foo")], "second")
        self.assertEqual(vals[cols.index("github_updated_at")], "2026-05-01T12:00:00Z")

    def test_update_ignores_reserved_columns_and_deduplicates_colliding_keys(self):
        state, conn_factory = self._make_db()
        with (
            patch.object(api, "get_db_connection", side_effect=conn_factory),
            patch.object(api, "_ensure_table"),
            patch.object(api, "invalidate_search_cache"),
        ):
            res = api.update(
                api.MemoryUpdate(
                    id="42",
                    category="code",
                    content="Updated issue body",
                    metadata={
                        "updated_at": "2026-05-01T12:00:00Z",
                        "created_at": "2026-04-01T00:00:00Z",
                        "github_updated_at": "2026-05-03T12:00:00Z",
                        "Foo": "first",
                        "foo": "second",
                    },
                ),
                token="test",
            )

        self.assertTrue(res["success"])
        updates = [(sql, vals) for sql, vals in state["statements"] if sql.startswith("UPDATE ")]
        self.assertEqual(len(updates), 1)
        sql, vals = updates[0]
        cols = _extract_update_columns(sql)
        self.assertEqual(len(cols), len(set(cols)))
        self.assertEqual(cols.count("updated_at"), 1)
        self.assertNotIn("created_at", cols)
        self.assertEqual(cols.count("foo"), 1)
        self.assertEqual(cols.count("github_updated_at"), 1)
        self.assertIn("second", vals)
        self.assertNotIn("first", vals)

    def test_supersede_ignores_reserved_columns_and_deduplicates_colliding_keys(self):
        state, conn_factory = self._make_db()
        with (
            patch.object(api, "get_db_connection", side_effect=conn_factory),
            patch.object(api, "_ensure_table"),
            patch.object(api, "invalidate_search_cache"),
        ):
            res = api.supersede(
                api.MemorySupersede(
                    previous_id="10",
                    previous_category="code",
                    category="code",
                    content="Replacement memory",
                    inherit_project_scope=False,
                    metadata={
                        "updated_at": "2026-05-01T12:00:00Z",
                        "created_at": "2026-04-01T00:00:00Z",
                        "Foo": "old",
                        "foo": "new",
                    },
                    previous_metadata={
                        "updated_at": "2026-05-01T12:00:00Z",
                        "created_at": "2026-04-01T00:00:00Z",
                        "Bar": "alpha",
                        "bar": "beta",
                    },
                ),
                token="test",
            )

        self.assertTrue(res["success"])
        updates = [(sql, vals) for sql, vals in state["statements"] if sql.startswith("UPDATE ")]
        inserts = [(sql, vals) for sql, vals in state["statements"] if sql.startswith("INSERT INTO ")]
        self.assertEqual(len(inserts), 1)
        self.assertGreaterEqual(len(updates), 1)

        prev_update_sql, prev_update_vals = updates[0]
        prev_cols = _extract_update_columns(prev_update_sql)
        self.assertEqual(len(prev_cols), len(set(prev_cols)))
        self.assertEqual(prev_cols.count("updated_at"), 1)
        self.assertNotIn("created_at", prev_cols)
        self.assertEqual(prev_cols.count("bar"), 1)
        self.assertIn("beta", prev_update_vals)
        self.assertNotIn("alpha", prev_update_vals)

        insert_sql, insert_vals = inserts[0]
        insert_cols = _extract_insert_columns(insert_sql)
        self.assertEqual(len(insert_cols), len(set(insert_cols)))
        self.assertEqual(insert_cols.count("updated_at"), 1)
        self.assertEqual(insert_cols.count("created_at"), 1)
        self.assertEqual(insert_cols.count("foo"), 1)
        self.assertEqual(insert_vals[insert_cols.index("foo")], "new")

    def test_sanitize_metadata_columns_email_uidvalidity_and_reserved_keys(self):
        populated = api.sanitize_metadata_columns(
            {
                "updated_at": "2026-05-01T12:00:00Z",
                "created_at": "2026-04-01T00:00:00Z",
                "UIDVALIDITY": "99",
                "uidvalidity": " \x0011\t ",
                "message_id": " <Abc-123@Example.com> ",
                "Foo": "first",
                "foo": "second",
            },
            category="emails",
        )
        self.assertEqual(
            populated,
            {
                "uidvalidity": "11",
                "message_id": "Abc-123@Example.com",
                "foo": "second",
            },
        )

        for blank_value in ("", "   ", "\x00", " \x00 \t ", None):
            blank = api.sanitize_metadata_columns(
                {
                    "updated_at": "2026-05-01T12:00:00Z",
                    "uidvalidity": blank_value,
                    "account": "mine",
                },
                category="emails",
            )
            self.assertEqual(blank, {"uidvalidity": None, "account": "mine"})

    def test_remember_email_normalizes_populated_and_blank_uidvalidity_with_reserved_keys(self):
        # Populated uidvalidity with surrounding whitespace/NUL, reserved keys, and colliding keys.
        state, conn_factory = self._make_db()
        with (
            patch.object(api, "get_db_connection", side_effect=conn_factory),
            patch.object(api, "_ensure_table"),
            patch.object(api, "invalidate_search_cache"),
        ):
            res = api.remember(
                api.MemoryCreate(
                    content="Populated uidvalidity email",
                    category="emails",
                    metadata={
                        "account": "mine",
                        "folder": "INBOX",
                        "uid": "101",
                        "UIDVALIDITY": "stale",
                        "uidvalidity": " \x0011 ",
                        "message_id": " <Msg-101@Example.com> ",
                        "updated_at": "2026-05-01T12:00:00Z",
                        "created_at": "2026-04-01T00:00:00Z",
                        "UPDATED_AT": "2026-05-02T00:00:00Z",
                        "Tag": "first",
                        "tag": "second",
                    },
                ),
                token="test",
            )

        self.assertTrue(res["success"])
        inserts = [(sql, vals) for sql, vals in state["statements"] if sql.startswith("INSERT INTO ")]
        self.assertEqual(len(inserts), 1)
        sql, vals = inserts[0]
        cols = _extract_insert_columns(sql)
        self.assertEqual(len(cols), len(set(cols)))
        self.assertEqual(cols.count("updated_at"), 1)
        self.assertEqual(cols.count("created_at"), 1)
        self.assertEqual(cols.count("uidvalidity"), 1)
        self.assertEqual(vals[cols.index("uidvalidity")], "11")
        self.assertEqual(vals[cols.index("message_id")], "Msg-101@Example.com")
        self.assertEqual(vals[cols.index("tag")], "second")

        # Blank/whitespace/NUL uidvalidity normalizes to SQL NULL alongside reserved-key filtering.
        for blank_value in ("", "   ", " \x00 \t "):
            blank_state, blank_conn_factory = self._make_db()
            with (
                patch.object(api, "get_db_connection", side_effect=blank_conn_factory),
                patch.object(api, "_ensure_table"),
                patch.object(api, "invalidate_search_cache"),
            ):
                blank_res = api.remember(
                    api.MemoryCreate(
                        content="Blank uidvalidity email",
                        category="emails",
                        metadata={
                            "account": "mine",
                            "folder": "INBOX",
                            "uid": "102",
                            "uidvalidity": blank_value,
                            "updated_at": "2026-05-01T12:00:00Z",
                            "created_at": "2026-04-01T00:00:00Z",
                            "Label": "a",
                            "label": "b",
                        },
                    ),
                    token="test",
                )

            self.assertTrue(blank_res["success"])
            blank_inserts = [
                (stmt_sql, stmt_vals)
                for stmt_sql, stmt_vals in blank_state["statements"]
                if stmt_sql.startswith("INSERT INTO ")
            ]
            self.assertEqual(len(blank_inserts), 1)
            b_sql, b_vals = blank_inserts[0]
            b_cols = _extract_insert_columns(b_sql)
            self.assertEqual(len(b_cols), len(set(b_cols)))
            self.assertEqual(b_cols.count("updated_at"), 1)
            self.assertEqual(b_cols.count("created_at"), 1)
            self.assertEqual(b_cols.count("uidvalidity"), 1)
            self.assertIsNone(b_vals[b_cols.index("uidvalidity")])
            self.assertEqual(b_vals[b_cols.index("label")], "b")


if __name__ == "__main__":
    unittest.main()

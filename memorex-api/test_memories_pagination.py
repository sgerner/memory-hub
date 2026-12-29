import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2
from psycopg2.extras import RealDictCursor

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

API_PATH = Path(__file__).with_name("main.py")
api_spec = importlib.util.spec_from_file_location("api_memories_under_test", API_PATH)
api = importlib.util.module_from_spec(api_spec)
sys.modules[api_spec.name] = api
api_spec.loader.exec_module(api)

ENRICHER_PATH = Path(__file__).resolve().parent.parent / "enricher-worker" / "enrich_memory.py"
sys.path.append(str(ENRICHER_PATH.parent))
enricher_spec = importlib.util.spec_from_file_location("enricher_for_parity", ENRICHER_PATH)
enricher = importlib.util.module_from_spec(enricher_spec)
sys.modules[enricher_spec.name] = enricher
enricher_spec.loader.exec_module(enricher)


def _try_pg_connection():
    try:
        conn = psycopg2.connect(
            dbname=os.getenv("TEST_POSTGRES_DB", os.getenv("POSTGRES_DB", "agentmemory")),
            user=os.getenv("TEST_POSTGRES_USER", os.getenv("POSTGRES_USER", "postgres")),
            password=os.getenv("TEST_POSTGRES_PASSWORD", os.getenv("POSTGRES_PASSWORD", "test")),
            host=os.getenv("TEST_POSTGRES_HOST", "127.0.0.1"),
            port=int(os.getenv("TEST_POSTGRES_PORT", "5432")),
            connect_timeout=2,
            cursor_factory=RealDictCursor,
        )
        return conn
    except Exception:
        return None


class GetMemoriesEndpointTests(unittest.TestCase):
    def _mock_db(self, rows=None):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        cursor.fetchall.return_value = rows if rows is not None else []
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        return conn, cursor

    def test_before_id_uses_keyset_predicate_without_offset(self):
        conn, cursor = self._mock_db(
            rows=[{"id": 99, "document": "short email", "metadata": {"needs_enrichment": "true"}}]
        )
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "needs_enrichment"}
        ) as cols:
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="emails",
                limit=50,
                offset=200,
                needs_enrichment="true",
                before_id=100,
                token="test",
            )

        self.assertTrue(result["success"])
        self.assertEqual([item["id"] for item in result["memories"]], [99])
        cols.assert_called_once_with(cursor, "memory_emails")

        select_calls = [
            call for call in cursor.execute.call_args_list if "FROM memory_emails" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        sql, params = select_calls[0].args
        self.assertIn("id < %s", sql)
        self.assertNotIn("OFFSET", sql.upper())
        self.assertIn("ORDER BY t.id DESC LIMIT %s", sql)
        self.assertIn("LOWER(COALESCE(t.needs_enrichment, 'false')) IN ('true', '1', 'yes')", sql)
        self.assertEqual(params, [100, 50])

    def test_without_before_id_preserves_offset_pagination(self):
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document"}
        ):
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="agent",
                limit=25,
                offset=50,
                token="test",
            )

        self.assertTrue(result["success"])
        select_calls = [
            call for call in cursor.execute.call_args_list if "FROM memory_agent" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        sql, params = select_calls[0].args
        self.assertNotIn("id < %s", sql)
        self.assertIn("LIMIT %s OFFSET %s", sql)
        self.assertEqual(params, [25, 50])

    def test_has_scope_filter_checks_project_repo_repository_columns(self):
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "project", "repo"}
        ):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(category="agent", limit=10, has_scope=True, token="test")
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertIn(
            "COALESCE(NULLIF(btrim(t.project), ''), NULLIF(btrim(t.repo), '')) IS NOT NULL",
            sql,
        )
        self.assertEqual(params, [10, 0])

        conn_false, cursor_false = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "project", "repository"}
        ):
            db.return_value.__enter__.return_value = conn_false
            api.get_memories_endpoint(category="agent", limit=10, has_scope=False, token="test")
        sql_false, _ = cursor_false.execute.call_args_list[-1].args
        self.assertIn(
            "COALESCE(NULLIF(btrim(t.project), ''), NULLIF(btrim(t.repository), '')) IS NULL",
            sql_false,
        )

        # When no scope columns exist, has_scope=True returns empty without querying SELECT
        conn_empty, cursor_empty = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document"}
        ):
            db.return_value.__enter__.return_value = conn_empty
            res = api.get_memories_endpoint(category="agent", limit=10, has_scope=True, token="test")
        self.assertEqual(res, {"success": True, "memories": []})
        select_calls = [
            call for call in cursor_empty.execute.call_args_list if "FROM memory_agent" in call.args[0]
        ]
        self.assertEqual(select_calls, [])

    def test_project_filter_is_bound_and_empty_without_project_columns(self):
        for cols, expected in (({"id", "document", "project"}, "translate("), ({"id", "document"}, "WHERE FALSE")):
            conn, cursor = self._mock_db(rows=[])
            with patch.object(api, "get_db_connection") as db, patch.object(
                api, "existing_columns", return_value=cols
            ):
                db.return_value.__enter__.return_value = conn
                api.get_memories_endpoint(
                    category="agent", limit=10, project="Demo", include_inactive=False, token="test"
                )
            sql, params = cursor.execute.call_args_list[-1].args
            self.assertIn(expected, sql)
            self.assertNotIn("Demo", sql)
            self.assertEqual(params, (["Demo"] if "project" in cols else []) + [10, 0])

    def test_ephemeral_expiry_applied_when_include_inactive_false_scoped_and_unscoped(self):
        cols = {"id", "document", "project", "retention", "created_at", "lifecycle_status"}
        for project, expected_prefix in ((None, []), ("Demo", ["Demo"])):
            with self.subTest(project=project):
                conn, cursor = self._mock_db(rows=[])
                with patch.object(api, "get_db_connection") as db, patch.object(
                    api, "existing_columns", return_value=cols
                ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 5):
                    db.return_value.__enter__.return_value = conn
                    api.get_memories_endpoint(
                        category="agent",
                        limit=15,
                        offset=5,
                        project=project,
                        include_inactive=False,
                        token="test",
                    )
                sql, params = cursor.execute.call_args_list[-1].args
                self.assertIn("t.retention IS DISTINCT FROM 'ephemeral'", sql)
                self.assertIn("t.created_at::double precision >= extract(epoch from now()) - %s", sql)
                self.assertIn("(t.lifecycle_status IS NULL OR t.lifecycle_status = 'active')", sql)
                if project is not None:
                    self.assertIn("translate(", sql)
                self.assertEqual(params, expected_prefix + [5 * 86400, 15, 5])

    def test_ephemeral_expiry_skipped_when_include_inactive_true_or_zero_days_or_missing_columns(self):
        full_cols = {"id", "document", "project", "retention", "created_at", "lifecycle_status"}

        # include_inactive=True (explicit and default) omits expiry and lifecycle clauses
        for kwargs in ({"include_inactive": True}, {}):
            with self.subTest(case="include_inactive_true", kwargs=kwargs):
                conn, cursor = self._mock_db(rows=[])
                with patch.object(api, "get_db_connection") as db, patch.object(
                    api, "existing_columns", return_value=full_cols
                ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
                    db.return_value.__enter__.return_value = conn
                    api.get_memories_endpoint(
                        category="agent",
                        limit=10,
                        project="Demo",
                        token="test",
                        **kwargs,
                    )
                sql, params = cursor.execute.call_args_list[-1].args
                self.assertNotIn("IS DISTINCT FROM 'ephemeral'", sql)
                self.assertNotIn("t.lifecycle_status = 'active'", sql)
                self.assertIn("translate(", sql)
                self.assertEqual(params, ["Demo", 10, 0])

        # EPHEMERAL_RECALL_DAYS=0 disables expiry even when include_inactive=False
        conn_zero, cursor_zero = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=full_cols
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 0):
            db.return_value.__enter__.return_value = conn_zero
            api.get_memories_endpoint(
                category="agent",
                limit=10,
                project="Demo",
                include_inactive=False,
                token="test",
            )
        sql_zero, params_zero = cursor_zero.execute.call_args_list[-1].args
        self.assertNotIn("IS DISTINCT FROM 'ephemeral'", sql_zero)
        self.assertIn("lifecycle_status", sql_zero)
        self.assertEqual(params_zero, ["Demo", 10, 0])

        # Missing retention or created_at column skips expiry while preserving lifecycle filter
        for missing_cols in (
            {"id", "document", "retention", "lifecycle_status"},
            {"id", "document", "created_at", "lifecycle_status"},
        ):
            with self.subTest(case="missing_columns", cols=sorted(missing_cols)):
                conn_missing, cursor_missing = self._mock_db(rows=[])
                with patch.object(api, "get_db_connection") as db, patch.object(
                    api, "existing_columns", return_value=missing_cols
                ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
                    db.return_value.__enter__.return_value = conn_missing
                    api.get_memories_endpoint(
                        category="agent",
                        limit=10,
                        include_inactive=False,
                        token="test",
                    )
                sql_missing, params_missing = cursor_missing.execute.call_args_list[-1].args
                self.assertNotIn("IS DISTINCT FROM 'ephemeral'", sql_missing)
                self.assertIn("lifecycle_status", sql_missing)
                self.assertEqual(params_missing, [10, 0])

        # Unsatisfiable project filter still emits WHERE FALSE even when retention/created_at exist
        conn_unsat, cursor_unsat = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "retention", "created_at", "lifecycle_status"}
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
            db.return_value.__enter__.return_value = conn_unsat
            api.get_memories_endpoint(
                category="agent",
                limit=10,
                project="Demo",
                include_inactive=False,
                token="test",
            )
        sql_unsat, params_unsat = cursor_unsat.execute.call_args_list[-1].args
        self.assertIn("WHERE FALSE", sql_unsat)
        self.assertEqual(params_unsat, [10, 0])

    def test_lifecycle_status_all_five_states_sql_and_params(self):
        full_cols = {
            "id",
            "document",
            "project",
            "lifecycle_status",
            "superseded_by_id",
            "retention",
            "created_at",
        }

        # active (case-insensitive, trimmed) overrides include_inactive=True
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=full_cols
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=10,
                include_inactive=True,
                lifecycle_status="  ACTIVE ",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertIn("(t.lifecycle_status IS NULL OR t.lifecycle_status = 'active')", sql)
        self.assertIn("(t.superseded_by_id IS NULL OR btrim(t.superseded_by_id) = '')", sql)
        self.assertIn("t.retention IS DISTINCT FROM 'ephemeral'", sql)
        self.assertEqual(params, [7 * 86400, 10, 0])

        # archived uses direct equality predicate and excludes rows with non-empty superseded_by_id
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=full_cols
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=20,
                offset=5,
                include_inactive=False,
                lifecycle_status="ARCHIVED",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertIn("t.lifecycle_status = %s", sql)
        self.assertIn("(t.superseded_by_id IS NULL OR btrim(t.superseded_by_id) = '')", sql)
        self.assertNotIn("IS DISTINCT FROM 'ephemeral'", sql)
        self.assertEqual(params, ["archived", 20, 5])

        # archived without superseded_by_id column omits superseded_by_id guard
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "lifecycle_status"}
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=20,
                offset=5,
                include_inactive=False,
                lifecycle_status="archived",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertIn("t.lifecycle_status = %s", sql)
        self.assertNotIn("superseded_by_id", sql)
        self.assertEqual(params, ["archived", 20, 5])

        # forgotten uses direct equality predicate regardless of superseded_by_id
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=full_cols
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=20,
                offset=5,
                include_inactive=False,
                lifecycle_status="FORGOTTEN",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        where_clause = sql.split("WHERE", 1)[1]
        self.assertIn("t.lifecycle_status = %s", where_clause)
        self.assertNotIn("superseded_by_id", where_clause)
        self.assertNotIn("IS DISTINCT FROM 'ephemeral'", where_clause)
        self.assertEqual(params, ["forgotten", 20, 5])

        # superseded matches non-forgotten rows with non-empty superseded_by_id or literal lifecycle_status='superseded'
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=full_cols
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=15,
                include_inactive=False,
                lifecycle_status="superseded",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertIn("t.lifecycle_status IS DISTINCT FROM 'forgotten'", sql)
        self.assertIn(
            "((t.superseded_by_id IS NOT NULL AND btrim(t.superseded_by_id) <> '') OR t.lifecycle_status = 'superseded')",
            sql,
        )
        self.assertEqual(params, [15, 0])

        # superseded with only lifecycle_status column still matches literal lifecycle_status='superseded'
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "lifecycle_status"}
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=15,
                include_inactive=False,
                lifecycle_status="superseded",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertIn("t.lifecycle_status = 'superseded'", sql)
        self.assertNotIn("superseded_by_id", sql)
        self.assertEqual(params, [15, 0])

        # superseded with only superseded_by_id column matches non-empty superseded_by_id
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "superseded_by_id"}
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=15,
                include_inactive=False,
                lifecycle_status="superseded",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertIn("(t.superseded_by_id IS NOT NULL AND btrim(t.superseded_by_id) <> '')", sql)
        self.assertNotIn("lifecycle_status", sql)
        self.assertEqual(params, [15, 0])

        # expired requires active/null lifecycle_status, empty/null superseded_by_id, retention='ephemeral', and expired created_at
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=full_cols
        ), patch.object(api, "EPHEMERAL_RECALL_DAYS", 7):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=12,
                include_inactive=False,
                lifecycle_status="expired",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertIn("(t.lifecycle_status IS NULL OR t.lifecycle_status = 'active')", sql)
        self.assertIn("(t.superseded_by_id IS NULL OR btrim(t.superseded_by_id) = '')", sql)
        self.assertIn("t.retention = 'ephemeral'", sql)
        self.assertIn("t.created_at::double precision < extract(epoch from now()) - %s", sql)
        self.assertEqual(params, [7 * 86400, 12, 0])

    def test_lifecycle_status_combined_with_project_filter(self):
        cols = {"id", "document", "project", "lifecycle_status", "superseded_by_id", "retention", "created_at"}
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=cols
        ):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=25,
                offset=10,
                include_inactive=False,
                project="memory-hub",
                lifecycle_status="archived",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertIn("translate(", sql)
        self.assertIn("t.lifecycle_status = %s", sql)
        self.assertEqual(params, ["memory-hub", "archived", 25, 10])

    def test_lifecycle_status_missing_columns_or_disabled_ephemeral_returns_empty(self):
        cases = [
            ("archived", {"id", "document"}, 7),
            ("forgotten", {"id", "document"}, 7),
            ("superseded", {"id", "document"}, 7),
            ("expired", {"id", "document", "lifecycle_status", "retention"}, 7),
            ("expired", {"id", "document", "lifecycle_status", "created_at"}, 7),
            ("expired", {"id", "document", "lifecycle_status", "retention", "created_at"}, 0),
        ]
        for status_val, cols, ephemeral_days in cases:
            with self.subTest(status=status_val, cols=sorted(cols), ephemeral_days=ephemeral_days):
                conn, cursor = self._mock_db(rows=[])
                with patch.object(api, "get_db_connection") as db, patch.object(
                    api, "existing_columns", return_value=cols
                ), patch.object(api, "EPHEMERAL_RECALL_DAYS", ephemeral_days):
                    db.return_value.__enter__.return_value = conn
                    res = api.get_memories_endpoint(
                        category="agent",
                        limit=10,
                        lifecycle_status=status_val,
                        token="test",
                    )
                self.assertEqual(res, {"success": True, "memories": []})
                sql, params = cursor.execute.call_args_list[-1].args
                self.assertIn("WHERE FALSE", sql)
                self.assertEqual(params, [10, 0])

    def test_lifecycle_status_invalid_value_returns_422_and_blank_is_omitted(self):
        with self.assertRaises(api.HTTPException) as ctx:
            api.get_memories_endpoint(
                category="agent",
                limit=10,
                lifecycle_status="deleted",
                token="test",
            )
        self.assertEqual(ctx.exception.status_code, 422)

        # Whitespace-only lifecycle_status is treated as omitted
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "lifecycle_status"}
        ):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="agent",
                limit=10,
                include_inactive=True,
                lifecycle_status="   ",
                token="test",
            )
        sql, params = cursor.execute.call_args_list[-1].args
        self.assertNotIn("WHERE", sql)
        self.assertEqual(params, [10, 0])

    def test_lifecycle_status_predicate_matches_superseded_archived_and_forgotten_rows(self):
        import sqlite3

        cols = {"id", "document", "lifecycle_status", "superseded_by_id"}
        db = sqlite3.connect(":memory:")
        db.create_function("btrim", 1, lambda s: s.strip() if isinstance(s, str) else s)
        db.execute(
            "CREATE TABLE memory_agent (id INTEGER, document TEXT, lifecycle_status TEXT, superseded_by_id TEXT)"
        )
        rows = [
            (1, "active row", "active", None),
            (2, "active blank link", "active", "   "),
            (3, "manually archived", "archived", None),
            (4, "manually archived blank link", "archived", "  "),
            (5, "post-supersede archived row", "archived", "1"),
            (6, "legacy superseded active row", "active", "1"),
            (7, "legacy superseded null row", None, "1"),
            (8, "literal superseded row", "superseded", None),
            (9, "forgotten row", "forgotten", None),
            (10, "forgotten superseded row", "forgotten", "1"),
        ]
        db.executemany(
            "INSERT INTO memory_agent (id, document, lifecycle_status, superseded_by_id) VALUES (?, ?, ?, ?)",
            rows,
        )

        def eval_status(status_name: str) -> list[int]:
            clauses, vals, unsatisfiable = api.lifecycle_status_predicate(cols, status_name, alias="t")
            self.assertFalse(unsatisfiable)
            # Translate PostgreSQL IS DISTINCT FROM and %s placeholders to SQLite equivalents.
            where_sql = " AND ".join(clauses).replace("IS DISTINCT FROM", "IS NOT").replace("%s", "?")
            cur = db.execute(f"SELECT t.id FROM memory_agent t WHERE {where_sql} ORDER BY t.id", vals)
            return [row[0] for row in cur.fetchall()]

        self.assertEqual(eval_status("active"), [1, 2])
        self.assertEqual(eval_status("archived"), [3, 4])
        self.assertEqual(eval_status("superseded"), [5, 6, 7, 8])
        self.assertEqual(eval_status("forgotten"), [9, 10])
        db.close()

    def test_uses_existing_columns_instead_of_information_schema_query(self):
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "needs_enrichment"}
        ) as cols:
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="emails",
                limit=10,
                needs_enrichment="true",
                token="test",
            )

        cols.assert_called_once_with(cursor, "memory_emails")
        executed_sql = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertFalse(any("information_schema.columns" in sql for sql in executed_sql))

    def test_email_strategy_off_returns_empty_without_querying_db(self):
        with patch.object(api, "get_db_connection") as db:
            for raw_strategy in ("off", "OFF", " off "):
                with self.subTest(strategy=raw_strategy):
                    result = api.get_memories_endpoint(
                        category="emails",
                        limit=50,
                        needs_enrichment="true",
                        email_strategy=raw_strategy,
                        token="test",
                    )
                    self.assertEqual(result, {"success": True, "memories": []})
        db.assert_not_called()

    def test_email_strategy_ignored_for_non_email_category(self):
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "needs_enrichment"}
        ):
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="obsidian",
                limit=10,
                email_strategy="off",
                token="test",
            )
        self.assertTrue(result["success"])
        db.assert_called_once()
        select_calls = [
            call for call in cursor.execute.call_args_list if "FROM memory_obsidian" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        self.assertNotIn("LATERAL", select_calls[0].args[0])

    def test_small_only_and_unknown_strategy_sql_binding(self):
        join_sql, clauses, vals = api.build_email_strategy_sql(
            "small_only", email_max_chars=8000, email_require_no_attachments=True
        )
        self.assertIn("CROSS JOIN LATERAL", join_sql)
        self.assertIn("stripped.body <> ''", clauses)
        combined = " AND ".join(clauses)
        self.assertIn("CHAR_LENGTH(stripped.body) <= %s", combined)
        self.assertEqual(vals, [8000])

        unknown_join, unknown_clauses, unknown_vals = api.build_email_strategy_sql(
            "unexpected_mode", email_max_chars=8000, email_require_no_attachments=True
        )
        self.assertEqual(unknown_join, "")
        self.assertNotIn("CROSS JOIN LATERAL", unknown_join)
        self.assertEqual(unknown_clauses, [api.EMAIL_NON_EMPTY_BODY_SQL])
        self.assertEqual(unknown_vals, [])

    def test_all_empty_unknown_and_off_strategies_omit_lateral_joins(self):
        for strategy in ("all", "ALL", " all ", "", "unexpected_mode", "off"):
            with self.subTest(strategy=strategy):
                join_sql, clauses, vals = api.build_email_strategy_sql(
                    strategy, email_max_chars=1500, email_require_no_attachments=True
                )
                self.assertEqual(join_sql, "")
                self.assertNotIn("LATERAL", join_sql.upper())
                self.assertTrue(clauses)
                self.assertEqual(vals, [])

        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "needs_enrichment"}
        ):
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="emails",
                limit=50,
                needs_enrichment="true",
                email_strategy="all",
                token="test",
            )
        self.assertTrue(result["success"])
        select_calls = [
            call for call in cursor.execute.call_args_list if "FROM memory_emails" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        sql, params = select_calls[0].args
        self.assertNotIn("LATERAL", sql.upper())
        self.assertIn("LOWER(COALESCE(t.needs_enrichment, 'false')) IN ('true', '1', 'yes')", sql)
        self.assertEqual(params, [50, 0])

    def test_filtered_strategies_do_not_duplicate_lower_and_short_circuit_length(self):
        for strategy in ("small_only", "large_only", "no_attachments"):
            for require_no_attachments in (True, False):
                with self.subTest(
                    strategy=strategy,
                    require_no_attachments=require_no_attachments,
                ):
                    join_sql, clauses, _ = api.build_email_strategy_sql(
                        strategy,
                        email_max_chars=1500,
                        email_require_no_attachments=require_no_attachments,
                    )
                    full_sql = f"{join_sql} {' AND '.join(clauses)}".upper()
                    self.assertIn("CROSS JOIN LATERAL", join_sql)
                    self.assertLessEqual(
                        full_sql.count("LOWER(STRIPPED.BODY)"),
                        1,
                        f"Expected at most 1 LOWER(stripped.body) call for {strategy}",
                    )

        _, small_clauses, small_vals = api.build_email_strategy_sql(
            "small_only", email_max_chars=1500, email_require_no_attachments=True
        )
        small_where = " AND ".join(small_clauses)
        length_pos = small_where.find("CHAR_LENGTH(stripped.body) <= %s")
        attachment_pos = small_where.find("attachments:")
        self.assertGreaterEqual(length_pos, 0)
        self.assertGreater(attachment_pos, length_pos)
        self.assertIn("CASE WHEN CHAR_LENGTH(stripped.body) <= %s THEN", small_where)
        self.assertEqual(small_vals, [1500])

    def test_document_max_chars_uses_sql_left_for_offset_and_before_id_queries(self):
        conn, cursor = self._mock_db(
            rows=[{"id": 42, "document": "truncated preview", "metadata": {}}]
        )
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document"}
        ):
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="documents",
                limit=30,
                offset=10,
                document_max_chars=1500,
                token="test",
            )

        self.assertTrue(result["success"])
        select_calls = [
            call for call in cursor.execute.call_args_list if "FROM memory_documents" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        sql, params = select_calls[0].args
        self.assertIn("LEFT(t.document::text, %s) AS document", sql)
        self.assertIn("LIMIT %s OFFSET %s", sql)
        self.assertEqual(params, [1500, 30, 10])

        conn2, cursor2 = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "needs_enrichment"}
        ):
            db.return_value.__enter__.return_value = conn2
            api.get_memories_endpoint(
                category="emails",
                limit=25,
                needs_enrichment="true",
                before_id=100,
                document_max_chars=500000,
                token="test",
            )

        select_calls2 = [
            call for call in cursor2.execute.call_args_list if "FROM memory_emails" in call.args[0]
        ]
        self.assertEqual(len(select_calls2), 1)
        sql2, params2 = select_calls2[0].args
        self.assertIn("LEFT(t.document::text, %s) AS document", sql2)
        self.assertIn("t.id < %s", sql2)
        self.assertIn("LOWER(COALESCE(t.needs_enrichment, 'false')) IN ('true', '1', 'yes')", sql2)
        self.assertEqual(params2, [500000, 100, 25])

    def test_document_max_chars_omitted_selects_full_document(self):
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document"}
        ):
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="documents",
                limit=30,
                offset=0,
                token="test",
            )

        select_calls = [
            call for call in cursor.execute.call_args_list if "FROM memory_documents" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        sql, params = select_calls[0].args
        self.assertIn("SELECT t.id, t.document,", sql)
        self.assertNotIn("LEFT(", sql)
        self.assertEqual(params, [30, 0])

    def test_document_max_chars_rejects_out_of_range_values_with_422(self):
        with patch.object(api, "get_db_connection") as db:
            for invalid in (0, -1, 500001):
                with self.subTest(document_max_chars=invalid):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.get_memories_endpoint(
                            category="documents",
                            limit=30,
                            document_max_chars=invalid,
                            token="test",
                        )
                    self.assertEqual(ctx.exception.status_code, 422)
        db.assert_not_called()

    def test_reflection_filters_sql_generation_and_before_id_pagination(self):
        conn, cursor = self._mock_db(
            rows=[{"id": 42, "document": "candidate", "metadata": {"project": "alpha"}}]
        )
        with patch.object(api, "get_db_connection") as db, patch.object(
            api,
            "existing_columns",
            return_value={"id", "document", "reflected", "source", "retention", "lifecycle_status"},
        ):
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="agent",
                limit=250,
                include_inactive=False,
                before_id=100,
                document_max_chars=1000,
                reflected="FALSE",
                exclude_source="reflection_worker",
                exclude_retention="ephemeral",
                token="test",
            )

        self.assertTrue(result["success"])
        self.assertEqual([item["id"] for item in result["memories"]], [42])
        select_calls = [
            call for call in cursor.execute.call_args_list if "FROM memory_agent" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        sql, params = select_calls[0].args
        self.assertIn("LEFT(t.document::text, %s) AS document", sql)
        self.assertIn("(t.reflected IS NULL OR LOWER(t.reflected) NOT IN ('true', '1'))", sql)
        self.assertIn("(t.source IS NULL OR t.source != %s)", sql)
        self.assertIn("(t.retention IS NULL OR t.retention != %s)", sql)
        self.assertIn("t.id < %s", sql)
        self.assertIn("ORDER BY t.id DESC LIMIT %s", sql)
        self.assertNotIn("OFFSET", sql.upper())
        self.assertEqual(params, [1000, "reflection_worker", "ephemeral", 100, 250])

    def test_reflected_true_and_source_filter_sql_generation(self):
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api,
            "existing_columns",
            return_value={"id", "document", "reflected", "source"},
        ):
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="agent",
                limit=50,
                offset=0,
                document_max_chars=1,
                reflected=" True ",
                source="reflection_worker",
                token="test",
            )

        self.assertTrue(result["success"])
        select_calls = [
            call for call in cursor.execute.call_args_list if "FROM memory_agent" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        sql, params = select_calls[0].args
        self.assertIn("LOWER(COALESCE(t.reflected, '')) IN ('true', '1')", sql)
        self.assertIn("t.source = %s", sql)
        self.assertEqual(params, [1, "reflection_worker", 50, 0])

    def test_reflection_filters_handle_missing_columns(self):
        # reflected=false, exclude_source, exclude_retention skip predicates when columns are missing
        conn, cursor = self._mock_db(rows=[{"id": 7, "document": "note", "metadata": {}}])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document"}
        ):
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="agent",
                limit=50,
                reflected="false",
                exclude_source="reflection_worker",
                exclude_retention="ephemeral",
                token="test",
            )

        self.assertTrue(result["success"])
        self.assertEqual([item["id"] for item in result["memories"]], [7])
        select_calls = [
            call for call in cursor.execute.call_args_list if "FROM memory_agent" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        sql, params = select_calls[0].args
        self.assertNotIn("WHERE", sql)
        self.assertEqual(params, [50, 0])

        # reflected=true returns empty without running SELECT when reflected column is missing
        conn2, cursor2 = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document"}
        ):
            db.return_value.__enter__.return_value = conn2
            result2 = api.get_memories_endpoint(
                category="agent",
                limit=50,
                reflected="true",
                token="test",
            )
        self.assertEqual(result2, {"success": True, "memories": []})
        self.assertFalse(
            any("FROM memory_agent" in call.args[0] for call in cursor2.execute.call_args_list)
        )

        # source=... returns empty without running SELECT when source column is missing
        conn3, cursor3 = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document"}
        ):
            db.return_value.__enter__.return_value = conn3
            result3 = api.get_memories_endpoint(
                category="agent",
                limit=50,
                source="reflection_worker",
                token="test",
            )
        self.assertEqual(result3, {"success": True, "memories": []})
        self.assertFalse(
            any("FROM memory_agent" in call.args[0] for call in cursor3.execute.call_args_list)
        )

    def test_needs_enrichment_filter_handles_missing_column(self):
        # Any non-None needs_enrichment value returns empty without querying the table
        for value in ("true", "True", "false"):
            with self.subTest(needs_enrichment=value):
                conn, cursor = self._mock_db(
                    rows=[{"id": 11, "document": "unflagged note", "metadata": {}}]
                )
                with patch.object(api, "get_db_connection") as db, patch.object(
                    api, "existing_columns", return_value={"id", "document"}
                ):
                    db.return_value.__enter__.return_value = conn
                    result = api.get_memories_endpoint(
                        category="agent",
                        limit=50,
                        needs_enrichment=value,
                        include_inactive=False,
                        before_id=100,
                        token="test",
                    )
                self.assertEqual(result, {"success": True, "memories": []})
                self.assertFalse(
                    any("FROM memory_agent" in call.args[0] for call in cursor.execute.call_args_list)
                )

        # Omitting needs_enrichment (None) still queries and returns rows normally on the same table
        conn_none, cursor_none = self._mock_db(
            rows=[{"id": 11, "document": "unflagged note", "metadata": {}}]
        )
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document"}
        ):
            db.return_value.__enter__.return_value = conn_none
            result_none = api.get_memories_endpoint(
                category="agent",
                limit=50,
                needs_enrichment=None,
                token="test",
            )
        self.assertTrue(result_none["success"])
        self.assertEqual([item["id"] for item in result_none["memories"]], [11])
        select_calls = [
            call
            for call in cursor_none.execute.call_args_list
            if "FROM memory_agent" in call.args[0]
        ]
        self.assertEqual(len(select_calls), 1)
        sql, params = select_calls[0].args
        self.assertNotIn("WHERE", sql)
        self.assertEqual(params, [50, 0])

    def test_reflected_rejects_invalid_values_with_422(self):
        with patch.object(api, "get_db_connection") as db:
            for invalid in ("yes", "1", "0", "", "  ", "invalid", True):
                with self.subTest(reflected=invalid):
                    with self.assertRaises(api.HTTPException) as ctx:
                        api.get_memories_endpoint(
                            category="agent",
                            limit=50,
                            reflected=invalid,
                            token="test",
                        )
                    self.assertEqual(ctx.exception.status_code, 422)
        db.assert_not_called()

    def test_ensure_vector_indexes_creates_agent_reflection_indexes(self):
        def run_bootstrap(agent_cols):
            executed_sql = []

            class BootstrapCursor:
                def __init__(self):
                    self._one = None
                    self._all = []

                def execute(self, query, params=None):
                    executed_sql.append((query, params))
                    normalized = " ".join(query.split())
                    if "SELECT to_regclass(%s)" in normalized and params == ("public.memory_agent",):
                        self._one = {"to_regclass": "memory_agent"}
                    elif "SELECT to_regclass(%s)" in normalized:
                        self._one = {"to_regclass": None}
                    elif "FROM information_schema.columns" in normalized:
                        self._all = [{"column_name": col} for col in sorted(agent_cols)]
                    elif "FROM pg_index i" in normalized:
                        self._one = None

                def fetchone(self):
                    return self._one

                def fetchall(self):
                    return list(self._all)

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

            api.schema_cache.clear()
            conn = MagicMock()
            conn.cursor.return_value = BootstrapCursor()
            with patch.object(api, "get_db_connection") as db:
                db.return_value.__enter__.return_value = conn
                api.ensure_vector_indexes()
            api.schema_cache.clear()
            return executed_sql

        with_cols = run_bootstrap({"id", "document", "reflected", "source"})
        unreflected_creates = [
            sql
            for sql, _ in with_cols
            if "CREATE INDEX CONCURRENTLY memory_agent_unreflected_id_idx ON memory_agent (id DESC) "
            "WHERE (reflected IS NULL OR LOWER(reflected) NOT IN ('true', '1'))" in sql
        ]
        source_creates = [
            sql
            for sql, _ in with_cols
            if "CREATE INDEX CONCURRENTLY memory_agent_source_id_idx ON memory_agent (source, id DESC)" in sql
        ]
        self.assertEqual(len(unreflected_creates), 1)
        self.assertEqual(len(source_creates), 1)

        without_cols = run_bootstrap({"id", "document"})
        self.assertFalse(
            any("memory_agent_unreflected_id_idx" in sql or "memory_agent_source_id_idx" in sql for sql, _ in without_cols)
        )


class EmailStrategySqlParityTests(unittest.TestCase):
    MAX_CHARS = 100

    @classmethod
    def _build_fixtures(cls) -> list[tuple[str, str]]:
        m = cls.MAX_CHARS
        return [
            ("empty", ""),
            ("whitespace_only", "   \n\t\r  "),
            ("short_normal", "Hello team, quick update on the deployment."),
            ("starts_and_ends_with_v", "\x0bvery valid email ending in v\x0b"),
            ("exact_boundary", "a" * m),
            ("over_boundary_by_one", "a" * (m + 1)),
            ("short_with_leading_trailing_ws", f"  \n\t {'b' * m} \r\n "),
            ("short_with_attachments_lower", "Please review. attachments: report.pdf"),
            ("short_with_attachments_upper", "Please review. ATTACHMENTS: report.pdf"),
            ("short_with_attachment_content_mixed", "See below.\nAttachment Content: invoice #42"),
            ("long_with_attachments", ("x" * (m + 20)) + "\nAttachments: deck.pptx"),
            ("long_without_attachments", "y" * (m + 50)),
            ("enrichment_v2_short_body", "Enrichment:\nCategory: email\nSummary: old\n\nShort original email."),
            ("enrichment_v2_long_body", "Enrichment:\nCategory: email\nSummary: old\n\n" + ("z" * (m + 10))),
            ("enrichment_v2_no_separator", "Enrichment:\nCategory: email\nSummary: orphaned without blank line"),
            ("enrichment_v2_blank_body", "Enrichment:\nCategory: email\nSummary: old\n\n   \n\t  "),
            ("enrichment_prefix_only", "Enrichment:"),
            ("enrichment_prefix_without_colon", "Enrichment"),
            ("enrichment_prefix_without_category_kept", "Enrichment:\nSummary: old\n\nBody must remain"),
            ("enrichment_v2_with_leading_ws_no_sep", "  \n\tEnrichment:\nCategory: email\nSummary: orphaned"),
            ("enrichment_v2_with_leading_ws_blank_body", "  \nEnrichment:\nCategory: email\nSummary: old\n\n  \t "),
            ("enrichment_v2_with_leading_ws_and_body", "  \nEnrichment:\nCategory: email\nSummary: old\n\nReal body"),
            ("summary_with_trailing_blank_body", "Subject: Hi\nSummary: old\n\n   \n\t "),
            (
                "enrichment_v2_attachment_only_in_header",
                "Enrichment:\nCategory: email\nAttachments: mentioned in header\n\nClean short body.",
            ),
            (
                "summary_with_newline_prefix_kept",
                "Header line\nSummary: prior summary\n\nActual short body",
            ),
            (
                "summary_with_body_prefix_kept",
                "Body: something Summary: prior summary\n\nActual short body",
            ),
            (
                "summary_with_subject_prefix_kept",
                "Subject: Re: Hi Summary: prior summary\n\n" + ("w" * (m + 5)),
            ),
            (
                "summary_without_valid_prefix_kept",
                "Plain intro Summary: not stripped\n\n" + ("k" * (m + 5)),
            ),
            (
                "summary_at_index_zero_kept",
                "Summary: starts at zero\n\nShort tail",
            ),
            (
                "summary_at_index_1999_kept",
                "Subject: " + ("p" * (1999 - len("Subject: "))) + "Summary: edge\n\nShort tail",
            ),
            (
                "summary_at_index_2000_kept",
                "Subject: " + ("p" * (2000 - len("Subject: "))) + "Summary: edge\n\nShort tail",
            ),
            (
                "summary_without_double_newline_kept",
                "Subject: Re: Hi\nSummary: no blank line after this",
            ),
            (
                "enrichment_without_category_and_summary_kept",
                "Enrichment:\nSubject: Hi\nSummary: no blank line",
            ),
            (
                "summary_with_attachment_kept",
                "Subject: Hi\nSummary: old\n\nBody text\nAttachments: spec.pdf",
            ),
        ]

    def test_v2_enrichment_stripping_and_summary_preservation(self):
        self.assertIn("LEFT(norm.norm_text, 21) = E'Enrichment:\\nCategory:'", api.EMAIL_STRIPPED_BODY_LATERAL_SQL)
        self.assertNotIn("Summary:", api.EMAIL_STRIPPED_BODY_LATERAL_SQL)
        self.assertIn("LEFT(t.document, 21) <> E'Enrichment:\\nCategory:'", api.EMAIL_NON_EMPTY_BODY_SQL)
        self.assertIn(
            f"LEFT(BTRIM(t.document, {api.EMAIL_TRIM_CHARS_SQL}), 21) <> E'Enrichment:\\nCategory:'",
            api.EMAIL_NON_EMPTY_BODY_SQL,
        )

        fixtures = dict(self._build_fixtures())
        self.assertEqual(
            enricher.strip_existing_enrichment(fixtures["enrichment_v2_short_body"]),
            "Short original email.",
        )
        self.assertEqual(
            enricher.strip_existing_enrichment(fixtures["enrichment_v2_no_separator"]),
            "",
        )
        self.assertEqual(
            enricher.strip_existing_enrichment(fixtures["enrichment_v2_blank_body"]),
            "",
        )
        self.assertEqual(
            enricher.strip_existing_enrichment(fixtures["enrichment_v2_with_leading_ws_and_body"]),
            "Real body",
        )
        self.assertEqual(
            enricher.strip_existing_enrichment(fixtures["enrichment_v2_attachment_only_in_header"]),
            "Clean short body.",
        )

        preserved_fixture_names = [
            "enrichment_prefix_only",
            "enrichment_prefix_without_category_kept",
            "summary_with_trailing_blank_body",
            "summary_with_newline_prefix_kept",
            "summary_with_body_prefix_kept",
            "summary_with_subject_prefix_kept",
            "summary_without_valid_prefix_kept",
            "summary_at_index_zero_kept",
            "summary_at_index_1999_kept",
            "summary_at_index_2000_kept",
            "summary_without_double_newline_kept",
            "enrichment_without_category_and_summary_kept",
            "summary_with_attachment_kept",
        ]
        for name in preserved_fixture_names:
            with self.subTest(fixture=name):
                self.assertEqual(
                    enricher.strip_existing_enrichment(fixtures[name]),
                    enricher.normalize_text(fixtures[name]),
                )

    def test_sql_predicate_matches_python_email_matches_strategy(self):
        conn = _try_pg_connection()
        if conn is None:
            self.skipTest("Local PostgreSQL instance not available for SQL parity verification")

        fixtures = self._build_fixtures()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TEMP TABLE memory_emails_parity (
                        id SERIAL PRIMARY KEY,
                        document TEXT NOT NULL,
                        needs_enrichment TEXT DEFAULT 'true'
                    )
                    """
                )
                name_by_id = {}
                for name, doc in fixtures:
                    cur.execute(
                        "INSERT INTO memory_emails_parity (document) VALUES (%s) RETURNING id",
                        (doc,),
                    )
                    row_id = cur.fetchone()["id"]
                    name_by_id[row_id] = (name, doc)

                # First verify stripped body parity directly.
                cur.execute(
                    f"""
                    SELECT t.id, stripped.body
                    FROM memory_emails_parity t
                    {api.EMAIL_STRIPPED_BODY_LATERAL_SQL}
                    ORDER BY t.id
                    """
                )
                for row in cur.fetchall():
                    name, doc = name_by_id[row["id"]]
                    expected_body = enricher.normalize_text(enricher.strip_existing_enrichment(doc))
                    self.assertEqual(
                        row["body"],
                        expected_body,
                        f"Stripped body mismatch on fixture '{name}'",
                    )

                # Now verify match decisions across all strategy modes and attachment flags.
                strategies = ["all", "", "small_only", "large_only", "no_attachments", "off", "unknown"]
                for strategy in strategies:
                    for require_no_attachments in (True, False):
                        with self.subTest(
                            strategy=strategy,
                            require_no_attachments=require_no_attachments,
                        ):
                            join_sql, where_clauses, where_vals = api.build_email_strategy_sql(
                                strategy,
                                email_max_chars=self.MAX_CHARS,
                                email_require_no_attachments=require_no_attachments,
                            )
                            where_sql = f"WHERE {' AND '.join(where_clauses)}"
                            cur.execute(
                                f"""
                                SELECT t.id
                                FROM memory_emails_parity t
                                {join_sql}
                                {where_sql}
                                ORDER BY t.id
                                """,
                                where_vals,
                            )
                            sql_matched_ids = {row["id"] for row in cur.fetchall()}

                            settings = {
                                "email_strategy": strategy,
                                "email_max_chars": self.MAX_CHARS,
                                "email_require_no_attachments": require_no_attachments,
                            }
                            py_matched_ids = {
                                row_id
                                for row_id, (_, doc) in name_by_id.items()
                                if enricher.email_matches_strategy(doc, {}, settings)
                            }

                            self.assertEqual(
                                sql_matched_ids,
                                py_matched_ids,
                                f"Parity mismatch for strategy={strategy!r}, "
                                f"require_no_attachments={require_no_attachments}: "
                                f"sql_only={[name_by_id[i][0] for i in sql_matched_ids - py_matched_ids]}, "
                                f"py_only={[name_by_id[i][0] for i in py_matched_ids - sql_matched_ids]}",
                            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

from contextlib import contextmanager
import copy
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("api_null_metadata_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class FakeNullMetadataDB:
    """In-memory DB harness capturing exact bound SQL values and DDL columns."""

    def __init__(self, tables: dict[str, dict[int, dict]] | None = None):
        self.tables = copy.deepcopy(tables or {})
        self.columns: dict[str, set[str]] = {}
        for table_name, rows in self.tables.items():
            cols = {"id", "document", "embedding", "created_at", "updated_at"}
            for row in rows.values():
                cols.update(row.keys())
            self.columns[table_name] = cols
        self.next_id = 100
        self.statements: list[tuple[str, list]] = []

    @contextmanager
    def connection(self):
        conn = _FakeConnection(self)
        yield conn

    def ensure_table(self, conn, category: str, metadata: dict):
        table_name = api.table_for(category)
        self.tables.setdefault(table_name, {})
        cols = self.columns.setdefault(
            table_name,
            set(api.BASE_TABLE_COLUMNS) | set(api.CONTROL_COLUMNS.keys()),
        )
        for key in (metadata or {}).keys():
            safe_key = api.safe_metadata_key(key)
            if safe_key:
                cols.add(safe_key)
        conn.commit()


class _FakeConnection:
    def __init__(self, db: FakeNullMetadataDB):
        self.db = db

    def cursor(self):
        return _FakeCursor(self.db)

    def commit(self):
        pass

    def rollback(self):
        pass


class _FakeCursor:
    def __init__(self, db: FakeNullMetadataDB):
        self.db = db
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
        self.db.statements.append((normalized, values))
        self.rowcount = 0
        self._result = None
        self._results = []

        if normalized.startswith("SET LOCAL "):
            return

        if normalized.startswith("CREATE TABLE IF NOT EXISTS "):
            table_name = normalized.split()[5]
            self.db.tables.setdefault(table_name, {})
            self.db.columns.setdefault(table_name, {"id", "document", "embedding", "created_at", "updated_at"})
            return

        if normalized.startswith("ALTER TABLE "):
            parts = normalized.split()
            table_name = parts[2]
            col_name = parts[8]
            self.db.columns.setdefault(table_name, set()).add(col_name)
            return

        if normalized.startswith("SELECT to_regclass"):
            table_name = values[0]
            exists = table_name if table_name in self.db.tables else None
            self._result = {"to_regclass": exists}
            return

        if normalized.startswith("SELECT column_name FROM information_schema.columns"):
            table_name = values[0]
            cols = sorted(self.db.columns.get(table_name, set()))
            self._results = [{"column_name": col} for col in cols]
            return

        if "FROM pg_proc" in normalized:
            return

        if normalized.startswith("SELECT ") and " FROM " in normalized and " WHERE id = %s" in normalized:
            select_part = normalized[len("SELECT "):normalized.index(" FROM ")]
            cols = [c.strip() for c in select_part.split(",")]
            after_from = normalized[normalized.index(" FROM ") + len(" FROM "):]
            table_name = after_from.split(" WHERE ", 1)[0].strip()
            row_id = values[0]
            row = self.db.tables.get(table_name, {}).get(row_id)
            if row is not None:
                self._result = {col: row.get(col) for col in cols}
                self.rowcount = 1
            return

        if normalized.startswith("INSERT INTO "):
            table_name = normalized.split()[2]
            col_str = normalized.split("(", 1)[1].split(")", 1)[0]
            columns = [c.strip() for c in col_str.split(",")]
            row = dict(zip(columns, values))
            new_id = self.db.next_id
            self.db.next_id += 1
            row["id"] = new_id
            self.db.tables.setdefault(table_name, {})[new_id] = row
            self.rowcount = 1
            self._result = {"id": new_id}
            return

        if normalized.startswith("UPDATE "):
            table_name = normalized.split()[1]
            set_part = normalized.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
            columns = [clause.split(" = ")[0].strip() for clause in set_part.split(",")]
            row_id = values[-1]
            table = self.db.tables.get(table_name, {})
            if row_id in table:
                for col, val in zip(columns, values[:-1]):
                    table[row_id][col] = val
                self.rowcount = 1
            return

        raise AssertionError(f"Unexpected SQL: {normalized}")

    def fetchone(self):
        return self._result

    def fetchall(self):
        return self._results


class NullMetadataTests(unittest.TestCase):
    def test_normalize_metadata_value_preserves_none_and_non_null_scalars(self):
        self.assertIsNone(api.normalize_metadata_value(None))
        self.assertEqual(api.normalize_metadata_value("owner/my-app"), "owner/my-app")
        self.assertEqual(api.normalize_metadata_value("bad\x00value"), "badvalue")
        self.assertEqual(api.normalize_metadata_value(""), "")
        self.assertEqual(api.normalize_metadata_value(42), "42")
        self.assertEqual(api.normalize_metadata_value(0.75), "0.75")
        self.assertEqual(api.normalize_metadata_value(True), "True")
        self.assertEqual(api.normalize_metadata_value(False), "False")

    def test_remember_binds_python_none_creates_nullable_column_and_omits_none_from_response(self):
        db = FakeNullMetadataDB()
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "invalidate_search_cache"),
        ):
            api._invalidate_schema_cache("memory_agent")
            result = api.remember(
                api.MemoryCreate(
                    content="Repository-scoped note",
                    category="agent",
                    metadata={
                        "project": None,
                        "repo": "owner/my-app",
                        "priority": 3,
                        "verified": True,
                    },
                ),
                token="test",
            )

        self.assertTrue(result["success"])
        self.assertIn("project", db.columns["memory_agent"])
        self.assertIn("repo", db.columns["memory_agent"])
        # Verify DDL created nullable TEXT column for explicit null metadata key
        alter_statements = [sql for sql, _ in db.statements if sql.startswith("ALTER TABLE memory_agent ADD COLUMN")]
        self.assertTrue(any("project TEXT" in sql for sql in alter_statements))

        stored_id = result["memory"]["id"]
        stored_row = db.tables["memory_agent"][stored_id]
        self.assertIsNone(stored_row["project"])
        self.assertEqual(stored_row["repo"], "owner/my-app")
        self.assertEqual(stored_row["priority"], "3")
        self.assertEqual(stored_row["verified"], "True")

        # Response metadata omits None keys to match metadata_projection_for_columns
        self.assertEqual(
            result["memory"]["metadata"],
            {"repo": "owner/my-app", "priority": 3, "verified": True},
        )
        self.assertNotIn("project", result["memory"]["metadata"])

    def test_update_binds_python_none_when_clearing_metadata_field(self):
        db = FakeNullMetadataDB(
            tables={
                "memory_agent": {
                    10: {
                        "id": 10,
                        "document": "Existing note",
                        "project": "old-project",
                        "file_path": "src/old.py",
                        "repo": "owner/my-app",
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            result = api.update(
                api.MemoryUpdate(
                    id="10",
                    category="agent",
                    metadata={"project": None, "file_path": None, "tag": "cleaned"},
                ),
                token="test",
            )

        self.assertEqual(result, {"success": True, "embedding_queued": False})
        row = db.tables["memory_agent"][10]
        self.assertIsNone(row["project"])
        self.assertIsNone(row["file_path"])
        self.assertEqual(row["tag"], "cleaned")
        self.assertEqual(row["repo"], "owner/my-app")

    def test_update_related_to_clears_sets_and_preserves_links(self):
        db = FakeNullMetadataDB(
            tables={
                "memory_agent": {
                    10: {
                        "id": 10,
                        "document": "Linked note",
                        "related_to": '["agent/1", "emails/2"]',
                    }
                }
            }
        )
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            # Omitting related_to leaves existing stored links untouched.
            omit_result = api.update(
                api.MemoryUpdate(
                    id="10",
                    category="agent",
                    metadata={"tag": "untouched"},
                ),
                token="test",
            )
            self.assertEqual(omit_result, {"success": True, "embedding_queued": False})
            self.assertEqual(db.tables["memory_agent"][10]["related_to"], '["agent/1", "emails/2"]')
            self.assertEqual(db.tables["memory_agent"][10]["tag"], "untouched")

            # Explicit empty related_to clears stored column to SQL NULL and overrides stale metadata aliases.
            clear_result = api.update(
                api.MemoryUpdate(
                    id="10",
                    category="agent",
                    metadata={
                        "related_to": '["stale/1"]',
                        "Related-To": '["stale/2"]',
                        "tag": "cleared",
                    },
                    related_to=[],
                ),
                token="test",
            )
            self.assertEqual(clear_result, {"success": True, "embedding_queued": False})
            self.assertIsNone(db.tables["memory_agent"][10]["related_to"])
            self.assertEqual(db.tables["memory_agent"][10]["tag"], "cleared")

            # Non-empty related_to stores JSON list and overrides stale metadata aliases.
            set_result = api.update(
                api.MemoryUpdate(
                    id="10",
                    category="agent",
                    metadata={"Related-To": '["stale/3"]'},
                    related_to=["agent/42", "emails/9"],
                ),
                token="test",
            )
            self.assertEqual(set_result, {"success": True, "embedding_queued": False})
            self.assertEqual(db.tables["memory_agent"][10]["related_to"], '["agent/42", "emails/9"]')

    def test_supersede_binds_python_none_for_previous_and_new_metadata_and_omits_none_from_response(self):
        db = FakeNullMetadataDB(
            tables={
                "memory_agent": {
                    20: {
                        "id": 20,
                        "document": "Old decision",
                        "project": "legacy-project",
                        "file_path": "docs/old.md",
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
                    previous_id="20",
                    previous_category="agent",
                    category="agent",
                    content="New decision",
                    metadata={"project": None, "repo": "owner/my-app", "file_path": None},
                    previous_metadata={"lifecycle_status": "archived", "file_path": None},
                    inherit_project_scope=False,
                ),
                token="test",
            )

        self.assertTrue(result["success"])
        prev_row = db.tables["memory_agent"][20]
        self.assertEqual(prev_row["lifecycle_status"], "archived")
        self.assertIsNone(prev_row["file_path"])

        new_id = result["memory"]["id"]
        new_row = db.tables["memory_agent"][new_id]
        self.assertIsNone(new_row["project"])
        self.assertIsNone(new_row["file_path"])
        self.assertEqual(new_row["repo"], "owner/my-app")

        # Response metadata omits None keys
        self.assertNotIn("project", result["memory"]["metadata"])
        self.assertNotIn("file_path", result["memory"]["metadata"])
        self.assertEqual(result["memory"]["metadata"]["repo"], "owner/my-app")
        self.assertEqual(result["memory"]["metadata"]["supersedes_id"], "20")

    def test_null_metadata_sql_filters_and_project_coalesce_fallback(self):
        cols = {"project", "repo", "repository", "enrichment_project", "file_path"}

        # Verify generated PostgreSQL WHERE clauses from build_metadata_where
        proj_sql, proj_vals = api.build_metadata_where(None, None, cols, project="my-app")
        self.assertIn("coalesce(NULLIF(btrim(t.project), ''), NULLIF(btrim(t.repo), '')", proj_sql)
        self.assertEqual(proj_vals, ["my-app"])

        is_null_sql, is_null_vals = api.build_metadata_where({"project": None}, None, cols)
        self.assertEqual(is_null_sql, "WHERE t.project IS NULL")
        self.assertEqual(is_null_vals, [])

        not_null_sql, not_null_vals = api.build_metadata_where(
            None,
            [SimpleNamespace(key="project", op="!=", value=None)],
            cols,
        )
        self.assertEqual(not_null_sql, "WHERE t.project IS DISTINCT FROM %s")
        self.assertEqual(not_null_vals, [None])

        # Verify real SQL behavior on rows written via /remember and cleared via /update
        db = FakeNullMetadataDB()
        with (
            patch.object(api, "get_db_connection", side_effect=db.connection),
            patch.object(api, "_ensure_table", side_effect=db.ensure_table),
            patch.object(api, "invalidate_search_cache"),
        ):
            r1 = api.remember(
                api.MemoryCreate(
                    content="Null project with repo fallback",
                    category="agent",
                    metadata={"project": None, "repo": "owner/my-app"},
                ),
                token="test",
            )
            r2 = api.remember(
                api.MemoryCreate(
                    content="Explicit project to be cleared",
                    category="agent",
                    metadata={"project": "other-app", "repo": "owner/my-app"},
                ),
                token="test",
            )
            r3 = api.remember(
                api.MemoryCreate(
                    content="Different project",
                    category="agent",
                    metadata={"project": "other-app", "repo": "owner/other-app"},
                ),
                token="test",
            )
            api.update(
                api.MemoryUpdate(
                    id=str(r2["memory"]["id"]),
                    category="agent",
                    metadata={"project": None},
                ),
                token="test",
            )

        # Load persisted bound values into SQLite and execute COALESCE / IS NULL / IS NOT NULL
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, project TEXT, repo TEXT)")
        for row_id, row in db.tables["memory_agent"].items():
            conn.execute("INSERT INTO t (id, project, repo) VALUES (?, ?, ?)", (row_id, row.get("project"), row.get("repo")))

        id1, id2, id3 = r1["memory"]["id"], r2["memory"]["id"], r3["memory"]["id"]

        # COALESCE(NULLIF(trim(project), ''), NULLIF(trim(repo), '')) falls back to repo when project is SQL NULL
        coalesced = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM t WHERE lower(COALESCE(NULLIF(trim(project), ''), NULLIF(trim(repo), ''))) = lower(?)",
                ("owner/my-app",),
            ).fetchall()
        ]
        self.assertEqual(sorted(coalesced), sorted([id1, id2]))

        # IS NULL matches rows written or cleared with None
        null_ids = [row[0] for row in conn.execute("SELECT id FROM t WHERE project IS NULL").fetchall()]
        self.assertEqual(sorted(null_ids), sorted([id1, id2]))

        # IS DISTINCT FROM NULL (IS NOT NULL) excludes rows written or cleared with None
        non_null_ids = [row[0] for row in conn.execute("SELECT id FROM t WHERE project IS NOT NULL").fetchall()]
        self.assertEqual(non_null_ids, [id3])
        conn.close()

    def test_build_metadata_where_project_semantics_and_shared_helper_parity(self):
        full_cols = {"project", "repo", "repository", "enrichment_project"}
        basename_expr, full_expr = api.project_key_expressions_sql(full_cols, alias="t")
        rhs = f"md5({api._project_key_sql('lower(%s)')})"

        # Slashless input uses basename expression with regexp_replace and separator/& folding
        for raw_project in ("my-app", "My App", "Feed & Go", "  My_App.v2  "):
            sql, vals = api.build_metadata_where(None, None, full_cols, project=raw_project)
            self.assertEqual(sql, f"WHERE {basename_expr} = {rhs}")
            self.assertEqual(vals, [raw_project])
            self.assertIn("regexp_replace(", sql)
            self.assertIn("replace(", sql)
            self.assertIn("translate(", sql)

        # Qualified owner/repo input uses full-path expression without regexp_replace
        for qualified in ("sgerner/memory-hub", "Acme/Feed & Go", "Owner/My_Repo.Name"):
            sql, vals = api.build_metadata_where(None, None, full_cols, project=qualified)
            self.assertEqual(sql, f"WHERE {full_expr} = {rhs}")
            self.assertEqual(vals, [qualified])
            self.assertNotIn("regexp_replace(", sql)

        # Fallback column subsets preserve precedence order: project -> repo -> repository -> enrichment_project
        subset_cols = {"enrichment_project", "repository"}
        sub_basename, sub_full = api.project_key_expressions_sql(subset_cols, alias="t")
        self.assertIn(
            "coalesce(NULLIF(btrim(t.repository), ''), NULLIF(btrim(t.enrichment_project), ''))",
            sub_basename,
        )
        self.assertEqual(
            api.build_metadata_where(None, None, subset_cols, project="demo"),
            (f"WHERE {sub_basename} = {rhs}", ["demo"]),
        )
        self.assertEqual(
            api.build_metadata_where(None, None, subset_cols, project="org/demo"),
            (f"WHERE {sub_full} = {rhs}", ["org/demo"]),
        )

        # Empty scope column set fails closed
        self.assertEqual(
            api.build_metadata_where(None, None, {"id", "document"}, project="demo"),
            ("WHERE FALSE", []),
        )


if __name__ == "__main__":
    unittest.main()

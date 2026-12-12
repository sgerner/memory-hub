import contextlib
import importlib.util
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test-token")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_list_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class SyntheticMemoryDB:
    """In-memory synthetic PostgreSQL stub for testing GET /memories/{category}."""

    def __init__(self, tables: dict[str, list[dict]], columns: dict[str, set[str]] | None = None):
        self.tables = tables
        self.columns = columns or {}
        self.executed_queries: list[tuple[str, list]] = []

    def cursor(self):
        return SyntheticCursor(self)

    @contextlib.contextmanager
    def connection(self):
        yield self


class SyntheticCursor:
    def __init__(self, db: SyntheticMemoryDB):
        self.db = db
        self._results: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query: str, params=None):
        params_list = list(params) if params is not None else []
        self.db.executed_queries.append((query, params_list))

        if "SELECT to_regclass" in query:
            table_name = params_list[0]
            self._results = [{"to_regclass": table_name if table_name in self.db.tables else None}]
            return

        if "FROM information_schema.columns" in query:
            table_name = params_list[0]
            cols = self.db.columns.get(table_name)
            if cols is None:
                cols = set()
                for row in self.db.tables.get(table_name, []):
                    cols.update(row.keys())
            if "column_name='lifecycle_status'" in query:
                self._results = [{"column_name": "lifecycle_status"}] if "lifecycle_status" in cols else []
            elif "column_name='needs_enrichment'" in query:
                self._results = [{"column_name": "needs_enrichment"}] if "needs_enrichment" in cols else []
            else:
                self._results = [{"column_name": col} for col in sorted(cols)]
            return

        match = re.search(r"FROM\s+([a-z0-9_]+)\s+t", query)
        assert match, f"Unexpected query: {query}"
        table_name = match.group(1)
        rows = list(self.db.tables.get(table_name, []))
        idx = 0

        if "LOWER(t.needs_enrichment) = LOWER(%s)" in query:
            expected = str(params_list[idx]).lower()
            idx += 1
            rows = [r for r in rows if str(r.get("needs_enrichment", "")).lower() == expected]

        if "t.lifecycle_status IS NULL" in query:
            rows = [
                r for r in rows
                if r.get("lifecycle_status") in (None, "", "active")
            ]

        if "t.id < %s" in query:
            before_id = int(params_list[idx])
            idx += 1
            rows = [r for r in rows if int(r["id"]) < before_id]

        rows.sort(key=lambda r: int(r["id"]), reverse=True)

        limit = int(params_list[idx])
        idx += 1
        offset = int(params_list[idx]) if "OFFSET %s" in query else 0
        sliced = rows[offset : offset + limit]

        excluded = {"id", "document", "embedding", *api.INTERNAL_METADATA_KEYS}
        self._results = [
            {
                "id": r["id"],
                "document": r["document"],
                "metadata": {k: v for k, v in r.items() if k not in excluded},
            }
            for r in sliced
        ]

    def fetchone(self):
        return self._results[0] if self._results else None

    def fetchall(self):
        return list(self._results)


class ListMemoriesPaginationTests(unittest.TestCase):
    def setUp(self):
        self.headers = {"Authorization": f"Bearer {api.AUTH_TOKEN}"}
        self.client = TestClient(api.app)

    def _make_mixed_db(self):
        agent_table = api.table_for("agent")
        return SyntheticMemoryDB(
            tables={
                agent_table: [
                    {"id": 1, "document": "oldest active", "lifecycle_status": "active", "embedding": [0.1], "embedding_status": "done"},
                    {"id": 2, "document": "archived row", "lifecycle_status": "archived"},
                    {"id": 3, "document": "null lifecycle active", "lifecycle_status": None},
                    {"id": 4, "document": "forgotten row", "lifecycle_status": "forgotten"},
                    {"id": 5, "document": "missing lifecycle active"},
                    {"id": 6, "document": "newest active", "lifecycle_status": "active"},
                ]
            },
            columns={agent_table: {"id", "document", "lifecycle_status", "embedding", "embedding_status"}},
        )

    def test_include_inactive_false_filters_in_sql_and_returns_full_active_page(self):
        db = self._make_mixed_db()
        with patch.object(api, "get_db_connection", db.connection):
            resp = self.client.get(
                "/memories/agent?limit=2&include_inactive=false",
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual([m["id"] for m in body["memories"]], [6, 5])
        self.assertTrue(body["has_more"])
        self.assertEqual(body["next_cursor"], 5)

        # Verify SQL filtered lifecycle_status before LIMIT
        select_query, select_params = db.executed_queries[-1]
        self.assertIn("t.lifecycle_status IS NULL", select_query)
        self.assertEqual(select_params[-2], 3)  # limit + 1

    def test_include_inactive_defaults_true_for_backward_compatibility(self):
        db = self._make_mixed_db()
        with patch.object(api, "get_db_connection", db.connection):
            resp = self.client.get("/memories/agent?limit=3", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual([m["id"] for m in body["memories"]], [6, 5, 4])
        self.assertTrue(body["has_more"])
        self.assertEqual(body["next_cursor"], 4)

    def test_keyset_pagination_stable_under_concurrent_insert(self):
        db = self._make_mixed_db()
        with patch.object(api, "get_db_connection", db.connection):
            page1 = self.client.get(
                "/memories/agent?limit=2&include_inactive=false",
                headers=self.headers,
            ).json()
            self.assertEqual([m["id"] for m in page1["memories"]], [6, 5])
            self.assertTrue(page1["has_more"])
            cursor1 = page1["next_cursor"]
            self.assertEqual(cursor1, 5)

            # Concurrent insert of a newer active memory between page requests
            db.tables[api.table_for("agent")].append(
                {"id": 7, "document": "concurrent insert", "lifecycle_status": "active"}
            )

            page2 = self.client.get(
                f"/memories/agent?limit=2&include_inactive=false&before_id={cursor1}",
                headers=self.headers,
            ).json()
            self.assertEqual([m["id"] for m in page2["memories"]], [3, 1])
            self.assertFalse(page2["has_more"])
            self.assertIsNone(page2["next_cursor"])

        all_ids = [m["id"] for m in page1["memories"]] + [m["id"] for m in page2["memories"]]
        self.assertEqual(all_ids, [6, 5, 3, 1])

    def test_offset_pagination_remains_backward_compatible(self):
        db = self._make_mixed_db()
        with patch.object(api, "get_db_connection", db.connection):
            resp = self.client.get(
                "/memories/agent?limit=2&offset=2&include_inactive=false",
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual([m["id"] for m in body["memories"]], [3, 1])
        self.assertFalse(body["has_more"])
        self.assertIsNone(body["next_cursor"])

    def test_before_id_with_nonzero_offset_returns_422(self):
        db = self._make_mixed_db()
        with patch.object(api, "get_db_connection", db.connection):
            resp = self.client.get(
                "/memories/agent?limit=2&before_id=5&offset=10",
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 422)

    def test_table_without_lifecycle_column_treats_all_rows_as_active(self):
        code_table = api.table_for("code")
        db = SyntheticMemoryDB(
            tables={
                code_table: [
                    {"id": 10, "document": "alpha"},
                    {"id": 11, "document": "beta"},
                ]
            },
            columns={code_table: {"id", "document"}},
        )
        with patch.object(api, "get_db_connection", db.connection):
            resp = self.client.get(
                "/memories/code?limit=1&include_inactive=false",
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual([m["id"] for m in body["memories"]], [11])
        self.assertTrue(body["has_more"])
        self.assertEqual(body["next_cursor"], 11)

    def test_missing_table_returns_empty_with_pagination_fields(self):
        db = SyntheticMemoryDB(tables={})
        with patch.object(api, "get_db_connection", db.connection):
            resp = self.client.get("/memories/agent?limit=10", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {"success": True, "memories": [], "has_more": False, "next_cursor": None},
        )


if __name__ == "__main__":
    unittest.main()

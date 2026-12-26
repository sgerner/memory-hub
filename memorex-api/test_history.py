from contextlib import contextmanager
import copy
import importlib.util
import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

import psycopg2
from fastapi.testclient import TestClient

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("api_history_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class FakeHistoryDB:
    """In-memory transactional store compatible with FakeTransactionalDB for history queries."""

    def __init__(
        self,
        tables: dict[str, dict[int, dict]],
        *,
        fail_on_select_count: int | None = None,
    ):
        self.committed_tables = copy.deepcopy(tables)
        self.connections: list["FakeHistoryConnection"] = []
        self.fail_on_select_count = fail_on_select_count
        self._select_calls = 0

    @contextmanager
    def connection(self):
        conn = FakeHistoryConnection(self)
        self.connections.append(conn)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    @property
    def all_statements(self) -> list[tuple[str, list]]:
        stmts: list[tuple[str, list]] = []
        for conn in self.connections:
            stmts.extend(conn.statements)
        return stmts


class FakeHistoryConnection:
    def __init__(self, db: FakeHistoryDB):
        self.db = db
        self.working_tables = copy.deepcopy(db.committed_tables)
        self.statements: list[tuple[str, list]] = []
        self.commit_count = 0
        self.rollback_count = 0

    def cursor(self):
        return FakeHistoryCursor(self)

    def commit(self):
        self.commit_count += 1

    def rollback(self):
        self.rollback_count += 1


class FakeHistoryCursor:
    _POINT_SELECT_RE = re.compile(
        r"^SELECT id, SUBSTRING\(COALESCE\(document, ''\) FROM 1 FOR %s\) AS document, .+ "
        r"FROM ([a-z0-9_]+) t WHERE id = %s LIMIT 1$"
    )

    def __init__(self, conn: FakeHistoryConnection):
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

        if normalized == "SET LOCAL statement_timeout = '4s'":
            return

        if normalized.startswith("SELECT to_regclass"):
            table_name = values[0]
            exists = table_name if table_name in self.conn.working_tables else None
            self._result = {"to_regclass": exists}
            return

        if normalized.startswith("SELECT column_name FROM information_schema.columns"):
            table_name = values[0]
            table = self.conn.working_tables.get(table_name, {})
            cols: set[str] = {"id", "document"}
            for row in table.values():
                cols.update(row.keys())
            self._results = [{"column_name": col} for col in sorted(cols)]
            return

        match = self._POINT_SELECT_RE.match(normalized)
        if match:
            self.conn.db._select_calls += 1
            if (
                self.conn.db.fail_on_select_count is not None
                and self.conn.db._select_calls >= self.conn.db.fail_on_select_count
            ):
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
            table_name = match.group(1)
            doc_limit, row_id = values[0], values[1]
            table = self.conn.working_tables.get(table_name, {})
            row = table.get(row_id)
            if row is None:
                self._result = None
                self.rowcount = 0
                return
            raw_doc = row.get("document") or ""
            metadata = {
                k: v
                for k, v in row.items()
                if k not in {"id", "document", "document_tsv", "embedding", *api.INTERNAL_METADATA_KEYS}
                and v is not None
            }
            self._result = {
                "id": row["id"],
                "document": raw_doc[:doc_limit],
                "metadata": metadata,
            }
            self.rowcount = 1
            return

        raise AssertionError(f"Unexpected SQL: {normalized}")

    def fetchone(self):
        return self._result

    def fetchall(self):
        return list(self._results)


class MemoryHistoryEndpointTests(unittest.TestCase):
    def setUp(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()
            api.lexical_index_mode_cache.clear()

    def _run_history(self, db: FakeHistoryDB, *args, **kwargs):
        with patch.object(api, "get_db_connection", side_effect=db.connection):
            return api.get_memory_history_endpoint(*args, token="test", **kwargs)

    def test_same_category_multi_hop_chain_uses_single_connection_and_single_regclass(self):
        rows: dict[int, dict] = {}
        depth = 10
        for i in range(1, depth + 2):
            row: dict = {
                "id": i,
                "document": f"revision {i} " + ("x" * 600),
                "lifecycle_status": "active" if i == depth + 1 else "archived",
                "recorded_at": f"2026-01-{i:02d}T00:00:00Z",
            }
            if i > 1:
                row["supersedes_category"] = "agent"
                row["supersedes_id"] = str(i - 1)
            if i < depth + 1:
                row["superseded_by_category"] = "agent"
                row["superseded_by_id"] = str(i + 1)
            rows[i] = row

        db = FakeHistoryDB(tables={"memory_agent": rows})
        result = self._run_history(db, "agent", "6", max_hops=20, document_limit=64)

        self.assertTrue(result["success"])
        self.assertEqual([item["id"] for item in result["items"]], [str(i) for i in range(1, depth + 2)])
        self.assertEqual(result["requested"], {"category": "agent", "id": "6"})
        self.assertEqual(result["requested_index"], 5)
        self.assertEqual(result["count"], depth + 1)
        self.assertFalse(result["truncated"])
        self.assertFalse(result["broken_link"])
        for item in result["items"]:
            self.assertLessEqual(len(item["document"]), 64)

        # Exactly 1 pooled connection checkout and 1 to_regclass probe for the touched table
        self.assertEqual(len(db.connections), 1)
        regclass_calls = [sql for sql, _ in db.all_statements if sql.startswith("SELECT to_regclass")]
        self.assertEqual(len(regclass_calls), 1)
        timeout_calls = [sql for sql, _ in db.all_statements if sql == "SET LOCAL statement_timeout = '4s'"]
        self.assertEqual(len(timeout_calls), 1)

    def test_cross_category_chain_probes_each_table_once_and_includes_inactive_and_ephemeral(self):
        db = FakeHistoryDB(
            tables={
                "memory_documents": {
                    1: {
                        "id": 1,
                        "document": "v1 expired ephemeral",
                        "lifecycle_status": "archived",
                        "retention": "ephemeral",
                        "created_at": "1000000000",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    }
                },
                "memory_agent": {
                    2: {
                        "id": 2,
                        "document": "v2 forgotten",
                        "lifecycle_status": "forgotten",
                        "supersedes_category": "documents",
                        "supersedes_id": "1",
                        "superseded_by_category": "code",
                        "superseded_by_id": "3",
                    },
                    4: {
                        "id": 4,
                        "document": "v4 active head",
                        "lifecycle_status": "active",
                        "supersedes_category": "code",
                        "supersedes_id": "3",
                    },
                },
                "memory_code": {
                    3: {
                        "id": 3,
                        "document": "v3 superseded",
                        "lifecycle_status": "superseded",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "4",
                    }
                },
            }
        )

        result = self._run_history(db, "agent", "2")
        self.assertEqual(
            [(item["category"], item["id"]) for item in result["items"]],
            [("documents", "1"), ("agent", "2"), ("code", "3"), ("agent", "4")],
        )
        self.assertEqual(result["requested_index"], 1)
        self.assertFalse(result["truncated"])
        self.assertFalse(result["broken_link"])

        self.assertEqual(len(db.connections), 1)
        regclass_tables = [
            params[0] for sql, params in db.all_statements if sql.startswith("SELECT to_regclass")
        ]
        # 3 distinct category tables touched (memory_agent touched twice, probed once)
        self.assertEqual(len(regclass_tables), 3)
        self.assertEqual(set(regclass_tables), {"memory_agent", "memory_code", "memory_documents"})

    def test_include_start_false_with_link_hints_skips_start_fetch(self):
        db = FakeHistoryDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "code",
                        "superseded_by_id": "2",
                    },
                    3: {
                        "id": 3,
                        "document": "v3",
                        "lifecycle_status": "active",
                        "supersedes_category": "code",
                        "supersedes_id": "2",
                    },
                },
                "memory_code": {
                    2: {
                        "id": 2,
                        "document": "v2 start",
                        "lifecycle_status": "archived",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "3",
                    }
                },
            }
        )

        result = self._run_history(
            db,
            "code",
            "2",
            include_start=False,
            supersedes_category="agent",
            supersedes_id="1",
            superseded_by_category="agent",
            superseded_by_id="3",
        )
        self.assertEqual(
            [(item["category"], item["id"]) for item in result["items"]],
            [("agent", "1"), ("agent", "3")],
        )
        self.assertEqual(result["requested"], {"category": "code", "id": "2"})
        self.assertEqual(result["requested_index"], 1)
        self.assertEqual(result["count"], 2)
        self.assertFalse(result["truncated"])
        self.assertFalse(result["broken_link"])
        # memory_code table was never even probed!
        regclass_tables = [
            params[0] for sql, params in db.all_statements if sql.startswith("SELECT to_regclass")
        ]
        self.assertEqual(regclass_tables, ["memory_agent"])

    def test_include_start_false_without_link_hints_fetches_start_and_omits_it(self):
        db = FakeHistoryDB(
            tables={
                "memory_agent": {
                    1: {"id": 1, "document": "v1", "superseded_by_category": "agent", "superseded_by_id": "2"},
                    2: {
                        "id": 2,
                        "document": "v2",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "3",
                    },
                    3: {"id": 3, "document": "v3", "supersedes_category": "agent", "supersedes_id": "2"},
                }
            }
        )
        result = self._run_history(db, "agent", "2", include_start=False)
        self.assertEqual([item["id"] for item in result["items"]], ["1", "3"])
        self.assertEqual(result["requested_index"], 1)

    def test_forward_first_budget_limits(self):
        db = FakeHistoryDB(
            tables={
                "memory_agent": {
                    1: {"id": 1, "document": "h1", "superseded_by_category": "agent", "superseded_by_id": "2"},
                    2: {
                        "id": 2,
                        "document": "h2",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "3",
                    },
                    3: {
                        "id": 3,
                        "document": "h3",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "4",
                    },
                    4: {
                        "id": 4,
                        "document": "h4",
                        "supersedes_category": "agent",
                        "supersedes_id": "3",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "5",
                    },
                    5: {"id": 5, "document": "h5", "supersedes_category": "agent", "supersedes_id": "4"},
                }
            }
        )

        # max_hops=3 from node 3: forward gets 4, 5 (2 hops), backward gets 2 (1 hop)
        res3 = self._run_history(db, "agent", "3", max_hops=3)
        self.assertEqual([i["id"] for i in res3["items"]], ["2", "3", "4", "5"])
        self.assertEqual(res3["requested_index"], 1)
        self.assertTrue(res3["truncated"])
        self.assertFalse(res3["broken_link"])

        # max_hops=2 from node 3: forward consumes entire budget (4, 5), backward gets 0
        res2 = self._run_history(db, "agent", "3", max_hops=2)
        self.assertEqual([i["id"] for i in res2["items"]], ["3", "4", "5"])
        self.assertEqual(res2["requested_index"], 0)
        self.assertTrue(res2["truncated"])
        self.assertFalse(res2["broken_link"])

    def test_cycles_terminate_with_truncated_true(self):
        db = FakeHistoryDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "c1",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "c2",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "1",
                    },
                    # Cross-direction cycle: 20 -> fwd 30 -> 40; 20 -> bwd 10 -> 40
                    10: {
                        "id": 10,
                        "document": "x1",
                        "supersedes_category": "agent",
                        "supersedes_id": "40",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "20",
                    },
                    20: {
                        "id": 20,
                        "document": "x2",
                        "supersedes_category": "agent",
                        "supersedes_id": "10",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "30",
                    },
                    30: {
                        "id": 30,
                        "document": "x3",
                        "supersedes_category": "agent",
                        "supersedes_id": "20",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "40",
                    },
                    40: {"id": 40, "document": "x4"},
                }
            }
        )

        res = self._run_history(db, "agent", "1")
        self.assertEqual([i["id"] for i in res["items"]], ["1", "2"])
        self.assertTrue(res["truncated"])
        self.assertFalse(res["broken_link"])

        cross = self._run_history(db, "agent", "20")
        self.assertEqual([i["id"] for i in cross["items"]], ["10", "20", "30", "40"])
        self.assertEqual(cross["requested_index"], 1)
        self.assertTrue(cross["truncated"])
        self.assertFalse(cross["broken_link"])

    def test_broken_links_missing_row_non_numeric_invalid_category_and_missing_table(self):
        db = FakeHistoryDB(
            tables={
                "memory_agent": {
                    1: {"id": 1, "document": "missing row", "superseded_by_category": "agent", "superseded_by_id": "999"},
                    2: {"id": 2, "document": "non numeric", "superseded_by_category": "agent", "superseded_by_id": "purged-99"},
                    3: {"id": 3, "document": "bad category", "superseded_by_category": "not_a_cat", "superseded_by_id": "1"},
                    4: {"id": 4, "document": "missing table", "superseded_by_category": "code", "superseded_by_id": "1"},
                }
            }
        )
        for mem_id in ("1", "2", "3", "4"):
            with self.subTest(mem_id=mem_id):
                res = self._run_history(db, "agent", mem_id)
                self.assertEqual([i["id"] for i in res["items"]], [mem_id])
                self.assertTrue(res["broken_link"])
                self.assertFalse(res["truncated"])

    def test_missing_start_record_or_table_returns_404(self):
        db = FakeHistoryDB(tables={"memory_agent": {1: {"id": 1, "document": "exists"}}})
        for cat, mid in (("agent", "999"), ("agent", "not-a-number"), ("code", "1")):
            with self.subTest(cat=cat, mid=mid):
                with self.assertRaises(api.HTTPException) as ctx:
                    self._run_history(db, cat, mid)
                self.assertEqual(ctx.exception.status_code, 404)
                self.assertEqual(ctx.exception.detail, "Memory not found")

    def test_validation_errors_return_422(self):
        db = FakeHistoryDB(tables={"memory_agent": {1: {"id": 1, "document": "exists"}}})
        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(db, "agent", "1", max_hops=0)
        self.assertEqual(ctx.exception.status_code, 422)

        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(db, "agent", "1", max_hops=51)
        self.assertEqual(ctx.exception.status_code, 422)

        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(db, "agent", "1", document_limit=0)
        self.assertEqual(ctx.exception.status_code, 422)

        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(db, "agent", "1", document_limit=16001)
        self.assertEqual(ctx.exception.status_code, 422)

        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(db, "invalid_cat", "1")
        self.assertEqual(ctx.exception.status_code, 422)

        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(db, "agent", "1", include_start=False, supersedes_category="agent")
        self.assertEqual(ctx.exception.status_code, 422)

    def test_query_canceled_returns_503(self):
        db = FakeHistoryDB(
            tables={"memory_agent": {1: {"id": 1, "document": "slow"}}},
            fail_on_select_count=1,
        )
        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(db, "agent", "1")
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.detail, "History lookup timed out")

    def test_http_route_requires_token_and_returns_expected_json(self):
        db = FakeHistoryDB(
            tables={
                "memory_agent": {
                    1: {"id": 1, "document": "v1", "superseded_by_category": "agent", "superseded_by_id": "2"},
                    2: {"id": 2, "document": "v2", "supersedes_category": "agent", "supersedes_id": "1"},
                }
            }
        )
        with patch.object(api, "get_db_connection", side_effect=db.connection):
            client = TestClient(api.app)
            unauth = client.get("/memories/agent/1/history")
            self.assertEqual(unauth.status_code, 401)

            resp = client.get(
                "/memories/agent/1/history",
                headers={"Authorization": "Bearer test"},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertTrue(body["success"])
            self.assertEqual([i["id"] for i in body["items"]], ["1", "2"])
            self.assertEqual(len(db.connections), 1)

    def test_allowed_categories_stops_forward_and_backward_traversal_without_querying_disallowed_tables(self):
        db = FakeHistoryDB(
            tables={
                "memory_emails": {
                    99: {
                        "id": 99,
                        "document": "private email body",
                        "lifecycle_status": "archived",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "1",
                    }
                },
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "coding agent memory",
                        "lifecycle_status": "active",
                        "supersedes_category": "emails",
                        "supersedes_id": "99",
                        "superseded_by_category": "obsidian",
                        "superseded_by_id": "7",
                    }
                },
                "memory_obsidian": {
                    7: {
                        "id": 7,
                        "document": "private obsidian note",
                        "lifecycle_status": "active",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                    }
                },
            }
        )

        result = self._run_history(db, "agent", "1", allowed_categories="agent,code")
        self.assertTrue(result["success"])
        self.assertEqual([(item["category"], item["id"]) for item in result["items"]], [("agent", "1")])
        self.assertEqual(result["requested"], {"category": "agent", "id": "1"})
        self.assertEqual(result["requested_index"], 0)
        self.assertEqual(result["count"], 1)
        self.assertFalse(result["truncated"])
        self.assertTrue(result["broken_link"])

        # Zero SQL statements (to_regclass, information_schema, or SELECT) touch disallowed tables.
        for sql, params in db.all_statements:
            self.assertNotIn("memory_emails", sql)
            self.assertNotIn("memory_obsidian", sql)
            for param in params:
                self.assertNotEqual(param, "memory_emails")
                self.assertNotEqual(param, "memory_obsidian")

    def test_allowed_categories_preserves_backward_hop_budget_when_forward_hop_is_disallowed(self):
        db = FakeHistoryDB(
            tables={
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "v1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "2",
                    },
                    2: {
                        "id": 2,
                        "document": "v2",
                        "supersedes_category": "agent",
                        "supersedes_id": "1",
                        "superseded_by_category": "agent",
                        "superseded_by_id": "3",
                    },
                    3: {
                        "id": 3,
                        "document": "v3",
                        "supersedes_category": "agent",
                        "supersedes_id": "2",
                        "superseded_by_category": "obsidian",
                        "superseded_by_id": "4",
                    },
                },
                "memory_obsidian": {
                    4: {
                        "id": 4,
                        "document": "private v4",
                        "supersedes_category": "agent",
                        "supersedes_id": "3",
                        "superseded_by_category": "obsidian",
                        "superseded_by_id": "5",
                    },
                    5: {
                        "id": 5,
                        "document": "private v5",
                        "supersedes_category": "obsidian",
                        "supersedes_id": "4",
                    },
                },
            }
        )

        result = self._run_history(db, "agent", "3", max_hops=2, allowed_categories="agent,code")
        self.assertEqual([(item["category"], item["id"]) for item in result["items"]], [("agent", "1"), ("agent", "2"), ("agent", "3")])
        self.assertEqual(result["requested_index"], 2)
        self.assertEqual(result["count"], 3)
        self.assertFalse(result["truncated"])
        self.assertTrue(result["broken_link"])

        for sql, params in db.all_statements:
            self.assertNotIn("memory_obsidian", sql)
            for param in params:
                self.assertNotEqual(param, "memory_obsidian")

    def test_allowed_categories_ignores_categories_the_backend_does_not_enable(self):
        db = FakeHistoryDB(tables={"memory_agent": {1: {"id": 1, "document": "exists"}}})
        result = self._run_history(db, "agent", "1", allowed_categories="agent,unknown_cat")
        self.assertEqual(result["count"], 1)

    def test_allowed_categories_validation_errors_return_422(self):
        db = FakeHistoryDB(tables={"memory_agent": {1: {"id": 1, "document": "exists"}}})

        # Empty or whitespace-only allowlist
        for bad_allowlist in ("", "   ", " , , "):
            with self.subTest(bad_allowlist=bad_allowlist):
                with self.assertRaises(api.HTTPException) as ctx:
                    self._run_history(db, "agent", "1", allowed_categories=bad_allowlist)
                self.assertEqual(ctx.exception.status_code, 422)

        # Allowlist with no category enabled on this backend
        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(db, "agent", "1", allowed_categories="unknown_cat")
        self.assertEqual(ctx.exception.status_code, 422)

        # Starting category excluded from allowlist
        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(db, "agent", "1", allowed_categories="code")
        self.assertEqual(ctx.exception.status_code, 422)

        # Link-hint supersedes_category excluded from allowlist
        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(
                db,
                "agent",
                "1",
                include_start=False,
                supersedes_category="emails",
                supersedes_id="99",
                allowed_categories="agent,code",
            )
        self.assertEqual(ctx.exception.status_code, 422)

        # Link-hint superseded_by_category excluded from allowlist
        with self.assertRaises(api.HTTPException) as ctx:
            self._run_history(
                db,
                "agent",
                "1",
                include_start=False,
                superseded_by_category="obsidian",
                superseded_by_id="7",
                allowed_categories="agent,code",
            )
        self.assertEqual(ctx.exception.status_code, 422)

        # No DB connection should have been opened for any 422 validation error
        self.assertEqual(len(db.connections), 0)

    def test_http_route_supports_allowed_categories_query_param(self):
        db = FakeHistoryDB(
            tables={
                "memory_emails": {
                    99: {"id": 99, "document": "secret email", "superseded_by_category": "agent", "superseded_by_id": "1"}
                },
                "memory_agent": {
                    1: {
                        "id": 1,
                        "document": "allowed agent",
                        "supersedes_category": "emails",
                        "supersedes_id": "99",
                        "superseded_by_category": "obsidian",
                        "superseded_by_id": "7",
                    }
                },
                "memory_obsidian": {
                    7: {"id": 7, "document": "secret note", "supersedes_category": "agent", "supersedes_id": "1"}
                },
            }
        )
        with patch.object(api, "get_db_connection", side_effect=db.connection):
            client = TestClient(api.app)
            resp = client.get(
                "/memories/agent/1/history?allowed_categories=agent,code",
                headers={"Authorization": "Bearer test"},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual([(i["category"], i["id"]) for i in body["items"]], [("agent", "1")])
            self.assertEqual(body["requested_index"], 0)
            self.assertTrue(body["broken_link"])

            bad = client.get(
                "/memories/agent/1/history?allowed_categories=code",
                headers={"Authorization": "Bearer test"},
            )
            self.assertEqual(bad.status_code, 422)


if __name__ == "__main__":
    unittest.main()

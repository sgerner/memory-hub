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
    _BRANCH_RE = re.compile(
        r"(fwd|bwd|chain)\(id, ([a-z_]+)(?:, ([a-z_]+))?, hop, path\) AS \("
        r"SELECT t\.id, t\.\2(?:, t\.\3)?, 0 AS hop, ARRAY\[t\.id\] AS path "
        r"FROM ([a-z0-9_]+) t WHERE t\.id = %s UNION ALL "
        r"SELECT t\.id, t\.\2(?:, t\.\3)?, prev\.hop \+ 1, prev\.path \|\| t\.id "
        r"FROM \1 prev JOIN \4 t ON t\.id = \("
        r"CASE WHEN prev\.\2 IS NOT NULL AND TRIM\(prev\.\2::text\) ~ '\^-\?\[0-9\]\{1,10\}\$' "
        r"THEN CASE WHEN TRIM\(prev\.\2::text\)::bigint BETWEEN -2147483648 AND 2147483647 "
        r"THEN TRIM\(prev\.\2::text\)::int ELSE NULL END ELSE NULL END\) "
        r"WHERE prev\.hop < %s"
        r"(?: AND TRIM\(COALESCE\(prev\.\3::text, ''\)\) IN \('', %s\))?"
        r" AND NOT \(t\.id = ANY\(prev\.path\)\)\)"
    )
    _SQL_INT_RE = re.compile(r"^-?[0-9]{1,10}$")

    def __init__(self, conn: FakeHistoryConnection):
        self.conn = conn
        self.rowcount = 0
        self._result = None
        self._results: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def _project_row(self, row: dict, doc_limit: int) -> dict:
        raw_doc = row.get("document") or ""
        metadata = {
            k: v
            for k, v in row.items()
            if k not in {"id", "document", "document_tsv", "embedding", *api.INTERNAL_METADATA_KEYS}
            and v is not None
        }
        return {
            "id": row["id"],
            "document": raw_doc[:doc_limit],
            "metadata": metadata,
        }

    def _run_recursive_branch(
        self,
        table: dict[int, dict],
        start_id: int,
        hop_limit: int,
        id_key: str,
        category_key: str | None,
        category: str | None,
    ) -> list[tuple[int, int]]:
        if start_id not in table:
            return []
        results: list[tuple[int, int]] = [(start_id, 0)]
        path: set[int] = {start_id}
        curr_id = start_id
        hop = 0
        while hop < hop_limit:
            row = table[curr_id]
            if category_key is not None:
                raw_cat = row.get(category_key)
                cat_val = "" if raw_cat is None else str(raw_cat).strip()
                if cat_val not in ("", category):
                    break
            raw_next = row.get(id_key)
            if raw_next is None:
                break
            trimmed_next = str(raw_next).strip()
            if not self._SQL_INT_RE.fullmatch(trimmed_next):
                break
            next_int = int(trimmed_next)
            if next_int < -2147483648 or next_int > 2147483647:
                break
            if next_int in path or next_int not in table:
                break
            hop += 1
            path.add(next_int)
            results.append((next_int, hop))
            curr_id = next_int
        return results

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

        if normalized.startswith("WITH RECURSIVE "):
            self.conn.db._select_calls += 1
            if (
                self.conn.db.fail_on_select_count is not None
                and self.conn.db._select_calls >= self.conn.db.fail_on_select_count
            ):
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")

            branches = list(self._BRANCH_RE.finditer(normalized))
            if not branches:
                raise AssertionError(f"Unrecognized recursive CTE SQL: {normalized}")

            table_name = branches[0].group(4)
            if table_name not in self.conn.working_tables:
                raise psycopg2.errors.UndefinedTable(f'relation "{table_name}" does not exist')
            table = self.conn.working_tables[table_name]

            idx = 0
            branch_rows: dict[str, list[tuple[int, int]]] = {}
            for m in branches:
                cte_name, id_key, category_key, br_table = m.group(1), m.group(2), m.group(3), m.group(4)
                assert br_table == table_name
                start_id = values[idx]
                hop_limit = values[idx + 1]
                idx += 2
                category = None
                if category_key is not None:
                    category = values[idx]
                    idx += 1
                branch_rows[cte_name] = self._run_recursive_branch(
                    table, start_id, hop_limit, id_key, category_key, category
                )

            if "chain" in branch_rows:
                doc_limit = values[idx]
                explored_limit = values[idx + 1]
                idx += 2
                assert idx == len(values), f"Unused CTE params: {values[idx:]}"
                out = []
                for row_id, hop in branch_rows["chain"]:
                    proj = self._project_row(table[row_id], doc_limit)
                    proj["explored"] = hop < explored_limit
                    out.append(proj)
                self._results = out
                self.rowcount = len(out)
                return

            fwd_limit = None
            bwd_limit = None
            if "fwd" in branch_rows:
                fwd_limit = values[idx]
                idx += 1
            if "bwd" in branch_rows:
                bwd_limit = values[idx]
                idx += 1
            doc_limit = values[idx]
            idx += 1
            assert idx == len(values), f"Unused CTE params: {values[idx:]}"

            combined: dict[int, dict[str, bool]] = {}
            for row_id, hop in branch_rows.get("fwd", []):
                entry = combined.setdefault(row_id, {"explored_fwd": False, "explored_bwd": False})
                if fwd_limit is not None and hop < fwd_limit:
                    entry["explored_fwd"] = True
            for row_id, hop in branch_rows.get("bwd", []):
                entry = combined.setdefault(row_id, {"explored_fwd": False, "explored_bwd": False})
                if bwd_limit is not None and hop < bwd_limit:
                    entry["explored_bwd"] = True

            out = []
            for row_id, flags in combined.items():
                proj = self._project_row(table[row_id], doc_limit)
                proj["explored_fwd"] = flags["explored_fwd"]
                proj["explored_bwd"] = flags["explored_bwd"]
                out.append(proj)
            self._results = out
            self.rowcount = len(out)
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
            if table_name not in self.conn.working_tables:
                raise psycopg2.errors.UndefinedTable(f'relation "{table_name}" does not exist')
            doc_limit, row_id = values[0], values[1]
            table = self.conn.working_tables[table_name]
            row = table.get(row_id)
            if row is None:
                self._result = None
                self.rowcount = 0
                return
            self._result = self._project_row(row, doc_limit)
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

    def test_warm_schema_cache_single_category_chain_uses_two_sql_round_trips(self):
        for depth in (5, 20, 50):
            with self.subTest(depth=depth):
                rows: dict[int, dict] = {}
                for i in range(1, depth + 2):
                    row: dict = {
                        "id": i,
                        "document": f"rev {i}",
                        "lifecycle_status": "active" if i == depth + 1 else "archived",
                    }
                    if i > 1:
                        row["supersedes_category"] = "agent"
                        row["supersedes_id"] = str(i - 1)
                    if i < depth + 1:
                        row["superseded_by_category"] = "agent"
                        row["superseded_by_id"] = str(i + 1)
                    rows[i] = row

                # Warm the schema cache with a cold request first
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                cold_db = FakeHistoryDB(tables={"memory_agent": rows})
                self._run_history(cold_db, "agent", "1", max_hops=depth)

                # Warm request should issue 0 to_regclass, 0 information_schema, and 2 SQL statements total
                warm_db = FakeHistoryDB(tables={"memory_agent": rows})
                res = self._run_history(warm_db, "agent", "1", max_hops=depth)
                self.assertEqual([i["id"] for i in res["items"]], [str(i) for i in range(1, depth + 2)])
                self.assertFalse(res["truncated"])
                self.assertFalse(res["broken_link"])
                stmts = [sql for sql, _ in warm_db.all_statements]
                self.assertEqual(len(stmts), 2)
                self.assertEqual(stmts[0], "SET LOCAL statement_timeout = '4s'")
                self.assertTrue(stmts[1].startswith("WITH RECURSIVE "))
                self.assertFalse(any(s.startswith("SELECT to_regclass") for s in stmts))
                self.assertFalse(any("information_schema.columns" in s for s in stmts))

    def test_cross_category_fallback_batches_consecutive_same_category_hops(self):
        tables = {
            "memory_agent": {
                1: {"id": 1, "document": "a1", "superseded_by_category": "agent", "superseded_by_id": "2"},
                2: {
                    "id": 2,
                    "document": "a2",
                    "supersedes_category": "agent",
                    "supersedes_id": "1",
                    "superseded_by_category": "code",
                    "superseded_by_id": "10",
                },
                20: {
                    "id": 20,
                    "document": "a20",
                    "supersedes_category": "code",
                    "supersedes_id": "12",
                    "superseded_by_category": "agent",
                    "superseded_by_id": "21",
                },
                21: {"id": 21, "document": "a21", "supersedes_category": "agent", "supersedes_id": "20"},
            },
            "memory_code": {
                10: {
                    "id": 10,
                    "document": "c10",
                    "supersedes_category": "agent",
                    "supersedes_id": "2",
                    "superseded_by_category": "code",
                    "superseded_by_id": "11",
                },
                11: {
                    "id": 11,
                    "document": "c11",
                    "supersedes_category": "code",
                    "supersedes_id": "10",
                    "superseded_by_category": "code",
                    "superseded_by_id": "12",
                },
                12: {
                    "id": 12,
                    "document": "c12",
                    "supersedes_category": "code",
                    "supersedes_id": "11",
                    "superseded_by_category": "agent",
                    "superseded_by_id": "20",
                },
            },
        }
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (
                {"id", "document", "supersedes_category", "supersedes_id", "superseded_by_category", "superseded_by_id"},
                False,
            )
            api.schema_cache["memory_code"] = (
                {"id", "document", "supersedes_category", "supersedes_id", "superseded_by_category", "superseded_by_id"},
                False,
            )
        db = FakeHistoryDB(tables=tables)
        res = self._run_history(db, "agent", "1", max_hops=20)
        self.assertEqual(
            [(i["category"], i["id"]) for i in res["items"]],
            [
                ("agent", "1"),
                ("agent", "2"),
                ("code", "10"),
                ("code", "11"),
                ("code", "12"),
                ("agent", "20"),
                ("agent", "21"),
            ],
        )
        self.assertFalse(res["truncated"])
        self.assertFalse(res["broken_link"])
        cte_stmts = [sql for sql, _ in db.all_statements if sql.startswith("WITH RECURSIVE ")]
        # 1 bidirectional for agent:1..2 + 1 unidirectional for code:10..12 + 1 unidirectional for agent:20..21
        self.assertEqual(len(cte_stmts), 3)
        self.assertEqual(len(db.all_statements), 4)  # SET LOCAL + 3 CTEs

    def test_cross_category_return_to_bwd_prefetched_node_continues_forward(self):
        # agent:1 -> fwd code:2 -> agent:5 -> agent:6; agent:1 -> bwd agent:5
        tables = {
            "memory_agent": {
                1: {
                    "id": 1,
                    "document": "a1",
                    "supersedes_category": "agent",
                    "supersedes_id": "5",
                    "superseded_by_category": "code",
                    "superseded_by_id": "2",
                },
                5: {
                    "id": 5,
                    "document": "a5",
                    "superseded_by_category": "agent",
                    "superseded_by_id": "6",
                },
                6: {"id": 6, "document": "a6"},
            },
            "memory_code": {
                2: {
                    "id": 2,
                    "document": "c2",
                    "superseded_by_category": "agent",
                    "superseded_by_id": "5",
                }
            },
        }
        db = FakeHistoryDB(tables=tables)
        res = self._run_history(db, "agent", "1", max_hops=10)
        # Forward traverses a1 -> c2 -> a5 -> a6; backward sees a5 already visited -> truncated=True
        self.assertEqual(
            [(i["category"], i["id"]) for i in res["items"]],
            [("agent", "1"), ("code", "2"), ("agent", "5"), ("agent", "6")],
        )
        self.assertTrue(res["truncated"])
        self.assertFalse(res["broken_link"])

    def test_missing_link_columns_omit_absent_branches_and_category_filters(self):
        # Neither link column exists -> falls back to point SELECT
        with self.subTest("no_link_columns"):
            with api.schema_cache_lock:
                api.schema_cache.clear()
            db = FakeHistoryDB(tables={"memory_agent": {1: {"id": 1, "document": "plain"}}})
            res = self._run_history(db, "agent", "1")
            self.assertEqual([i["id"] for i in res["items"]], ["1"])
            self.assertFalse(res["broken_link"])
            self.assertFalse(any(s.startswith("WITH RECURSIVE ") for s, _ in db.all_statements))

        # Only superseded_by_id exists (no supersedes_id, no superseded_by_category)
        with self.subTest("forward_only_without_category_col"):
            with api.schema_cache_lock:
                api.schema_cache.clear()
            db = FakeHistoryDB(
                tables={
                    "memory_agent": {
                        1: {"id": 1, "document": "v1", "superseded_by_id": "2"},
                        2: {"id": 2, "document": "v2", "superseded_by_id": "3"},
                        3: {"id": 3, "document": "v3"},
                    }
                }
            )
            res = self._run_history(db, "agent", "1")
            self.assertEqual([i["id"] for i in res["items"]], ["1", "2", "3"])
            self.assertFalse(res["broken_link"])
            cte_sql = [s for s, _ in db.all_statements if s.startswith("WITH RECURSIVE ")]
            self.assertEqual(len(cte_sql), 1)
            self.assertIn("fwd(id, superseded_by_id, hop, path)", cte_sql[0])
            self.assertNotIn("bwd(", cte_sql[0])
            self.assertNotIn("superseded_by_category", cte_sql[0])

        # Only supersedes_id exists (no superseded_by_id, no supersedes_category)
        with self.subTest("backward_only_without_category_col"):
            with api.schema_cache_lock:
                api.schema_cache.clear()
            db = FakeHistoryDB(
                tables={
                    "memory_agent": {
                        1: {"id": 1, "document": "v1"},
                        2: {"id": 2, "document": "v2", "supersedes_id": "1"},
                        3: {"id": 3, "document": "v3", "supersedes_id": "2"},
                    }
                }
            )
            res = self._run_history(db, "agent", "3")
            self.assertEqual([i["id"] for i in res["items"]], ["1", "2", "3"])
            self.assertFalse(res["broken_link"])
            cte_sql = [s for s, _ in db.all_statements if s.startswith("WITH RECURSIVE ")]
            self.assertEqual(len(cte_sql), 1)
            self.assertIn("bwd(id, supersedes_id, hop, path)", cte_sql[0])
            self.assertNotIn("fwd(", cte_sql[0])
            self.assertNotIn("supersedes_category", cte_sql[0])

    def test_non_numeric_overflow_and_negative_ids_handled_safely(self):
        db = FakeHistoryDB(
            tables={
                "memory_agent": {
                    1: {"id": 1, "document": "overflow", "superseded_by_category": "agent", "superseded_by_id": "2147483648"},
                    2: {"id": 2, "document": "underflow", "superseded_by_category": "agent", "superseded_by_id": "-2147483649"},
                    3: {"id": 3, "document": "too_long", "superseded_by_category": "agent", "superseded_by_id": "99999999999"},
                    4: {"id": 4, "document": "neg_link", "superseded_by_category": "agent", "superseded_by_id": "-5"},
                    -5: {"id": -5, "document": "neg_target", "supersedes_category": "agent", "supersedes_id": "4"},
                    6: {"id": 6, "document": "plus_link", "superseded_by_category": "agent", "superseded_by_id": "+7"},
                    7: {"id": 7, "document": "plus_target"},
                }
            }
        )
        for bad_id in ("1", "2", "3"):
            with self.subTest(bad_id=bad_id):
                res = self._run_history(db, "agent", bad_id)
                self.assertEqual([i["id"] for i in res["items"]], [bad_id])
                self.assertTrue(res["broken_link"])
                self.assertFalse(res["truncated"])

        neg_res = self._run_history(db, "agent", "4")
        self.assertEqual([i["id"] for i in neg_res["items"]], ["4", "-5"])
        self.assertFalse(neg_res["broken_link"])

        plus_res = self._run_history(db, "agent", "6")
        self.assertEqual([i["id"] for i in plus_res["items"]], ["6", "7"])
        self.assertFalse(plus_res["broken_link"])

    def test_prefetched_same_category_broken_link_issues_no_extra_query(self):
        rows = {
            1: {"id": 1, "document": "v1", "superseded_by_category": "agent", "superseded_by_id": "2"},
            2: {"id": 2, "document": "v2", "superseded_by_category": "agent", "superseded_by_id": "999"},
        }
        with api.schema_cache_lock:
            api.schema_cache["memory_agent"] = (
                {"id", "document", "superseded_by_category", "superseded_by_id"},
                False,
            )
        db = FakeHistoryDB(tables={"memory_agent": rows})
        res = self._run_history(db, "agent", "1", max_hops=10)
        self.assertEqual([i["id"] for i in res["items"]], ["1", "2"])
        self.assertTrue(res["broken_link"])
        self.assertFalse(res["truncated"])
        # Exactly SET LOCAL + 1 CTE; no extra point SELECT for missing id 999
        self.assertEqual(len(db.all_statements), 2)

    def test_include_start_false_with_link_hints_batches_chains_without_probing_start_table(self):
        tables = {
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
                4: {"id": 4, "document": "v4", "superseded_by_category": "agent", "superseded_by_id": "5"},
                5: {
                    "id": 5,
                    "document": "v5",
                    "supersedes_category": "agent",
                    "supersedes_id": "4",
                    "superseded_by_category": "agent",
                    "superseded_by_id": "6",
                },
                6: {"id": 6, "document": "v6", "supersedes_category": "agent", "supersedes_id": "5"},
            },
            "memory_code": {50: {"id": 50, "document": "start"}},
        }
        db = FakeHistoryDB(tables=tables)
        res = self._run_history(
            db,
            "code",
            "50",
            include_start=False,
            supersedes_category="agent",
            supersedes_id="3",
            superseded_by_category="agent",
            superseded_by_id="4",
        )
        self.assertEqual([i["id"] for i in res["items"]], ["1", "2", "3", "4", "5", "6"])
        self.assertEqual(res["requested_index"], 3)
        self.assertFalse(res["truncated"])
        self.assertFalse(res["broken_link"])
        for sql, params in db.all_statements:
            self.assertNotIn("memory_code", sql)
            self.assertNotIn("memory_code", params)
        cte_stmts = [sql for sql, _ in db.all_statements if sql.startswith("WITH RECURSIVE ")]
        self.assertEqual(len(cte_stmts), 2)

    def test_stale_schema_cache_undefined_table_evicts_cache_entry(self):
        # Start table dropped while cached -> 404 and cache evicted
        with self.subTest("dropped_start_table"):
            with api.schema_cache_lock:
                api.schema_cache["memory_agent"] = (
                    {"id", "document", "superseded_by_category", "superseded_by_id"},
                    False,
                )
            db = FakeHistoryDB(tables={})
            with self.assertRaises(api.HTTPException) as ctx:
                self._run_history(db, "agent", "1")
            self.assertEqual(ctx.exception.status_code, 404)
            with api.schema_cache_lock:
                self.assertNotIn("memory_agent", api.schema_cache)

        # Linked table dropped while cached -> broken_link=True, cache evicted, backward walk still succeeds
        with self.subTest("dropped_linked_table"):
            with api.schema_cache_lock:
                api.schema_cache["memory_agent"] = (
                    {"id", "document", "supersedes_category", "supersedes_id", "superseded_by_category", "superseded_by_id"},
                    False,
                )
                api.schema_cache["memory_code"] = (
                    {"id", "document", "superseded_by_category", "superseded_by_id"},
                    False,
                )
            db = FakeHistoryDB(
                tables={
                    "memory_agent": {
                        1: {"id": 1, "document": "v1", "superseded_by_category": "agent", "superseded_by_id": "2"},
                        2: {
                            "id": 2,
                            "document": "v2",
                            "supersedes_category": "agent",
                            "supersedes_id": "1",
                            "superseded_by_category": "code",
                            "superseded_by_id": "9",
                        },
                    }
                }
            )
            res = self._run_history(db, "agent", "2", max_hops=10)
            self.assertEqual([i["id"] for i in res["items"]], ["1", "2"])
            self.assertTrue(res["broken_link"])
            self.assertFalse(res["truncated"])
            with api.schema_cache_lock:
                self.assertNotIn("memory_code", api.schema_cache)
                self.assertIn("memory_agent", api.schema_cache)


if __name__ == "__main__":
    unittest.main()

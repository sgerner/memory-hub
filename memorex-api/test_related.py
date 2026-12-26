from contextlib import contextmanager
import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time
import unittest
from unittest.mock import patch

import psycopg2
from fastapi.testclient import TestClient

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("api_related_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class FakeRelatedDB:
    def __init__(
        self,
        tables: dict[str, dict[int, dict]],
        *,
        fail_on_reverse_scan: bool = False,
    ):
        self.committed_tables = copy.deepcopy(tables)
        self.connections: list["FakeRelatedConnection"] = []
        self.fail_on_reverse_scan = fail_on_reverse_scan

    @contextmanager
    def connection(self):
        conn = FakeRelatedConnection(self)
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


class FakeRelatedConnection:
    def __init__(self, db: FakeRelatedDB):
        self.db = db
        self.working_tables = copy.deepcopy(db.committed_tables)
        self.statements: list[tuple[str, list]] = []

    def cursor(self):
        return FakeRelatedCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass


class FakeRelatedCursor:
    _START_SELECT_RE = re.compile(
        r"^SELECT id, .+ FROM ([a-z0-9_]+) t WHERE id = %s LIMIT 1$"
    )
    _BATCH_SELECT_RE = re.compile(
        r"^SELECT id, SUBSTRING\(COALESCE\(document, ''\) FROM 1 FOR %s\) AS document, .+ "
        r"FROM ([a-z0-9_]+) t WHERE id = ANY\(%s\)$"
    )
    _REVERSE_SELECT_RE = re.compile(
        r"^SELECT id, SUBSTRING\(COALESCE\(document, ''\) FROM 1 FOR %s\) AS document, .+ "
        r"FROM ([a-z0-9_]+) t WHERE (.+) ORDER BY t\.id DESC LIMIT %s$"
    )

    def __init__(self, conn: FakeRelatedConnection):
        self.conn = conn
        self._result = None
        self._results: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def _row_to_dict(self, row: dict, doc_limit: int | None = None) -> dict:
        metadata = {
            k: v
            for k, v in row.items()
            if k not in {"id", "document", "document_tsv", "embedding", *api.INTERNAL_METADATA_KEYS}
            and v is not None
        }
        payload = {"id": row["id"], "metadata": metadata}
        if doc_limit is not None:
            payload["document"] = (row.get("document") or "")[:doc_limit]
        return payload

    def execute(self, sql: str, params=None):
        normalized = " ".join(sql.split())
        values = list(params) if params is not None else []
        self.conn.statements.append((normalized, values))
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

        start_match = self._START_SELECT_RE.match(normalized)
        if start_match:
            table_name = start_match.group(1)
            row_id = values[0]
            row = self.conn.working_tables.get(table_name, {}).get(row_id)
            self._result = self._row_to_dict(row) if row is not None else None
            return

        batch_match = self._BATCH_SELECT_RE.match(normalized)
        if batch_match:
            table_name = batch_match.group(1)
            doc_limit, id_list = values[0], values[1]
            table = self.conn.working_tables.get(table_name, {})
            self._results = [
                self._row_to_dict(table[rid], doc_limit=doc_limit)
                for rid in id_list
                if rid in table
            ]
            return

        reverse_match = self._REVERSE_SELECT_RE.match(normalized)
        if reverse_match:
            if self.conn.db.fail_on_reverse_scan:
                raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
            table_name = reverse_match.group(1)
            where_sql = reverse_match.group(2)
            doc_limit = values[0]
            fetch_limit = values[-1]
            middle_params = list(values[1:-1])
            idx = 0

            exclude_id = None
            if "t.id <> %s" in where_sql:
                exclude_id = middle_params[idx]
                idx += 1

            like_pattern = middle_params[idx]
            idx += 1
            regex_pattern = middle_params[idx]
            idx += 1

            ephemeral_seconds = None
            if "extract(epoch from now()) - %s" in where_sql:
                ephemeral_seconds = middle_params[idx]
                idx += 1

            filter_active_lifecycle = "t.lifecycle_status IS NULL OR t.lifecycle_status = 'active'" in where_sql
            filter_not_superseded = "t.superseded_by_id IS NULL OR btrim(t.superseded_by_id) = ''" in where_sql

            like_sub = like_pattern.strip("%")
            compiled_re = re.compile(regex_pattern)
            now_ts = time.time()

            table = self.conn.working_tables.get(table_name, {})
            matched_rows = []
            for rid in sorted(table.keys(), reverse=True):
                row = table[rid]
                if exclude_id is not None and rid == exclude_id:
                    continue
                rel = row.get("related_to")
                if not isinstance(rel, str):
                    continue
                if like_sub not in rel:
                    continue
                if not compiled_re.search(rel):
                    continue
                if filter_active_lifecycle:
                    ls = row.get("lifecycle_status")
                    if ls is not None and ls != "active":
                        continue
                if filter_not_superseded:
                    sb = row.get("superseded_by_id")
                    if sb is not None and str(sb).strip() != "":
                        continue
                if ephemeral_seconds is not None and row.get("retention") == "ephemeral":
                    created = row.get("created_at")
                    if created is not None and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]+)?", str(created)):
                        if float(created) < now_ts - ephemeral_seconds:
                            continue
                matched_rows.append(self._row_to_dict(row, doc_limit=doc_limit))
                if len(matched_rows) >= fetch_limit:
                    break
            self._results = matched_rows
            return

        raise AssertionError(f"Unexpected SQL: {normalized}")

    def fetchone(self):
        return self._result

    def fetchall(self):
        return list(self._results)


class MemoryRelatedEndpointTests(unittest.TestCase):
    AUTH = {"Authorization": "Bearer test"}

    def _client(self) -> TestClient:
        return TestClient(api.app)

    def test_hydrates_outgoing_links_in_batches_and_finds_bidirectional_backlinks(self):
        tables = {
            "memory_agent": {
                10: {
                    "id": 10,
                    "document": "Core auth decision record",
                    "lifecycle_status": "active",
                    "related_to": json.dumps(["11", "code/20", "agent/999"]),
                    "created_at": "1733011200",
                },
                11: {
                    "id": 11,
                    "document": "Same-category target memory with a detailed description for preview.",
                    "lifecycle_status": "active",
                    "memory_kind": "decision",
                    "project": "memory-hub",
                    "created_by": "codex",
                    "created_at": "1733097600",
                },
                12: {
                    "id": 12,
                    "document": "Cites 10 via bare same-category ID",
                    "lifecycle_status": "active",
                    "related_to": json.dumps(["10"]),
                    "created_at": "1733184000",
                },
                13: {
                    "id": 13,
                    "document": "False positive ID 100 and 110 must not match 10",
                    "lifecycle_status": "active",
                    "related_to": json.dumps(["100", "110", "emails/10"]),
                    "created_at": "1733184000",
                },
            },
            "memory_code": {
                20: {
                    "id": 20,
                    "document": "OAuth handler implementation " + ("x" * 300),
                    "lifecycle_status": "active",
                    "repo": "sgerner/memory-hub",
                    "path": "agent-gateway/main.py",
                    "created_at": "1733097600",
                },
                21: {
                    "id": 21,
                    "document": "Code file citing agent/10 explicitly",
                    "lifecycle_status": "active",
                    "related_to": json.dumps(["agent/10"]),
                    "repo": "sgerner/memory-hub",
                    "created_at": "1733270400",
                },
            },
        }
        db = FakeRelatedDB(tables)
        with patch.object(api, "get_db_connection", db.connection):
            resp = self._client().get(
                "/memories/agent/10/related?categories=agent,code&document_limit=40",
                headers=self.AUTH,
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["requested"], {"category": "agent", "id": "10"})
        self.assertFalse(data["truncated"])

        # Outgoing: agent/11 (hydrated), code/20 (hydrated & clipped), agent/999 (missing)
        outgoing = data["related_to"]
        self.assertEqual([item["id"] for item in outgoing], ["11", "20", "999"])
        self.assertEqual(outgoing[0]["category"], "agent")
        self.assertFalse(outgoing[0]["missing"])
        self.assertEqual(outgoing[0]["lifecycle_status"], "active")
        self.assertEqual(outgoing[0]["recorded_at"], "2024-12-02")
        self.assertIn("project: memory-hub", outgoing[0]["provenance"])
        self.assertLessEqual(len(outgoing[0]["document"]), 40)
        self.assertTrue(outgoing[0]["document"].endswith("…"))

        self.assertEqual(outgoing[1]["category"], "code")
        self.assertFalse(outgoing[1]["missing"])
        self.assertLessEqual(len(outgoing[1]["document"]), 40)
        self.assertTrue(outgoing[1]["document"].endswith("…"))

        self.assertEqual(outgoing[2]["category"], "agent")
        self.assertTrue(outgoing[2]["missing"])
        self.assertEqual(outgoing[2]["document"], "")

        # Incoming backlinks: agent/12 (bare ID) and code/21 (qualified), NOT agent/13
        incoming = data["referenced_by"]
        self.assertEqual([(i["category"], i["id"]) for i in incoming], [("agent", "12"), ("code", "21")])

        # Verify statement_timeout was set and outgoing hydration was batched (1 ANY query per category)
        sqls = [sql for sql, _ in db.all_statements]
        self.assertIn("SET LOCAL statement_timeout = '4s'", sqls)
        batch_queries = [sql for sql in sqls if "WHERE id = ANY(%s)" in sql]
        self.assertEqual(len(batch_queries), 2)

    def test_include_inactive_filters_archived_forgotten_superseded_and_expired_ephemeral(self):
        old_ts = str(int(time.time()) - (30 * 86400))
        fresh_ts = str(int(time.time()) - 60)
        tables = {
            "memory_agent": {
                1: {
                    "id": 1,
                    "document": "Root memory",
                    "lifecycle_status": "active",
                    "related_to": json.dumps(["2", "3", "4", "5", "6"]),
                    "created_at": fresh_ts,
                },
                2: {"id": 2, "document": "Active target", "lifecycle_status": "active", "created_at": fresh_ts},
                3: {"id": 3, "document": "Archived target", "lifecycle_status": "archived", "created_at": fresh_ts},
                4: {"id": 4, "document": "Forgotten target", "lifecycle_status": "forgotten", "created_at": fresh_ts},
                5: {
                    "id": 5,
                    "document": "Expired ephemeral target",
                    "lifecycle_status": "active",
                    "retention": "ephemeral",
                    "created_at": old_ts,
                },
                6: {
                    "id": 6,
                    "document": "Superseded target",
                    "lifecycle_status": "active",
                    "superseded_by_id": "2",
                    "created_at": fresh_ts,
                },
                7: {
                    "id": 7,
                    "document": "Active backlink",
                    "lifecycle_status": "active",
                    "related_to": json.dumps(["1"]),
                    "created_at": fresh_ts,
                },
                8: {
                    "id": 8,
                    "document": "Archived backlink",
                    "lifecycle_status": "archived",
                    "related_to": json.dumps(["1"]),
                    "created_at": fresh_ts,
                },
                9: {
                    "id": 9,
                    "document": "Expired ephemeral backlink",
                    "lifecycle_status": "active",
                    "retention": "ephemeral",
                    "related_to": json.dumps(["1"]),
                    "created_at": old_ts,
                },
            }
        }
        db = FakeRelatedDB(tables)
        with patch.object(api, "get_db_connection", db.connection):
            active_resp = self._client().get(
                "/memories/agent/1/related?categories=agent",
                headers=self.AUTH,
            )
            all_resp = self._client().get(
                "/memories/agent/1/related?categories=agent&include_inactive=true",
                headers=self.AUTH,
            )

        self.assertEqual(active_resp.status_code, 200)
        active_data = active_resp.json()
        self.assertEqual([i["id"] for i in active_data["related_to"]], ["2"])
        self.assertEqual([i["id"] for i in active_data["referenced_by"]], ["7"])

        self.assertEqual(all_resp.status_code, 200)
        all_data = all_resp.json()
        self.assertEqual([i["id"] for i in all_data["related_to"]], ["2", "3", "4", "5", "6"])
        status_by_id = {i["id"]: i["lifecycle_status"] for i in all_data["related_to"]}
        self.assertEqual(status_by_id["3"], "archived")
        self.assertEqual(status_by_id["4"], "forgotten")
        self.assertEqual(status_by_id["5"], "expired")
        self.assertEqual([i["id"] for i in all_data["referenced_by"]], ["9", "8", "7"])

    def test_categories_allowlist_and_truncation_bounds(self):
        tables = {
            "memory_agent": {
                1: {
                    "id": 1,
                    "document": "Root",
                    "lifecycle_status": "active",
                    "related_to": json.dumps(["emails/50", "code/2"]),
                },
                10: {"id": 10, "document": "Ref 1", "lifecycle_status": "active", "related_to": json.dumps(["1"])},
                11: {"id": 11, "document": "Ref 2", "lifecycle_status": "active", "related_to": json.dumps(["1"])},
            },
            "memory_code": {
                2: {"id": 2, "document": "Allowed code target", "lifecycle_status": "active"},
                20: {
                    "id": 20,
                    "document": "Code ref 3",
                    "lifecycle_status": "active",
                    "related_to": json.dumps(["agent/1"]),
                },
            },
            "memory_emails": {
                50: {
                    "id": 50,
                    "document": "Disallowed email",
                    "lifecycle_status": "active",
                    "related_to": json.dumps(["agent/1"]),
                }
            },
        }
        db = FakeRelatedDB(tables)
        with patch.object(api, "get_db_connection", db.connection):
            resp = self._client().get(
                "/memories/agent/1/related?categories=agent,code&limit=2",
                headers=self.AUTH,
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        # emails/50 must not appear in outgoing or incoming, and memory_emails must not be queried
        self.assertEqual([(i["category"], i["id"]) for i in data["related_to"]], [("code", "2")])
        self.assertEqual(len(data["referenced_by"]), 2)
        self.assertTrue(data["truncated"])
        for sql, params in db.all_statements:
            self.assertNotIn("memory_emails", sql)
            self.assertNotIn("memory_emails", params)

    def test_timeout_returns_503_and_validation_rejects_bad_params(self):
        tables = {
            "memory_agent": {
                1: {"id": 1, "document": "Root", "lifecycle_status": "active", "related_to": "[]"}
            }
        }
        db = FakeRelatedDB(tables, fail_on_reverse_scan=True)
        with patch.object(api, "get_db_connection", db.connection):
            timeout_resp = self._client().get("/memories/agent/1/related?categories=agent", headers=self.AUTH)
            missing_resp = self._client().get("/memories/agent/999/related?categories=agent", headers=self.AUTH)
            bad_limit = self._client().get("/memories/agent/1/related?limit=51", headers=self.AUTH)
            bad_doc_limit = self._client().get("/memories/agent/1/related?document_limit=0", headers=self.AUTH)

        self.assertEqual(timeout_resp.status_code, 503)
        self.assertEqual(missing_resp.status_code, 404)
        self.assertEqual(bad_limit.status_code, 422)
        self.assertEqual(bad_doc_limit.status_code, 422)


if __name__ == "__main__":
    unittest.main()


class RelatedCategoryListTests(unittest.TestCase):
    def _call(self, categories):
        db = FakeRelatedDB(tables={"memory_agent": {
            1: {"id": 1, "document": "start", "related_to": '["2","02"]'},
            2: {"id": 2, "document": "target"},
        }})

        with patch.object(api, "get_db_connection", db.connection):
            return api.get_memory_related_endpoint(
                "agent", "1", categories=categories, limit=20, document_limit=240,
                include_inactive=False, token="test",
            )

    def test_omitted_or_wider_category_list_uses_enabled_categories_once(self):
        for categories in (None, "agent,not_enabled"):
            with self.subTest(categories=categories):
                self.assertEqual([item["id"] for item in self._call(categories)["related_to"]], ["2"])

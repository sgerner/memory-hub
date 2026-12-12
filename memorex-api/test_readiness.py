import asyncio
import importlib.util
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import psycopg2
from fastapi.testclient import TestClient

os.environ.setdefault("POSTGRES_PASSWORD", "super-secret-db-password")
os.environ.setdefault("AGENTMEMORY_TOKEN", "super-secret-backend-token")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("api_readiness_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class FakeCursor:
    def __init__(self, *, extensions=None, existing_tables=None, indexes_by_table=None, fail_on_select1=None):
        self.extensions = extensions if extensions is not None else ["vector", "pg_prewarm"]
        self.existing_tables = set(existing_tables if existing_tables is not None else ["memory_agent"])
        self.indexes_by_table = (
            indexes_by_table
            if indexes_by_table is not None
            else {
                "memory_agent": [
                    {
                        "index_name": "memory_agent_embedding_halfvec_hnsw_idx",
                        "indisvalid": True,
                        "indisready": True,
                    }
                ]
            }
        )
        self.fail_on_select1 = fail_on_select1
        self._result = None
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        self.executed.append((query, params))
        normalized = " ".join(query.split())
        if normalized.startswith("SET LOCAL statement_timeout"):
            self._result = None
        elif normalized == "SELECT 1 AS ok":
            if self.fail_on_select1 is not None:
                raise self.fail_on_select1
            self._result = {"ok": 1}
        elif "FROM pg_extension" in normalized:
            requested = set(params[0]) if params else set()
            self._result = [{"extname": ext} for ext in self.extensions if ext in requested]
        elif "SELECT to_regclass" in normalized:
            table_ref = params[0] if params else ""
            table_name = table_ref.removeprefix("public.")
            self._result = {"table_ref": table_name if table_name in self.existing_tables else None}
        elif "FROM pg_index" in normalized:
            table_name = params[0] if params else ""
            self._result = list(self.indexes_by_table.get(table_name, []))
        else:
            raise AssertionError(f"Unexpected query: {normalized}")

    def fetchone(self):
        return self._result

    def fetchall(self):
        return self._result if isinstance(self._result, list) else []


class FakeConnection:
    def __init__(self, cursor_factory, *, closed=0, close_on_error=False):
        self._cursor_factory = cursor_factory
        self.closed = closed
        self.close_on_error = close_on_error
        self.autocommit = False
        self.committed = 0
        self.rolled_back = 0

    def cursor(self):
        if self.closed:
            raise psycopg2.InterfaceError("connection already closed")
        return self._cursor_factory()

    def commit(self):
        if self.closed:
            raise psycopg2.InterfaceError("connection already closed")
        self.committed += 1

    def rollback(self):
        if self.closed:
            raise psycopg2.InterfaceError("connection already closed")
        self.rolled_back += 1


class FakePool:
    def __init__(self, connections):
        self._connections = list(connections)
        self.put_calls = []
        self.closed = False

    def getconn(self):
        if not self._connections:
            raise psycopg2.OperationalError("connection refused to host=memory-db password=super-secret-db-password")
        return self._connections.pop(0)

    def putconn(self, conn, close=False):
        self.put_calls.append((conn, close))


class ReadinessAndPoolTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)

    def test_health_stays_200_when_database_pool_is_unavailable(self):
        with patch.object(api, "db_pool", None):
            response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "healthy"})

    def test_ready_returns_200_when_all_checks_pass(self):
        conn = FakeConnection(lambda: FakeCursor())
        pool = FakePool([conn])
        with patch.object(api, "db_pool", pool):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ready")
        self.assertTrue(body["checks"]["database"]["ok"])
        self.assertTrue(body["checks"]["extensions"]["ok"])
        self.assertEqual(body["checks"]["extensions"]["installed"], ["pg_prewarm", "vector"])
        self.assertTrue(body["checks"]["indexes"]["ok"])
        self.assertEqual(body["checks"]["indexes"]["checked_tables"], ["memory_agent"])
        self.assertNotIn("authenticated", body)

    def test_ready_with_valid_and_invalid_authorization_header(self):
        conn = FakeConnection(lambda: FakeCursor())
        pool = FakePool([conn])
        with patch.object(api, "db_pool", pool):
            ok_response = self.client.get("/ready", headers={"Authorization": f"Bearer {api.AUTH_TOKEN}"})
            bad_response = self.client.get("/ready", headers={"Authorization": "Bearer wrong-token"})

        self.assertEqual(ok_response.status_code, 200)
        self.assertTrue(ok_response.json().get("authenticated"))
        self.assertEqual(bad_response.status_code, 403)

    def test_ready_returns_503_when_db_pool_is_none(self):
        with patch.object(api, "db_pool", None):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "not_ready")
        self.assertFalse(body["checks"]["database"]["ok"])
        self.assertIn("not initialized", body["checks"]["database"]["error"])

    def test_ready_returns_503_when_postgres_is_down_without_leaking_secrets(self):
        error = psycopg2.OperationalError(
            "could not connect to server: password=super-secret-db-password token=super-secret-backend-token"
        )
        conn = FakeConnection(lambda: FakeCursor(fail_on_select1=error))
        pool = FakePool([conn])
        with patch.object(api, "db_pool", pool):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "not_ready")
        self.assertFalse(body["checks"]["database"]["ok"])
        self.assertIn("error", body["checks"]["database"])
        self.assertNotIn("super-secret-db-password", response.text)
        self.assertNotIn("super-secret-backend-token", response.text)
        self.assertNotIn("Traceback", response.text)
        self.assertEqual(pool.put_calls[-1][1], True)

    def test_ready_returns_503_when_vector_extension_is_missing(self):
        conn = FakeConnection(lambda: FakeCursor(extensions=["pg_prewarm"]))
        pool = FakePool([conn])
        with patch.object(api, "db_pool", pool):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "not_ready")
        self.assertTrue(body["checks"]["database"]["ok"])
        self.assertFalse(body["checks"]["extensions"]["ok"])
        self.assertEqual(body["checks"]["extensions"]["missing"], ["vector"])
        self.assertIn("vector", body["checks"]["extensions"]["error"])

    def test_ready_returns_503_when_category_table_has_invalid_index(self):
        conn = FakeConnection(
            lambda: FakeCursor(
                existing_tables=["memory_agent"],
                indexes_by_table={
                    "memory_agent": [
                        {
                            "index_name": "memory_agent_embedding_halfvec_hnsw_idx",
                            "indisvalid": False,
                            "indisready": True,
                        }
                    ]
                },
            )
        )
        pool = FakePool([conn])
        with patch.object(api, "db_pool", pool):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "not_ready")
        self.assertTrue(body["checks"]["database"]["ok"])
        self.assertTrue(body["checks"]["extensions"]["ok"])
        self.assertFalse(body["checks"]["indexes"]["ok"])
        self.assertEqual(
            body["checks"]["indexes"]["invalid_indexes"],
            ["memory_agent.memory_agent_embedding_halfvec_hnsw_idx"],
        )

    def test_ready_enforces_bounded_timeout(self):
        def slow_check(_timeout_ms):
            time.sleep(0.3)
            return True, {}

        with patch.object(api, "READINESS_TIMEOUT_SECONDS", 0.05), patch.object(
            api, "_run_readiness_checks", side_effect=slow_check
        ):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["status"], "not_ready")
        self.assertIn("timed out", body["checks"]["database"]["error"])

    def test_get_db_connection_handles_none_pool_without_attribute_error(self):
        with patch.object(api, "db_pool", None):
            with self.assertRaises(RuntimeError):
                with api.get_db_connection():
                    pass

    def test_get_db_connection_replaces_closed_connection_and_discards_broken_one(self):
        closed_conn = FakeConnection(lambda: FakeCursor(), closed=1)
        healthy_conn = FakeConnection(lambda: FakeCursor(), closed=0)
        pool = FakePool([closed_conn, healthy_conn])

        with patch.object(api, "db_pool", pool):
            with api.get_db_connection() as conn:
                self.assertIs(conn, healthy_conn)

        self.assertEqual(pool.put_calls[0], (closed_conn, True))
        self.assertEqual(pool.put_calls[1], (healthy_conn, False))

    def test_get_db_connection_does_not_raise_secondary_interface_error_on_closed_conn(self):
        conn = FakeConnection(lambda: FakeCursor(), closed=0)
        pool = FakePool([conn])

        with patch.object(api, "db_pool", pool):
            with self.assertRaises(psycopg2.OperationalError):
                with api.get_db_connection() as active_conn:
                    active_conn.closed = 2
                    raise psycopg2.OperationalError("server closed the connection unexpectedly")

        self.assertEqual(pool.put_calls, [(conn, True)])


if __name__ == "__main__":
    unittest.main()

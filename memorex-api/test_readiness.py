import importlib.util
import os
import sys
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
    def __init__(self, *, has_vector=True, fail_on_query=None):
        self.has_vector = has_vector
        self.fail_on_query = fail_on_query
        self._result = None
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        self.executed.append((query, params))
        if self.fail_on_query is not None:
            raise self.fail_on_query
        if "FROM pg_extension" in query:
            self._result = {"?column?": 1} if self.has_vector else None
        else:
            raise AssertionError(f"Unexpected query: {query}")

    def fetchone(self):
        return self._result


class FakeConnection:
    def __init__(self, cursor_factory, *, closed=0):
        self._cursor_factory = cursor_factory
        self.closed = closed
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
        self.auth_headers = {"Authorization": f"Bearer {api.AUTH_TOKEN}"}

    def test_health_stays_200_when_database_pool_is_unavailable(self):
        with patch.object(api, "db_pool", None):
            response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "healthy"})

    def test_ready_requires_authentication(self):
        response = self.client.get("/ready")
        self.assertIn(response.status_code, (401, 403))

        bad_response = self.client.get("/ready", headers={"Authorization": "Bearer wrong-token"})
        self.assertEqual(bad_response.status_code, 403)

    def test_ready_returns_200_when_vector_and_embedding_probe_succeed(self):
        conn = FakeConnection(lambda: FakeCursor(has_vector=True))
        pool = FakePool([conn])
        with (
            patch.object(api, "db_pool", pool),
            patch.object(api, "get_embedding", return_value=[0.1] * api.EMBEDDING_DIMS) as embed,
        ):
            response = self.client.get("/ready", headers=self.auth_headers)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ready"})
        embed.assert_called_once_with("readiness")

    def test_ready_returns_503_when_embedding_probe_fails(self):
        conn = FakeConnection(lambda: FakeCursor(has_vector=True))
        pool = FakePool([conn])
        with (
            patch.object(api, "db_pool", pool),
            patch.object(api, "get_embedding", return_value=[]),
        ):
            response = self.client.get("/ready", headers=self.auth_headers)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "Memory search unavailable")

    def test_ready_returns_503_when_vector_extension_is_missing(self):
        conn = FakeConnection(lambda: FakeCursor(has_vector=False))
        pool = FakePool([conn])
        with patch.object(api, "db_pool", pool):
            response = self.client.get("/ready", headers=self.auth_headers)

        self.assertEqual(response.status_code, 503)

    def test_ready_returns_503_when_postgres_is_down_without_leaking_secrets(self):
        error = psycopg2.OperationalError(
            "could not connect to server: password=super-secret-db-password token=super-secret-backend-token"
        )
        conn = FakeConnection(lambda: FakeCursor(fail_on_query=error))
        pool = FakePool([conn])
        with patch.object(api, "db_pool", pool):
            response = self.client.get("/ready", headers=self.auth_headers)

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("super-secret-db-password", response.text)
        self.assertNotIn("super-secret-backend-token", response.text)
        self.assertNotIn("Traceback", response.text)
        self.assertEqual(pool.put_calls[-1][1], True)

    def test_malformed_connect_timeout_env_does_not_fail_at_import(self):
        for bad_value, expected in (("not-an-int", 2), ("", 2), ("   ", 2), ("0", 1), ("-5", 1), ("7", 7)):
            with patch.dict(os.environ, {"POSTGRES_CONNECT_TIMEOUT": bad_value}):
                self.assertEqual(api._parse_positive_int_env("POSTGRES_CONNECT_TIMEOUT", 2), expected)

        with patch.dict(os.environ, {"POSTGRES_CONNECT_TIMEOUT": "malformed", "READINESS_TIMEOUT_SECONDS": "bad"}):
            reload_spec = importlib.util.spec_from_file_location(
                "api_readiness_malformed_env_test",
                Path(__file__).with_name("main.py"),
            )
            reloaded = importlib.util.module_from_spec(reload_spec)
            reload_spec.loader.exec_module(reloaded)
            self.assertEqual(reloaded.POSTGRES_CONNECT_TIMEOUT, 2)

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

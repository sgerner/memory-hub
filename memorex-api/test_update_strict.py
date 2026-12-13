import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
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
        psycopg2_mod.extras = extras_mod
        psycopg2_mod.pool = pool_mod
        sys.modules["psycopg2"] = psycopg2_mod
        sys.modules["psycopg2.extras"] = extras_mod
        sys.modules["psycopg2.pool"] = pool_mod

    try:
        import requests  # noqa: F401
    except ImportError:
        requests_mod = types.ModuleType("requests")
        requests_mod.Session = MagicMock
        sys.modules["requests"] = requests_mod


_ensure_optional_stubs()
spec = importlib.util.spec_from_file_location("memorex_api_update_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class StrictUpdateTests(unittest.TestCase):
    def _mock_db(self, rowcount):
        cursor = MagicMock()
        cursor.rowcount = rowcount
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        return conn, cursor

    def test_api1_update_missing_id_returns_404_without_success(self):
        conn, cursor = self._mock_db(rowcount=0)
        with (
            patch.object(api, "get_db_connection") as db,
            patch.object(api, "_ensure_table"),
            patch.object(api, "invalidate_search_cache") as invalidate_cache,
        ):
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(
                    api.MemoryUpdate(
                        id="456",
                        category="obsidian",
                        content="Updated content",
                        metadata={"title": "Missing"},
                    ),
                    token="test",
                )

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.detail, "Memory not found")
        conn.commit.assert_not_called()
        invalidate_cache.assert_not_called()
        self.assertIn("UPDATE ", cursor.execute.call_args.args[0])

    def test_email_identity_conflict_is_atomic(self):
        conn, cursor = self._mock_db(rowcount=0)
        expected = dict.fromkeys(api.MAIL_GUARD_FIELDS)
        expected.update(account="work", uid="4", folder="Inbox")
        with (patch.object(api,"get_db_connection") as db,
              patch.object(api,"_ensure_table"),
              patch.object(api,"existing_columns",return_value=set(expected)|{"lifecycle_status"})):
            db.return_value.__enter__.return_value = conn
            with self.assertRaises(api.HTTPException) as ctx:
                api.update(api.MemoryUpdate(id="42",category="emails",metadata={"uid":"7"},
                                            expected_mail=expected))
        self.assertEqual(ctx.exception.status_code,409)
        sql,values = cursor.execute.call_args.args
        self.assertIn("uid IS NOT DISTINCT FROM %s",sql)
        self.assertIn("lifecycle_status",sql)
        self.assertIn("4",values)
        conn.commit.assert_not_called()

    def test_update_existing_id_commits_and_returns_success(self):
        conn, cursor = self._mock_db(rowcount=1)
        with (
            patch.object(api, "get_db_connection") as db,
            patch.object(api, "_ensure_table"),
            patch.object(api, "invalidate_search_cache") as invalidate_cache,
        ):
            db.return_value.__enter__.return_value = conn
            result = api.update(
                api.MemoryUpdate(
                    id="123",
                    category="documents",
                    content="Updated content",
                    metadata={"title": "Doc"},
                ),
                token="test",
            )

        self.assertEqual(result, {"success": True, "embedding_queued": True})
        conn.commit.assert_called_once()
        invalidate_cache.assert_called_once()
        self.assertIn("UPDATE ", cursor.execute.call_args.args[0])

    def test_update_and_cascade_update_share_strict_handler(self):
        routes = {
            route.path: route.endpoint
            for route in api.app.routes
            if getattr(route, "path", None) in {"/update", "/cascade-update"}
        }
        self.assertIn("/update", routes)
        self.assertIn("/cascade-update", routes)
        self.assertIs(routes["/update"], api.update)
        self.assertIs(routes["/cascade-update"], api.update)


if __name__ == "__main__":
    unittest.main()

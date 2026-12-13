import contextlib
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

API_PATH = Path(__file__).with_name("main.py")
api_spec = importlib.util.spec_from_file_location("api_email_thread_under_test", API_PATH)
api = importlib.util.module_from_spec(api_spec)
sys.modules[api_spec.name] = api
api_spec.loader.exec_module(api)

FULL_COLS = {
    "id", "document", "account", "message_id", "in_reply_to",
    "references_ids", "date", "lifecycle_status",
}


class EmailThreadEndpointTests(unittest.TestCase):
    def _mock_db(self, rows=None, fetchone_side_effect=None):
        cursor = MagicMock()
        if fetchone_side_effect is not None:
            cursor.fetchone.side_effect = fetchone_side_effect
        else:
            cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        cursor.fetchall.return_value = rows if rows is not None else []
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        return conn, cursor

    def _call(self, conn, memory_id="2", limit=20, offset=0, columns=None):
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=set(columns or FULL_COLS)
        ):
            db.return_value.__enter__.return_value = conn
            return api.get_email_thread_endpoint(
                memory_id=memory_id, limit=limit, offset=offset, token="test"
            )

    def _thread_rows(self):
        return [
            {
                "id": 2, "document": "x" * 2000, "depth": 0, "thread_total": 2,
                "metadata": {
                    "account": "a@x", "message_id": "<Mid@X>",
                    "in_reply_to": "<Root@X>", "references_ids": "root@x",
                    "date": "2024-01-02T00:00:00Z",
                },
            },
            {
                "id": 1, "document": "root", "depth": 1, "thread_total": 2,
                "metadata": {
                    "account": "a@x", "message_id": "root@x",
                    "in_reply_to": "", "references_ids": "",
                    "date": "2024-01-01T00:00:00Z",
                },
            },
        ]

    def test_chronological_capped_and_paginated(self):
        conn, cursor = self._mock_db(rows=self._thread_rows())
        result = self._call(conn)
        self.assertEqual(result["total"], 2)
        self.assertFalse(result["partial"])
        self.assertEqual([m["id"] for m in result["messages"]], [1, 2])
        self.assertEqual(len(result["messages"][1]["document"]), 1500)
        self.assertEqual(set(result["messages"][0].keys()), {"id", "metadata", "document"})

        conn, _ = self._mock_db(rows=self._thread_rows())
        result = self._call(conn, limit=1, offset=1)
        self.assertEqual([m["id"] for m in result["messages"]], [2])
        self.assertEqual(result["total"], 2)

        conn, _ = self._mock_db(rows=self._thread_rows())
        result = self._call(conn, limit=20, offset=5)
        self.assertEqual(result["messages"], [])
        self.assertEqual(result["total"], 2)

    def test_route_is_registered_and_authenticated(self):
        matches = [
            r for r in api.app.routes
            if getattr(r, "path", None) == "/memories/emails/{memory_id}/thread"
        ]
        self.assertEqual(len(matches), 1)
        self.assertIn("GET", matches[0].methods)
        dependency_calls = [d.call for d in matches[0].dependant.dependencies]
        self.assertIn(api.verify_token, dependency_calls)

    def test_missing_parent_marks_partial(self):
        rows = [self._thread_rows()[0]]
        rows[0] = dict(rows[0], thread_total=1)
        conn, _ = self._mock_db(rows=rows)
        result = self._call(conn)
        self.assertTrue(result["partial"])
        self.assertEqual(result["total"], 1)

    def test_node_limit_marks_partial(self):
        conn, _ = self._mock_db(rows=self._thread_rows())
        with patch.object(api, "EMAIL_THREAD_MAX_NODES", 1):
            self.assertTrue(self._call(conn)["partial"])

    def test_legacy_missing_columns_returns_single_partial(self):
        anchor = {"id": 9, "document": "legacy body", "metadata": {"account": "a@x"}}
        conn, cursor = self._mock_db(
            fetchone_side_effect=[{"to_regclass": "memory_emails"}, anchor]
        )
        result = self._call(conn, memory_id="9", columns={"id", "document", "account"})
        self.assertEqual(result["total"], 1)
        self.assertTrue(result["partial"])
        self.assertEqual([m["id"] for m in result["messages"]], [9])

    def test_legacy_missing_anchor_is_404(self):
        conn, _ = self._mock_db(
            fetchone_side_effect=[{"to_regclass": "memory_emails"}, None]
        )
        with self.assertRaises(api.HTTPException) as ctx:
            self._call(conn, memory_id="9", columns={"id", "document"})
        self.assertEqual(ctx.exception.status_code, 404)

    def test_normalization_helpers(self):
        self.assertEqual(api.normalize_thread_message_id("  <Root@X> "), "root@x")
        self.assertEqual(
            api.thread_reference_tokens("<A@x>  <B@x>\n c@x"),
            ["a@x", "b@x", "c@x"],
        )


class EmailThreadPostgresTests(unittest.TestCase):
    def test_recursive_traversal_against_postgres_when_available(self):
        try:
            import psycopg2
            from psycopg2.extras import RealDictCursor

            conn = psycopg2.connect(
                dbname=os.getenv("TEST_POSTGRES_DB", os.getenv("POSTGRES_DB", "agentmemory")),
                user=os.getenv("TEST_POSTGRES_USER", os.getenv("POSTGRES_USER", "postgres")),
                password=os.getenv("TEST_POSTGRES_PASSWORD", os.getenv("POSTGRES_PASSWORD", "test")),
                host=os.getenv("TEST_POSTGRES_HOST", "127.0.0.1"),
                port=int(os.getenv("TEST_POSTGRES_PORT", "5432")),
                connect_timeout=2,
                cursor_factory=RealDictCursor,
            )
        except Exception:
            self.skipTest("Local PostgreSQL instance not available")

        cols = FULL_COLS | {"subject"}
        rows = [
            # id, document, account, message_id, in_reply_to, references_ids, date, lifecycle, subject
            (1, "root", "a@x", "<Root@X>", "", "", "2024-01-01T00:00:00Z", "active", "Hello"),
            (2, "mid", "a@x", "mid@x", "<Root@X>", "root@x", "2024-01-02T00:00:00Z", "active", "Re: Hello"),
            (3, "child", "a@x", "child@x", "MID@x", "root@x mid@x", "2024-01-03T00:00:00Z", "active", "Re: Hello"),
            (4, "other account", "b@x", "other@x", "root@x", "root@x", "2024-01-01T00:00:00Z", "active", "Re: Hello"),
            (5, "same subject only", "a@x", "unrelated@x", "", "", "2024-01-01T00:00:00Z", "active", "Re: Hello"),
            (6, "archived child", "a@x", "archived@x", "child@x", "child@x", "2024-01-04T00:00:00Z", "archived", "Re: Hello"),
            (7, "cycle a", "a@x", "cycle-a@x", "cycle-b@x", "cycle-b@x", "2024-01-05T00:00:00Z", "active", "Cycle"),
            (8, "cycle b", "a@x", "cycle-b@x", "cycle-a@x", "cycle-a@x", "2024-01-06T00:00:00Z", "active", "Cycle"),
        ]
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TEMP TABLE memory_emails (
                        id INTEGER PRIMARY KEY,
                        document TEXT NOT NULL,
                        account TEXT,
                        message_id TEXT,
                        in_reply_to TEXT,
                        "references_ids" TEXT,
                        date TEXT,
                        lifecycle_status TEXT,
                        subject TEXT
                    )
                    """
                )
                cur.executemany(
                    'INSERT INTO memory_emails (id, document, account, message_id, in_reply_to, "references_ids", date, lifecycle_status, subject) '
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    rows,
                )
            conn.commit()

            @contextlib.contextmanager
            def fake_db():
                yield conn

            with patch.object(api, "get_db_connection", fake_db), patch.object(
                api, "existing_columns", return_value=set(cols)
            ):
                result = api.get_email_thread_endpoint(memory_id="2", limit=20, offset=0, token="test")
                self.assertEqual([m["id"] for m in result["messages"]], [1, 2, 3])
                self.assertEqual(result["total"], 3)
                self.assertFalse(result["partial"])

                cycle = api.get_email_thread_endpoint(memory_id="7", limit=20, offset=0, token="test")
                self.assertEqual([m["id"] for m in cycle["messages"]], [7, 8])
                self.assertEqual(cycle["total"], 2)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

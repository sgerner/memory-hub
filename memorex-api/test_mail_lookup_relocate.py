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

spec = importlib.util.spec_from_file_location("api_mail_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)

FULL_COLS = {
    "id", "document", "embedding", "account", "message_id", "folder", "uid",
    "uidvalidity", "lifecycle_status", "updated_at",
}


def _lookup_request(message_ids, account="mine@example.test"):
    return api.MailLookupRequest(
        account=account,
        messages=[
            {"message_id": mid, "folder": "Archive", "uid": 99, "uidvalidity": "77"}
            for mid in message_ids
        ],
    )


class MailRouteTests(unittest.TestCase):
    def test_routes_registered_and_authenticated(self):
        routes = {
            r.path: r for r in api.app.routes
            if getattr(r, "path", None) in ("/mail/lookup", "/mail/relocate")
        }
        self.assertEqual(set(routes), {"/mail/lookup", "/mail/relocate"})
        for route in routes.values():
            self.assertIn("POST", route.methods)
            deps = [d.call for d in route.dependant.dependencies]
            self.assertIn(api.verify_token, deps)


class MailLookupMockTests(unittest.TestCase):
    def test_unique_match_parallel_and_ambiguous_or_missing_null(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        cursor.fetchall.return_value = [
            {"id": 10, "message_id": "abc@example.test", "msg_key": "abc@example.test"},
            {"id": 11, "message_id": "dup@example.test", "msg_key": "dup@example.test"},
            {"id": 12, "message_id": "dup@example.test", "msg_key": "dup@example.test"},
        ]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=set(FULL_COLS)
        ):
            db.return_value.__enter__.return_value = conn
            result = api.mail_lookup(
                _lookup_request(["<ABC@example.test>", "dup@example.test", "missing@example.test", ""]),
                token="test",
            )
        self.assertEqual(result, {"ids": ["10", None, None, None]})
        main_calls = [c for c in cursor.execute.call_args_list if "ANY(%s)" in c.args[0]]
        self.assertEqual(len(main_calls), 1)
        sql, params = main_calls[0].args
        self.assertIn("account = %s", sql)
        self.assertIn("lifecycle_status", sql)
        self.assertEqual(params[0], "mine@example.test")
        self.assertEqual(params[1], ["abc@example.test", "dup@example.test", "missing@example.test"])

    def test_missing_table_returns_all_null(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": None}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            result = api.mail_lookup(_lookup_request(["a@example.test"]), token="test")
        self.assertEqual(result, {"ids": [None]})


class MailModelTests(unittest.TestCase):
    def test_lookup_max_50(self):
        messages = [
            {"message_id": f"m{i}@example.test", "folder": "INBOX", "uid": 1, "uidvalidity": "1"}
            for i in range(51)
        ]
        with self.assertRaises(Exception):
            api.MailLookupRequest(account="mine@example.test", messages=messages)

    def test_account_required_non_empty(self):
        with self.assertRaises(Exception):
            api.MailLookupRequest(account="  ", messages=[])

    def test_relocate_uid_bool_rejected_and_text_accepted(self):
        with self.assertRaises(Exception):
            api.MailRelocateRequest(
                account="a", memory_id="1", message_id="m@x", folder="INBOX", uid=True, uidvalidity="1"
            )
        req = api.MailRelocateRequest(
            account="a", memory_id=7, message_id="m@x", folder="INBOX", uid="12", uidvalidity=34
        )
        self.assertEqual((req.memory_id, req.uid, req.uidvalidity), ("7", 12, "34"))


class MailRelocateMockTests(unittest.TestCase):
    def test_update_only_location_columns(self):
        cursor = MagicMock()
        cursor.fetchone.side_effect = [
            {"to_regclass": "memory_emails"},
            {"id": 5, "account": "mine@example.test", "message_id": "<M@x>", "folder": "INBOX", "uid": "1", "uidvalidity": "9"},
        ]
        cursor.fetchall.return_value = []
        cursor.rowcount = 1
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value=set(FULL_COLS)
        ), patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.mail_relocate(
                api.MailRelocateRequest(
                    account="mine@example.test", memory_id="5", message_id="m@x",
                    folder="Archive", uid=42, uidvalidity="10",
                ),
                token="test",
            )
        self.assertEqual(result["status"], "relocated")
        self.assertEqual(result["memory_id"], "5")
        update_calls = [c for c in cursor.execute.call_args_list if c.args[0].startswith("UPDATE")]
        self.assertEqual(len(update_calls), 1)
        sql, params = update_calls[0].args
        self.assertNotIn("embedding", sql)
        self.assertNotIn("document", sql)
        self.assertNotIn("message_id =", sql.split("WHERE")[0])
        self.assertEqual(params, ["Archive", "42", "10", 5])


def _pg_conn():
    import psycopg2
    from psycopg2.extras import RealDictCursor

    return psycopg2.connect(
        dbname=os.getenv("TEST_POSTGRES_DB", os.getenv("POSTGRES_DB", "agentmemory")),
        user=os.getenv("TEST_POSTGRES_USER", os.getenv("POSTGRES_USER", "postgres")),
        password=os.getenv("TEST_POSTGRES_PASSWORD", os.getenv("POSTGRES_PASSWORD", "test")),
        host=os.getenv("TEST_POSTGRES_HOST", "127.0.0.1"),
        port=int(os.getenv("TEST_POSTGRES_PORT", "5432")),
        connect_timeout=2,
        cursor_factory=RealDictCursor,
    )


class MailPostgresTests(unittest.TestCase):
    def setUp(self):
        try:
            self.conn = _pg_conn()
        except Exception:
            self.skipTest("Local PostgreSQL instance not available")
        with self.conn.cursor() as cur:
            cur.execute(
                """
                CREATE TEMP TABLE memory_emails (
                    id INTEGER PRIMARY KEY,
                    document TEXT NOT NULL,
                    embedding TEXT,
                    account TEXT,
                    message_id TEXT,
                    folder TEXT,
                    uid TEXT,
                    uidvalidity TEXT,
                    lifecycle_status TEXT,
                    updated_at TEXT
                )
                """
            )
            cur.executemany(
                "INSERT INTO memory_emails VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    (1, "body-1", "emb-1", "mine@example.test", "<ABC@example.test>", "INBOX", "1", "11", "active", "100"),
                    # Archived duplicate of the same Message-ID must not make id 1 ambiguous.
                    (2, "archived dup", "emb-2", "mine@example.test", "abc@example.test", "INBOX", "2", "11", "archived", "100"),
                    (3, "ambiguous a", "emb-3", "mine@example.test", "dup@example.test", "INBOX", "3", "11", "active", "100"),
                    (4, "ambiguous b", "emb-4", "mine@example.test", "<dup@example.test>", "Archive", "9", "11", "active", "100"),
                    (5, "other account", "emb-5", "other@example.test", "abc@example.test", "INBOX", "1", "11", "active", "100"),
                    (6, "only archived", "emb-6", "mine@example.test", "arch@example.test", "INBOX", "6", "11", "archived", "100"),
                    (7, "occupant", "emb-7", "mine@example.test", "occupant@example.test", "Archive", "42", "10", "active", "100"),
                ],
            )
        self.conn.commit()

        @contextlib.contextmanager
        def fake_db():
            try:
                yield self.conn
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

        self._db_patch = patch.object(api, "get_db_connection", fake_db)
        self._cols_patch = patch.object(api, "existing_columns", return_value=set(FULL_COLS))
        self._db_patch.start()
        self._cols_patch.start()

    def tearDown(self):
        self._cols_patch.stop()
        self._db_patch.stop()
        self.conn.close()

    def _row(self, row_id):
        with self.conn.cursor() as cur:
            cur.execute("SELECT * FROM memory_emails WHERE id = %s", (row_id,))
            return cur.fetchone()

    def test_lookup_unique_active_even_if_location_differs(self):
        result = api.mail_lookup(
            _lookup_request(["abc@example.test", "dup@example.test", "arch@example.test", "nope@example.test"]),
            token="test",
        )
        self.assertEqual(result, {"ids": ["1", None, None, None]})

    def test_relocate_updates_only_location(self):
        result = api.mail_relocate(
            api.MailRelocateRequest(
                account="mine@example.test", memory_id="1", message_id="ABC@example.test",
                folder="Archive", uid=43, uidvalidity="12",
            ),
            token="test",
        )
        self.assertEqual(result["memory_id"], "1")
        row = self._row(1)
        self.assertEqual((row["folder"], row["uid"], row["uidvalidity"]), ("Archive", "43", "12"))
        self.assertEqual(row["document"], "body-1")
        self.assertEqual(row["embedding"], "emb-1")
        self.assertEqual(row["message_id"], "<ABC@example.test>")
        self.assertEqual(row["lifecycle_status"], "active")

    def test_delayed_reconciliation_cannot_overwrite_a_later_move(self):
        initial = self._row(1)
        stale = api.MailRelocateRequest(
            account="mine@example.test", memory_id="1", message_id="ABC@example.test",
            folder="Archive", uid=43, uidvalidity="12",
            previous={"message_id": "ABC@example.test", "folder": "Old", "uid": 1, "uidvalidity": "9"},
        )
        with self.assertRaises(api.HTTPException) as error:
            api.mail_relocate(stale, token="test")
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self._row(1), initial)

    def test_relocate_location_collision_conflict(self):
        with self.assertRaises(api.HTTPException) as ctx:
            api.mail_relocate(
                api.MailRelocateRequest(
                    account="mine@example.test", memory_id="1", message_id="abc@example.test",
                    folder="Archive", uid=42, uidvalidity="10",
                ),
                token="test",
            )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self._row(1)["folder"], "INBOX")

    def test_relocate_duplicate_message_id_conflict(self):
        with self.assertRaises(api.HTTPException) as ctx:
            api.mail_relocate(
                api.MailRelocateRequest(
                    account="mine@example.test", memory_id="3", message_id="dup@example.test",
                    folder="INBOX", uid=100, uidvalidity="11",
                ),
                token="test",
            )
        self.assertEqual(ctx.exception.status_code, 409)

    def test_relocate_mismatch_and_inactive_are_404(self):
        cases = [
            # wrong account
            dict(account="nope@example.test", memory_id="1", message_id="abc@example.test"),
            # wrong message_id for that id
            dict(account="mine@example.test", memory_id="1", message_id="other@example.test"),
            # archived memory
            dict(account="mine@example.test", memory_id="6", message_id="arch@example.test"),
            # missing id
            dict(account="mine@example.test", memory_id="999", message_id="abc@example.test"),
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(api.HTTPException) as ctx:
                    api.mail_relocate(
                        api.MailRelocateRequest(folder="Archive", uid=50, uidvalidity="11", **case),
                        token="test",
                    )
                self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()

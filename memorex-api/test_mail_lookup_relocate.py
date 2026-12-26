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


class MailReplayLookupRelocateMockTests(unittest.TestCase):
    def test_replay_variants_dedup_then_lookup_relocate_and_delete(self):
        rows = []
        next_id = [100]

        class FakeCursor:
            def __init__(self):
                self._one = None
                self._all = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                params = list(params or [])
                normalized_sql = " ".join(sql.split())
                if normalized_sql.startswith("SELECT to_regclass"):
                    self._one = {"to_regclass": "memory_emails"}
                    self._all = []
                elif normalized_sql.startswith("SET LOCAL "):
                    self._one = None
                    self._all = []
                elif "pg_advisory_xact_lock" in normalized_sql:
                    self._one = None
                    self._all = []
                elif normalized_sql.startswith("SELECT id FROM memory_emails WHERE account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s"):
                    account, msg_key = params
                    matches = [
                        r for r in rows
                        if r["account"] == account and api._mail_message_key(r.get("message_id")) == msg_key
                    ]
                    matches.sort(key=lambda r: r["id"], reverse=True)
                    self._one = {"id": matches[0]["id"]} if matches else None
                    self._all = []
                elif normalized_sql.startswith("SELECT id FROM memory_emails WHERE account = %s AND folder = %s AND uid = %s"):
                    account, folder, uid = params[:3]
                    uidvalidity = params[3] if len(params) > 3 else None
                    matches = [
                        r for r in rows
                        if r["account"] == account and r.get("folder") == folder and r.get("uid") == uid
                        and (uidvalidity is None or r.get("uidvalidity") == uidvalidity)
                    ]
                    self._one = {"id": matches[0]["id"]} if matches else None
                    self._all = []
                elif normalized_sql.startswith("INSERT INTO memory_emails"):
                    cols = [c.strip() for c in normalized_sql.split("(", 1)[1].split(")", 1)[0].split(",")]
                    row = dict(zip(cols, params))
                    row["id"] = next_id[0]
                    next_id[0] += 1
                    row.setdefault("lifecycle_status", "active")
                    rows.append(row)
                    self._one = {"id": row["id"]}
                    self._all = []
                elif "AS msg_key FROM memory_emails t" in normalized_sql:
                    account, keys = params
                    key_set = set(keys)
                    self._all = [
                        {
                            "id": r["id"],
                            "message_id": r.get("message_id"),
                            "msg_key": api._mail_message_key(r.get("message_id")),
                        }
                        for r in rows
                        if r["account"] == account
                        and r.get("lifecycle_status", "active") == "active"
                        and api._mail_message_key(r.get("message_id")) in key_set
                    ]
                    self._one = None
                elif normalized_sql.startswith("SELECT t.account, t.message_id, t.folder, t.uid, t.uidvalidity FROM memory_emails t"):
                    memory_id, account = params
                    match = next(
                        (r for r in rows if r["id"] == memory_id and r["account"] == account and r.get("lifecycle_status", "active") == "active"),
                        None,
                    )
                    self._one = dict(match) if match else None
                    self._all = []
                elif normalized_sql.startswith("SELECT 1 FROM memory_emails t WHERE t.account = %s AND t.id <> %s"):
                    if "btrim(coalesce(t.message_id, ''), ' <>') <> ''" in normalized_sql:
                        account, memory_id, msg_key = params
                        self._all = [
                            {"?column?": 1}
                            for r in rows
                            if r["account"] == account
                            and r["id"] != memory_id
                            and r.get("lifecycle_status", "active") == "active"
                            and api._mail_message_key(r.get("message_id")) == msg_key
                            and api._mail_message_key(r.get("message_id")) != ""
                        ][:1]
                    else:
                        account, memory_id, folder, uid, uidvalidity = params
                        self._all = [
                            {"?column?": 1}
                            for r in rows
                            if r["account"] == account
                            and r["id"] != memory_id
                            and r.get("lifecycle_status", "active") == "active"
                            and r.get("folder") == folder
                            and r.get("uid") == uid
                            and r.get("uidvalidity") == uidvalidity
                        ][:1]
                    self._one = None
                elif normalized_sql.startswith("UPDATE memory_emails SET folder = %s, uid = %s, uidvalidity = %s WHERE id = %s"):
                    folder, uid, uidvalidity, memory_id = params
                    for r in rows:
                        if r["id"] == memory_id:
                            r["folder"] = folder
                            r["uid"] = uid
                            r["uidvalidity"] = uidvalidity
                    self._one = None
                    self._all = []
                elif normalized_sql.startswith("DELETE FROM memory_emails WHERE account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s"):
                    account, msg_key = params
                    deleted = [
                        r for r in rows
                        if r["account"] == account and api._mail_message_key(r.get("message_id")) == msg_key
                    ]
                    for r in deleted:
                        rows.remove(r)
                    self._all = [{"id": r["id"]} for r in deleted]
                    self._one = None
                else:
                    raise AssertionError(f"Unexpected SQL: {normalized_sql}")

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._all)

        conn = MagicMock()
        conn.cursor.side_effect = lambda: FakeCursor()

        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value=set(FULL_COLS)), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn

            # Insert an email in another account to ensure isolation.
            other = api.remember(api.MemoryCreate(
                content="other account mail",
                category="emails",
                metadata=dict(
                    account="other@example.test", folder="INBOX", uid="1", uidvalidity="11",
                    message_id="<abc-123@example.com>",
                ),
            ))
            self.assertFalse(other["memory"].get("deduplicated", False))

            # Replay bracketed, lowercase, and mixed-case variants across folders for target account.
            first = api.remember(api.MemoryCreate(
                content="hello world",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="INBOX", uid="10", uidvalidity="11",
                    message_id="<Abc-123@Example.com>",
                ),
            ))
            second = api.remember(api.MemoryCreate(
                content="hello world",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="Archive", uid="20", uidvalidity="12",
                    message_id="abc-123@example.com",
                ),
            ))
            third = api.remember(api.MemoryCreate(
                content="hello world",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="All Mail", uid="30", uidvalidity="13",
                    message_id="Abc-123@Example.com",
                ),
            ))

            self.assertFalse(first["memory"].get("deduplicated", False))
            self.assertTrue(second["memory"]["deduplicated"])
            self.assertTrue(third["memory"]["deduplicated"])
            self.assertEqual(second["memory"]["id"], first["memory"]["id"])
            self.assertEqual(third["memory"]["id"], first["memory"]["id"])

            mine_rows = [r for r in rows if r["account"] == "mine@example.test"]
            self.assertEqual(len(mine_rows), 1)
            self.assertEqual(mine_rows[0]["message_id"], "Abc-123@Example.com")

            # Lookup returns single row ID and relocate succeeds without HTTP 409.
            lookup = api.mail_lookup(_lookup_request(["<abc-123@example.com>"]), token="test")
            self.assertEqual(lookup, {"ids": [str(first["memory"]["id"])]})

            relocated = api.mail_relocate(
                api.MailRelocateRequest(
                    account="mine@example.test",
                    memory_id=str(first["memory"]["id"]),
                    message_id="ABC-123@EXAMPLE.COM",
                    folder="Archive",
                    uid=20,
                    uidvalidity="12",
                ),
                token="test",
            )
            self.assertEqual(relocated, {"status": "relocated", "memory_id": str(first["memory"]["id"])})
            self.assertEqual(mine_rows[0]["folder"], "Archive")

            # Deleting with uppercase variant removes target account row and preserves other account.
            deleted = api.delete_email(api.EmailDelete(account="mine@example.test", message_id="ABC-123@EXAMPLE.COM"))
            self.assertEqual(deleted["deleted_ids"], [first["memory"]["id"]])
            self.assertEqual([r["account"] for r in rows], ["other@example.test"])

    def test_remember_dedup_query_includes_partial_index_predicate(self):
        executed = []

        class RecordingCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                executed.append((" ".join(sql.split()), list(params or [])))

            def fetchone(self):
                last_sql = executed[-1][0] if executed else ""
                if last_sql.startswith("SELECT id FROM memory_emails"):
                    return {"id": 42}
                return None

        conn = MagicMock()
        conn.cursor.side_effect = lambda: RecordingCursor()

        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value=set(FULL_COLS)), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(api.MemoryCreate(
                content="hello world",
                category="emails",
                metadata=dict(
                    account="mine@example.test",
                    folder="INBOX",
                    uid="10",
                    uidvalidity="11",
                    message_id="<Abc-123@Example.com>",
                ),
            ))

        self.assertTrue(result["memory"]["deduplicated"])
        self.assertEqual(result["memory"]["id"], 42)
        dedup_queries = [sql for sql, _ in executed if sql.startswith("SELECT id FROM memory_emails")]
        self.assertEqual(len(dedup_queries), 1)
        self.assertIn("btrim(coalesce(message_id, ''), ' <>') <> ''", dedup_queries[0])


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

    def test_delete_email_normalized_message_id_against_postgres(self):
        with patch.object(api, "invalidate_search_cache"):
            result = api.delete_email(
                api.EmailDelete(account="mine@example.test", message_id="ABC@EXAMPLE.TEST"),
                token="test",
            )
        self.assertEqual(sorted(result["deleted_ids"]), [1, 2])
        self.assertIsNone(self._row(1))
        self.assertIsNone(self._row(2))
        # Row 5 belongs to other@example.test and must remain untouched.
        self.assertIsNotNone(self._row(5))

    def test_remember_replay_lookup_relocate_delete_and_index_usage_against_postgres(self):
        with self.conn.cursor() as cur:
            cur.execute("DROP TABLE memory_emails")
            cur.execute(
                """
                CREATE TEMP TABLE memory_emails (
                    id SERIAL PRIMARY KEY,
                    document TEXT NOT NULL,
                    embedding TEXT,
                    embedding_source_text TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    embedding_status TEXT,
                    embedding_queued_at TEXT,
                    embedding_started_at TEXT,
                    embedding_finished_at TEXT,
                    embedding_available_at TEXT,
                    embedding_attempts INTEGER,
                    embedding_error TEXT,
                    account TEXT,
                    message_id TEXT,
                    folder TEXT,
                    uid TEXT,
                    uidvalidity TEXT,
                    subject TEXT,
                    sender TEXT,
                    receiver TEXT,
                    date TEXT,
                    lifecycle_status TEXT DEFAULT 'active'
                )
                """
            )
            cur.execute(
                "CREATE INDEX memory_emails_mail_lookup_idx ON memory_emails "
                "(account, lower(btrim(coalesce(message_id, ''), ' <>'))) "
                "WHERE btrim(coalesce(message_id, ''), ' <>') <> ''"
            )
            cur.execute(
                "CREATE INDEX memory_emails_account_date_idx ON memory_emails (account, date)"
            )
            cur.execute("SELECT * FROM memory_emails LIMIT 0")
            columns = {column.name for column in cur.description}
        self.conn.commit()

        with patch.object(api, "_ensure_table"), patch.object(api, "invalidate_search_cache"), \
             patch.object(api, "existing_columns", return_value=columns):
            other = api.remember(api.MemoryCreate(
                content="other account body",
                category="emails",
                metadata=dict(
                    account="other@example.test", folder="INBOX", uid="1", uidvalidity="11",
                    date="2026-03-01", message_id="<Abc-123@Example.com>",
                ),
            ))
            first = api.remember(api.MemoryCreate(
                content="target body",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="INBOX", uid="10", uidvalidity="11",
                    date="2026-03-01", message_id="<Abc-123@Example.com>",
                ),
            ))
            second = api.remember(api.MemoryCreate(
                content="target body",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="Archive", uid="20", uidvalidity="12",
                    date="2026-03-01", message_id="abc-123@example.com",
                ),
            ))
            third = api.remember(api.MemoryCreate(
                content="target body",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="All Mail", uid="30", uidvalidity="13",
                    date="2026-03-01", message_id="Abc-123@Example.com",
                ),
            ))

            self.assertFalse(first["memory"].get("deduplicated", False))
            self.assertTrue(second["memory"]["deduplicated"])
            self.assertTrue(third["memory"]["deduplicated"])
            self.assertEqual(second["memory"]["id"], first["memory"]["id"])
            self.assertEqual(third["memory"]["id"], first["memory"]["id"])

            stored = self._row(first["memory"]["id"])
            self.assertEqual(stored["message_id"], "Abc-123@Example.com")

            lookup = api.mail_lookup(_lookup_request(["<abc-123@example.com>"]), token="test")
            self.assertEqual(lookup, {"ids": [str(first["memory"]["id"])]})

            relocated = api.mail_relocate(
                api.MailRelocateRequest(
                    account="mine@example.test",
                    memory_id=str(first["memory"]["id"]),
                    message_id="abc-123@example.com",
                    folder="Archive",
                    uid=20,
                    uidvalidity="12",
                ),
                token="test",
            )
            self.assertEqual(relocated, {"status": "relocated", "memory_id": str(first["memory"]["id"])})
            self.assertEqual(self._row(first["memory"]["id"])["folder"], "Archive")

            # Verify PostgreSQL planner uses memory_emails_mail_lookup_idx for both queries.
            with self.conn.cursor() as cur:
                cur.execute("SET LOCAL enable_seqscan = off")
                cur.execute(
                    "EXPLAIN SELECT id FROM memory_emails "
                    "WHERE account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s "
                    "AND btrim(coalesce(message_id, ''), ' <>') <> '' "
                    "ORDER BY id DESC LIMIT 1",
                    ("mine@example.test", "abc-123@example.com"),
                )
                select_plan = "\n".join(row["QUERY PLAN"] for row in cur.fetchall())
                self.assertIn("memory_emails_mail_lookup_idx", select_plan)

                cur.execute(
                    "EXPLAIN DELETE FROM memory_emails "
                    "WHERE account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s "
                    "AND btrim(coalesce(message_id, ''), ' <>') <> '' RETURNING id",
                    ("mine@example.test", "abc-123@example.com"),
                )
                delete_plan = "\n".join(row["QUERY PLAN"] for row in cur.fetchall())
                self.assertIn("memory_emails_mail_lookup_idx", delete_plan)

                cur.execute(
                    "EXPLAIN DELETE FROM memory_emails "
                    "WHERE account = %s AND subject = %s AND sender = %s AND receiver = %s AND date = %s "
                    "AND btrim(coalesce(message_id, ''), ' <>') = '' RETURNING id",
                    ("mine@example.test", "Subject", "sender@example.test", "mine@example.test", "2026-03-01"),
                )
                fallback_delete_plan = "\n".join(row["QUERY PLAN"] for row in cur.fetchall())
                self.assertIn("memory_emails_account_date_idx", fallback_delete_plan)
            self.conn.commit()

            deleted = api.delete_email(
                api.EmailDelete(account="mine@example.test", message_id="ABC-123@EXAMPLE.COM"),
                token="test",
            )
            self.assertEqual(deleted["deleted_ids"], [first["memory"]["id"]])
            self.assertIsNone(self._row(first["memory"]["id"]))
            self.assertIsNotNone(self._row(other["memory"]["id"]))

            # Independent exact identifier deletions must purge separate matching rows
            # without triggering metadata fallback, while a reused UID from a different
            # uidvalidity epoch and matching-header rows survive.
            msg_row = api.remember(api.MemoryCreate(
                content="msg match",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="INBOX", uid="100", uidvalidity="11",
                    message_id="<Split-Match@Example.test>",
                    subject="Different", sender="other@example.test", receiver="mine@example.test", date="2026-02-01",
                ),
            ))
            uid_row = api.remember(api.MemoryCreate(
                content="uid match",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="Spam", uid="200", uidvalidity="12",
                    subject="Another", sender="another@example.test", receiver="mine@example.test", date="2026-02-02",
                ),
            ))
            reused_uid_old_epoch = api.remember(api.MemoryCreate(
                content="reused uid old epoch",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="Spam", uid="200", uidvalidity="11",
                    message_id="<Keep-Old-Epoch@Example.test>",
                    subject="Keep Me", sender="friend@example.test", receiver="mine@example.test", date="2026-01-01",
                ),
            ))
            fallback_row = api.remember(api.MemoryCreate(
                content="metadata fallback match",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="All Mail", uid="300", uidvalidity="11",
                    subject="Spam Offer", sender="spam@example.test", receiver="mine@example.test", date="2026-03-01",
                ),
            ))
            distinct_msg_same_headers = api.remember(api.MemoryCreate(
                content="distinct message same headers",
                category="emails",
                metadata=dict(
                    account="mine@example.test", folder="INBOX", uid="301", uidvalidity="11",
                    message_id="<Distinct-Same-Headers@Example.test>",
                    subject="Spam Offer", sender="spam@example.test", receiver="mine@example.test", date="2026-03-01",
                ),
            ))

            multi_deleted = api.delete_email(
                api.EmailDelete(
                    account="mine@example.test",
                    folder="Spam",
                    uid="200",
                    uidvalidity="12",
                    message_id="split-match@example.test",
                    subject="Spam Offer",
                    sender="spam@example.test",
                    receiver="mine@example.test",
                    date="2026-03-01",
                ),
                token="test",
            )
            self.assertEqual(
                multi_deleted["deleted_ids"],
                [msg_row["memory"]["id"], uid_row["memory"]["id"]],
            )
            self.assertIsNone(self._row(msg_row["memory"]["id"]))
            self.assertIsNone(self._row(uid_row["memory"]["id"]))
            self.assertIsNotNone(self._row(reused_uid_old_epoch["memory"]["id"]))
            self.assertIsNotNone(self._row(fallback_row["memory"]["id"]))
            self.assertIsNotNone(self._row(distinct_msg_same_headers["memory"]["id"]))

            # When all exact attempts miss, metadata fallback deletes only rows with a blank
            # stored Message-ID while preserving rows with a distinct stored Message-ID.
            fallback_deleted = api.delete_email(
                api.EmailDelete(
                    account="mine@example.test",
                    folder="Spam",
                    uid="200",
                    uidvalidity="12",
                    message_id="miss@example.test",
                    subject="Spam Offer",
                    sender="spam@example.test",
                    receiver="mine@example.test",
                    date="2026-03-01",
                ),
                token="test",
            )
            self.assertEqual(fallback_deleted["deleted_ids"], [fallback_row["memory"]["id"]])
            self.assertIsNone(self._row(fallback_row["memory"]["id"]))
            self.assertIsNotNone(self._row(reused_uid_old_epoch["memory"]["id"]))
            self.assertIsNotNone(self._row(distinct_msg_same_headers["memory"]["id"]))


if __name__ == "__main__":
    unittest.main()

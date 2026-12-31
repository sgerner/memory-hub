import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""
spec = importlib.util.spec_from_file_location("api_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)

class PurgeTests(unittest.TestCase):
    def test_missing_message_id_purges_across_folders_and_keeps_other_accounts(self):
        rows = [
            dict(id=1, account="mine", folder="All Mail", uid="9001", subject="Letter", sender="sender", receiver="me", date="today"),
            dict(id=2, account="other", folder="All Mail", uid="9001", subject="Letter", sender="sender", receiver="me", date="today"),
        ]
        cursor = MagicMock()
        def execute(sql, values):
            if "to_regclass" in sql:
                cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
                return
            fields = [part.split(" = ")[0] for part in sql.split(" WHERE ")[1].split(" RETURNING")[0].split(" AND ")]
            deleted = [row for row in rows if all(row.get(key) == value for key, value in zip(fields, values))]
            cursor.fetchall.return_value = [{"id": row["id"]} for row in deleted]
            for row in deleted:
                rows.remove(row)
        cursor.execute.side_effect = execute
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(api, "existing_columns", return_value=set(rows[0])), patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(api.EmailDelete(account="mine", folder="Trash", uid="312", subject="Letter", sender="sender", receiver="me", date="today"))
        self.assertEqual(result["deleted_ids"], [1])
        self.assertEqual([r["id"] for r in rows], [2])

    def test_one_fallback_field_is_not_enough(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        cursor.fetchall.return_value = []
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(api, "existing_columns", return_value={"account", "folder", "uid", "subject"}), patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            api.delete_email(api.EmailDelete(account="mine", folder="Trash", uid="312", subject="Letter"))
        delete_calls = [call for call in cursor.execute.call_args_list if call.args[0].startswith("DELETE FROM ")]
        self.assertEqual(len(delete_calls), 1)

    def test_delete_email_matches_bracketed_and_mixed_case_message_id_in_target_account(self):
        for query_message_id in ("<abc-123@example.com>", "abc-123@example.com", "ABC-123@EXAMPLE.COM"):
            with self.subTest(query_message_id=query_message_id):
                rows = [
                    dict(id=1, account="mine", message_id="<Abc-123@Example.com>"),
                    dict(id=2, account="mine", message_id="ABC-123@example.com"),
                    dict(id=3, account="other", message_id="abc-123@example.com"),
                ]
                executed_sql = []
                cursor = MagicMock()

                def execute(sql, values):
                    if "to_regclass" in sql:
                        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
                        return
                    executed_sql.append((sql, list(values)))
                    self.assertIn("account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s", sql)
                    target_account, target_key = values
                    deleted = [
                        row for row in rows
                        if row["account"] == target_account
                        and api._mail_message_key(row.get("message_id")) == target_key
                    ]
                    cursor.fetchall.return_value = [{"id": row["id"]} for row in deleted]
                    for row in deleted:
                        rows.remove(row)

                cursor.execute.side_effect = execute
                conn = MagicMock()
                conn.cursor.return_value.__enter__.return_value = cursor
                with patch.object(api, "get_db_connection") as db, \
                     patch.object(api, "existing_columns", return_value={"account", "message_id"}), \
                     patch.object(api, "invalidate_search_cache"):
                    db.return_value.__enter__.return_value = conn
                    result = api.delete_email(api.EmailDelete(account="mine", message_id=query_message_id))

                self.assertEqual(result["deleted_ids"], [1, 2])
                self.assertEqual(result["deleted_count"], 2)
                self.assertEqual([r["id"] for r in rows], [3])
                self.assertEqual(executed_sql[0][1], ["mine", "abc-123@example.com"])

    @staticmethod
    def _run_synthetic_delete(rows, existing_cols, payload):
        executed_sql = []
        cursor = MagicMock()

        def row_matches(row, where_sql, values):
            clauses = where_sql.split(" AND ")
            val_iter = iter(values)
            for clause in clauses:
                if clause == "lower(btrim(coalesce(message_id, ''), ' <>')) = %s":
                    expected = next(val_iter)
                    if api._mail_message_key(row.get("message_id")) != expected:
                        return False
                elif clause == "btrim(coalesce(message_id, ''), ' <>') = ''":
                    if api._mail_message_key(row.get("message_id")) != "":
                        return False
                elif clause == "btrim(coalesce(message_id, ''), ' <>') <> ''":
                    if api._mail_message_key(row.get("message_id")) == "":
                        return False
                else:
                    field = clause.split(" = ")[0]
                    expected = next(val_iter)
                    if row.get(field) != expected:
                        return False
            return True

        def execute(sql, values):
            if "to_regclass" in sql:
                cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
                return
            executed_sql.append((sql, list(values)))
            where_sql = sql.split(" WHERE ", 1)[1].split(" RETURNING", 1)[0]
            deleted = [row for row in rows if row_matches(row, where_sql, values)]
            cursor.fetchall.return_value = [{"id": row["id"]} for row in deleted]
            for row in deleted:
                rows.remove(row)

        cursor.execute.side_effect = execute
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value=existing_cols), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(payload)
        return result, executed_sql

    def test_matched_message_id_skips_metadata_fallback_and_preserves_inbox_rows(self):
        rows = [
            dict(
                id=1, account="mine", folder="Trash", uid="301", uidvalidity="10",
                message_id="<target@example.com>",
                subject="Weekly Digest", sender="news@example.com", receiver="me@example.com", date="2026-03-01",
            ),
            dict(
                id=2, account="mine", folder="INBOX", uid="401", uidvalidity="11",
                message_id="<other-inbox@example.com>",
                subject="Weekly Digest", sender="news@example.com", receiver="me@example.com", date="2026-03-01",
            ),
            dict(
                id=3, account="mine", folder="INBOX", uid="402", uidvalidity="11",
                message_id=None,
                subject="Weekly Digest", sender="news@example.com", receiver="me@example.com", date="2026-03-01",
            ),
        ]
        existing_cols = {"account", "folder", "uid", "uidvalidity", "message_id", "subject", "sender", "receiver", "date"}
        payload = api.EmailDelete(
            account="mine", folder="Trash", uid="301", uidvalidity="10",
            message_id="<target@example.com>",
            subject="Weekly Digest", sender="news@example.com", receiver="me@example.com", date="2026-03-01",
        )

        result, executed_sql = self._run_synthetic_delete(rows, existing_cols, payload)

        self.assertEqual(result["deleted_ids"], [1])
        self.assertEqual([r["id"] for r in rows], [2, 3])
        self.assertEqual(len(executed_sql), 2)
        self.assertIn("lower(btrim(coalesce(message_id, ''), ' <>')) = %s", executed_sql[0][0])
        self.assertIn("folder = %s AND uid = %s AND uidvalidity = %s", executed_sql[1][0])
        self.assertTrue(all("subject = %s" not in sql for sql, _ in executed_sql))

    def test_matched_folder_uid_uidvalidity_skips_metadata_fallback(self):
        rows = [
            dict(
                id=1, account="mine", folder="Trash", uid="301", uidvalidity="10",
                message_id=None,
                subject="Receipt", sender="billing@example.com", receiver="me@example.com", date="2026-03-02",
            ),
            dict(
                id=2, account="mine", folder="INBOX", uid="401", uidvalidity="11",
                message_id="<inbox-receipt@example.com>",
                subject="Receipt", sender="billing@example.com", receiver="me@example.com", date="2026-03-02",
            ),
            dict(
                id=3, account="mine", folder="INBOX", uid="402", uidvalidity="11",
                message_id="",
                subject="Receipt", sender="billing@example.com", receiver="me@example.com", date="2026-03-02",
            ),
        ]
        existing_cols = {"account", "folder", "uid", "uidvalidity", "message_id", "subject", "sender", "receiver", "date"}
        payload = api.EmailDelete(
            account="mine", folder="Trash", uid="301", uidvalidity="10",
            message_id="<quarantine-only@example.com>",
            subject="Receipt", sender="billing@example.com", receiver="me@example.com", date="2026-03-02",
        )

        result, executed_sql = self._run_synthetic_delete(rows, existing_cols, payload)

        self.assertEqual(result["deleted_ids"], [1])
        self.assertEqual([r["id"] for r in rows], [2, 3])
        self.assertEqual(len(executed_sql), 2)
        self.assertTrue(all("subject = %s" not in sql for sql, _ in executed_sql))

    def test_unmatched_exact_delete_fallback_only_deletes_legacy_rows_without_message_id(self):
        rows = [
            dict(
                id=1, account="mine", folder="INBOX", uid="501", uidvalidity="11",
                message_id="<distinct-inbox@example.com>",
                subject="Alert", sender="alerts@example.com", receiver="me@example.com", date="2026-03-03",
            ),
            dict(
                id=2, account="mine", folder="INBOX", uid="502", uidvalidity="11",
                message_id=None,
                subject="Alert", sender="alerts@example.com", receiver="me@example.com", date="2026-03-03",
            ),
            dict(
                id=3, account="mine", folder="All Mail", uid="503", uidvalidity="11",
                message_id=" <> ",
                subject="Alert", sender="alerts@example.com", receiver="me@example.com", date="2026-03-03",
            ),
            dict(
                id=4, account="other", folder="INBOX", uid="504", uidvalidity="11",
                message_id=None,
                subject="Alert", sender="alerts@example.com", receiver="me@example.com", date="2026-03-03",
            ),
        ]
        existing_cols = {"account", "folder", "uid", "uidvalidity", "message_id", "subject", "sender", "receiver", "date"}
        payload = api.EmailDelete(
            account="mine", folder="Spam", uid="999", uidvalidity="10",
            message_id="<never-ingested@example.com>",
            subject="Alert", sender="alerts@example.com", receiver="me@example.com", date="2026-03-03",
        )

        result, executed_sql = self._run_synthetic_delete(rows, existing_cols, payload)

        self.assertEqual(result["deleted_ids"], [2, 3])
        self.assertEqual([r["id"] for r in rows], [1, 4])
        self.assertEqual(len(executed_sql), 3)
        self.assertIn("btrim(coalesce(message_id, ''), ' <>') = ''", executed_sql[2][0])

    def test_delete_email_purges_separate_rows_matching_different_exact_identifiers_and_skips_fallback(self):
        rows = [
            dict(
                id=1,
                account="mine",
                folder="INBOX",
                uid="10",
                uidvalidity="11",
                message_id="<Hit@Example.com>",
                subject="Different Subject",
                sender="other@example.com",
                receiver="me@example.com",
                date="2026-02-01",
            ),
            dict(
                id=2,
                account="mine",
                folder="Spam",
                uid="42",
                uidvalidity="12",
                message_id=None,
                subject="Another Subject",
                sender="another@example.com",
                receiver="me@example.com",
                date="2026-02-02",
            ),
            dict(
                id=3,
                account="mine",
                folder="All Mail",
                uid="99",
                uidvalidity="11",
                message_id=None,
                subject="Spam Offer",
                sender="spam@example.com",
                receiver="me@example.com",
                date="2026-03-01",
            ),
            dict(
                id=4,
                account="other",
                folder="Spam",
                uid="42",
                uidvalidity="12",
                message_id="<hit@example.com>",
                subject="Spam Offer",
                sender="spam@example.com",
                receiver="me@example.com",
                date="2026-03-01",
            ),
            dict(
                id=5,
                account="mine",
                folder="INBOX",
                uid="77",
                uidvalidity="12",
                message_id="<keep@example.com>",
                subject="Keep Me",
                sender="friend@example.com",
                receiver="me@example.com",
                date="2026-03-02",
            ),
        ]
        cols = {"account", "folder", "uid", "uidvalidity", "message_id", "subject", "sender", "receiver", "date"}
        payload = api.EmailDelete(
            account="mine",
            folder="Spam",
            uid="42",
            uidvalidity="12",
            message_id="hit@example.com",
            subject="Spam Offer",
            sender="spam@example.com",
            receiver="me@example.com",
            date="2026-03-01",
        )

        result, executed_sql = self._run_synthetic_delete(rows, cols, payload)

        self.assertEqual(result["deleted_ids"], [1, 2])
        self.assertEqual(result["deleted_count"], 2)
        self.assertEqual([r["id"] for r in rows], [3, 4, 5])
        self.assertEqual(len(executed_sql), 2)
        self.assertIn("account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s", executed_sql[0][0])
        self.assertEqual(executed_sql[0][1], ["mine", "hit@example.com"])
        self.assertIn("account = %s AND folder = %s AND uid = %s AND uidvalidity = %s", executed_sql[1][0])
        self.assertEqual(executed_sql[1][1], ["mine", "Spam", "42", "12"])
        self.assertTrue(all("subject = %s" not in sql for sql, _ in executed_sql))

    def test_delete_email_single_identifier_runs_one_indexed_delete(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        cursor.fetchall.return_value = [{"id": 10}]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        cols = {"account", "folder", "uid", "uidvalidity", "message_id", "subject", "sender", "receiver", "date"}
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value=cols), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(api.EmailDelete(
                account="mine",
                message_id="<hit@example.com>",
            ))

        self.assertEqual(result["deleted_ids"], [10])
        self.assertEqual(result["deleted_count"], 1)
        delete_calls = [call for call in cursor.execute.call_args_list if call.args[0].startswith("DELETE FROM ")]
        self.assertEqual(len(delete_calls), 1)
        sql, values = delete_calls[0].args
        self.assertIn("account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s", sql)
        self.assertEqual(values, ["mine", "hit@example.com"])

    def test_delete_email_reused_uid_mismatched_uidvalidity_falls_back_to_blank_message_id_metadata(self):
        rows = [
            dict(
                id=10,
                account="mine",
                folder="Spam",
                uid="42",
                uidvalidity="11",
                message_id="<old-epoch@example.com>",
                subject="Important Old Mail",
                sender="friend@example.com",
                receiver="me@example.com",
                date="2026-01-01",
            ),
            dict(
                id=20,
                account="mine",
                folder="INBOX",
                uid="99",
                uidvalidity="11",
                message_id=None,
                subject="Spam Offer",
                sender="spam@example.com",
                receiver="me@example.com",
                date="2026-03-01",
            ),
            dict(
                id=30,
                account="mine",
                folder="INBOX",
                uid="100",
                uidvalidity="11",
                message_id="<distinct-same-headers@example.com>",
                subject="Spam Offer",
                sender="spam@example.com",
                receiver="me@example.com",
                date="2026-03-01",
            ),
        ]
        cols = {"account", "folder", "uid", "uidvalidity", "message_id", "subject", "sender", "receiver", "date"}
        payload = api.EmailDelete(
            account="mine",
            folder="Spam",
            uid="42",
            uidvalidity="12",
            message_id="<miss@example.com>",
            subject="Spam Offer",
            sender="spam@example.com",
            receiver="me@example.com",
            date="2026-03-01",
        )

        result, executed_sql = self._run_synthetic_delete(rows, cols, payload)

        self.assertEqual(result["deleted_ids"], [20])
        self.assertEqual(result["deleted_count"], 1)
        self.assertEqual([r["id"] for r in rows], [10, 30])
        self.assertEqual(len(executed_sql), 3)
        self.assertIn("message_id", executed_sql[0][0])
        self.assertIn("account = %s AND folder = %s AND uid = %s AND uidvalidity = %s", executed_sql[1][0])
        self.assertEqual(executed_sql[1][1], ["mine", "Spam", "42", "12"])
        self.assertIn(
            "account = %s AND subject = %s AND sender = %s AND receiver = %s AND date = %s "
            "AND btrim(coalesce(message_id, ''), ' <>') = ''",
            executed_sql[2][0],
        )
        self.assertEqual(executed_sql[2][1], ["mine", "Spam Offer", "spam@example.com", "me@example.com", "2026-03-01"])

    def test_ensure_vector_indexes_creates_account_date_index_for_emails(self):
        def run_bootstrap(email_cols):
            executed_sql = []

            class BootstrapCursor:
                def __init__(self):
                    self._one = None
                    self._all = []

                def execute(self, query, params=None):
                    executed_sql.append((query, params))
                    normalized = " ".join(query.split())
                    if "SELECT to_regclass(%s)" in normalized and params == ("public.memory_emails",):
                        self._one = {"to_regclass": "memory_emails"}
                    elif "SELECT to_regclass(%s)" in normalized:
                        self._one = {"to_regclass": None}
                    elif "FROM information_schema.columns" in normalized:
                        self._all = [{"column_name": col} for col in sorted(email_cols)]
                    elif "FROM pg_index i" in normalized:
                        self._one = None

                def fetchone(self):
                    return self._one

                def fetchall(self):
                    return list(self._all)

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

            api.schema_cache.clear()
            conn = MagicMock()
            conn.cursor.return_value = BootstrapCursor()
            with patch.object(api, "get_db_connection") as db:
                db.return_value.__enter__.return_value = conn
                api.ensure_vector_indexes()
            api.schema_cache.clear()
            return executed_sql

        with_date = run_bootstrap({"id", "document", "account", "date"})
        created = [
            sql for sql, _ in with_date
            if "CREATE INDEX CONCURRENTLY memory_emails_account_date_idx ON memory_emails (account, date)" in sql
        ]
        self.assertEqual(len(created), 1)

        without_date = run_bootstrap({"id", "document", "account"})
        skipped = [
            sql for sql, _ in without_date
            if "memory_emails_account_date_idx" in sql
        ]
        self.assertEqual(skipped, [])

    def test_delete_email_absent_table_returns_zero_deletes_for_normal_and_sparse_payloads(self):
        payloads = [
            (
                "normal_quarantine",
                api.EmailDelete(
                    account="mine",
                    folder="Spam",
                    uid="42",
                    uidvalidity="12",
                    message_id="<spam@example.com>",
                    subject="Spam Offer",
                    sender="spam@example.com",
                    receiver="me@example.com",
                    date="2026-03-01",
                ),
            ),
            (
                "sparse_quarantine",
                api.EmailDelete(
                    account="mine",
                    folder="Trash",
                    uid="7",
                    uidvalidity="12",
                    subject="Only Subject",
                ),
            ),
        ]
        for label, payload in payloads:
            with self.subTest(payload=label):
                with api.schema_cache_lock:
                    api.schema_cache.clear()
                cursor = MagicMock()
                cursor.fetchone.return_value = {"to_regclass": None}
                conn = MagicMock()
                conn.cursor.return_value.__enter__.return_value = cursor
                with patch.object(api, "get_db_connection") as db, \
                     patch.object(api, "invalidate_search_cache") as inv:
                    db.return_value.__enter__.return_value = conn
                    result = api.delete_email(payload)

                self.assertEqual(result, {"success": True, "deleted_count": 0, "deleted_ids": []})
                self.assertEqual(cursor.execute.call_count, 1)
                self.assertIn("to_regclass", cursor.execute.call_args.args[0])
                inv.assert_not_called()
                with api.schema_cache_lock:
                    self.assertNotIn("memory_emails", api.schema_cache)

    def test_delete_email_partial_schema_guards_missing_columns_without_422(self):
        # Missing account column -> immediate zero-delete.
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value={"id", "document", "message_id"}), \
             patch.object(api, "invalidate_search_cache") as inv:
            db.return_value.__enter__.return_value = conn
            res = api.delete_email(api.EmailDelete(account="mine", message_id="<m@example.com>"))
        self.assertEqual(res, {"success": True, "deleted_count": 0, "deleted_ids": []})
        self.assertEqual(cursor.execute.call_count, 1)
        inv.assert_not_called()

        # Legacy table without uidvalidity: request with folder+uid+uidvalidity and no fallback
        # must skip folder+uid exact delete and return zero-delete HTTP 200 (not 422).
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value={"account", "folder", "uid"}), \
             patch.object(api, "invalidate_search_cache") as inv:
            db.return_value.__enter__.return_value = conn
            res = api.delete_email(api.EmailDelete(account="mine", folder="Trash", uid="5", uidvalidity="99"))
        self.assertEqual(res, {"success": True, "deleted_count": 0, "deleted_ids": []})
        self.assertEqual(cursor.execute.call_count, 1)
        inv.assert_not_called()

        # Partial schema missing folder/uid and with fewer than two fallback columns present
        # returns zero-delete HTTP 200 (not 422).
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value={"account", "subject"}), \
             patch.object(api, "invalidate_search_cache") as inv:
            db.return_value.__enter__.return_value = conn
            res = api.delete_email(
                api.EmailDelete(account="mine", folder="Trash", uid="5", subject="Hello", sender="a@example.com")
            )
        self.assertEqual(res, {"success": True, "deleted_count": 0, "deleted_ids": []})
        self.assertEqual(cursor.execute.call_count, 1)
        inv.assert_not_called()

        # A supplied fallback field with no column must not widen the delete to the other fields.
        rows = [dict(id=11, account="mine", subject="Alert", sender="alerts@example.com")]
        result, executed_sql = self._run_synthetic_delete(
            rows,
            {"account", "subject", "sender"},
            api.EmailDelete(account="mine", subject="Alert", sender="alerts@example.com", date="2026-03-03"),
        )
        self.assertEqual(result, {"success": True, "deleted_count": 0, "deleted_ids": []})
        self.assertEqual(executed_sql, [])
        self.assertEqual([r["id"] for r in rows], [11])

    def test_delete_email_invalid_payloads_raise_422_before_db_access(self):
        invalid_cases = [
            ("empty_account", api.EmailDelete(account="", message_id="<m@example.com>")),
            ("nul_only_account", api.EmailDelete(account="\x00", message_id="<m@example.com>")),
            ("no_identifiers", api.EmailDelete(account="mine")),
            ("folder_without_uid", api.EmailDelete(account="mine", folder="Trash")),
            ("uid_without_folder", api.EmailDelete(account="mine", uid="42")),
            ("single_fallback_only", api.EmailDelete(account="mine", subject="Only One")),
        ]
        for label, payload in invalid_cases:
            with self.subTest(case=label):
                with patch.object(api, "get_db_connection") as db:
                    with self.assertRaises(HTTPException) as ctx:
                        api.delete_email(payload)
                self.assertEqual(ctx.exception.status_code, 422)
                db.assert_not_called()

    def test_existing_columns_does_not_cache_empty_result(self):
        with api.schema_cache_lock:
            api.schema_cache.clear()
        try:
            empty_cursor = MagicMock()
            empty_cursor.fetchall.return_value = []
            self.assertEqual(api.existing_columns(empty_cursor, "memory_emails"), set())
            with api.schema_cache_lock:
                self.assertNotIn("memory_emails", api.schema_cache)

            populated_cursor = MagicMock()
            populated_cursor.fetchall.return_value = [{"column_name": "id"}, {"column_name": "account"}]
            self.assertEqual(api.existing_columns(populated_cursor, "memory_emails"), {"id", "account"})
            with api.schema_cache_lock:
                self.assertEqual(api.schema_cache.get("memory_emails"), ({"id", "account"}, False))
        finally:
            with api.schema_cache_lock:
                api.schema_cache.clear()

    def test_delete_email_with_supersession_columns_deduplicates_exact_matches_and_skips_fallback(self):
        rows = [
            dict(
                id=1,
                account="mine",
                folder="Spam",
                uid="42",
                uidvalidity="12",
                message_id="<dup@example.com>",
                subject="Offer",
                sender="spam@example.com",
                receiver="me@example.com",
                date="2026-03-01",
                supersedes_category=None,
                supersedes_id=None,
                superseded_by_category=None,
                superseded_by_id=None,
            ),
            dict(
                id=2,
                account="mine",
                folder="INBOX",
                uid="99",
                uidvalidity="12",
                message_id=None,
                subject="Offer",
                sender="spam@example.com",
                receiver="me@example.com",
                date="2026-03-01",
                supersedes_category=None,
                supersedes_id=None,
                superseded_by_category=None,
                superseded_by_id=None,
            ),
        ]
        executed_sql = []
        cursor = MagicMock()

        def execute(sql, values=None):
            if "to_regclass" in sql:
                cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
                return
            executed_sql.append((sql, list(values or [])))
            if sql.startswith("SELECT ") and sql.endswith(" FOR UPDATE"):
                if "message_id" in sql or "uidvalidity" in sql:
                    cursor.fetchall.return_value = [dict(rows[0])]
                else:
                    cursor.fetchall.return_value = [dict(rows[1])]
            elif sql.startswith("DELETE FROM memory_emails WHERE id = %s"):
                target_id = values[0]
                before = len(rows)
                rows[:] = [r for r in rows if r["id"] != target_id]
                cursor.rowcount = before - len(rows)

        cursor.execute.side_effect = execute
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        cols = set(rows[0].keys())
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value=cols), \
             patch.object(api, "invalidate_search_cache") as inv:
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(
                api.EmailDelete(
                    account="mine",
                    message_id="<dup@example.com>",
                    folder="Spam",
                    uid="42",
                    uidvalidity="12",
                    subject="Offer",
                    sender="spam@example.com",
                    receiver="me@example.com",
                    date="2026-03-01",
                )
            )

        self.assertEqual(result, {"success": True, "deleted_count": 1, "deleted_ids": [1]})
        self.assertEqual([r["id"] for r in rows], [2])
        self.assertTrue(all("subject = %s" not in sql for sql, _ in executed_sql))
        delete_stmts = [sql for sql, _ in executed_sql if sql.startswith("DELETE FROM ")]
        self.assertEqual(len(delete_stmts), 1)
        inv.assert_called_once_with(["emails"])

    def test_delete_email_with_supersession_columns_demotes_cross_category_predecessor_and_invalidates_both(self):
        tables = {
            "memory_agent": {
                1: {
                    "id": 1,
                    "lifecycle_status": "superseded",
                    "supersedes_category": None,
                    "supersedes_id": None,
                    "superseded_by_category": "emails",
                    "superseded_by_id": "2",
                }
            },
            "memory_emails": {
                2: {
                    "id": 2,
                    "account": "mine",
                    "message_id": "<head@example.com>",
                    "lifecycle_status": "active",
                    "supersedes_category": "agent",
                    "supersedes_id": "1",
                    "superseded_by_category": None,
                    "superseded_by_id": None,
                }
            },
        }
        cursor = MagicMock()

        def execute(sql, values=None):
            vals = list(values or [])
            if "to_regclass" in sql:
                tname = vals[0]
                cursor.fetchone.return_value = {"to_regclass": tname if tname in tables else None}
                return
            if sql.startswith("SELECT ") and " FROM memory_emails WHERE account = %s" in sql:
                cursor.fetchall.return_value = [dict(tables["memory_emails"][2])] if 2 in tables["memory_emails"] else []
                return
            if sql.startswith("SELECT ") and (
                " WHERE id = %s FOR UPDATE" in sql
                or (" WHERE id = %s AND (" in sql and sql.endswith(" FOR UPDATE"))
            ):
                tname = sql.split(" FROM ", 1)[1].split(" WHERE ", 1)[0].strip()
                row = tables.get(tname, {}).get(vals[0])
                cursor.fetchone.return_value = dict(row) if row is not None else None
                return
            if sql.startswith("UPDATE "):
                tname = sql.split()[1]
                set_part = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
                set_cols = [c.split(" = ")[0].strip() for c in set_part.split(",")]
                row = tables[tname][vals[-1]]
                for col, val in zip(set_cols, vals[:-1]):
                    row[col] = val
                cursor.rowcount = 1
                return
            if sql.startswith("DELETE FROM "):
                tname = sql.split()[2]
                removed = tables[tname].pop(vals[0], None)
                cursor.rowcount = 1 if removed is not None else 0
                return
            raise AssertionError(f"Unexpected SQL: {sql}")

        cursor.execute.side_effect = execute
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor

        def fake_existing_columns(_cur, table_name):
            if table_name == "memory_emails":
                return {
                    "id",
                    "account",
                    "message_id",
                    "lifecycle_status",
                    "supersedes_category",
                    "supersedes_id",
                    "superseded_by_category",
                    "superseded_by_id",
                }
            return {
                "id",
                "lifecycle_status",
                "supersedes_category",
                "supersedes_id",
                "superseded_by_category",
                "superseded_by_id",
            }

        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", side_effect=fake_existing_columns), \
             patch.object(api, "invalidate_search_cache") as inv:
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(api.EmailDelete(account="mine", message_id="<head@example.com>"))

        self.assertEqual(result, {"success": True, "deleted_count": 1, "deleted_ids": [2]})
        self.assertNotIn(2, tables["memory_emails"])
        pred = tables["memory_agent"][1]
        self.assertIsNone(pred["superseded_by_id"])
        self.assertIsNone(pred["superseded_by_category"])
        self.assertEqual(pred["lifecycle_status"], "archived")
        inv.assert_called_once()
        self.assertEqual(set(inv.call_args.args[0]), {"emails", "agent"})

    def test_delete_email_zero_matches_skips_cache_invalidation(self):
        for label, cols in (
            ("without_link_cols", {"account", "message_id"}),
            ("with_link_cols", {"account", "message_id", "supersedes_id", "superseded_by_id"}),
        ):
            with self.subTest(schema=label):
                cursor = MagicMock()
                cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
                cursor.fetchall.return_value = []
                conn = MagicMock()
                conn.cursor.return_value.__enter__.return_value = cursor
                with patch.object(api, "get_db_connection") as db, \
                     patch.object(api, "existing_columns", return_value=cols), \
                     patch.object(api, "invalidate_search_cache") as inv:
                    db.return_value.__enter__.return_value = conn
                    result = api.delete_email(api.EmailDelete(account="mine", message_id="<missing@example.com>"))
                self.assertEqual(result, {"success": True, "deleted_count": 0, "deleted_ids": []})
                inv.assert_not_called()

if __name__ == "__main__":
    unittest.main()

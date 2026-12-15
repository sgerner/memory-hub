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
spec = importlib.util.spec_from_file_location("api_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)

class EmailIdentityTests(unittest.TestCase):
    def test_uid_reuse_in_new_epoch_is_inserted(self):
        cursor = MagicMock()
        # No row for the new epoch, then the inserted row ID.
        cursor.fetchone.side_effect = [None, {"id": 2}]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(api, "_ensure_table"), patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(api.MemoryCreate(content="new mail", category="emails", metadata=dict(account="mine", folder="INBOX", uid="1", uidvalidity="11")))
        query, values = cursor.execute.call_args_list[0].args
        self.assertIn("uidvalidity = %s", query)
        self.assertEqual(values, ("mine", "INBOX", "1", "11"))
        self.assertFalse(result["memory"].get("deduplicated", False))

    def test_current_epoch_still_deduplicates(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 1}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(api, "_ensure_table"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(api.MemoryCreate(content="same mail", category="emails", metadata=dict(account="mine", folder="INBOX", uid="1", uidvalidity="11")))
        self.assertTrue(result["memory"]["deduplicated"])
        self.assertEqual(cursor.execute.call_count, 1)

    def test_message_id_deduplicates_across_uidvalidity_epochs(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 7}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(api, "_ensure_table"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(api.MemoryCreate(
                content="same mail",
                category="emails",
                metadata=dict(
                    account="mine", folder="INBOX", uid="1", uidvalidity="12",
                    message_id="message-1@example.test",
                ),
            ))

        query, values = cursor.execute.call_args.args
        self.assertIn("account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s", query)
        self.assertEqual(values, ("mine", "message-1@example.test"))
        self.assertTrue(result["memory"]["deduplicated"])
        self.assertEqual(cursor.execute.call_count, 1)

    def test_message_id_dedup_and_advisory_lock_normalize_brackets_and_case(self):
        lock_keys = []
        dedup_params = []
        for variant in ("<Abc-123@Example.com>", "abc-123@example.com", "ABC-123@EXAMPLE.COM"):
            cursor = MagicMock()
            cursor.fetchone.return_value = {"id": 9}
            conn = MagicMock()
            conn.cursor.return_value.__enter__.return_value = cursor
            with patch.object(api, "get_db_connection") as db, patch.object(api, "_ensure_table"):
                db.return_value.__enter__.return_value = conn
                result = api.remember(api.MemoryCreate(
                    content="replayed mail",
                    category="emails",
                    metadata=dict(
                        account="mine", folder="Archive", uid="42", uidvalidity="12",
                        date="2026-03-01", message_id=variant,
                    ),
                ))
            self.assertTrue(result["memory"]["deduplicated"])
            self.assertEqual(result["memory"]["id"], 9)
            self.assertEqual(cursor.execute.call_count, 2)
            lock_sql, lock_vals = cursor.execute.call_args_list[0].args
            self.assertIn("pg_advisory_xact_lock", lock_sql)
            lock_keys.append(lock_vals[0])
            dedup_sql, dedup_vals = cursor.execute.call_args_list[1].args
            self.assertIn("account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s", dedup_sql)
            dedup_params.append(dedup_vals)

        self.assertEqual(set(lock_keys), {'["mine", "abc-123@example.com"]'})
        self.assertEqual(set(dedup_params), {("mine", "abc-123@example.com")})

    def test_remember_email_strips_outer_angle_brackets_and_preserves_case_on_insert(self):
        cursor = MagicMock()
        # No message_id match, no folder/uid match, then inserted row ID.
        cursor.fetchone.side_effect = [None, None, {"id": 15}]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(api.MemoryCreate(
                content="fresh mail",
                category="emails",
                metadata=dict(
                    account="mine", folder="INBOX", uid="5", uidvalidity="11",
                    message_id=" <Abc-123@Example.com> ",
                ),
            ))
        self.assertFalse(result["memory"].get("deduplicated", False))
        self.assertEqual(result["memory"]["id"], 15)
        insert_sql, insert_vals = cursor.execute.call_args_list[-1].args
        self.assertIn("INSERT INTO memory_emails", insert_sql)
        cols = [c.strip() for c in insert_sql.split("(")[1].split(")")[0].split(",")]
        inserted = dict(zip(cols, insert_vals))
        self.assertEqual(inserted["message_id"], "Abc-123@Example.com")

    def test_legacy_client_only_matches_rows_without_uidvalidity(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 8}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value={"uidvalidity"}):
            db.return_value.__enter__.return_value = conn
            result = api.remember(api.MemoryCreate(
                content="legacy mail",
                category="emails",
                metadata=dict(account="mine", folder="INBOX", uid="1"),
            ))

        query, values = cursor.execute.call_args.args
        self.assertIn("uidvalidity IS NULL", query)
        self.assertEqual(values, ("mine", "INBOX", "1"))
        self.assertTrue(result["memory"]["deduplicated"])

    def test_delete_by_uid_is_scoped_to_uidvalidity(self):
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"id": 7}]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value={"uidvalidity"}), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(api.EmailDelete(
                account="mine", folder="INBOX", uid="1", uidvalidity="12",
            ))

        query, values = cursor.execute.call_args.args
        self.assertIn("account = %s AND folder = %s AND uid = %s AND uidvalidity = %s", query)
        self.assertEqual(values, ["mine", "INBOX", "1", "12"])
        self.assertEqual(result["deleted_ids"], [7])

    def test_delete_legacy_rows_can_use_crossfolder_metadata_fallback(self):
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"id": 7}]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value={"account", "folder", "uid", "subject", "sender"}), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            result = api.delete_email(api.EmailDelete(
                account="mine", folder="Trash", uid="1", uidvalidity="12",
                subject="same subject", sender="sender@example.test",
            ))
        query, values = cursor.execute.call_args.args
        self.assertNotIn("uid =", query)
        self.assertEqual(values, ["mine", "same subject", "sender@example.test"])
        self.assertEqual(result["deleted_ids"], [7])

if __name__ == "__main__":
    unittest.main()


def test_legacy_claim_requires_unique_exact_document():
    cur = MagicMock()
    meta = dict(account="one",folder="inbox",uid="2",uidvalidity="3",
                sender="a",subject="project",date="2026-02-01",message_id="<a@b>")
    cur.fetchall.return_value = [{"id":10}]
    assert api.bind_legacy_mail(cur,meta,"exact body") == 10
    sql, params = cur.execute.call_args_list[0].args
    assert "document=%s" in sql and "FOR UPDATE" in sql and params[-1] == "exact body"
    assert cur.execute.call_args.args[1][-1] == 10
    cur.reset_mock()
    cur.fetchall.return_value = [{"id":1},{"id":2}]
    assert api.bind_legacy_mail(cur,meta,"exact body") is None
    assert cur.execute.call_count == 1
    assert api.bind_legacy_mail(cur,dict(meta,date=""),"exact body") is None
    assert cur.execute.call_count == 1

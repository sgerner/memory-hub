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
        lock_query, lock_values = cursor.execute.call_args_list[0].args
        self.assertIn("pg_advisory_xact_lock", lock_query)
        self.assertEqual(lock_values, ('["mine", ["INBOX", "1"]]',))
        query, values = cursor.execute.call_args_list[1].args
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
        self.assertEqual(cursor.execute.call_count, 2)
        self.assertIn("pg_advisory_xact_lock", cursor.execute.call_args_list[0].args[0])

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

        self.assertEqual(cursor.execute.call_count, 3)
        lock_keys = [call.args[1][0] for call in cursor.execute.call_args_list[:2]]
        self.assertEqual(lock_keys, ['["mine", "message-1@example.test"]', '["mine", ["INBOX", "1"]]'])
        query, values = cursor.execute.call_args.args
        self.assertIn("account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s", query)
        self.assertEqual(values, ("mine", "message-1@example.test"))
        self.assertTrue(result["memory"]["deduplicated"])

    def test_message_id_dedup_and_advisory_lock_normalize_brackets_and_case(self):
        lock_key_sequences = []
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
            self.assertEqual(cursor.execute.call_count, 3)
            seq = []
            for call in cursor.execute.call_args_list[:2]:
                lock_sql, lock_vals = call.args
                self.assertIn("pg_advisory_xact_lock", lock_sql)
                seq.append(lock_vals[0])
            lock_key_sequences.append(tuple(seq))
            dedup_sql, dedup_vals = cursor.execute.call_args_list[2].args
            self.assertIn("account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s", dedup_sql)
            dedup_params.append(dedup_vals)

        self.assertEqual(
            set(lock_key_sequences),
            {('["mine", "abc-123@example.com"]', '["mine", ["Archive", "42"]]')},
        )
        self.assertEqual(set(dedup_params), {("mine", "abc-123@example.com")})

    def test_partial_account_message_id_acquires_advisory_lock(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"id": 19}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, patch.object(api, "_ensure_table"):
            db.return_value.__enter__.return_value = conn
            result = api.remember(api.MemoryCreate(
                content="partial replay",
                category="emails",
                metadata=dict(account="mine", message_id=" <Part-1@Example.com> "),
            ))
        self.assertTrue(result["memory"]["deduplicated"])
        self.assertEqual(result["memory"]["id"], 19)
        self.assertEqual(cursor.execute.call_count, 2)
        lock_sql, lock_vals = cursor.execute.call_args_list[0].args
        self.assertIn("pg_advisory_xact_lock", lock_sql)
        self.assertEqual(lock_vals, ('["mine", "part-1@example.com"]',))

    def test_requests_with_and_without_message_id_share_folder_uid_lock_key_in_order(self):
        def _locks_for(metadata):
            cursor = MagicMock()
            cursor.fetchone.return_value = {"id": 21}
            conn = MagicMock()
            conn.cursor.return_value.__enter__.return_value = cursor
            with patch.object(api, "get_db_connection") as db, \
                 patch.object(api, "_ensure_table"), \
                 patch.object(api, "existing_columns", return_value={"uidvalidity"}):
                db.return_value.__enter__.return_value = conn
                api.remember(api.MemoryCreate(content="mail", category="emails", metadata=metadata))
            return [
                call.args[1][0]
                for call in cursor.execute.call_args_list
                if "pg_advisory_xact_lock" in call.args[0]
            ]

        with_mid = _locks_for(dict(account="mine", folder="INBOX", uid="7", message_id="<Msg@Example.com>"))
        without_mid = _locks_for(dict(account="mine", folder="INBOX", uid="7"))

        self.assertEqual(with_mid, sorted(with_mid))
        self.assertEqual(with_mid, ['["mine", "msg@example.com"]', '["mine", ["INBOX", "7"]]'])
        self.assertEqual(without_mid, ['["mine", ["INBOX", "7"]]'])
        self.assertIn(without_mid[0], with_mid)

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
                    account="mine", folder="INBOX", uid="5", uidvalidity=" 11 ",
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
        self.assertEqual(inserted["uidvalidity"], "11")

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

        self.assertEqual(cursor.execute.call_count, 2)
        lock_sql, lock_vals = cursor.execute.call_args_list[0].args
        self.assertIn("pg_advisory_xact_lock", lock_sql)
        self.assertEqual(lock_vals, ('["mine", ["INBOX", "1"]]',))
        query, values = cursor.execute.call_args.args
        self.assertIn("NULLIF(uidvalidity, '') IS NULL", query)
        self.assertEqual(values, ("mine", "INBOX", "1"))
        self.assertTrue(result["memory"]["deduplicated"])

    def _make_in_memory_db(self, initial_rows=None):
        rows = list(initial_rows or [])
        next_id = [max((r["id"] for r in rows), default=0) + 1]
        locks = []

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
                normalized = " ".join(sql.split())
                if "pg_advisory_xact_lock" in normalized:
                    locks.append(params[0])
                    self._one = None
                    self._all = []
                elif normalized.startswith("SELECT id FROM memory_emails WHERE account = %s AND folder = %s AND uid = %s"):
                    account, folder, uid = params[:3]
                    if "NULLIF(uidvalidity, '') IS NULL" in normalized:
                        matches = [
                            r for r in rows
                            if r.get("account") == account
                            and r.get("folder") == folder
                            and r.get("uid") == uid
                            and (r.get("uidvalidity") is None or r.get("uidvalidity") == "")
                        ]
                    elif "AND uidvalidity = %s" in normalized:
                        uidvalidity = params[3]
                        matches = [
                            r for r in rows
                            if r.get("account") == account
                            and r.get("folder") == folder
                            and r.get("uid") == uid
                            and r.get("uidvalidity") == uidvalidity
                        ]
                    else:
                        raise AssertionError(f"Unexpected uidvalidity filter: {normalized}")
                    matches.sort(key=lambda r: r["id"], reverse=True)
                    self._one = {"id": matches[0]["id"]} if matches else None
                    self._all = []
                elif normalized.startswith("INSERT INTO memory_emails"):
                    cols = [c.strip() for c in normalized.split("(", 1)[1].split(")", 1)[0].split(",")]
                    row = dict(zip(cols, params))
                    row["id"] = next_id[0]
                    next_id[0] += 1
                    rows.append(row)
                    self._one = {"id": row["id"]}
                    self._all = []
                else:
                    raise AssertionError(f"Unexpected SQL: {normalized}")

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._all)

        conn = MagicMock()
        conn.cursor.side_effect = lambda: FakeCursor()
        return conn, rows, locks

    def test_blank_uidvalidity_normalizes_to_null_on_insert_and_deduplicates_on_replay(self):
        self.assertIsNone(api.normalize_uidvalidity(None))
        self.assertIsNone(api.normalize_uidvalidity(""))
        self.assertIsNone(api.normalize_uidvalidity("   "))
        self.assertIsNone(api.normalize_uidvalidity("\x00"))
        self.assertIsNone(api.normalize_uidvalidity(" \x00 \t "))
        self.assertEqual(api.normalize_uidvalidity(" 11 "), "11")
        self.assertEqual(api.normalize_uidvalidity(11), "11")

        conn, rows, locks = self._make_in_memory_db()
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value={"uidvalidity"}), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            first = api.remember(api.MemoryCreate(
                content="blank epoch mail",
                category="emails",
                metadata=dict(account="mine", folder="INBOX", uid="99", uidvalidity=""),
            ))
            second = api.remember(api.MemoryCreate(
                content="blank epoch mail",
                category="emails",
                metadata=dict(account="mine", folder="INBOX", uid="99", uidvalidity="   "),
            ))
            third = api.remember(api.MemoryCreate(
                content="blank epoch mail",
                category="emails",
                metadata=dict(account="mine", folder="INBOX", uid="99", uidvalidity="\x00"),
            ))

        self.assertFalse(first["memory"].get("deduplicated", False))
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["uidvalidity"])
        self.assertTrue(second["memory"]["deduplicated"])
        self.assertEqual(second["memory"]["id"], first["memory"]["id"])
        self.assertTrue(third["memory"]["deduplicated"])
        self.assertEqual(third["memory"]["id"], first["memory"]["id"])
        self.assertEqual(locks, ['["mine", ["INBOX", "99"]]'] * 3)

    def test_blank_uidvalidity_matches_legacy_empty_string_row_but_not_epoched_row(self):
        legacy_conn, legacy_rows, _ = self._make_in_memory_db([
            {"id": 4, "account": "mine", "folder": "INBOX", "uid": "10", "uidvalidity": ""},
        ])
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value={"uidvalidity"}), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = legacy_conn
            matched = api.remember(api.MemoryCreate(
                content="legacy empty string row",
                category="emails",
                metadata=dict(account="mine", folder="INBOX", uid="10", uidvalidity=""),
            ))
        self.assertTrue(matched["memory"]["deduplicated"])
        self.assertEqual(matched["memory"]["id"], 4)
        self.assertEqual(len(legacy_rows), 1)

        epoched_conn, epoched_rows, _ = self._make_in_memory_db([
            {"id": 5, "account": "mine", "folder": "INBOX", "uid": "10", "uidvalidity": "11"},
        ])
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value={"uidvalidity"}), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = epoched_conn
            inserted = api.remember(api.MemoryCreate(
                content="epoch-less request must not match epoched row",
                category="emails",
                metadata=dict(account="mine", folder="INBOX", uid="10", uidvalidity="   "),
            ))
        self.assertFalse(inserted["memory"].get("deduplicated", False))
        self.assertEqual(len(epoched_rows), 2)
        self.assertIsNone(epoched_rows[1]["uidvalidity"])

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
    meta = dict(account="one",folder="inbox",uid="2",uidvalidity=" 3 ",
                sender="a",subject="project",date="2026-02-01",message_id="<a@b>")
    cur.fetchall.return_value = [{"id":10}]
    assert api.bind_legacy_mail(cur,meta,"exact body") == 10
    sql, params = cur.execute.call_args_list[0].args
    assert "document=%s" in sql and "FOR UPDATE" in sql and params[-1] == "exact body"
    assert cur.execute.call_args.args[1] == ("3", "a@b", 10)
    cur.reset_mock()
    cur.fetchall.return_value = [{"id":1},{"id":2}]
    assert api.bind_legacy_mail(cur,meta,"exact body") is None
    assert cur.execute.call_count == 1
    assert api.bind_legacy_mail(cur,dict(meta,date=""),"exact body") is None
    assert cur.execute.call_count == 1
    for blank_validity in ("", "   ", "\x00", None):
        assert api.bind_legacy_mail(cur, dict(meta, uidvalidity=blank_validity), "exact body") is None
    assert cur.execute.call_count == 1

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
                self.rowcount = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                params = list(params or [])
                normalized = " ".join(sql.split())
                self.rowcount = 0
                self._one = None
                self._all = []
                if normalized.startswith("SELECT to_regclass"):
                    self._one = {"to_regclass": "memory_emails"}
                elif "pg_advisory_xact_lock" in normalized:
                    locks.append(params[0])
                elif normalized.startswith("SELECT superseded_by_category, superseded_by_id, lifecycle_status FROM memory_emails WHERE id = %s FOR UPDATE"):
                    row_id = params[0]
                    match = next((r for r in rows if r["id"] == row_id), None)
                    if match is not None:
                        self._one = {
                            "superseded_by_category": match.get("superseded_by_category"),
                            "superseded_by_id": match.get("superseded_by_id"),
                            "lifecycle_status": match.get("lifecycle_status"),
                        }
                        self.rowcount = 1
                elif normalized.startswith("SELECT id FROM memory_emails WHERE account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s"):
                    account, msg_key = params
                    matches = [
                        r for r in rows
                        if r.get("account") == account and api._mail_message_key(r.get("message_id")) == msg_key
                    ]
                    matches.sort(key=lambda r: r["id"], reverse=True)
                    self._one = {"id": matches[0]["id"]} if matches else None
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
                elif normalized.startswith("SELECT t.account, t.message_id, t.folder, t.uid, t.uidvalidity FROM memory_emails t"):
                    memory_id, account = params
                    match = next(
                        (
                            r for r in rows
                            if r["id"] == memory_id
                            and r.get("account") == account
                            and (r.get("lifecycle_status") is None or r.get("lifecycle_status") == "active")
                        ),
                        None,
                    )
                    self._one = dict(match) if match else None
                elif normalized.startswith("SELECT 1 FROM memory_emails t WHERE t.account = %s AND t.id <> %s"):
                    if "btrim(coalesce(t.message_id, ''), ' <>') <> ''" in normalized:
                        account, memory_id, msg_key = params
                        self._all = [
                            {"?column?": 1}
                            for r in rows
                            if r.get("account") == account
                            and r["id"] != memory_id
                            and (r.get("lifecycle_status") is None or r.get("lifecycle_status") == "active")
                            and api._mail_message_key(r.get("message_id")) == msg_key
                            and api._mail_message_key(r.get("message_id")) != ""
                        ][:1]
                    else:
                        account, memory_id, folder, uid, uidvalidity = params
                        self._all = [
                            {"?column?": 1}
                            for r in rows
                            if r.get("account") == account
                            and r["id"] != memory_id
                            and (r.get("lifecycle_status") is None or r.get("lifecycle_status") == "active")
                            and r.get("folder") == folder
                            and r.get("uid") == uid
                            and r.get("uidvalidity") == uidvalidity
                        ][:1]
                elif normalized.startswith("UPDATE memory_emails SET "):
                    set_part = normalized.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
                    cols = [clause.split(" = ")[0].strip() for clause in set_part.split(",")]
                    row_id = params[-1]
                    for r in rows:
                        if r["id"] == row_id:
                            for col, val in zip(cols, params[:-1]):
                                r[col] = val
                            self.rowcount = 1
                            break
                elif normalized.startswith("DELETE FROM memory_emails WHERE account = %s AND folder = %s AND uid = %s AND uidvalidity = %s"):
                    account, folder, uid, uidvalidity = params
                    deleted = [
                        r for r in rows
                        if r.get("account") == account
                        and r.get("folder") == folder
                        and r.get("uid") == uid
                        and r.get("uidvalidity") == uidvalidity
                    ]
                    for r in deleted:
                        rows.remove(r)
                    self._all = [{"id": r["id"]} for r in deleted]
                    self.rowcount = len(deleted)
                elif normalized.startswith("INSERT INTO memory_emails"):
                    cols = [c.strip() for c in normalized.split("(", 1)[1].split(")", 1)[0].split(",")]
                    row = dict(zip(cols, params))
                    row["id"] = next_id[0]
                    next_id[0] += 1
                    rows.append(row)
                    self._one = {"id": row["id"]}
                    self.rowcount = 1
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
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        cursor.fetchall.return_value = [{"id": 7}]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "existing_columns", return_value={"account", "folder", "uid", "uidvalidity"}), \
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
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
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

    def test_update_email_normalizes_message_id_and_uidvalidity_and_preserves_non_email(self):
        email_cols = {"account", "folder", "uid", "uidvalidity", "message_id", "lifecycle_status"}
        conn, rows, _ = self._make_in_memory_db([
            {
                "id": 1,
                "account": "mine",
                "folder": "INBOX",
                "uid": "5",
                "uidvalidity": "10",
                "message_id": "old@example.com",
                "lifecycle_status": "active",
            }
        ])
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value=email_cols), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn
            res = api.update(
                api.MemoryUpdate(
                    id="1",
                    category="emails",
                    metadata={
                        "uidvalidity": " 11 ",
                        "message_id": "  <Abc@Example.com>  ",
                    },
                ),
                token="test",
            )
            self.assertEqual(res, {"success": True, "embedding_queued": False})
            self.assertEqual(rows[0]["uidvalidity"], "11")
            self.assertEqual(rows[0]["message_id"], "Abc@Example.com")

            for blank_validity in ("", "   ", "\x00", " \x00 \t "):
                api.update(
                    api.MemoryUpdate(
                        id="1",
                        category="emails",
                        metadata={"uidvalidity": blank_validity},
                    ),
                    token="test",
                )
                self.assertIsNone(rows[0]["uidvalidity"])

        # Non-email category keeps raw values via normalize_metadata_value.
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": "memory_agent"}
        cursor.rowcount = 1
        agent_conn = MagicMock()
        agent_conn.cursor.return_value.__enter__.return_value = cursor
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = agent_conn
            api.update(
                api.MemoryUpdate(
                    id="1",
                    category="agent",
                    metadata={
                        "uidvalidity": " 11 ",
                        "message_id": "  <Keep@Raw.com>  ",
                    },
                ),
                token="test",
            )
        update_sql, update_vals = cursor.execute.call_args.args
        set_part = update_sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
        set_cols = [clause.split(" = ")[0].strip() for clause in set_part.split(",")]
        updated = dict(zip(set_cols, update_vals[:-1]))
        self.assertEqual(updated["uidvalidity"], " 11 ")
        self.assertEqual(updated["message_id"], "  <Keep@Raw.com>  ")

    def test_update_email_normalized_uidvalidity_supports_remember_relocate_and_delete(self):
        email_cols = {"account", "folder", "uid", "uidvalidity", "message_id", "lifecycle_status"}
        conn, rows, _ = self._make_in_memory_db([
            {
                "id": 1,
                "account": "mine",
                "folder": "INBOX",
                "uid": "5",
                "uidvalidity": "9",
                "message_id": "initial@example.com",
                "lifecycle_status": "active",
            }
        ])
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value=email_cols), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn

            api.update(
                api.MemoryUpdate(
                    id="1",
                    category="emails",
                    metadata={
                        "uidvalidity": " 11 ",
                        "message_id": "  <Abc@Example.com>  ",
                    },
                ),
                token="test",
            )
            self.assertEqual(rows[0]["uidvalidity"], "11")
            self.assertEqual(rows[0]["message_id"], "Abc@Example.com")

            # Follow-up /remember without message_id deduplicates via exact uidvalidity match.
            dedup = api.remember(
                api.MemoryCreate(
                    content="duplicate mail",
                    category="emails",
                    metadata=dict(account="mine", folder="INBOX", uid="5", uidvalidity="11"),
                )
            )
            self.assertTrue(dedup["memory"]["deduplicated"])
            self.assertEqual(dedup["memory"]["id"], 1)
            self.assertEqual(len(rows), 1)

            # Follow-up /mail/relocate succeeds (no HTTP 409) when checking previous.uidvalidity.
            relocated = api.mail_relocate(
                api.MailRelocateRequest(
                    account="mine",
                    memory_id="1",
                    message_id="Abc@Example.com",
                    folder="Archive",
                    uid=25,
                    uidvalidity="12",
                    previous={
                        "message_id": "Abc@Example.com",
                        "folder": "INBOX",
                        "uid": 5,
                        "uidvalidity": "11",
                    },
                ),
                token="test",
            )
            self.assertEqual(relocated, {"status": "relocated", "memory_id": "1"})
            self.assertEqual((rows[0]["folder"], rows[0]["uid"], rows[0]["uidvalidity"]), ("Archive", "25", "12"))

            # Follow-up /delete-email matches by exact uidvalidity.
            deleted = api.delete_email(
                api.EmailDelete(account="mine", folder="Archive", uid="25", uidvalidity="12")
            )
            self.assertEqual(deleted["deleted_ids"], [1])
            self.assertEqual(rows, [])

    def test_update_email_blank_uidvalidity_deduplicates_on_remember(self):
        email_cols = {"account", "folder", "uid", "uidvalidity", "message_id", "lifecycle_status"}
        conn, rows, _ = self._make_in_memory_db([
            {
                "id": 1,
                "account": "mine",
                "folder": "INBOX",
                "uid": "7",
                "uidvalidity": "11",
                "lifecycle_status": "active",
            }
        ])
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value=email_cols), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn

            api.update(
                api.MemoryUpdate(
                    id="1",
                    category="emails",
                    metadata={"uidvalidity": "   "},
                ),
                token="test",
            )
            self.assertIsNone(rows[0]["uidvalidity"])

            dedup = api.remember(
                api.MemoryCreate(
                    content="epoch-less replay",
                    category="emails",
                    metadata=dict(account="mine", folder="INBOX", uid="7", uidvalidity="   "),
                )
            )
            self.assertTrue(dedup["memory"]["deduplicated"])
            self.assertEqual(dedup["memory"]["id"], 1)
            self.assertEqual(len(rows), 1)

    def test_supersede_email_normalized_uidvalidity_supports_remember_relocate_and_delete(self):
        email_cols = {"account", "folder", "uid", "uidvalidity", "message_id", "lifecycle_status"}
        conn, rows, _ = self._make_in_memory_db([
            {
                "id": 1,
                "account": "mine",
                "folder": "INBOX",
                "uid": "21",
                "uidvalidity": "10",
                "message_id": "Old@Example.com",
                "lifecycle_status": "active",
            }
        ])
        with patch.object(api, "get_db_connection") as db, \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "existing_columns", return_value=email_cols), \
             patch.object(api, "invalidate_search_cache"):
            db.return_value.__enter__.return_value = conn

            superseded = api.supersede(
                api.MemorySupersede(
                    previous_category="emails",
                    previous_id="1",
                    content="replacement email body",
                    category="emails",
                    metadata={
                        "account": "mine",
                        "folder": "INBOX",
                        "uid": "22",
                        "uidvalidity": " 11 ",
                        "message_id": "  <New@Example.com>  ",
                        "lifecycle_status": "active",
                    },
                    previous_metadata={
                        "lifecycle_status": "archived",
                        "uidvalidity": "   ",
                        "message_id": "  <Old@Example.com>  ",
                    },
                ),
                token="test",
            )
            new_id = superseded["memory"]["id"]
            self.assertIsNone(rows[0]["uidvalidity"])
            self.assertEqual(rows[0]["message_id"], "Old@Example.com")
            self.assertEqual(rows[1]["uidvalidity"], "11")
            self.assertEqual(rows[1]["message_id"], "New@Example.com")

            # Follow-up /remember deduplicates on the replacement row's normalized uidvalidity.
            dedup = api.remember(
                api.MemoryCreate(
                    content="duplicate replacement",
                    category="emails",
                    metadata=dict(account="mine", folder="INBOX", uid="22", uidvalidity="11"),
                )
            )
            self.assertTrue(dedup["memory"]["deduplicated"])
            self.assertEqual(dedup["memory"]["id"], new_id)

            # Follow-up /mail/relocate succeeds against normalized previous.uidvalidity.
            relocated = api.mail_relocate(
                api.MailRelocateRequest(
                    account="mine",
                    memory_id=str(new_id),
                    message_id="New@Example.com",
                    folder="Archive",
                    uid=33,
                    uidvalidity="12",
                    previous={
                        "message_id": "New@Example.com",
                        "folder": "INBOX",
                        "uid": 22,
                        "uidvalidity": "11",
                    },
                ),
                token="test",
            )
            self.assertEqual(relocated, {"status": "relocated", "memory_id": str(new_id)})

            # Follow-up /delete-email deletes the relocated row by exact uidvalidity.
            deleted = api.delete_email(
                api.EmailDelete(account="mine", folder="Archive", uid="33", uidvalidity="12")
            )
            self.assertEqual(deleted["deleted_ids"], [new_id])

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

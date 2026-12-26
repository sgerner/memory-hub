import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import imap_actions
import ingest_emails as worker
from imap_actions import Provider

SECRET = "fixture-secret-not-real"


def headers_bytes(message_id, subject="Hello", sender="sender@example.test",
                  date="Thu, 01 Jan 2026 00:00:00 +0000"):
    return (
        f"Message-ID: <{message_id}>\r\n"
        f"Subject: {subject}\r\n"
        f"From: {sender}\r\n"
        f"To: recipient@example.test\r\n"
        f"Date: {date}\r\n"
        f"Content-Type: text/plain\r\n\r\n"
    ).encode("utf-8")


def identity_for(folder="INBOX", uid=7, uidvalidity="99",
                 message_id="msg-7@example.test", account="acct"):
    return {
        "account": account,
        "folder": folder,
        "uid": uid,
        "uidvalidity": uidvalidity,
        "message_id": message_id,
    }


class FakeIMAPClient:
    """In-memory IMAPClient stand-in with real MOVE/COPY UID behaviour."""

    def __init__(self, folders=None, move_capable=True, return_copyuid=True,
                 include_uidnext=True, include_exists=True):
        # folders: {name: (flags, uidvalidity)}
        self.folders = {}
        for name, (flags, validity) in (folders or {}).items():
            self.folders[name] = {
                "flags": list(flags),
                "uidvalidity": validity,
                "messages": {},  # uid -> {headers, flags, internaldate, next_uid}
                "next_uid": 1000,
            }
        self.move_capable = move_capable
        self.return_copyuid = return_copyuid
        self.include_uidnext = include_uidnext
        self.include_exists = include_exists
        self.current = None
        self.calls = []
        self.extra_duplicate_on_move = False

    # -- setup helpers -----------------------------------------------------
    def add_message(self, folder, uid, message_id, subject="Hello",
                    sender="sender@example.test",
                    date="Thu, 01 Jan 2026 00:00:00 +0000", flags=()):
        box = self.folders[folder]
        box["messages"][uid] = {
            "headers": headers_bytes(message_id, subject, sender, date),
            "flags": list(flags),
            "internaldate": "2026-01-01 00:00:00+00:00",
        }
        box["next_uid"] = max(box["next_uid"], uid + 1)

    def has_message(self, folder, uid):
        return uid in self.folders[folder]["messages"]

    def message_flags(self, folder, uid):
        return list(self.folders[folder]["messages"][uid]["flags"])

    def calls_named(self, name):
        return [call for call in self.calls if call[0] == name]

    # -- IMAPClient surface --------------------------------------------------
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def login(self, _user, _password):
        self.calls.append(("login",))
        return None

    def has_capability(self, capability):
        return self.move_capable if capability == "MOVE" else True

    def list_folders(self):
        self.calls.append(("list_folders",))
        return [
            (list(box["flags"]), b"/", name)
            for name, box in self.folders.items()
        ]

    def select_folder(self, name, readonly=False):
        if name not in self.folders:
            raise Exception(f"no such folder {name}")
        self.current = name
        self.calls.append(("select_folder", name, readonly))
        box = self.folders[name]
        result = {b"UIDVALIDITY": box["uidvalidity"]}
        if self.include_uidnext:
            result[b"UIDNEXT"] = box["next_uid"]
        if self.include_exists:
            result[b"EXISTS"] = len(box["messages"])
        return result

    def search(self, criteria=("ALL",)):
        self.calls.append(("search", list(criteria)))
        box = self.folders[self.current]
        uids = sorted(box["messages"])
        if criteria and criteria[0] == "HEADER" and len(criteria) >= 3:
            needle = str(criteria[2]).strip("<>")
            return [
                uid for uid in uids
                if needle.encode() in box["messages"][uid]["headers"]
            ]
        if getattr(self, "static_all_search", False):
            return [7]
        if criteria and criteria[0] == "UID" and len(criteria) > 1:
            text = str(criteria[1])
            if ":" in text:
                low, high = text.split(":", 1)
                low_n = int(low) if low.isdigit() else 1
                high_n = int(high) if high.isdigit() else max(uids, default=0)
                return [uid for uid in uids if low_n <= uid <= high_n]
        return uids

    def fetch(self, uids, items):
        self.calls.append(("fetch", list(uids), list(items)))
        box = self.folders[self.current]
        result = {}
        for uid in uids:
            message = box["messages"].get(uid)
            if message is None:
                continue
            result[uid] = {
                b"RFC822.HEADER": message["headers"],
                b"FLAGS": list(message["flags"]),
                b"INTERNALDATE": message["internaldate"],
            }
        return result

    def add_flags(self, uids, flags):
        self.calls.append(("add_flags", list(uids), list(flags)))
        return self._set_flags(uids, flags, add=True)

    def remove_flags(self, uids, flags):
        self.calls.append(("remove_flags", list(uids), list(flags)))
        return self._set_flags(uids, flags, add=False)

    def _set_flags(self, uids, flags, add):
        box = self.folders[self.current]
        result = {}
        for uid in uids:
            message = box["messages"].get(uid)
            if message is None:
                continue
            for flag in flags:
                if add and flag not in message["flags"]:
                    message["flags"].append(flag)
                if not add and flag in message["flags"]:
                    message["flags"].remove(flag)
            result[uid] = tuple(message["flags"])
        return result

    def delete_messages(self, uids):
        return self.add_flags(uids, ["\\Deleted"])

    def uid_expunge(self, uids):
        self.calls.append(("expunge", list(uids) if uids else None))
        box = self.folders[self.current]
        for uid in list(box["messages"]):
            if uids and uid not in uids:
                continue
            if "\\Deleted" in box["messages"][uid]["flags"]:
                del box["messages"][uid]

    def move(self, uids, folder):
        self.calls.append(("move", list(uids), folder))
        return self._transfer(uids, folder, remove=True)

    def copy(self, uids, folder):
        self.calls.append(("copy", list(uids), folder))
        return self._transfer(uids, folder, remove=False)

    def _transfer(self, uids, folder, remove):
        source = self.folders[self.current]
        dest = self.folders[folder]
        new_uids = []
        for uid in uids:
            message = source["messages"].get(uid)
            if message is None:
                continue
            new_uid = dest["next_uid"]
            dest["next_uid"] += 1
            dest["messages"][new_uid] = {
                "headers": message["headers"],
                "flags": list(message["flags"]),
                "internaldate": message["internaldate"],
            }
            new_uids.append(new_uid)
            if remove:
                del source["messages"][uid]
            if self.extra_duplicate_on_move:
                dup_uid = dest["next_uid"]
                dest["next_uid"] += 1
                dest["messages"][dup_uid] = dict(dest["messages"][new_uid])
        if not self.return_copyuid or not new_uids:
            return None
        return (
            f"[COPYUID {dest['uidvalidity']} {uids[0]} {new_uids[0]}]"
        ).encode("utf-8")


def account(**overrides):
    value = {
        "name": "acct",
        "host": "imap.example.test",
        "user": "u",
        "password": SECRET,
    }
    value.update(overrides)
    return value


def standard_fake(**kwargs):
    fake = FakeIMAPClient(
        folders={
            "INBOX": ([b"\\Inbox"], 99),
            "Archive": ([], 55),
            "Sent": ([b"\\Sent"], 56),
            "Trash": ([b"\\Trash"], 57),
            "Drafts": ([b"\\Drafts"], 58),
            "NoSelect": ([b"\\Noselect"], 59),
        },
        **kwargs,
    )
    fake.add_message("INBOX", 7, "msg-7@example.test", subject="Seven")
    return fake


class ProviderTestCase(unittest.TestCase):
    def make_provider(self, fake=None, acct=None, patch_worker_factory=False):
        fake = fake if fake is not None else standard_fake()
        factory_calls = []

        def factory(*args, **_kwargs):
            factory_calls.append(args)
            return fake

        patches = [
            patch.object(worker, "validate_imap_host", lambda host, port: host),
        ]
        if patch_worker_factory:
            patches.append(patch.object(worker, "IMAPClient", factory))
        else:
            patches.append(patch.object(imap_actions, "IMAPClient", factory))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fake = fake
        self.factory_calls = factory_calls
        return Provider(acct if acct is not None else account())


class AccountValidationTests(ProviderTestCase):
    def test_rejects_incomplete_accounts_without_connecting(self):
        for bad in (
            None,
            {},
            {"name": "acct"},
            account(host=""),
            account(user=""),
            account(password=""),
            account(port=0),
            account(port=70000),
            account(archive_folder="  "),
        ):
            with self.subTest(account=bad):
                with self.assertRaises(imap_actions.InvalidAccountError):
                    Provider(bad)

    def test_repr_does_not_leak_password(self):
        provider = Provider(account())
        self.assertEqual(provider.name, "acct")
        self.assertNotIn(SECRET, repr(provider))

    def test_worker_imapclient_patch_point_is_honoured(self):
        provider = self.make_provider(patch_worker_factory=True)
        result = provider.flag(identity_for(), "seen", True)
        self.assertEqual(result["identity"]["uid"], 7)
        self.assertEqual(len(self.factory_calls), 1)


class IdentityValidationTests(ProviderTestCase):
    def test_account_mismatch_rejected_before_connecting(self):
        provider = self.make_provider()
        with self.assertRaises(imap_actions.IdentityMismatchError):
            provider.flag(identity_for(account="other"), "seen", True)
        self.assertEqual(self.factory_calls, [])
        self.assertEqual(self.fake.calls_named("add_flags"), [])

    def test_malformed_identities_rejected_before_connecting(self):
        provider = self.make_provider()
        bad_identities = [
            None,
            {},
            identity_for(uid=0),
            identity_for(uid="not-a-number"),
            identity_for(uid=True),
            identity_for(uidvalidity=""),
            identity_for(message_id=""),
            identity_for(message_id="<>"),
            identity_for(folder=""),
            identity_for(folder="INBOX\r\nINBOX"),
        ]
        for bad in bad_identities:
            with self.subTest(identity=bad):
                with self.assertRaises(ValueError):
                    provider.move(bad, "Archive")
        self.assertEqual(self.factory_calls, [])

    def test_angle_bracket_and_digit_string_forms_are_normalised(self):
        provider = self.make_provider()
        result = provider.flag(
            identity_for(uid="7", uidvalidity=99,
                         message_id="<msg-7@example.test>"),
            "seen", True,
        )
        self.assertEqual(result["identity"], identity_for())


class ListTests(ProviderTestCase):
    def setUp(self):
        self.fake = standard_fake()
        for uid in (10, 20, 30, 40, 50):
            self.fake.add_message(
                "INBOX", uid, f"msg-{uid}@example.test",
                subject=f"Subject {uid}", flags=["\\Seen"] if uid == 50 else [])
        self.provider = self.make_provider(fake=self.fake)

    def test_newest_first_page_with_mapping_fields(self):
        messages = self.provider.list("INBOX", 2)
        self.assertEqual([m["uid"] for m in messages], [50, 40])
        self.assertEqual(messages[0], {
            "folder": "INBOX",
            "uid": 50,
            "uidvalidity": "99",
            "message_id": "msg-50@example.test",
            "subject": "Subject 50",
            "sender": "sender@example.test",
            "date": "Thu, 01 Jan 2026 00:00:00 +0000",
            "flags": ["\\Seen"],
        })

    def test_before_uid_pages_strictly_below(self):
        messages = self.provider.list("INBOX", 2, before_uid=40)
        self.assertEqual([m["uid"] for m in messages], [30, 20])
        self.assertEqual(self.provider.list("INBOX", 2, before_uid=1), [])

    def test_limit_is_clamped_and_folder_case_canonicalised(self):
        messages = self.provider.list("inbox", 999)
        self.assertEqual(len(messages), 6)  # all INBOX fixtures; cap is 50
        self.assertTrue(all(m["folder"] == "INBOX" for m in messages))

    def test_invalid_limit_before_uid_and_folder(self):
        with self.assertRaises(ValueError):
            self.provider.list("INBOX", 0)
        with self.assertRaises(ValueError):
            self.provider.list("INBOX", 2, before_uid=0)
        with self.assertRaises(imap_actions.FolderNotFoundError):
            self.provider.list("Missing", 2)
        with self.assertRaises(imap_actions.FolderNotFoundError):
            self.provider.list("NoSelect", 2)

    def test_dense_folder_uses_single_bounded_uid_window(self):
        fake = FakeIMAPClient(folders={"INBOX": ([b"\\Inbox"], 99)})
        for uid in range(1, 501):
            fake.add_message("INBOX", uid, f"msg-{uid}@example.test")
        fake.folders["INBOX"]["next_uid"] = 501
        provider = self.make_provider(fake=fake)

        messages = provider.list("INBOX", limit=20)
        self.assertEqual([m["uid"] for m in messages], list(range(500, 480, -1)))
        self.assertEqual(
            fake.calls_named("search"),
            [("search", ["UID", "301:*"])],
        )

    def test_sparse_uid_gaps_expand_windows_without_skipping(self):
        fake = FakeIMAPClient(folders={"INBOX": ([b"\\Inbox"], 99)})
        sparse_uids = [5, 10, 500, 2000]
        for uid in sparse_uids:
            fake.add_message("INBOX", uid, f"msg-{uid}@example.test")
        fake.folders["INBOX"]["next_uid"] = 5000
        provider = self.make_provider(fake=fake)

        messages = provider.list("INBOX", limit=3)
        self.assertEqual([m["uid"] for m in messages], [2000, 500, 10])
        searches = [criteria for _, criteria in fake.calls_named("search")]
        self.assertGreater(len(searches), 1)
        self.assertEqual(searches[0], ["UID", "4800:*"])
        self.assertTrue(all(c[0] == "UID" for c in searches))
        self.assertNotIn(["ALL"], searches)

    def test_before_uid_pagination_uses_bounded_window_and_filters_high_uids(self):
        fake = FakeIMAPClient(folders={"INBOX": ([b"\\Inbox"], 99)})
        for uid in range(1, 601):
            fake.add_message("INBOX", uid, f"msg-{uid}@example.test")
        orig_search = fake.search

        def quirky_search(criteria=("ALL",)):
            # Simulate a quirky server that appends a UID >= before_uid.
            return orig_search(criteria) + [600]

        fake.search = quirky_search
        provider = self.make_provider(fake=fake)

        messages = provider.list("INBOX", limit=5, before_uid=550)
        self.assertEqual([m["uid"] for m in messages], [549, 548, 547, 546, 545])
        self.assertEqual(
            fake.calls_named("search"),
            [("search", ["UID", "350:549"])],
        )

    def test_exists_zero_returns_empty_without_search(self):
        fake = FakeIMAPClient(folders={"INBOX": ([b"\\Inbox"], 99)})
        provider = self.make_provider(fake=fake)

        self.assertEqual(provider.list("INBOX", limit=20), [])
        self.assertEqual(fake.calls_named("search"), [])

    def test_missing_uidnext_falls_back_to_all_search(self):
        fake = standard_fake(include_uidnext=False, include_exists=False)
        for uid in (10, 20, 30, 40, 50):
            fake.add_message("INBOX", uid, f"msg-{uid}@example.test")
        provider = self.make_provider(fake=fake)

        messages = provider.list("INBOX", limit=3)
        self.assertEqual([m["uid"] for m in messages], [50, 40, 30])
        self.assertEqual(fake.calls_named("search"), [("search", ["ALL"])])


class FlagTests(ProviderTestCase):
    def test_enable_records_prior_state_for_undo(self):
        provider = self.make_provider()
        result = provider.flag(identity_for(), "seen", True)
        self.assertEqual(result, {
            "identity": identity_for(),
            "undo": {"flag": "seen", "enabled": False},
        })
        self.assertEqual(self.fake.message_flags("INBOX", 7), ["\\Seen"])
        self.assertEqual(
            self.fake.calls_named("add_flags"),
            [("add_flags", [7], ["\\Seen"])])

        reversed_result = provider.flag(result["identity"], **result["undo"])
        self.assertEqual(reversed_result["undo"], {"flag": "seen", "enabled": True})
        self.assertEqual(self.fake.message_flags("INBOX", 7), [])

    def test_disable_flagged_and_already_in_state_undo(self):
        self.fake = standard_fake()
        self.fake.folders["INBOX"]["messages"][7]["flags"] = ["\\Flagged", "\\Seen"]
        provider = self.make_provider(fake=self.fake)
        result = provider.flag(identity_for(), "flagged", False)
        self.assertEqual(result["undo"], {"flag": "flagged", "enabled": True})
        self.assertEqual(self.fake.message_flags("INBOX", 7), ["\\Seen"])

        again = provider.flag(identity_for(), "seen", True)
        self.assertEqual(again["undo"], {"flag": "seen", "enabled": True})

    def test_invalid_flag_and_enabled_rejected_before_connecting(self):
        provider = self.make_provider()
        for flag, enabled in (("answered", True), ("seen", "yes"), ("seen", 1),
                              (None, True)):
            with self.subTest(flag=flag, enabled=enabled):
                with self.assertRaises(ValueError):
                    provider.flag(identity_for(), flag, enabled)
        self.assertEqual(self.factory_calls, [])

    def test_uidvalidity_message_id_and_missing_message_block_mutation(self):
        cases = [
            (identity_for(uidvalidity="100"),
             imap_actions.IdentityMismatchError),
            (identity_for(message_id="other@example.test"),
             imap_actions.IdentityMismatchError),
            (identity_for(uid=404), imap_actions.MessageNotFoundError),
        ]
        for identity, error_type in cases:
            with self.subTest(identity=identity):
                provider = self.make_provider(fake=standard_fake())
                with self.assertRaises(error_type):
                    provider.flag(identity, "seen", True)
                self.assertEqual(self.fake.calls_named("add_flags"), [])
                self.assertEqual(self.fake.calls_named("remove_flags"), [])
                self.assertEqual(self.fake.message_flags("INBOX", 7), [])


class MoveTests(ProviderTestCase):
    def test_move_uses_copyuid_mapping_not_source_uid(self):
        provider = self.make_provider()
        result = provider.move(identity_for(), "Archive")
        self.assertEqual(result["identity"], {
            "account": "acct",
            "folder": "Archive",
            "uid": 1000,
            "uidvalidity": "55",
            "message_id": "msg-7@example.test",
        })
        self.assertEqual(result["undo"], {"folder": "INBOX"})
        self.assertEqual(self.fake.calls_named("search"), [])
        self.assertFalse(self.fake.has_message("INBOX", 7))
        self.assertTrue(self.fake.has_message("Archive", 1000))

        undone = provider.move(result["identity"], **result["undo"])
        self.assertEqual(undone["identity"]["folder"], "INBOX")
        self.assertEqual(undone["undo"], {"folder": "Archive"})
        self.assertEqual(self.fake.calls_named("search"), [])

    def test_move_uses_folder_status_watermark_and_zero_searches_on_copyuid(self):
        fake = standard_fake()
        status_calls = []

        def folder_status(folder, what):
            status_calls.append((folder, list(what)))
            box = fake.folders[folder]
            return {b"UIDVALIDITY": box["uidvalidity"], b"UIDNEXT": box["next_uid"]}

        fake.folder_status = folder_status
        provider = self.make_provider(fake=fake)
        result = provider.move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1000)
        self.assertEqual(fake.calls_named("search"), [])
        self.assertEqual(status_calls, [("Archive", ["UIDNEXT", "UIDVALIDITY"])])

    def test_move_without_copyuid_maps_by_snapshot_and_message_id(self):
        provider = self.make_provider(fake=standard_fake(return_copyuid=False))
        result = provider.move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1000)
        self.assertEqual(result["identity"]["folder"], "Archive")
        self.assertEqual(
            self.fake.calls_named("search"),
            [("search", ["UID", "1000:*"])],
        )

    def test_move_without_copyuid_or_uidnext_falls_back_to_header_search(self):
        fake = standard_fake(return_copyuid=False, include_uidnext=False)
        provider = self.make_provider(fake=fake)
        result = provider.move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1000)
        self.assertEqual(result["identity"]["folder"], "Archive")
        searches = [criteria for _, criteria in fake.calls_named("search")]
        self.assertTrue(searches)
        self.assertTrue(all(c[0] == "HEADER" for c in searches))
        self.assertNotIn(["ALL"], searches)

    def test_move_uidvalidity_rotation_skips_uidnext_range_and_uses_header_search(self):
        fake = standard_fake(return_copyuid=False)
        orig_move = fake.move

        def rotating_move(uids, folder):
            result = orig_move(uids, folder)
            fake.folders[folder]["uidvalidity"] = 999
            return result

        fake.move = rotating_move
        provider = self.make_provider(fake=fake)
        result = provider.move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1000)
        self.assertEqual(result["identity"]["uidvalidity"], "999")
        searches = [criteria for _, criteria in fake.calls_named("search")]
        self.assertTrue(searches)
        self.assertTrue(all(c[0] == "HEADER" for c in searches))

    def test_move_copyuid_uid_mismatch_falls_back_to_uidnext_search(self):
        fake = standard_fake()
        fake.add_message("Archive", 900, "other@example.test")
        orig_move = fake.move

        def wrong_copyuid_move(uids, folder):
            orig_move(uids, folder)
            # Report wrong destination UID 900 (different Message-ID).
            return b"[COPYUID 55 7 900]"

        fake.move = wrong_copyuid_move
        provider = self.make_provider(fake=fake)
        result = provider.move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1000)
        self.assertEqual(
            fake.calls_named("search"),
            [("search", ["UID", "1000:*"])],
        )

    def test_move_copyuid_uidvalidity_mismatch_raises_without_expunging_source(self):
        fake = standard_fake(move_capable=False)
        orig_copy = fake.copy

        def wrong_validity_copy(uids, folder):
            orig_copy(uids, folder)
            return b"[COPYUID 999 7 1000]"

        fake.copy = wrong_validity_copy
        provider = self.make_provider(fake=fake)
        with self.assertRaises(imap_actions.MoveMappingError):
            provider.move(identity_for(), "Archive")
        self.assertTrue(fake.has_message("INBOX", 7))
        self.assertEqual(fake.calls_named("expunge"), [])

    def test_move_mapping_falls_back_to_header_search(self):
        fake = standard_fake(return_copyuid=False)
        fake.static_all_search = True
        provider = self.make_provider(fake=fake)
        result = provider.move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1000)
        self.assertEqual(result["identity"]["folder"], "Archive")

    def test_move_without_move_capability_copies_then_expunges_source(self):
        provider = self.make_provider(
            fake=standard_fake(move_capable=False, return_copyuid=False))
        result = provider.move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1000)
        self.assertEqual(len(self.fake.calls_named("copy")), 1)
        self.assertEqual(len(self.fake.calls_named("move")), 0)
        self.assertEqual(len(self.fake.calls_named("expunge")), 1)
        self.assertFalse(self.fake.has_message("INBOX", 7))
        self.assertTrue(self.fake.has_message("Archive", 1000))

    def test_refuses_move_before_copy_without_targeted_expunge(self):
        fake = standard_fake(move_capable=False)
        fake.has_capability = lambda capability: False
        provider = self.make_provider(fake=fake)
        with self.assertRaisesRegex(Exception, "UIDPLUS"):
            provider.move(identity_for(), "Archive")
        self.assertEqual(fake.calls_named("copy"), [])

    def test_ambiguous_copy_mapping_leaves_source_intact(self):
        for include_uidnext in (True, False):
            with self.subTest(include_uidnext=include_uidnext):
                fake = standard_fake(
                    move_capable=False,
                    return_copyuid=False,
                    include_uidnext=include_uidnext,
                )
                fake.extra_duplicate_on_move = True
                provider = self.make_provider(fake=fake)
                with self.assertRaises(imap_actions.MoveMappingError):
                    provider.move(identity_for(), "Archive")
                # The copy fallback must not delete the source when mapping failed.
                self.assertTrue(fake.has_message("INBOX", 7))
                self.assertEqual(fake.calls_named("expunge"), [])

    def test_destination_validation_blocks_mutation(self):
        provider = self.make_provider()
        for dest, error_type in (
            ("Missing", imap_actions.FolderNotFoundError),
            ("NoSelect", imap_actions.FolderNotFoundError),
            ("Trash", imap_actions.FolderNotFoundError),
            ("Drafts", imap_actions.FolderNotFoundError),
            ("inbox", ValueError),
            ("INBOX", ValueError),
        ):
            with self.subTest(dest=dest):
                with self.assertRaises(error_type):
                    provider.move(identity_for(), dest)
        self.assertEqual(self.fake.calls_named("move"), [])
        self.assertEqual(self.fake.calls_named("copy"), [])
        self.assertTrue(self.fake.has_message("INBOX", 7))

    def test_move_uidvalidity_mismatch_blocks_mutation(self):
        provider = self.make_provider()
        with self.assertRaises(imap_actions.IdentityMismatchError):
            provider.move(identity_for(uidvalidity="123"), "Archive")
        self.assertEqual(self.fake.calls_named("move"), [])
        self.assertTrue(self.fake.has_message("INBOX", 7))


class ArchiveTests(ProviderTestCase):
    def test_configured_archive_folder_is_used(self):
        provider = self.make_provider(acct=account(archive_folder="Archive"))
        result = provider.archive(identity_for())
        self.assertEqual(result["identity"]["folder"], "Archive")
        self.assertEqual(result["undo"], {"folder": "INBOX"})
        self.assertEqual(self.fake.calls_named("search"), [])

    def test_configured_archive_folder_must_exist(self):
        provider = self.make_provider(acct=account(archive_folder="Missing"))
        with self.assertRaises(imap_actions.FolderNotFoundError):
            provider.archive(identity_for())
        self.assertEqual(self.fake.calls_named("move"), [])
        self.assertTrue(self.fake.has_message("INBOX", 7))

    def test_gmail_archive_moves_to_all_mail(self):
        fake = FakeIMAPClient(folders={
            "INBOX": ([b"\\Inbox"], 99),
            "[Gmail]/All Mail": ([b"\\All"], 77),
            "[Gmail]/Sent Mail": ([b"\\Sent"], 78),
        })
        fake.add_message("INBOX", 7, "msg-7@example.test")
        provider = self.make_provider(
            fake=fake, acct=account(host="imap.gmail.com"))
        result = provider.archive(identity_for())
        self.assertEqual(result["identity"], {
            "account": "acct",
            "folder": "[Gmail]/All Mail",
            "uid": 1000,
            "uidvalidity": "77",
            "message_id": "msg-7@example.test",
        })
        self.assertEqual(result["undo"], {"folder": "INBOX"})
        self.assertEqual(
            fake.calls_named("move"),
            [("move", [7], "[Gmail]/All Mail")])
        self.assertEqual(fake.calls_named("search"), [])

    def test_gmail_already_in_all_mail_is_verified_noop(self):
        fake = FakeIMAPClient(folders={
            "INBOX": ([b"\\Inbox"], 99),
            "[Gmail]/All Mail": ([b"\\All"], 77),
        })
        fake.add_message("[Gmail]/All Mail", 7, "msg-7@example.test")
        provider = self.make_provider(
            fake=fake, acct=account(host="imap.gmail.com"))
        labels = {"\\Inbox"}
        fake.get_gmail_labels = lambda uids: {7: labels}
        fake.remove_gmail_labels = lambda uids, values: labels.difference_update(values)
        fake.add_gmail_labels = lambda uids, values: labels.update(values)
        result = provider.archive(identity_for(
            folder="[Gmail]/All Mail", uidvalidity="77"))
        self.assertEqual(result["undo"], {"restore_inbox": True})
        self.assertFalse(labels)
        provider.restore_inbox(result["identity"])
        self.assertEqual(labels, {"\\Inbox"})
        self.assertEqual(result["identity"]["folder"], "[Gmail]/All Mail")
        self.assertEqual(fake.calls_named("move"), [])

    def test_non_gmail_without_archive_folder_refuses(self):
        provider = self.make_provider()
        with self.assertRaises(imap_actions.ArchiveNotConfiguredError):
            provider.archive(identity_for())
        self.assertEqual(self.fake.calls_named("move"), [])
        self.assertTrue(self.fake.has_message("INBOX", 7))


class PoolTests(unittest.TestCase):
    def setUp(self):
        imap_actions.close_pooled_connections()
        self.addCleanup(imap_actions.close_pooled_connections)

    def _run_with_pool(self, factory):
        sentinel_open = object()
        def open_fn(host, port, ssl=True, timeout=None, client_factory=None):
            return factory()
        patches = [
            patch.object(imap_actions, "_REAL_IMAPCLIENT", factory),
            patch.object(imap_actions, "IMAPClient", factory),
            patch.object(worker, "IMAPClient", factory),
            patch.object(imap_actions, "_REAL_OPEN_IMAP_CLIENT", open_fn),
            patch.object(worker, "open_imap_client", open_fn),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return sentinel_open

    def test_pool_reuses_max_two_and_checks_noop_and_ttl(self):
        created = []

        class PooledFake(FakeIMAPClient):
            def __init__(self):
                super().__init__(folders={"INBOX": ([b"\\Inbox"], 99)})
                self.noops = 0
                self.closed = False
                self.fail_noop = False

            def noop(self):
                self.noops += 1
                if self.fail_noop:
                    raise OSError("dead socket")
                return (b"OK", [])

            def __exit__(self, *_args):
                self.closed = True
                return False

        def make():
            inst = PooledFake()
            created.append(inst)
            return inst

        self._run_with_pool(make)
        prov = Provider(account())

        # Sequential checkouts reuse the single pooled connection and call NOOP.
        with prov._connect() as c1:
            self.assertIs(c1, created[0])
        with prov._connect() as c2:
            self.assertIs(c2, created[0])
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].noops, 1)
        self.assertFalse(created[0].closed)

        # Max 2 idle connections per key; 3rd concurrent checkout closes excess on release.
        with prov._connect() as a, prov._connect() as b, prov._connect() as c:
            self.assertEqual(len(created), 3)
            self.assertIsNot(a, b)
            self.assertIsNot(b, c)
        self.assertEqual(sum(1 for inst in created if inst.closed), 1)

        # Failing NOOP evicts and closes the stale connection, replacing with a fresh one.
        for inst in created:
            if not inst.closed:
                inst.fail_noop = True
        with prov._connect() as replacement:
            self.assertIs(replacement, created[-1])
        self.assertTrue(all(inst.closed for inst in created[:-1]))

        # TTL expiration closes idle connection before checkout.
        fresh_inst = created[-1]
        with patch.object(imap_actions, "_POOL_IDLE_TTL_SECONDS", 0.0):
            with prov._connect() as after_ttl:
                self.assertIsNot(after_ttl, fresh_inst)
        self.assertTrue(fresh_inst.closed)

    def test_pool_evicts_and_closes_on_error(self):
        created = []

        class PooledFake(FakeIMAPClient):
            def __init__(self):
                super().__init__(folders={"INBOX": ([b"\\Inbox"], 99)})
                self.closed = False

            def noop(self):
                return (b"OK", [])

            def __exit__(self, *_args):
                self.closed = True
                return False

        def make():
            inst = PooledFake()
            created.append(inst)
            return inst

        self._run_with_pool(make)
        prov = Provider(account())
        with self.assertRaises(RuntimeError):
            with prov._connect():
                raise RuntimeError("boom")
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)
        with prov._connect() as c2:
            self.assertIsNot(c2, created[0])

    def test_verify_message_include_raw_and_extra_items(self):
        class ThridFake(FakeIMAPClient):
            def fetch(self, uids, items):
                result = super().fetch(uids, items)
                if "X-GM-THRID" in items:
                    for data in result.values():
                        data[b"X-GM-THRID"] = 4242
                return result

        fake = ThridFake(folders={"INBOX": ([b"\\Inbox"], 99)})
        fake.add_message("INBOX", 7, "msg-7@example.test")
        self._run_with_pool(lambda: fake)
        prov = Provider(account())
        with prov._connect() as client:
            norm = prov._normalize_identity(identity_for())
            summary, flags = prov._verify_message(client, norm, "INBOX", readonly=True)
            self.assertEqual(summary["message_id"], "msg-7@example.test")
            self.assertEqual(flags, [])
            summary, flags, raw_data = prov._verify_message(
                client, norm, "INBOX", readonly=True,
                extra_items=["X-GM-THRID"], include_raw=True,
            )
            self.assertEqual(summary["message_id"], "msg-7@example.test")
            self.assertEqual(flags, [])
            self.assertEqual(raw_data[b"X-GM-THRID"], 4242)
            self.assertIn(b"RFC822.HEADER", raw_data)


class FolderCacheAndRPCTests(unittest.TestCase):
    def setUp(self):
        imap_actions.close_pooled_connections()
        self.addCleanup(imap_actions.close_pooled_connections)

    def _run_with_pool(self, factory):
        def open_fn(host, port, ssl=True, timeout=None, client_factory=None):
            return factory()
        patches = [
            patch.object(imap_actions, "_REAL_IMAPCLIENT", factory),
            patch.object(imap_actions, "IMAPClient", factory),
            patch.object(worker, "IMAPClient", factory),
            patch.object(imap_actions, "_REAL_OPEN_IMAP_CLIENT", open_fn),
            patch.object(worker, "open_imap_client", open_fn),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _make_pooled_fake(folders=None, with_folder_status=True, **kwargs):
        class PooledFake(FakeIMAPClient):
            def __init__(self):
                super().__init__(
                    folders=folders or {
                        "INBOX": ([b"\\Inbox"], 99),
                        "Archive": ([], 55),
                        "Sent": ([b"\\Sent"], 56),
                    },
                    **kwargs,
                )

            def noop(self):
                self.calls.append(("noop",))
                return (b"OK", [])

        fake = PooledFake()
        if with_folder_status:
            def folder_status(folder, what):
                fake.calls.append(("folder_status", folder, list(what)))
                box = fake.folders[folder]
                return {
                    b"UIDVALIDITY": box["uidvalidity"],
                    b"UIDNEXT": box["next_uid"],
                }
            fake.folder_status = folder_status
        return fake

    def test_folder_cache_hits_across_providers_and_clears_on_close(self):
        fake = self._make_pooled_fake()
        fake.add_message("INBOX", 7, "msg-7@example.test")
        fake.add_message("INBOX", 8, "msg-8@example.test")
        self._run_with_pool(lambda: fake)
        acct = account(archive_folder="Archive")

        # Separate Provider instances (as constructed per HTTP request) share the folder cache.
        Provider(acct).list("INBOX", limit=5)
        Provider(acct).flag(identity_for(uid=7, message_id="msg-7@example.test"), "seen", True)
        moved = Provider(acct).move(identity_for(uid=7, message_id="msg-7@example.test"), "Archive")
        Provider(acct).archive(identity_for(uid=8, message_id="msg-8@example.test"))

        self.assertEqual(moved["identity"]["folder"], "Archive")
        self.assertEqual(len(fake.calls_named("list_folders")), 1)

        # Clearing pooled connections also clears the folder cache.
        imap_actions.close_pooled_connections()
        Provider(acct).list("INBOX", limit=5)
        self.assertEqual(len(fake.calls_named("list_folders")), 2)

    def test_folder_cache_ttl_expiry_refreshes(self):
        fake = self._make_pooled_fake()
        fake.add_message("INBOX", 7, "msg-7@example.test")
        self._run_with_pool(lambda: fake)
        acct = account()

        Provider(acct).list("INBOX", limit=5)
        Provider(acct).list("INBOX", limit=5)
        self.assertEqual(len(fake.calls_named("list_folders")), 1)

        with patch.object(imap_actions, "_FOLDER_CACHE_TTL_SECONDS", 0.0):
            Provider(acct).list("INBOX", limit=5)
        self.assertEqual(len(fake.calls_named("list_folders")), 2)

    def test_folder_cache_miss_refreshes_once_for_newly_added_folders(self):
        fake = self._make_pooled_fake()
        fake.add_message("INBOX", 7, "msg-7@example.test")
        self._run_with_pool(lambda: fake)
        acct = account(archive_folder="NewArchive")

        # Warm the cache before new folders exist.
        Provider(acct).list("INBOX", limit=5)
        self.assertEqual(len(fake.calls_named("list_folders")), 1)

        # Add a new folder and verify list() refreshes once and caches the update.
        fake.folders["Projects"] = {
            "flags": [], "uidvalidity": 70, "messages": {}, "next_uid": 100,
        }
        fake.add_message("Projects", 12, "msg-12@example.test")
        msgs = Provider(acct).list("Projects", limit=5)
        self.assertEqual([m["uid"] for m in msgs], [12])
        self.assertEqual(len(fake.calls_named("list_folders")), 2)
        Provider(acct).list("Projects", limit=5)
        self.assertEqual(len(fake.calls_named("list_folders")), 2)

        # Add another folder and verify flag() refreshes once on miss.
        fake.folders["FollowUp"] = {
            "flags": [], "uidvalidity": 71, "messages": {}, "next_uid": 100,
        }
        fake.add_message("FollowUp", 15, "msg-15@example.test")
        flagged = Provider(acct).flag(
            identity_for(folder="FollowUp", uid=15, uidvalidity="71",
                         message_id="msg-15@example.test"),
            "flagged", True,
        )
        self.assertEqual(flagged["identity"]["folder"], "FollowUp")
        self.assertEqual(len(fake.calls_named("list_folders")), 3)

        # Add a new move destination and verify move() refreshes once on miss.
        fake.folders["Done"] = {
            "flags": [], "uidvalidity": 72, "messages": {}, "next_uid": 200,
        }
        moved = Provider(acct).move(
            identity_for(folder="FollowUp", uid=15, uidvalidity="71",
                         message_id="msg-15@example.test"),
            "Done",
        )
        self.assertEqual(moved["identity"]["folder"], "Done")
        self.assertEqual(len(fake.calls_named("list_folders")), 4)

        # Add the configured archive folder and verify archive() refreshes once on miss.
        fake.folders["NewArchive"] = {
            "flags": [], "uidvalidity": 73, "messages": {}, "next_uid": 300,
        }
        archived = Provider(acct).archive(identity_for())
        self.assertEqual(archived["identity"]["folder"], "NewArchive")
        self.assertEqual(len(fake.calls_named("list_folders")), 5)

        # A genuinely missing folder refreshes once against a warm cache and raises.
        with self.assertRaises(imap_actions.FolderNotFoundError):
            Provider(acct).list("StillMissing", limit=5)
        self.assertEqual(len(fake.calls_named("list_folders")), 6)

    def test_archive_gmail_all_mail_cache_miss_refreshes_once(self):
        fake = self._make_pooled_fake(folders={"INBOX": ([b"\\Inbox"], 99)})
        fake.add_message("INBOX", 7, "msg-7@example.test")
        self._run_with_pool(lambda: fake)
        acct = account(host="imap.gmail.com")

        # Warm the cache when All Mail is not yet listed.
        Provider(acct).list("INBOX", limit=5)
        self.assertEqual(len(fake.calls_named("list_folders")), 1)

        # All Mail appears; archive() catches ArchiveNotConfiguredError and refreshes once.
        fake.folders["[Gmail]/All Mail"] = {
            "flags": [b"\\All"], "uidvalidity": 77, "messages": {}, "next_uid": 1000,
        }
        archived = Provider(acct).archive(identity_for())
        self.assertEqual(archived["identity"]["folder"], "[Gmail]/All Mail")
        self.assertEqual(len(fake.calls_named("list_folders")), 2)

    def test_unpooled_clients_do_not_share_folder_cache(self):
        fake1 = standard_fake()
        fake2 = FakeIMAPClient(folders={"INBOX": ([b"\\Inbox"], 99)})
        fake2.add_message("INBOX", 7, "msg-7@example.test")

        with patch.object(worker, "validate_imap_host", lambda host, port: host):
            with patch.object(imap_actions, "IMAPClient", lambda *a, **kw: fake1):
                Provider(account()).list("Archive", limit=5)
            with patch.object(imap_actions, "IMAPClient", lambda *a, **kw: fake2):
                with self.assertRaises(imap_actions.FolderNotFoundError):
                    Provider(account()).list("Archive", limit=5)
        self.assertEqual(len(fake1.calls_named("list_folders")), 1)
        self.assertEqual(len(fake2.calls_named("list_folders")), 1)

    def test_move_single_pre_verification_and_exact_rpc_count_with_folder_status(self):
        fake = self._make_pooled_fake(with_folder_status=True)
        fake.add_message("INBOX", 7, "msg-7@example.test")
        self._run_with_pool(lambda: fake)
        acct = account()

        # Warm the connection pool and folder cache.
        Provider(acct).list("INBOX", limit=5)
        fake.calls.clear()

        result = Provider(acct).move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1000)

        # Warm pooled move with folder_status + COPYUID:
        # NOOP + SELECT(INBOX, rw) + FETCH([7]) + STATUS(Archive) + MOVE + SELECT(Archive, ro) + FETCH([1000])
        self.assertEqual(fake.calls_named("list_folders"), [])
        self.assertEqual(
            fake.calls_named("select_folder"),
            [("select_folder", "INBOX", False), ("select_folder", "Archive", True)],
        )
        self.assertEqual(
            fake.calls_named("fetch"),
            [
                ("fetch", [7], imap_actions._FETCH_ITEMS),
                ("fetch", [1000], imap_actions._FETCH_ITEMS),
            ],
        )
        self.assertEqual(
            fake.calls_named("folder_status"),
            [("folder_status", "Archive", ["UIDNEXT", "UIDVALIDITY"])],
        )
        self.assertEqual(
            [call[0] for call in fake.calls],
            ["noop", "select_folder", "fetch", "folder_status", "move", "select_folder", "fetch"],
        )

    def test_move_re_verifies_source_when_folder_status_fails_or_missing(self):
        for mode in ("raises", "missing"):
            with self.subTest(mode=mode):
                imap_actions.close_pooled_connections()
                fake = self._make_pooled_fake(with_folder_status=False)
                fake.add_message("INBOX", 7, "msg-7@example.test")
                if mode == "raises":
                    def broken_status(folder, what):
                        fake.calls.append(("folder_status", folder, list(what)))
                        raise RuntimeError("STATUS unsupported")
                    fake.folder_status = broken_status
                self._run_with_pool(lambda: fake)

                result = Provider(account()).move(identity_for(), "Archive")
                self.assertEqual(result["identity"]["uid"], 1000)
                self.assertEqual(
                    fake.calls_named("select_folder"),
                    [
                        ("select_folder", "INBOX", False),
                        ("select_folder", "Archive", True),
                        ("select_folder", "INBOX", False),
                        ("select_folder", "Archive", True),
                    ],
                )
                self.assertEqual(
                    fake.calls_named("fetch"),
                    [
                        ("fetch", [7], imap_actions._FETCH_ITEMS),
                        ("fetch", [7], imap_actions._FETCH_ITEMS),
                        ("fetch", [1000], imap_actions._FETCH_ITEMS),
                    ],
                )

    def test_move_without_copyuid_batches_uidnext_candidate_fetches(self):
        fake = self._make_pooled_fake(with_folder_status=True, return_copyuid=False)
        fake.add_message("INBOX", 7, "msg-7@example.test")
        orig_move = fake.move

        def concurrent_move(uids, folder):
            # Simulate 50 concurrent messages arriving in Archive alongside the move.
            for offset in range(50):
                fake.add_message(folder, 1000 + offset, f"decoy-{offset}@example.test")
            return orig_move(uids, folder)

        fake.move = concurrent_move
        self._run_with_pool(lambda: fake)
        acct = account()

        Provider(acct).list("INBOX", limit=5)
        fake.calls.clear()

        result = Provider(acct).move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1050)

        # 51 destination candidates (1000..1050) are fetched in a single batched FETCH.
        fetch_calls = fake.calls_named("fetch")
        self.assertEqual(len(fetch_calls), 2)
        self.assertEqual(fetch_calls[0], ("fetch", [7], imap_actions._FETCH_ITEMS))
        self.assertEqual(fetch_calls[1], ("fetch", list(range(1000, 1051)), imap_actions._FETCH_ITEMS))
        # Total warm RPCs: noop + select + fetch + folder_status + move + select + search + 1 batched fetch = 8.
        self.assertEqual(
            [call[0] for call in fake.calls],
            ["noop", "select_folder", "fetch", "folder_status", "move", "select_folder", "search", "fetch"],
        )

    def test_move_without_copyuid_chunks_large_candidate_batches(self):
        fake = self._make_pooled_fake(with_folder_status=True, return_copyuid=False)
        fake.add_message("INBOX", 7, "msg-7@example.test")
        orig_move = fake.move

        def concurrent_move(uids, folder):
            for offset in range(24):
                fake.add_message(folder, 1000 + offset, f"decoy-{offset}@example.test")
            return orig_move(uids, folder)

        fake.move = concurrent_move
        self._run_with_pool(lambda: fake)

        with patch.object(imap_actions, "_MOVE_LOCATE_FETCH_BATCH_SIZE", 10):
            result = Provider(account()).move(identity_for(), "Archive")

        self.assertEqual(result["identity"]["uid"], 1024)
        dest_fetches = [uids for _, uids, _ in fake.calls_named("fetch")[1:]]
        self.assertEqual(
            [len(batch) for batch in dest_fetches],
            [10, 10, 5],
        )

    def test_move_without_copyuid_batches_header_search_fallback(self):
        fake = self._make_pooled_fake(
            with_folder_status=False, return_copyuid=False, include_uidnext=False,
        )
        fake.add_message("INBOX", 7, "msg-7@example.test")
        # Add decoys whose headers contain the needle in Subject so fake HEADER search returns them.
        for uid in (901, 902, 903, 904):
            fake.add_message(
                "Archive", uid, f"other-{uid}@example.test",
                subject="Re: msg-7@example.test",
            )
        self._run_with_pool(lambda: fake)

        result = Provider(account()).move(identity_for(), "Archive")
        self.assertEqual(result["identity"]["uid"], 1000)

        # All 5 header-search candidates (901..904, 1000) are fetched in one batch.
        dest_fetches = [uids for _, uids, _ in fake.calls_named("fetch")[2:]]
        self.assertEqual(dest_fetches, [[901, 902, 903, 904, 1000]])

    def test_move_without_copyuid_batched_duplicate_message_id_raises(self):
        fake = self._make_pooled_fake(with_folder_status=True, return_copyuid=False)
        fake.add_message("INBOX", 7, "msg-7@example.test")
        fake.extra_duplicate_on_move = True
        self._run_with_pool(lambda: fake)

        with self.assertRaises(imap_actions.MoveMappingError):
            Provider(account()).move(identity_for(), "Archive")

    def test_fetch_one_from_data_fallback_parses_headers_without_worker_parser(self):
        prov = Provider(account())
        data = {
            b"RFC822.HEADER": headers_bytes("fallback-1@example.test", subject="Fallback", sender="a@b.test"),
            b"FLAGS": [b"\\Seen"],
        }
        with patch.object(worker, "parse_message_headers", None):
            summary, flags = prov._fetch_one_from_data(42, data)
        self.assertEqual(summary["uid"], 42)
        self.assertEqual(summary["message_id"], "fallback-1@example.test")
        self.assertEqual(summary["subject"], "Fallback")
        self.assertEqual(summary["from"], "a@b.test")
        self.assertEqual(flags, ["\\Seen"])


if __name__ == "__main__":
    unittest.main()

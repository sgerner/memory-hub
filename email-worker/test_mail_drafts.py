import smtplib
import ssl
import unittest
from email import policy
from email.mime.text import MIMEText
from email.parser import BytesParser
from unittest.mock import patch

import ingest_emails as worker
import mail_drafts
from imapclient.exceptions import IMAPClientError, LoginError
from mail_drafts import (
    DraftConfigError,
    DraftConflict,
    DraftNotFound,
    DraftUpstreamError,
    DraftValidationError,
    Drafts,
)

BOB = "bob@example.test"
ALICE = "alice@example.test"


def make_raw(to=BOB, subject="Hello", body="secret body", extra_headers=None):
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = ALICE
    msg["To"] = to
    msg["Subject"] = subject
    for key, value in (extra_headers or {}).items():
        msg[key] = value
    return msg.as_bytes()


def parse_raw(raw):
    return BytesParser(policy=policy.default).parsebytes(raw)


class FakeMailbox:
    """Folder/UID state shared by every FakeIMAPClient connection."""

    def __init__(self, folders=None):
        # name -> (flags, uidvalidity)
        self.folders = folders or {
            "INBOX": ([b"\\Inbox"], 111),
            "Drafts": ([b"\\Drafts"], 222),
        }
        self.messages = {name: [] for name in self.folders}
        self.next_uid = {name: 101 for name in self.folders}
        self.appends = []
        self.append_returns_uidplus = True
        self.append_error = None
        self.login_error = None
        self.fail_expunge = None

    def set_validity(self, folder, validity):
        flags, _old = self.folders[folder]
        self.folders[folder] = (flags, validity)

    def add_message(self, folder, raw, flags=()):
        uid = self.next_uid[folder]
        self.next_uid[folder] += 1
        self.messages[folder].append({"uid": uid, "raw": raw, "flags": set(flags)})
        return uid

    def find(self, folder, uid):
        for message in self.messages.get(folder, []):
            if message["uid"] == uid:
                return message
        return None


class FakeIMAPClient:
    def __init__(self, mailbox):
        self.mailbox = mailbox
        self.current_folder = None
        self.selects = []
        self.logins = []
        self.factory_args = None
        self.factory_kwargs = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def login(self, user, password):
        self.logins.append((user, password))
        if self.mailbox.login_error is not None:
            raise self.mailbox.login_error
        return None

    def list_folders(self):
        return [(list(flags), b"/", name) for name, (flags, _v) in self.mailbox.folders.items()]

    def select_folder(self, name, readonly=True):
        if name not in self.mailbox.folders:
            raise IMAPClientError(f"no such folder {name}")
        self.current_folder = name
        self.selects.append((name, readonly))
        return {b"UIDVALIDITY": self.mailbox.folders[name][1]}

    def append(self, folder, msg, flags=(), msg_time=None):
        if self.mailbox.append_error is not None:
            raise self.mailbox.append_error
        raw = msg if isinstance(msg, bytes) else str(msg).encode("utf-8")
        uid = self.mailbox.add_message(folder, raw, flags=set(flags))
        self.mailbox.appends.append((folder, raw, set(flags), uid))
        if self.mailbox.append_returns_uidplus:
            validity = self.mailbox.folders[folder][1]
            return b"[APPENDUID %d %d] Append completed." % (validity, uid)
        return b"Append completed."

    def search(self, criteria="ALL", charset=None):
        messages = self.mailbox.messages.get(self.current_folder, [])
        if isinstance(criteria, str):
            criteria = [criteria]
        if criteria and criteria[0] == "HEADER" and len(criteria) >= 3:
            header_name, wanted = criteria[1], str(criteria[2]).strip("<>")
            result = []
            for message in messages:
                msg = parse_raw(message["raw"])
                if str(msg.get(header_name) or "").strip("<>") == wanted:
                    result.append(message["uid"])
            return result
        return [m["uid"] for m in messages]

    def fetch(self, uids, items):
        result = {}
        for uid in uids:
            uid = int(uid)
            message = self.mailbox.find(self.current_folder, uid)
            if message is None:
                continue
            entry = {}
            if "RFC822" in items:
                entry[b"RFC822"] = message["raw"]
            if "RFC822.HEADER" in items:
                head = message["raw"].split(b"\n\n", 1)[0].split(b"\r\n\r\n", 1)[0]
                entry[b"RFC822.HEADER"] = head + b"\n\n"
            if "FLAGS" in items:
                entry[b"FLAGS"] = list(message["flags"])
            result[uid] = entry
        return result

    def delete_messages(self, uids, silent=False):
        for uid in uids:
            message = self.mailbox.find(self.current_folder, int(uid))
            if message is not None:
                message["flags"].add("\\Deleted")
        return None

    def uid_expunge(self, uids):
        if self.mailbox.fail_expunge is not None:
            raise self.mailbox.fail_expunge
        for uid in uids:
            message = self.mailbox.find(self.current_folder, int(uid))
            if message is not None and "\\Deleted" in message["flags"]:
                self.mailbox.messages[self.current_folder].remove(message)
        return None

    def expunge(self, uids=None):
        if self.mailbox.fail_expunge is not None:
            raise self.mailbox.fail_expunge
        messages = self.mailbox.messages.get(self.current_folder, [])
        if uids is None:
            self.mailbox.messages[self.current_folder] = [
                m for m in messages if "\\Deleted" not in m["flags"]]
        else:
            for uid in uids:
                message = self.mailbox.find(self.current_folder, int(uid))
                if message is not None and "\\Deleted" in message["flags"]:
                    messages.remove(message)
        return None

    def remove_flags(self, uids, flags):
        for uid in uids:
            message = self.mailbox.find(self.current_folder, int(uid))
            if message is not None:
                message["flags"].difference_update(flags)
        return None

    def add_flags(self, uids, flags, silent=False):
        for uid in uids:
            message = self.mailbox.find(self.current_folder, int(uid))
            if message is not None:
                message["flags"].update(flags)
        return None

    def has_capability(self, capability):
        return str(capability).upper() == "UIDPLUS"


class FakeSMTPServer:
    def __init__(self, control, kind="plain"):
        self.control = control
        self.kind = kind
        self.calls = []
        self.factory_args = None
        self.factory_kwargs = None
        self.sent_message = None
        self.sent_from = None
        self.sent_to = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def ehlo(self):
        self.calls.append(("ehlo",))
        return None

    def starttls(self, context=None, **_kwargs):
        self.calls.append(("starttls", context))
        return None

    def login(self, user, password):
        self.calls.append(("login", user, password))
        if self.control.get("login_error") is not None:
            raise self.control["login_error"]
        return None

    def send_message(self, message, from_addr=None, to_addrs=None):
        self.calls.append(("send_message", from_addr, list(to_addrs or [])))
        self.sent_message = message
        self.sent_from = from_addr
        self.sent_to = list(to_addrs or [])
        if self.control.get("send_error") is not None:
            raise self.control["send_error"]
        return self.control.get("refused") or {}


class DraftsTests(unittest.TestCase):
    def setUp(self):
        self.mailbox = FakeMailbox()
        self.smtp_control = {}
        self.imap_clients = []
        self.smtp_clients = []
        self.smtp_ssl_clients = []
        patches = [
            patch.object(mail_drafts, "IMAPClient", self._imap_factory),
            patch.object(mail_drafts, "SMTP", self._smtp_factory),
            patch.object(mail_drafts, "SMTP_SSL", self._smtp_ssl_factory),
            patch.object(mail_drafts, "_validate_host", lambda host, port: host),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.drafts = self.make_drafts()

    # -- factories / fixtures ---------------------------------------------

    def _imap_factory(self, *args, **kwargs):
        client = FakeIMAPClient(self.mailbox)
        client.factory_args = args
        client.factory_kwargs = kwargs
        self.imap_clients.append(client)
        return client

    def _smtp_factory(self, *args, **kwargs):
        client = FakeSMTPServer(self.smtp_control, kind="plain")
        client.factory_args = args
        client.factory_kwargs = kwargs
        self.smtp_clients.append(client)
        return client

    def _smtp_ssl_factory(self, *args, **kwargs):
        client = FakeSMTPServer(self.smtp_control, kind="ssl")
        client.factory_args = args
        client.factory_kwargs = kwargs
        self.smtp_ssl_clients.append(client)
        return client

    def make_drafts(self, **overrides):
        account = {
            "name": "acct",
            "host": "imap.example.test",
            "port": 993,
            "ssl": True,
            "user": ALICE,
            "password": "imap-secret",
            "from_address": ALICE,
            "smtp_host": "smtp.example.test",
            "smtp_port": 587,
            "smtp_security": "starttls",
            "smtp_user": ALICE,
            "smtp_password": "smtp-secret",
        }
        for key, value in overrides.items():
            if value is None:
                account.pop(key, None)
            else:
                account[key] = value
        return Drafts(account)

    def create_simple(self, drafts=None, **kwargs):
        drafts = drafts or self.drafts
        args = {"to": BOB, "subject": "Hello", "body": "Héllo\nsecond line"}
        args.update(kwargs)
        return drafts.draft(**args)

    def valid_identity(self, **overrides):
        metadata = {
            "account": "acct",
            "folder": "INBOX",
            "uid": "7",
            "uidvalidity": "111",
            "message_id": "<parent@example.test>",
        }
        metadata.update(overrides)
        identity = worker._email_identity_from_metadata(metadata)
        self.assertIsNotNone(identity)
        return identity

    def stored_draft(self, folder="Drafts"):
        messages = self.mailbox.messages[folder]
        self.assertEqual(len(messages), 1)
        return messages[0]

    # -- creation / preview -----------------------------------------------

    def test_create_and_preview_roundtrip_exact_content(self):
        created = self.create_simple()
        self.assertEqual(set(created), {"draft_id", "version"})
        self.assertIsInstance(created["draft_id"], str)
        self.assertIsInstance(created["version"], str)

        preview = self.drafts.preview(created["draft_id"])
        self.assertEqual(preview, {
            "to": BOB,
            "subject": "Hello",
            "body": "Héllo\nsecond line",
            "version": created["version"],
            "draft_id": created["draft_id"],
        })

        stored = self.stored_draft()
        self.assertIn("\\Draft", stored["flags"])
        parsed = parse_raw(stored["raw"])
        self.assertEqual(str(parsed["X-MemoryHub-Draft-Id"]),
                         mail_drafts._decode_draft_id(created["draft_id"])["id"])
        self.assertEqual(str(parsed["X-MemoryHub-Draft-Version"]), created["version"])
        self.assertEqual(str(parsed["From"]), ALICE)

        # IMAP was configured from the account dict.
        client = self.imap_clients[0]
        self.assertEqual(client.factory_args, ("imap.example.test",))
        self.assertEqual(client.factory_kwargs["port"], 993)
        self.assertTrue(client.factory_kwargs["ssl"])
        self.assertIn(("Drafts", False), client.selects)
        preview_client = self.imap_clients[1]
        self.assertIn(("Drafts", True), preview_client.selects)

    def test_empty_body_and_surrounding_subject_whitespace_roundtrip(self):
        created = self.drafts.draft(BOB, "  Hello  ", "")
        preview = self.drafts.preview(created["draft_id"])
        self.assertEqual(preview["subject"], "Hello")
        self.assertEqual(preview["body"], "")
        self.assertEqual(preview["version"], created["version"])

    def test_display_name_recipient_is_rejected(self):
        for bad_to in ["Bob <bob@example.test>", "bob@example.test (Bob)",
                       "<bob@example.test>"]:
            with self.subTest(to=bad_to):
                with self.assertRaises(DraftValidationError):
                    self.drafts.draft(bad_to, "Hi", "body")
        self.assertEqual(self.imap_clients, [])

    def test_draft_without_uidplus_appenduid_is_located_by_message_id(self):
        self.mailbox.append_returns_uidplus = False
        created = self.create_simple()
        preview = self.drafts.preview(created["draft_id"])
        self.assertEqual(preview["body"], "Héllo\nsecond line")
        self.assertEqual(len(self.mailbox.messages["Drafts"]), 1)

    def test_drafts_folder_discovered_via_special_use_flag(self):
        self.mailbox = FakeMailbox({
            "INBOX": ([b"\\Inbox"], 111),
            "[Gmail]/Drafts": ([b"\\Drafts"], 333),
        })
        created = self.create_simple()
        self.assertEqual(mail_drafts._decode_draft_id(created["draft_id"])["folder"],
                         "[Gmail]/Drafts")
        self.assertEqual(len(self.mailbox.messages["[Gmail]/Drafts"]), 1)

    def test_configured_drafts_folder_overrides_discovery(self):
        self.mailbox = FakeMailbox({
            "INBOX": ([b"\\Inbox"], 111),
            "Drafts": ([b"\\Drafts"], 222),
            "Custom Drafts": ([b"\\Drafts"], 444),
        })
        drafts = self.make_drafts(drafts_folder="Custom Drafts")
        created = drafts.draft(BOB, "Hi", "body")
        self.assertEqual(mail_drafts._decode_draft_id(created["draft_id"])["folder"],
                         "Custom Drafts")
        self.assertEqual(len(self.mailbox.messages["Custom Drafts"]), 1)

    def test_sender_defaults_to_email_user_when_no_from_configured(self):
        drafts = self.make_drafts(from_address=None)
        created = drafts.draft(BOB, "Hi", "body")
        parsed = parse_raw(self.stored_draft()["raw"])
        self.assertEqual(str(parsed["From"]), ALICE)
        result = drafts.send(created["draft_id"], created["version"])
        self.assertEqual(result["status"], "sent")
        self.assertEqual(self.smtp_clients[0].sent_from, ALICE)

    # -- reply identity -----------------------------------------------------

    def test_reply_identity_adds_threading_headers_and_validates(self):
        identity = self.valid_identity()
        created = self.drafts.draft(BOB, "Re: Hello", "reply body",
                                    reply_identity=identity)
        parsed = parse_raw(self.stored_draft()["raw"])
        self.assertEqual(str(parsed["In-Reply-To"]), "<parent@example.test>")
        self.assertEqual(str(parsed["References"]), "<parent@example.test>")
        preview = self.drafts.preview(created["draft_id"])
        self.assertEqual(preview["version"], created["version"])
        self.assertEqual(preview["reply_message_id"], "parent@example.test")
        updated = self.drafts.draft(BOB, "Re: Hello", "edited reply",
                                    draft_id=created["draft_id"], reply_identity=identity)
        self.assertNotEqual(updated["draft_id"], created["draft_id"])
        preview = self.drafts.preview(updated["draft_id"])
        self.assertEqual(preview["reply_message_id"], "parent@example.test")

        self.drafts.send(updated["draft_id"], preview["version"])
        sent = parse_raw(self.smtp_clients[0].sent_message.as_bytes())
        self.assertEqual(str(sent["In-Reply-To"]), "<parent@example.test>")
        self.assertEqual(str(sent["References"]), "<parent@example.test>")

    def test_reply_identity_rejects_malformed_and_cross_account_values(self):
        valid = self.valid_identity()
        cases = []
        missing = dict(valid); del missing["uid"]; cases.append(missing)
        extra = dict(valid); extra["sender"] = BOB; cases.append(extra)
        for key, value in [
            ("uid", 0), ("uid", -1), ("uid", "x"), ("uid", True),
            ("uidvalidity", ""), ("message_id", ""), ("folder", ""),
            ("account", "other-acct"), ("folder", "INBOX\r\nX-Evil: 1"),
        ]:
            mutated = dict(valid); mutated[key] = value; cases.append(mutated)
        cases.append("not-a-dict")
        cases.append(123)
        for case in cases:
            with self.subTest(case=repr(case)):
                with self.assertRaises(DraftValidationError):
                    self.drafts.draft(BOB, "Hi", "body", reply_identity=case)
        self.assertEqual(self.imap_clients, [])
        self.assertEqual(self.mailbox.messages["Drafts"], [])

    # -- input validation -----------------------------------------------------

    def test_recipient_subject_and_body_validation_happens_before_imap(self):
        for bad_to in ["a@example.test, b@example.test", "", "not-an-address",
                       [BOB], 123, "a@example.test\nBcc: evil@example.test", None]:
            with self.subTest(to=repr(bad_to)):
                with self.assertRaises(DraftValidationError):
                    self.drafts.draft(bad_to, "Hi", "body")
        for bad_subject in ["Hi\nBcc: evil@example.test", None, 42, b"Hi"]:
            with self.subTest(subject=repr(bad_subject)):
                with self.assertRaises(DraftValidationError):
                    self.drafts.draft(BOB, bad_subject, "body")
        for bad_body in [None, 42, b"bytes"]:
            with self.subTest(body=repr(bad_body)):
                with self.assertRaises(DraftValidationError):
                    self.drafts.draft(BOB, "Hi", bad_body)
        self.assertEqual(self.imap_clients, [])
        self.assertEqual(self.mailbox.messages["Drafts"], [])

    def test_account_must_be_a_dict(self):
        with self.assertRaises(DraftValidationError):
            Drafts("acct")
        with self.assertRaises(DraftValidationError):
            Drafts(None)

    # -- editing / safe replace --------------------------------------------

    def test_edit_replaces_atomically_and_identical_edit_is_noop(self):
        created = self.create_simple()
        same = self.create_simple(draft_id=created["draft_id"])
        self.assertEqual(same, created)
        self.assertEqual(len(self.mailbox.appends), 1)

        edited = self.drafts.draft(BOB, "Hello again", "new body",
                                   draft_id=created["draft_id"])
        self.assertNotEqual(edited["draft_id"], created["draft_id"])
        self.assertNotEqual(edited["version"], created["version"])
        self.assertEqual(len(self.mailbox.messages["Drafts"]), 1)
        preview = self.drafts.preview(edited["draft_id"])
        self.assertEqual(preview["subject"], "Hello again")
        self.assertEqual(preview["body"], "new body")
        # The stable managed id is preserved across the replace.
        self.assertEqual(
            mail_drafts._decode_draft_id(edited["draft_id"])["id"],
            mail_drafts._decode_draft_id(created["draft_id"])["id"])

    def test_failed_append_leaves_previous_draft_untouched(self):
        created = self.create_simple()
        self.mailbox.append_error = IMAPClientError("append exploded canary-secret")
        with self.assertRaises(DraftUpstreamError) as caught:
            self.drafts.draft(BOB, "Changed", "changed", draft_id=created["draft_id"])
        self.assertNotIn("canary-secret", str(caught.exception))
        preview = self.drafts.preview(created["draft_id"])
        self.assertEqual(preview["body"], "Héllo\nsecond line")
        self.assertEqual(len(self.mailbox.messages["Drafts"]), 1)

    def test_edit_unknown_draft_id_preserves_existing_draft(self):
        created = self.create_simple()
        decoded = mail_drafts._decode_draft_id(created["draft_id"])
        unknown = mail_drafts._encode_draft_id(decoded["id"], "Drafts", "222", 9999)
        with self.assertRaises(DraftNotFound):
            self.drafts.draft(BOB, "Changed", "changed", draft_id=unknown)
        self.assertEqual(len(self.mailbox.messages["Drafts"]), 1)

    # -- draft_id integrity ----------------------------------------------------

    def test_malformed_draft_ids_are_validation_errors(self):
        for bad in ["", "garbage", "mh-draft-v1.not-base64!!!", 123, None, ["x"]]:
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(DraftValidationError) as caught:
                    self.drafts.preview(bad)
                self.assertEqual(caught.exception.status, 400)
                self.assertTrue(caught.exception.detail)

    def test_well_formed_unknown_draft_id_is_not_found(self):
        token = mail_drafts._encode_draft_id("a" * 32, "Drafts", "222", 9999)
        with self.assertRaises(DraftNotFound) as caught:
            self.drafts.preview(token)
        self.assertEqual(caught.exception.status, 404)

    def test_draft_id_pointing_outside_drafts_folder_is_rejected(self):
        inbox_uid = self.mailbox.add_message("INBOX", make_raw(), flags={"\\Seen"})
        token = mail_drafts._encode_draft_id("a" * 32, "INBOX", "111", inbox_uid)
        with self.assertRaises(DraftConflict):
            self.drafts.preview(token)
        with self.assertRaises(DraftConflict):
            self.drafts.send(token, "0" * 64)
        self.assertEqual(self.smtp_clients, [])
        self.assertIsNotNone(self.mailbox.find("INBOX", inbox_uid))

    def test_unmanaged_drafts_folder_message_cannot_be_sent(self):
        uid = self.mailbox.add_message("Drafts", make_raw(), flags={"\\Draft"})
        token = mail_drafts._encode_draft_id("b" * 32, "Drafts", "222", uid)
        with self.assertRaises(DraftConflict):
            self.drafts.preview(token)
        with self.assertRaises(DraftConflict):
            self.drafts.send(token, "0" * 64)
        self.assertEqual(self.smtp_clients, [])
        self.assertIsNotNone(self.mailbox.find("Drafts", uid))

    def test_tampered_stored_content_is_rejected(self):
        created = self.create_simple()
        stored = self.stored_draft()
        stored["raw"] = stored["raw"].replace(b"Hello", b"Hacked", 1)
        with self.assertRaises(DraftConflict):
            self.drafts.preview(created["draft_id"])
        with self.assertRaises(DraftConflict):
            self.drafts.send(created["draft_id"], created["version"])
        self.assertEqual(self.smtp_clients, [])

    def test_uidvalidity_change_invalidates_draft_id(self):
        created = self.create_simple()
        self.mailbox.set_validity("Drafts", 999)
        with self.assertRaises(DraftConflict):
            self.drafts.preview(created["draft_id"])
        with self.assertRaises(DraftConflict):
            self.drafts.send(created["draft_id"], created["version"])
        self.assertEqual(self.smtp_clients, [])

    # -- sending ---------------------------------------------------------------

    def test_send_starttls_happy_path_deletes_draft_and_cannot_resend(self):
        created = self.create_simple()
        preview = self.drafts.preview(created["draft_id"])
        result = self.drafts.send(created["draft_id"], preview["version"])
        self.assertEqual(result, {
            "status": "sent",
            "draft_id": created["draft_id"],
            "version": preview["version"],
        })

        self.assertEqual(self.smtp_ssl_clients, [])
        self.assertEqual(len(self.smtp_clients), 1)
        server = self.smtp_clients[0]
        self.assertEqual(server.factory_args, ("smtp.example.test",))
        self.assertEqual(server.factory_kwargs["port"], 587)
        self.assertEqual([call[0] for call in server.calls],
                         ["ehlo", "starttls", "ehlo", "login", "send_message"])
        self.assertEqual(server.calls[3], ("login", ALICE, "smtp-secret"))
        self.assertEqual(server.sent_from, ALICE)
        self.assertEqual(server.sent_to, [BOB])

        sent = parse_raw(server.sent_message.as_bytes())
        self.assertEqual(str(sent["From"]), ALICE)
        self.assertEqual(str(sent["To"]), BOB)
        self.assertEqual(str(sent["Subject"]), "Hello")
        self.assertEqual(sent.get_content(), "Héllo\nsecond line")

        self.assertEqual(self.mailbox.messages["Drafts"], [])
        with self.assertRaises(DraftNotFound):
            self.drafts.send(created["draft_id"], preview["version"])
        self.assertEqual(len(self.smtp_clients), 1)

    def test_send_version_mismatch_never_touches_smtp(self):
        created = self.create_simple()
        with self.assertRaises(DraftConflict):
            self.drafts.send(created["draft_id"], "0" * 64)
        for bad_version in ["", None, 123, b"x"]:
            with self.subTest(version=repr(bad_version)):
                with self.assertRaises(DraftValidationError):
                    self.drafts.send(created["draft_id"], bad_version)
        self.assertEqual(self.smtp_clients, [])
        self.assertEqual(self.smtp_ssl_clients, [])
        self.assertEqual(len(self.mailbox.messages["Drafts"]), 1)

    def test_send_rebuild_drops_smuggled_bcc_header(self):
        created = self.create_simple()
        stored = self.stored_draft()
        stored["raw"] = stored["raw"].replace(
            b"\n\n", b"\nBcc: evil@example.test\n\n", 1)
        preview = self.drafts.preview(created["draft_id"])
        self.drafts.send(created["draft_id"], preview["version"])
        server = self.smtp_clients[0]
        self.assertEqual(server.sent_to, [BOB])
        sent = parse_raw(server.sent_message.as_bytes())
        self.assertIsNone(sent.get("Bcc"))
        self.assertEqual(str(sent["To"]), BOB)

    def test_send_ssl_mode_uses_smtp_ssl_without_starttls(self):
        drafts = self.make_drafts(smtp_security="ssl", smtp_port=465)
        created = drafts.draft(BOB, "Hi", "body")
        result = drafts.send(created["draft_id"], created["version"])
        self.assertEqual(result["status"], "sent")
        self.assertEqual(self.smtp_clients, [])
        self.assertEqual(len(self.smtp_ssl_clients), 1)
        server = self.smtp_ssl_clients[0]
        self.assertEqual(server.factory_kwargs["port"], 465)
        self.assertIsInstance(server.factory_kwargs["context"], ssl.SSLContext)
        self.assertEqual([call[0] for call in server.calls], ["login", "send_message"])

    def test_send_plain_security_is_rejected_before_smtp(self):
        drafts = self.make_drafts(smtp_security="none", smtp_port=2525)
        created = drafts.draft(BOB, "Hi", "body")
        with self.assertRaises(DraftConfigError):
            drafts.send(created["draft_id"], created["version"])
        self.assertEqual(self.smtp_clients, [])
        self.assertEqual(self.smtp_ssl_clients, [])
        self.assertEqual(drafts.preview(created["draft_id"])["version"],
                         created["version"])

    def test_send_without_smtp_host_is_config_error_and_keeps_draft(self):
        drafts = self.make_drafts(smtp_host=None, smtp_port=None)
        created = drafts.draft(BOB, "Hi", "body")
        with self.assertRaises(DraftConfigError):
            drafts.send(created["draft_id"], created["version"])
        self.assertEqual(self.smtp_clients, [])
        self.assertEqual(drafts.preview(created["draft_id"])["version"],
                         created["version"])

    def test_send_refused_recipient_keeps_draft(self):
        created = self.create_simple()
        self.smtp_control["refused"] = {BOB: (550, b"no such user")}
        with self.assertRaises(DraftUpstreamError):
            self.drafts.send(created["draft_id"], created["version"])
        self.assertEqual(len(self.mailbox.messages["Drafts"]), 1)

    def test_send_smtp_failure_is_sanitised_and_keeps_draft(self):
        created = self.create_simple()
        self.smtp_control["login_error"] = smtplib.SMTPAuthenticationError(
            535, b"canary-password-banner")
        with self.assertRaises(mail_drafts.SubmissionNotStarted) as caught:
            self.drafts.send(created["draft_id"], created["version"])
        self.assertNotIn("canary-password-banner", str(caught.exception))
        self.assertNotIn("smtp-secret", str(caught.exception))
        self.assertEqual(len(self.mailbox.messages["Drafts"]), 1)

    def test_send_cleanup_failure_still_reports_sent(self):
        created = self.create_simple()
        self.mailbox.fail_expunge = IMAPClientError("expunge canary-secret")
        result = self.drafts.send(created["draft_id"], created["version"])
        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["draft_deleted"], False)
        self.assertEqual(len(self.smtp_clients), 1)
        stored = self.stored_draft()
        self.assertNotIn("\\Deleted", stored["flags"])

    # -- IMAP upstream sanitisation -------------------------------------------

    def test_imap_login_failure_is_sanitised(self):
        self.mailbox.login_error = LoginError("AUTHENTICATIONFAILED canary-secret")
        with self.assertRaises(DraftUpstreamError) as caught:
            self.create_simple()
        self.assertIn("Invalid password", str(caught.exception))
        self.assertNotIn("canary-secret", str(caught.exception))

    def test_missing_drafts_folder_is_config_error(self):
        self.mailbox = FakeMailbox({"INBOX": ([b"\\Inbox"], 111)})
        with self.assertRaises(DraftConfigError):
            self.create_simple()

    def test_send_presmtp_imap_errors_raise_submission_not_started(self):
        created = self.create_simple()

        # 1. IMAP login failure before reading draft.
        self.mailbox.login_error = LoginError("AUTHENTICATIONFAILED")
        try:
            with self.assertRaises(mail_drafts.SubmissionNotStarted):
                self.drafts.send(created["draft_id"], created["version"])
        finally:
            self.mailbox.login_error = None
        self.assertEqual(self.smtp_clients, [])

        # 2. Missing UIDVALIDITY on folder selection.
        with patch.object(FakeIMAPClient, "select_folder", return_value={}):
            with self.assertRaises(mail_drafts.SubmissionNotStarted):
                self.drafts.send(created["draft_id"], created["version"])
        self.assertEqual(self.smtp_clients, [])

        # 3. IMAP fetch error during _fetch_managed.
        with patch.object(FakeIMAPClient, "fetch", side_effect=IMAPClientError("fetch timeout")):
            with self.assertRaises(mail_drafts.SubmissionNotStarted):
                self.drafts.send(created["draft_id"], created["version"])
        self.assertEqual(self.smtp_clients, [])

    def test_send_post_submission_smtp_error_stays_draft_upstream_error(self):
        created = self.create_simple()
        with patch.object(FakeSMTPServer, "send_message", side_effect=TimeoutError("read timed out")):
            with self.assertRaises(DraftUpstreamError) as caught:
                self.drafts.send(created["draft_id"], created["version"])
        self.assertNotIsInstance(caught.exception, mail_drafts.SubmissionNotStarted)
        self.assertEqual(len(self.mailbox.messages["Drafts"]), 1)



if __name__ == "__main__":
    unittest.main()

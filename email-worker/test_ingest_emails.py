import os
import socket
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ingest_emails as worker

PUBLIC_ADDRINFO = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 993))]


def _addrinfo_for(ip, port=993):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]


MESSAGE_ID = "<message-1@example.test>"
HEADER = (
    b"Message-ID: <message-1@example.test>\r\n"
    b"Subject: Weekly update\r\n"
    b"From: sender@example.test\r\n"
    b"To: recipient@example.test\r\n"
    b"Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n\r\n"
)
FULL_MESSAGE = HEADER + b"Content-Type: text/plain\r\n\r\nHello\r\n"


class FakeIMAPClient:
    def __init__(self, folders):
        self.folders = folders
        self.current_folder = None
        self.header_fetches = []
        self.full_fetches = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def login(self, _user, _password):
        return None

    def list_folders(self):
        return [(flags, b"/", name) for name, flags in self.folders]

    def select_folder(self, name, readonly=True):
        self.current_folder = name
        return {b"UIDVALIDITY": 1}

    def search(self, _criteria):
        return [1]

    def fetch(self, uids, items):
        if items == worker.HEADER_FETCH_ITEMS:
            self.header_fetches.append((self.current_folder, list(uids)))
            return {
                uid: {
                    b"RFC822.HEADER": HEADER,
                    b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
                }
                for uid in uids
            }

        self.full_fetches.append((self.current_folder, list(uids), list(items)))
        return {
            uid: {
                b"RFC822": FULL_MESSAGE,
                b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
            }
            for uid in uids
        }


class EmailWorkerTests(unittest.TestCase):
    def setUp(self):
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(worker, "DEAD_LETTER_PATH", str(Path(temp_dir) / "dead-letter.json")))

    def test_uid_search_drops_wildcard_fallback_at_mailbox_end(self):
        self.assertEqual(worker.new_uids_after(100, [100]), [])
        self.assertEqual(worker.new_uids_after(100, [102, 101, 100]), [101, 102])

    def test_all_mail_detection_and_header_parsing(self):
        self.assertTrue(worker.is_all_mail_folder([b"\\All"], "Archive"))
        self.assertTrue(worker.is_all_mail_folder([], "[Gmail]/All Mail"))
        self.assertFalse(worker.is_all_mail_folder([b"\\Inbox"], "Inbox"))

        summary = worker.parse_message_headers(
            7,
            {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "internal-date"},
        )
        self.assertEqual(summary["uid"], 7)
        self.assertEqual(summary["message_id"], "message-1@example.test")
        self.assertEqual(summary["subject"], "Weekly update")
        self.assertEqual(worker.message_dedupe_key(summary), MESSAGE_ID[1:-1])

    def test_overlapping_non_canonical_folders_fetch_one_full_message(self):
        fake_client = FakeIMAPClient([
            ("Inbox", [b"\\Inbox"]),
            ("Archive", []),
        ])
        pushed = []
        statuses = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker.socket, "getaddrinfo", return_value=PUBLIC_ADDRINFO), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

        self.assertEqual(len(pushed), 1)
        self.assertEqual(len(fake_client.full_fetches), 1)
        self.assertEqual(len(fake_client.header_fetches), 2)
        self.assertEqual(statuses[-1]["details"]["deduplicated"], 1)

    def test_all_mail_skips_redundant_label_without_fetching_headers(self):
        fake_client = FakeIMAPClient([
            ("[Gmail]/All Mail", [b"\\All"]),
            ("INBOX", [b"\\Inbox"]),
        ])
        pushed = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker.socket, "getaddrinfo", return_value=PUBLIC_ADDRINFO), \
                 patch.object(worker, "IMAPClient", return_value=fake_client), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                self.assertTrue(worker.process_account(
                    {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                ))

        self.assertEqual(len(pushed), 1)
        self.assertEqual(len(fake_client.full_fetches), 1)
        self.assertEqual(fake_client.header_fetches, [("[Gmail]/All Mail", [1])])

    def test_disallowed_ip_ranges_rejected_before_imap_connect(self):
        blocked_cases = [
            ("loopback_v4", "localhost", _addrinfo_for("127.0.0.1")),
            ("loopback_v6", "localhost", _addrinfo_for("::1")),
            ("private_10", "internal.example", _addrinfo_for("10.0.0.5")),
            ("private_172", "memory-db", _addrinfo_for("172.18.0.3")),
            ("private_192", "lan.example", _addrinfo_for("192.168.1.20")),
            ("private_v6", "ula.example", _addrinfo_for("fc00::1")),
            ("link_local_v4", "metadata.example", _addrinfo_for("169.254.169.254")),
            ("link_local_v6", "ll.example", _addrinfo_for("fe80::1%eth0")),
            ("unspecified", "zero.example", _addrinfo_for("0.0.0.0")),
            ("multicast", "mcast.example", _addrinfo_for("224.0.0.1")),
            ("ipv4_mapped_v6", "mapped.example", _addrinfo_for("::ffff:127.0.0.1")),
            ("mixed_public_and_private", "dual.example", PUBLIC_ADDRINFO + _addrinfo_for("10.1.2.3")),
        ]

        for label, host, addrinfo in blocked_cases:
            with self.subTest(case=label):
                statuses = []
                with tempfile.TemporaryDirectory() as temp_dir:
                    state_path = Path(temp_dir) / "state.json"
                    with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": ""}, clear=False), \
                         patch.object(worker.socket, "getaddrinfo", return_value=addrinfo), \
                         patch.object(worker, "IMAPClient") as imap_cls, \
                         patch.object(worker, "STATE_PATH", str(state_path)), \
                         patch.object(worker, "save_status", side_effect=statuses.append):
                        ok = worker.process_account(
                            {"name": "blocked-acct", "host": host, "user": "u", "password": "p"},
                            {"batch_size": 200, "attachment_text_limit": 50000},
                        )

                self.assertFalse(ok)
                imap_cls.assert_not_called()
                self.assertEqual(statuses[-1]["status"], "error")
                self.assertIn("not allowed", statuses[-1]["last_error"])
                self.assertNotIn("127.0.0.1", statuses[-1]["last_error"])
                self.assertNotIn("169.254.169.254", statuses[-1]["last_error"])
                self.assertNotIn("172.18.0.3", statuses[-1]["last_error"])

    def test_allowlisted_internal_host_is_permitted_with_timeout(self):
        fake_client = FakeIMAPClient([("INBOX", [b"\\Inbox"])])
        pushed = []

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.dict(os.environ, {"EMAIL_ALLOWED_INTERNAL_HOSTS": "proton-bridge, 127.0.0.1"}, clear=False), \
                 patch.object(worker.socket, "getaddrinfo", return_value=_addrinfo_for("127.0.0.1")), \
                 patch.object(worker, "IMAPClient", return_value=fake_client) as imap_cls, \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status"), \
                 patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
                ok = worker.process_account(
                    {"name": "bridge", "host": "proton-bridge", "port": 1143, "ssl": False, "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                )

        self.assertTrue(ok)
        self.assertEqual(len(pushed), 1)
        imap_cls.assert_called_once_with(
            "proton-bridge",
            port=1143,
            ssl=False,
            timeout=worker.IMAP_TIMEOUT_SECONDS,
        )

    def test_raw_exception_banners_are_not_written_to_last_error(self):
        secret_banner = "SSH-2.0-OpenSSH_9.6 internal-banner-172.18.0.5"
        error_cases = [
            ("connection_error", ConnectionRefusedError(f"refused: {secret_banner}"), "Could not connect to IMAP server"),
            ("timeout_error", TimeoutError(f"timed out: {secret_banner}"), "timed out"),
            ("dns_error", socket.gaierror(f"nxdomain: {secret_banner}"), "Could not resolve IMAP host"),
            ("tls_error", ssl.SSLError(f"cert mismatch: {secret_banner}"), "TLS/SSL handshake failed"),
            ("imap_error", worker.IMAPClientError(secret_banner), "IMAP server error"),
            ("generic_error", RuntimeError(secret_banner), "IMAP sync failed"),
        ]

        for label, exc, expected_phrase in error_cases:
            with self.subTest(case=label):
                statuses = []
                with tempfile.TemporaryDirectory() as temp_dir:
                    state_path = Path(temp_dir) / "state.json"
                    with patch.object(worker.socket, "getaddrinfo", return_value=PUBLIC_ADDRINFO), \
                         patch.object(worker, "IMAPClient", side_effect=exc), \
                         patch.object(worker, "STATE_PATH", str(state_path)), \
                         patch.object(worker, "save_status", side_effect=statuses.append), \
                         patch.object(worker.logger, "error") as log_error:
                        ok = worker.process_account(
                            {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
                            {"batch_size": 200, "attachment_text_limit": 50000},
                        )

                self.assertFalse(ok)
                self.assertEqual(statuses[-1]["status"], "error")
                self.assertIn(expected_phrase, statuses[-1]["last_error"])
                self.assertNotIn(secret_banner, statuses[-1]["last_error"])
                self.assertNotIn("172.18.0.5", statuses[-1]["last_error"])
                log_error.assert_called()

    def test_authentication_failure_reports_invalid_password_without_raw_banner(self):
        statuses = []
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            with patch.object(worker.socket, "getaddrinfo", return_value=PUBLIC_ADDRINFO), \
                 patch.object(worker, "IMAPClient", side_effect=worker.LoginError("AUTHENTICATIONFAILED secret-detail")), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "save_status", side_effect=statuses.append):
                ok = worker.process_account(
                    {"name": "work", "host": "imap.example.test", "user": "u", "password": "p"},
                    {"batch_size": 200, "attachment_text_limit": 50000},
                )

        self.assertFalse(ok)
        self.assertEqual(statuses[-1]["last_error"], "Invalid password for account: work")
        self.assertNotIn("secret-detail", statuses[-1]["last_error"])

    def _build_pdf_attachment_msg_data(self, body_text="See attached.", filename="report.pdf", pdf_bytes=b"%PDF-1.4 fake"):
        from email.mime.application import MIMEApplication
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText

        msg = MIMEMultipart()
        msg["Message-ID"] = "<pdf-test@example.test>"
        msg["Subject"] = "PDF Report"
        msg["From"] = "sender@example.test"
        msg["To"] = "recipient@example.test"
        msg.attach(MIMEText(body_text, "plain"))
        attachment = MIMEApplication(pdf_bytes, _subtype="pdf")
        attachment.add_header("Content-Disposition", "attachment", filename=filename)
        msg.attach(attachment)
        return {
            b"RFC822": msg.as_bytes(),
            b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
        }

    def test_parse_rfc822_email_pdf_stops_at_attachment_limit_and_matches_full_slice(self):
        class _CountingPage:
            def __init__(self, text, counter):
                self._text = text
                self._counter = counter

            def extract_text(self):
                self._counter["calls"] += 1
                return self._text

        class _FakePdfReader:
            def __init__(self, pages, counter):
                self.pages = [_CountingPage(text, counter) for text in pages]

        pages = ["alpha", "bravo", "charlie", "delta", "echo"]
        full_text = "\n".join(pages)
        msg_data = self._build_pdf_attachment_msg_data()

        for limit, expected_calls in [(5, 1), (6, 2), (11, 2), (12, 3), (100, 5)]:
            with self.subTest(limit=limit):
                counter = {"calls": 0}
                with patch.object(worker, "PdfReader", return_value=_FakePdfReader(pages, counter)):
                    parsed = worker._parse_rfc822_email(msg_data, limit)
                expected_block = (
                    f"See attached.\n\n--- Attachment Content: report.pdf ---\n"
                    f"{full_text[:limit]}\n--- End Attachment ---\n\nAttachments: report.pdf"
                )
                self.assertEqual(parsed["body"], expected_block)
                self.assertEqual(counter["calls"], expected_calls)

    def test_extract_pdf_text_empty_pages_and_non_positive_limits(self):
        class _CountingPage:
            def __init__(self, text, counter):
                self._text = text
                self._counter = counter

            def extract_text(self):
                self._counter["calls"] += 1
                return self._text

        class _FakePdfReader:
            def __init__(self, pages, counter):
                self.pages = [_CountingPage(text, counter) for text in pages]

        pages = [None, "", "abcd", None, "", "efgh"]
        full_text = "\n".join(p or "" for p in pages)
        msg_data = self._build_pdf_attachment_msg_data()

        for limit in (1, 2, 5, 6, 7, 8, 20):
            with self.subTest(limit=limit):
                counter = {"calls": 0}
                with patch.object(worker, "PdfReader", return_value=_FakePdfReader(pages, counter)):
                    extracted = worker._extract_pdf_text(b"fake", limit)
                self.assertEqual(extracted, full_text[:limit])

        for non_positive_limit in (0, -1, -50):
            with self.subTest(non_positive_limit=non_positive_limit):
                with patch.object(worker, "PdfReader") as mock_reader:
                    parsed = worker._parse_rfc822_email(msg_data, non_positive_limit)
                mock_reader.assert_not_called()
                self.assertEqual(parsed["body"], "See attached.\n\nAttachments: report.pdf")

    def test_parse_rfc822_email_pdf_mid_read_exception_handling(self):
        class _Page:
            def __init__(self, text=None, exc=None, counter=None):
                self._text = text
                self._exc = exc
                self._counter = counter

            def extract_text(self):
                if self._counter is not None:
                    self._counter["calls"] += 1
                if self._exc is not None:
                    raise self._exc
                return self._text

        class _FakePdfReader:
            def __init__(self, pages):
                self.pages = pages

        msg_data = self._build_pdf_attachment_msg_data()

        # Exception before reaching limit leaves extracted_text empty (no attachment section added).
        before_limit_pages = [
            _Page("page one"),
            _Page(exc=RuntimeError("corrupt page")),
            _Page("page three"),
        ]
        with patch.object(worker, "PdfReader", return_value=_FakePdfReader(before_limit_pages)):
            parsed = worker._parse_rfc822_email(msg_data, 50)
        self.assertEqual(parsed["body"], "See attached.\n\nAttachments: report.pdf")

        # Exception after reaching limit is never triggered.
        counter = {"calls": 0}
        after_limit_pages = [
            _Page("1234567890", counter=counter),
            _Page("abcdefghij", counter=counter),
            _Page(exc=RuntimeError("corrupt trailing page"), counter=counter),
        ]
        with patch.object(worker, "PdfReader", return_value=_FakePdfReader(after_limit_pages)):
            parsed = worker._parse_rfc822_email(msg_data, 15)
        self.assertEqual(counter["calls"], 2)
        self.assertEqual(
            parsed["body"],
            "See attached.\n\n--- Attachment Content: report.pdf ---\n1234567890\nabcd\n--- End Attachment ---\n\nAttachments: report.pdf",
        )

    def test_parse_message_headers_records_rfc822_size_and_handles_invalid_values(self):
        self.assertEqual(
            worker.parse_message_headers(
                1,
                {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "d", b"RFC822.SIZE": 4096},
            )["rfc822_size"],
            4096,
        )
        self.assertEqual(
            worker.parse_message_headers(
                2,
                {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "d", "RFC822.SIZE": "8192"},
            )["rfc822_size"],
            8192,
        )
        self.assertEqual(
            worker.parse_message_headers(
                3,
                {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "d", b"RFC822.SIZE": b"0"},
            )["rfc822_size"],
            0,
        )
        for bad_data in (
            {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "d"},
            {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "d", b"RFC822.SIZE": "not-a-number"},
            {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "d", b"RFC822.SIZE": -10},
            {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "d", b"RFC822.SIZE": True},
            {b"RFC822.HEADER": HEADER, b"INTERNALDATE": "d", b"RFC822.SIZE": None},
        ):
            self.assertIsNone(worker.parse_message_headers(4, bad_data)["rfc822_size"])

    def test_parse_rfc822_email_still_indexes_a_file_named_only_by_its_type(self):
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText

        msg = MIMEMultipart()
        part = MIMEText("kept text", "plain")
        part.add_header("Content-Disposition", "attachment", filename="txt")
        msg.attach(part)

        parsed = worker._parse_rfc822_email({b"RFC822": msg.as_bytes(), b"INTERNALDATE": "d"}, 50000)

        self.assertIn("--- Attachment Content: txt ---\nkept text", parsed["body"])

    def test_parse_rfc822_email_skips_decoding_unindexed_attachments_while_preserving_footer(self):
        from email.message import Message
        from email.mime.application import MIMEApplication
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText

        msg = MIMEMultipart()
        msg["Message-ID"] = "<mixed-att@example.test>"
        msg["Subject"] = "Mixed Attachments"
        msg["From"] = "sender@example.test"
        msg["To"] = "recipient@example.test"
        msg.attach(MIMEText("Main body text.", "plain"))

        indexed_txt = MIMEApplication(b"Hello from txt", _subtype="plain")
        indexed_txt.add_header("Content-Disposition", "attachment", filename="notes.TXT")
        msg.attach(indexed_txt)

        indexed_pdf = MIMEApplication(b"%PDF-1.4 fake", _subtype="pdf")
        indexed_pdf.add_header("Content-Disposition", "attachment", filename="report.pdf")
        msg.attach(indexed_pdf)

        for fname in ("blob.bin", "photo.PNG", "archive.zip", "README"):
            unindexed = MIMEApplication(b"\x00\x01\x02binary-data", _subtype="octet-stream")
            unindexed.add_header("Content-Disposition", "attachment", filename=fname)
            msg.attach(unindexed)

        msg_data = {
            b"RFC822": msg.as_bytes(),
            b"INTERNALDATE": "2026-01-01 00:00:00+00:00",
        }

        decoded_filenames = []
        original_get_payload = Message.get_payload

        def spy_get_payload(part, i=None, decode=False):
            if decode and part.get_filename():
                decoded_filenames.append(part.get_filename())
            return original_get_payload(part, i=i, decode=decode)

        class _SinglePagePdf:
            class _Page:
                def extract_text(self):
                    return "PDF extracted text"

            def __init__(self, _stream):
                self.pages = [self._Page()]

        with patch.object(Message, "get_payload", spy_get_payload), \
             patch.object(worker, "PdfReader", _SinglePagePdf):
            parsed = worker._parse_rfc822_email(msg_data, 50000)

        self.assertEqual(decoded_filenames, ["notes.TXT", "report.pdf"])
        self.assertIn("Main body text.", parsed["body"])
        self.assertIn("--- Attachment Content: notes.TXT ---\nHello from txt\n--- End Attachment ---", parsed["body"])
        self.assertIn("--- Attachment Content: report.pdf ---\nPDF extracted text\n--- End Attachment ---", parsed["body"])
        self.assertTrue(
            parsed["body"].endswith(
                "\n\nAttachments: notes.TXT, report.pdf, blob.bin, photo.PNG, archive.zip, README"
            )
        )


if __name__ == "__main__":
    unittest.main()

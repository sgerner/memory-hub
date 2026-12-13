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


if __name__ == "__main__":
    unittest.main()

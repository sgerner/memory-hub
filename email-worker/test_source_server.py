import base64
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import ingest_emails as worker
import source_server

ATTACHMENT_BODY = b"attachment-body"
ORIGINAL = (
    b"Message-ID: <msg-1@example.test>\r\n"
    b"Subject: Hi\r\n"
    b"From: sender@example.test\r\n"
    b"To: recipient@example.test\r\n"
    b"Date: Thu, 01 Jan 2026 00:00:00 +0000\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="BOUND"\r\n'
    b"\r\n"
    b"--BOUND\r\n"
    b"Content-Type: text/plain\r\n"
    b"\r\n"
    b"Hello\r\n"
    b"--BOUND\r\n"
    b'Content-Type: text/plain; name="note.txt"\r\n'
    b'Content-Disposition: attachment; filename="note.txt"\r\n'
    b"Content-Transfer-Encoding: base64\r\n"
    b"\r\n"
    + base64.b64encode(ATTACHMENT_BODY) + b"\r\n"
    b"--BOUND--\r\n"
)


def make_metadata(**overrides):
    metadata = {
        "account": "acct",
        "folder": "INBOX",
        "uid": "7",
        "uidvalidity": "99",
        "message_id": "msg-1@example.test",
        "source": "email",
    }
    metadata.update(overrides)
    return metadata


class FakeIMAPClient:
    def __init__(self, validity=99, raw=ORIGINAL):
        self.validity = validity
        self.raw = raw
        self.fetches = []
        self.selects = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def login(self, _user, _password):
        return None

    def select_folder(self, name, readonly=True):
        self.selects.append((name, readonly))
        return {b"UIDVALIDITY": self.validity}

    def fetch(self, uids, items):
        self.fetches.append((list(uids), list(items)))
        if items == ["RFC822.SIZE"]:
            return {uid: {b"RFC822.SIZE": len(self.raw)} for uid in uids}
        return {
            uid: {b"RFC822": self.raw, b"INTERNALDATE": "2026-01-01 00:00:00+00:00"}
            for uid in uids
        }


class SourceServerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.accounts_path = Path(self.temp_dir.name) / "accounts.json"
        self.accounts_path.write_text(json.dumps([{
            "name": "acct", "host": "imap.example.test", "user": "u", "password": "p",
        }]), encoding="utf-8")

        self.imap_instances = []
        self.backend_record = {"id": 42, "metadata": make_metadata()}

        self._patches = [
            patch.object(source_server, "AGENTMEMORY_TOKEN", "test-token"),
            patch.object(source_server, "ACCOUNTS_PATH", str(self.accounts_path)),
            patch.object(source_server, "fetch_memory_from_backend",
                         lambda memory_id: self.backend_record),
            patch.object(worker, "validate_imap_host", lambda host, port: host),
            patch.object(worker, "IMAPClient", self._imap_factory),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        self.server = source_server.make_server("127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _imap_factory(self, *args, **kwargs):
        instance = FakeIMAPClient(
            validity=getattr(self, "imap_validity", 99),
            raw=getattr(self, "imap_raw", ORIGINAL),
        )
        self.imap_instances.append(instance)
        return instance

    def request(self, method, path, token="test-token"):
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, dict(resp.getheaders()), body
        finally:
            conn.close()

    def test_requires_valid_token(self):
        status, _headers, _body = self.request("GET", "/emails/42/original", token=None)
        self.assertEqual(status, 401)
        status, _headers, _body = self.request("GET", "/emails/42/original", token="wrong")
        self.assertEqual(status, 401)
        self.assertEqual(self.imap_instances, [])

    def test_original_returns_exact_bytes_read_only(self):
        status, headers, body = self.request("GET", "/emails/42/original")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "message/rfc822")
        self.assertEqual(body, ORIGINAL)
        self.assertTrue(self.imap_instances)
        self.assertTrue(all(readonly for _name, readonly in self.imap_instances[0].selects))

    def test_attachments_list_and_download(self):
        status, headers, body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/json")
        self.assertEqual(json.loads(body), {
            "attachments": [{"index": 0, "name": "note.txt", "size": len(ATTACHMENT_BODY)}],
        })

        status, headers, body = self.request("GET", "/emails/42/attachments/0")
        self.assertEqual(status, 200)
        self.assertEqual(body, ATTACHMENT_BODY)
        self.assertIn("note.txt", headers.get("Content-Disposition", ""))

        status, _headers, _body = self.request("GET", "/emails/42/attachments/9")
        self.assertEqual(status, 404)

    def test_inactive_record_is_not_found(self):
        self.backend_record = {"id": 42, "metadata": make_metadata(lifecycle_status="archived")}
        status, _headers, _body = self.request("GET", "/emails/42/original")
        self.assertEqual(status, 404)
        self.assertEqual(self.imap_instances, [])

    def test_uidvalidity_mismatch_is_conflict(self):
        self.imap_validity = 100
        status, _headers, _body = self.request("GET", "/emails/42/original")
        self.assertEqual(status, 409)

    def test_message_id_mismatch_is_conflict(self):
        self.imap_raw = ORIGINAL.replace(b"<msg-1@example.test>", b"<other@example.test>")
        status, _headers, _body = self.request("GET", "/emails/42/original")
        self.assertEqual(status, 409)

    def test_missing_identity_is_conflict(self):
        self.backend_record = {"id": 42, "metadata": make_metadata(uid="")}
        status, _headers, _body = self.request("GET", "/emails/42/original")
        self.assertEqual(status, 409)

    def test_invalid_id_and_method_and_route(self):
        status, _headers, _body = self.request("GET", "/emails/not-a-number/original")
        self.assertEqual(status, 400)
        status, _headers, _body = self.request("POST", "/emails/42/original")
        self.assertEqual(status, 405)
        status, _headers, _body = self.request("GET", "/nope")
        self.assertEqual(status, 404)

    def test_oversize_original_is_rejected(self):
        with patch.object(source_server, "MAX_ORIGINAL_BYTES", 10):
            status, _headers, _body = self.request("GET", "/emails/42/original")
        self.assertEqual(status, 413)

    def test_default_port_is_3120(self):
        self.assertEqual(source_server.PORT, 3120)


if __name__ == "__main__":
    unittest.main()

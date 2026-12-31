import base64
import email
import http.client
import json
import os
import quopri
import tempfile
from types import SimpleNamespace
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from imapclient.response_types import BodyData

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


def _params_tuple(pairs):
    if not pairs:
        return None
    flat = []
    for key, val in pairs:
        if isinstance(val, tuple) and len(val) == 3:
            charset, lang, text = val
            from urllib.parse import quote
            encoded = f"{charset or ''}'{lang or ''}'{quote(str(text), safe='')}"
            flat.append(f"{key}*".upper().encode("latin-1"))
            flat.append(encoded.encode("latin-1"))
        else:
            flat.append(str(key).upper().encode("latin-1"))
            flat.append(str(val).encode("latin-1"))
    return tuple(flat)


def _part_to_bodystructure(part, section, sections):
    mtype = (part.get_content_maintype() or "application").upper().encode("latin-1")
    subtype = (part.get_content_subtype() or "octet-stream").upper().encode("latin-1")
    if part.is_multipart() and not (mtype == b"MESSAGE" and subtype == b"RFC822"):
        children = []
        for idx, sub in enumerate(part.get_payload(), start=1):
            child_sec = f"{section}.{idx}" if section else str(idx)
            children.append(_part_to_bodystructure(sub, child_sec, sections))
        params = _params_tuple((part.get_params() or [])[1:])
        return BodyData((children, subtype, params, None, None, None))

    leaf_sec = section or "1"
    raw_payload = part.get_payload(decode=False)
    if isinstance(raw_payload, list):
        raw_bytes = b"".join(sub.as_bytes() for sub in raw_payload)
    elif isinstance(raw_payload, str):
        raw_bytes = raw_payload.encode("latin-1", errors="ignore")
    elif isinstance(raw_payload, bytes):
        raw_bytes = raw_payload
    else:
        raw_bytes = b""
    sections[leaf_sec] = raw_bytes

    ct_params = _params_tuple((part.get_params() or [])[1:])
    encoding = (part.get("Content-Transfer-Encoding") or "7BIT").strip().upper().encode("latin-1")

    disp_header = part.get_content_disposition()
    disp = None
    if disp_header:
        disp_params = _params_tuple((part.get_params(header="content-disposition") or [])[1:])
        disp = (disp_header.upper().encode("latin-1"), disp_params)

    if mtype == b"TEXT":
        lines = raw_bytes.count(b"\n") + (1 if raw_bytes and not raw_bytes.endswith(b"\n") else 0)
        return BodyData((mtype, subtype, ct_params, None, None, encoding, len(raw_bytes), lines, None, disp, None, None))
    if mtype == b"MESSAGE" and subtype == b"RFC822":
        return BodyData((mtype, subtype, ct_params, None, None, encoding, len(raw_bytes), None, None, 0, None, disp, None, None))
    return BodyData((mtype, subtype, ct_params, None, None, encoding, len(raw_bytes), None, disp, None, None))


def _build_bodystructure_and_sections(raw):
    msg = email.message_from_bytes(raw)
    sections = {}
    bs = _part_to_bodystructure(msg, "", sections)
    msg_id = msg.get("Message-ID")
    header_bytes = f"Message-ID: {msg_id}\r\n\r\n".encode("utf-8") if msg_id is not None else b"\r\n"
    return bs, sections, header_bytes


class FakeIMAPClient:
    def __init__(
        self,
        validity=99,
        raw=ORIGINAL,
        include_bodystructure=True,
        bodystructure_override=None,
        section_overrides=None,
    ):
        self.validity = validity
        self.raw = raw
        self.include_bodystructure = include_bodystructure
        self.bodystructure_override = bodystructure_override
        self.section_overrides = dict(section_overrides or {})
        self.fetches = []
        self.selects = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def login(self, _user, _password):
        return None

    def select_folder(self, name, readonly=True):
        idx = len(self.selects)
        self.selects.append((name, readonly))
        if isinstance(self.validity, (list, tuple)):
            val = self.validity[min(idx, len(self.validity) - 1)]
        else:
            val = self.validity
        return {b"UIDVALIDITY": val}

    def fetch(self, uids, items):
        self.fetches.append((list(uids), list(items)))
        bs, sections, header_bytes = _build_bodystructure_and_sections(self.raw)
        if self.bodystructure_override is not None:
            bs = self.bodystructure_override
        sections.update(self.section_overrides)
        result = {}
        for uid in uids:
            row = {}
            for item in items:
                text = str(item)
                upper = text.upper()
                if upper == "RFC822.SIZE":
                    row[b"RFC822.SIZE"] = len(self.raw)
                elif upper == "RFC822":
                    row[b"RFC822"] = self.raw
                elif upper == "INTERNALDATE":
                    row[b"INTERNALDATE"] = "2026-01-01 00:00:00+00:00"
                elif upper == "BODYSTRUCTURE":
                    if self.include_bodystructure:
                        row[b"BODYSTRUCTURE"] = bs
                elif upper == "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]":
                    row[b"BODY[HEADER.FIELDS (MESSAGE-ID)]"] = header_bytes
                elif upper.startswith("BODY.PEEK[") and upper.endswith("]"):
                    sec = text[len("BODY.PEEK["):-1]
                    if sec in sections:
                        row[f"BODY[{sec}]".encode("ascii")] = sections[sec]
            result[uid] = row
        return result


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
            include_bodystructure=getattr(self, "imap_include_bodystructure", True),
            bodystructure_override=getattr(self, "imap_bodystructure_override", None),
            section_overrides=getattr(self, "imap_section_overrides", None),
        )
        self.imap_instances.append(instance)
        return instance

    def _all_fetched_items(self):
        return [
            item
            for client in self.imap_instances
            for _uids, items in client.fetches
            for item in items
        ]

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
        encoded_len = len(base64.b64encode(ATTACHMENT_BODY))
        self.assertEqual(json.loads(body), {
            "attachments": [{
                "index": 0,
                "name": "note.txt",
                "size": None,
                "size_exact": False,
                "estimated_size": (encoded_len * 3) // 4,
                "encoded_size": encoded_len,
            }],
        })
        self.assertEqual(
            self.imap_instances[-1].fetches,
            [([7], ["BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]", "BODYSTRUCTURE"])],
        )

        status, headers, body = self.request("GET", "/emails/42/attachments/0")
        self.assertEqual(status, 200)
        self.assertEqual(body, ATTACHMENT_BODY)
        self.assertIn("note.txt", headers.get("Content-Disposition", ""))
        self.assertEqual(
            self.imap_instances[-1].fetches,
            [
                ([7], ["BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]", "BODYSTRUCTURE"]),
                ([7], ["BODY.PEEK[2]"]),
            ],
        )

        status, _headers, _body = self.request("GET", "/emails/42/attachments/9")
        self.assertEqual(status, 404)
        self.assertEqual(
            self.imap_instances[-1].fetches,
            [([7], ["BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]", "BODYSTRUCTURE"])],
        )

        fetched_items = self._all_fetched_items()
        self.assertNotIn("RFC822", fetched_items)
        self.assertNotIn("RFC822.SIZE", fetched_items)

    def test_attachments_message_id_mismatch_is_conflict(self):
        self.imap_raw = ORIGINAL.replace(b"<msg-1@example.test>", b"<other@example.test>")
        status, _headers, _body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 409)
        status, _headers, _body = self.request("GET", "/emails/42/attachments/0")
        self.assertEqual(status, 409)
        fetched_items = self._all_fetched_items()
        self.assertNotIn("RFC822", fetched_items)
        self.assertNotIn("BODY.PEEK[2]", fetched_items)

    def test_attachments_uidvalidity_mismatch_is_conflict(self):
        self.imap_validity = 100
        status, _headers, _body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 409)
        status, _headers, _body = self.request("GET", "/emails/42/attachments/0")
        self.assertEqual(status, 409)
        self.assertEqual(self._all_fetched_items(), [])

        self.imap_instances.clear()
        self.imap_validity = [99, 100]
        status, _headers, _body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 409)
        status, _headers, _body = self.request("GET", "/emails/42/attachments/0")
        self.assertEqual(status, 409)
        self.assertNotIn("RFC822", self._all_fetched_items())

    def test_attachments_oversize_rejected_before_and_after_section_fetch(self):
        large_body = b"x" * 60
        self.imap_raw = (
            b"Message-ID: <msg-1@example.test>\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="B_BIG"\r\n'
            b"\r\n"
            b"--B_BIG\r\n"
            b'Content-Type: application/octet-stream; name="big.bin"\r\n'
            b'Content-Disposition: attachment; filename="big.bin"\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(large_body) + b"\r\n"
            b"--B_BIG--\r\n"
        )
        with patch.object(source_server, "MAX_ATTACHMENT_BYTES", 10):
            status, _headers, _body = self.request("GET", "/emails/42/attachments/0")
        self.assertEqual(status, 413)
        self.assertEqual(
            self.imap_instances[-1].fetches,
            [([7], ["BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]", "BODYSTRUCTURE"])],
        )
        self.assertNotIn("RFC822", self._all_fetched_items())

        # Post-decode enforcement: wire octets fit limit ceiling, decoded bytes exceed limit.
        self.imap_instances.clear()
        self.imap_raw = ORIGINAL
        self.imap_bodystructure_override = BodyData(([
            BodyData((b"TEXT", b"PLAIN", None, None, None, b"7BIT", 5, 1, None, None, None, None)),
            BodyData((b"APPLICATION", b"OCTET-STREAM", None, None, None, b"BASE64", 16, None,
                      (b"ATTACHMENT", (b"FILENAME", b"note.txt", b"SIZE", b"5")), None, None)),
        ], b"MIXED", (b"BOUNDARY", b"BOUND"), None, None, None))
        self.imap_section_overrides = {"2": base64.b64encode(b"012345678901")}
        with patch.object(source_server, "MAX_ATTACHMENT_BYTES", 10):
            status, _headers, _body = self.request("GET", "/emails/42/attachments/0")
        self.assertEqual(status, 413)
        self.assertNotIn("RFC822", self._all_fetched_items())

    def test_attachments_base64_padding_size_contract_and_limits(self):
        one_byte = b"a"
        two_bytes = b"ab"
        self.imap_raw = (
            b"Message-ID: <msg-1@example.test>\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="BPAD"\r\n'
            b"\r\n"
            b"--BPAD\r\n"
            b'Content-Type: application/octet-stream; name="one.bin"\r\n'
            b'Content-Disposition: attachment; filename="one.bin"\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(one_byte) + b"\r\n"
            b"--BPAD\r\n"
            b'Content-Type: application/octet-stream; name="two.bin"\r\n'
            b'Content-Disposition: attachment; filename="two.bin"\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(two_bytes) + b"\r\n"
            b"--BPAD--\r\n"
        )

        status, _headers, body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 200)
        listed = json.loads(body)["attachments"]
        # Base64 estimates must not be reported as exact decoded size (e.g. 1-byte != 3).
        self.assertEqual(listed, [
            {
                "index": 0,
                "name": "one.bin",
                "size": None,
                "size_exact": False,
                "estimated_size": 3,
                "encoded_size": 4,
            },
            {
                "index": 1,
                "name": "two.bin",
                "size": None,
                "size_exact": False,
                "estimated_size": 3,
                "encoded_size": 4,
            },
        ])

        with patch.object(source_server, "MAX_ATTACHMENT_BYTES", 1):
            status, _headers, body = self.request("GET", "/emails/42/attachments/0")
            self.assertEqual(status, 200)
            self.assertEqual(body, one_byte)

            status, _headers, _body = self.request("GET", "/emails/42/attachments/1")
            self.assertEqual(status, 413)

        with patch.object(source_server, "MAX_ATTACHMENT_BYTES", 2):
            status, _headers, body = self.request("GET", "/emails/42/attachments/1")
            self.assertEqual(status, 200)
            self.assertEqual(body, two_bytes)

        self.assertNotIn("RFC822", self._all_fetched_items())

    def test_attachments_wrapping_does_not_reject_valid_downloads(self):
        b64_payload = bytes(range(100))
        b64_raw = base64.b64encode(b64_payload)
        wrapped_76 = b"\r\n".join(b64_raw[i:i + 76] for i in range(0, len(b64_raw), 76)) + b"\r\n"
        wrapped_16 = b"\r\n".join(b64_raw[i:i + 16] for i in range(0, len(b64_raw), 16)) + b"\r\n"
        qp_payload = ("é" * 50).encode("utf-8")  # 100 UTF-8 bytes -> 300 QP chars + soft breaks
        qp_wrapped = quopri.encodestring(qp_payload)

        self.imap_raw = (
            b"Message-ID: <msg-1@example.test>\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="BWRAP"\r\n'
            b"\r\n"
            b"--BWRAP\r\n"
            b'Content-Type: application/octet-stream; name="wrap76.bin"\r\n'
            b'Content-Disposition: attachment; filename="wrap76.bin"\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + wrapped_76 + b"\r\n"
            b"--BWRAP\r\n"
            b'Content-Type: application/octet-stream; name="wrap16.bin"\r\n'
            b'Content-Disposition: attachment; filename="wrap16.bin"\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + wrapped_16 + b"\r\n"
            b"--BWRAP\r\n"
            b'Content-Type: text/plain; charset=utf-8; name="wrapped.txt"\r\n'
            b'Content-Disposition: attachment; filename="wrapped.txt"\r\n'
            b"Content-Transfer-Encoding: quoted-printable\r\n"
            b"\r\n"
            + qp_wrapped + b"\r\n"
            b"--BWRAP--\r\n"
        )

        status, _headers, body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 200)
        listed = json.loads(body)["attachments"]
        self.assertEqual(len(listed), 3)
        for item in listed:
            self.assertIsNone(item["size"])
            self.assertFalse(item["size_exact"])
            self.assertIn("estimated_size", item)
            self.assertIn("encoded_size", item)

        with patch.object(source_server, "MAX_ATTACHMENT_BYTES", 100):
            status, _headers, body = self.request("GET", "/emails/42/attachments/0")
            self.assertEqual(status, 200)
            self.assertEqual(body, b64_payload)

            status, _headers, body = self.request("GET", "/emails/42/attachments/1")
            self.assertEqual(status, 200)
            self.assertEqual(body, b64_payload)

            status, _headers, body = self.request("GET", "/emails/42/attachments/2")
            self.assertEqual(status, 200)
            self.assertEqual(body, qp_payload)

        with patch.object(source_server, "MAX_ATTACHMENT_BYTES", 99):
            status, _headers, _body = self.request("GET", "/emails/42/attachments/0")
            self.assertEqual(status, 413)
            status, _headers, _body = self.request("GET", "/emails/42/attachments/2")
            self.assertEqual(status, 413)

        self.assertNotIn("RFC822", self._all_fetched_items())

    def test_attachments_misleading_content_disposition_size(self):
        small_body = b"hello"
        plain_body = b"plain"
        big_body = b"z" * 100
        self.imap_raw = (
            b"Message-ID: <msg-1@example.test>\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="BDISP"\r\n'
            b"\r\n"
            b"--BDISP\r\n"
            b'Content-Type: application/octet-stream; name="small.bin"\r\n'
            b'Content-Disposition: attachment; filename="small.bin"; size=999999999\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(small_body) + b"\r\n"
            b"--BDISP\r\n"
            b'Content-Type: text/plain; name="plain.txt"\r\n'
            b'Content-Disposition: attachment; filename="plain.txt"; size=999999999\r\n'
            b"Content-Transfer-Encoding: 7bit\r\n"
            b"\r\n"
            + plain_body + b"\r\n"
            b"--BDISP\r\n"
            b'Content-Type: application/octet-stream; name="big.bin"\r\n'
            b'Content-Disposition: attachment; filename="big.bin"; size=1\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(big_body) + b"\r\n"
            b"--BDISP--\r\n"
        )

        status, _headers, body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 200)
        listed = json.loads(body)["attachments"]
        self.assertEqual(listed[0]["size"], None)
        self.assertFalse(listed[0]["size_exact"])
        self.assertNotEqual(listed[0]["estimated_size"], 999999999)
        self.assertEqual(listed[1], {
            "index": 1,
            "name": "plain.txt",
            "size": len(plain_body),
            "size_exact": True,
        })

        with patch.object(source_server, "MAX_ATTACHMENT_BYTES", 10):
            # Small base64 part with huge Content-Disposition size must succeed.
            status, _headers, body = self.request("GET", "/emails/42/attachments/0")
            self.assertEqual(status, 200)
            self.assertEqual(body, small_body)

            # Small 7bit part with huge Content-Disposition size must succeed.
            status, _headers, body = self.request("GET", "/emails/42/attachments/1")
            self.assertEqual(status, 200)
            self.assertEqual(body, plain_body)

            # Large base64 part with tiny Content-Disposition size must still be rejected pre-fetch.
            self.imap_instances.clear()
            status, _headers, _body = self.request("GET", "/emails/42/attachments/2")
            self.assertEqual(status, 413)
            self.assertEqual(
                self.imap_instances[-1].fetches,
                [([7], ["BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]", "BODYSTRUCTURE"])],
            )

        self.assertNotIn("RFC822", self._all_fetched_items())

    def test_attachments_fallback_when_bodystructure_absent_decodes_single_index(self):
        first_body = b"first-attachment-data"
        second_body = b"second-attachment-data"
        self.imap_raw = (
            b"Message-ID: <msg-1@example.test>\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="B2"\r\n'
            b"\r\n"
            b"--B2\r\n"
            b'Content-Type: application/octet-stream; name="first.bin"\r\n'
            b'Content-Disposition: attachment; filename="first.bin"\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(first_body) + b"\r\n"
            b"--B2\r\n"
            b'Content-Type: application/octet-stream; name="second.bin"\r\n'
            b'Content-Disposition: attachment; filename="second.bin"\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(second_body) + b"\r\n"
            b"--B2--\r\n"
        )
        self.imap_include_bodystructure = False

        status, _headers, body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {
            "attachments": [
                {"index": 0, "name": "first.bin", "size": len(first_body), "size_exact": True},
                {"index": 1, "name": "second.bin", "size": len(second_body), "size_exact": True},
            ],
        })

        decode_calls = []
        orig_get_payload = email.message.Message.get_payload

        def spy_get_payload(msg_self, i=None, decode=False):
            if decode:
                decode_calls.append(msg_self.get_filename())
            return orig_get_payload(msg_self, i=i, decode=decode)

        with patch.object(email.message.Message, "get_payload", spy_get_payload):
            status, _headers, body = self.request("GET", "/emails/42/attachments/1")
        self.assertEqual(status, 200)
        self.assertEqual(body, second_body)
        self.assertEqual(decode_calls, ["second.bin"])

    def test_attachments_fallback_on_nested_message_rfc822(self):
        inner_body = b"inner-file-bytes"
        forwarded = (
            b"Message-ID: <inner@example.test>\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="INNER_FWD"\r\n'
            b"\r\n"
            b"--INNER_FWD\r\n"
            b"Content-Type: text/plain\r\n"
            b"\r\n"
            b"Forwarded body\r\n"
            b"--INNER_FWD\r\n"
            b'Content-Type: text/plain; name="inner.txt"\r\n'
            b'Content-Disposition: attachment; filename="inner.txt"\r\n'
            b"\r\n"
            + inner_body + b"\r\n"
            b"--INNER_FWD--\r\n"
        )
        self.imap_raw = (
            b"Message-ID: <msg-1@example.test>\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="B3"\r\n'
            b"\r\n"
            b"--B3\r\n"
            b"Content-Type: text/plain\r\n"
            b"\r\n"
            b"See attached email\r\n"
            b"--B3\r\n"
            b'Content-Type: message/rfc822; name="fwd.eml"\r\n'
            b'Content-Disposition: attachment; filename="fwd.eml"\r\n'
            b"\r\n"
            + forwarded +
            b"--B3--\r\n"
        )
        status, _headers, body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {
            "attachments": [{"index": 0, "name": "inner.txt", "size": len(inner_body), "size_exact": True}],
        })
        self.assertIn("RFC822", self._all_fetched_items())

        status, _headers, body = self.request("GET", "/emails/42/attachments/0")
        self.assertEqual(status, 200)
        self.assertEqual(body, inner_body)

    def test_attachments_nested_multipart_and_encodings(self):
        qp_body = "Café notes = 100%\r\n".encode("utf-8")
        pdf_body = b"%PDF-1.4\nhello world"
        self.imap_raw = (
            b"Message-ID: <msg-1@example.test>\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="OUTER"\r\n'
            b"\r\n"
            b"--OUTER\r\n"
            b'Content-Type: multipart/alternative; boundary="INNER"\r\n'
            b"\r\n"
            b"--INNER\r\n"
            b"Content-Type: text/plain\r\n"
            b"\r\n"
            b"Plain text\r\n"
            b"--INNER\r\n"
            b"Content-Type: text/html\r\n"
            b"\r\n"
            b"<p>HTML</p>\r\n"
            b"--INNER--\r\n"
            b"--OUTER\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b'Content-Disposition: attachment; filename="=?UTF-8?Q?caf=C3=A9.txt?="\r\n'
            b"Content-Transfer-Encoding: quoted-printable\r\n"
            b"\r\n"
            + quopri.encodestring(qp_body) + b"\r\n"
            b"--OUTER\r\n"
            b"Content-Type: application/pdf\r\n"
            b"Content-Disposition: attachment; filename*=UTF-8''report%202026.pdf; size="
            + str(len(pdf_body)).encode("ascii") + b"\r\n"
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(pdf_body) + b"\r\n"
            b"--OUTER--\r\n"
        )

        status, _headers, body = self.request("GET", "/emails/42/attachments")
        self.assertEqual(status, 200)
        listed = json.loads(body)["attachments"]
        self.assertEqual(len(listed), 2)
        self.assertEqual(listed[0]["name"], "café.txt")
        self.assertIsNone(listed[0]["size"])
        self.assertFalse(listed[0]["size_exact"])
        pdf_encoded_len = len(base64.b64encode(pdf_body))
        self.assertEqual(listed[1], {
            "index": 1,
            "name": "report 2026.pdf",
            "size": None,
            "size_exact": False,
            "estimated_size": (pdf_encoded_len * 3) // 4,
            "encoded_size": pdf_encoded_len,
        })

        status, headers, body = self.request("GET", "/emails/42/attachments/0")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/plain")
        self.assertEqual(body, qp_body)
        self.assertEqual(
            self.imap_instances[-1].fetches[-1],
            ([7], ["BODY.PEEK[2]"]),
        )

        status, headers, body = self.request("GET", "/emails/42/attachments/1")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/pdf")
        self.assertEqual(body, pdf_body)
        self.assertEqual(
            self.imap_instances[-1].fetches[-1],
            ([7], ["BODY.PEEK[3]"]),
        )

        self.assertNotIn("RFC822", self._all_fetched_items())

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

    def test_http11_keep_alive_reuse_for_valid_get_requests(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {"Authorization": "Bearer test-token"}
            conn.request("GET", "/emails/42/original", headers=headers)
            r1 = conn.getresponse()
            body1 = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual(body1, ORIGINAL)
            self.assertIsNone(r1.getheader("Connection"))
            sock1 = conn.sock
            self.assertIsNotNone(sock1)

            conn.request("GET", "/emails/42/attachments", headers=headers)
            r2 = conn.getresponse()
            r2.read()
            self.assertEqual(r2.status, 200)
            self.assertIsNone(r2.getheader("Connection"))
            self.assertIs(conn.sock, sock1)

            conn.request(
                "GET",
                "/emails/42/attachments",
                headers={**headers, "Content-Length": "0"},
            )
            r3 = conn.getresponse()
            r3.read()
            self.assertEqual(r3.status, 200)
            self.assertIsNone(r3.getheader("Connection"))
            self.assertIs(conn.sock, sock1)
        finally:
            conn.close()

    def test_http11_closes_connection_on_401_405_and_unconsumed_body(self):
        import socket

        # 401 with unread JSON body -> Connection: close and socket closed.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "GET",
                "/emails/42/original",
                body=b'{"unused":true}',
                headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
            )
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 401)
            self.assertEqual((r.getheader("Connection") or "").lower(), "close")
            self.assertTrue(r.will_close)
            self.assertIsNone(conn.sock)
        finally:
            conn.close()

        # 405 POST with unread JSON body -> Connection: close and socket closed.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "POST",
                "/emails/42/original",
                body=b'{"action":"noop"}',
                headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"},
            )
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 405)
            self.assertEqual((r.getheader("Connection") or "").lower(), "close")
            self.assertTrue(r.will_close)
            self.assertIsNone(conn.sock)
        finally:
            conn.close()

        # GET with non-zero Content-Length on _send_bytes -> Connection: close.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "GET",
                "/emails/42/original",
                body=b'{"unexpected":"body"}',
                headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"},
            )
            r = conn.getresponse()
            body = r.read()
            self.assertEqual(r.status, 200)
            self.assertEqual(body, ORIGINAL)
            self.assertEqual((r.getheader("Connection") or "").lower(), "close")
            self.assertTrue(r.will_close)
            self.assertIsNone(conn.sock)
        finally:
            conn.close()

        # GET with non-zero Content-Length on _send_json -> Connection: close.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "GET",
                "/emails/42/attachments",
                body=b'{"unexpected":"body"}',
                headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"},
            )
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 200)
            self.assertEqual((r.getheader("Connection") or "").lower(), "close")
            self.assertTrue(r.will_close)
            self.assertIsNone(conn.sock)
        finally:
            conn.close()

        # GET with Transfer-Encoding: chunked -> Connection: close and server closes socket.
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.settimeout(5)
            sock.sendall(
                f"GET /emails/42/attachments HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Authorization: Bearer test-token\r\n"
                f"Transfer-Encoding: chunked\r\n"
                f"\r\n"
                f"0\r\n\r\n".encode()
            )
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        head = b"".join(chunks).split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
        self.assertTrue(head.startswith("HTTP/1.1 200 "))
        self.assertIn("connection: close", head.lower())

    def test_non_ascii_digit_content_length_still_gets_a_response(self):
        import socket

        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(
                b"GET /emails/42/attachments HTTP/1.1\r\nHost: x\r\n"
                b"Authorization: Bearer test-token\r\nContent-Length: \xb2\r\n\r\n"
            )
            head = sock.recv(65536).lower()
        self.assertTrue(head.startswith(b"http/1.1 200 "), head)
        self.assertIn(b"connection: close", head)

    def test_oversize_original_is_rejected(self):
        with patch.object(source_server, "MAX_ORIGINAL_BYTES", 10):
            status, _headers, _body = self.request("GET", "/emails/42/original")
        self.assertEqual(status, 413)

    def test_default_port_is_3120(self):
        self.assertEqual(source_server.PORT, 3120)


class FetchMemoryFromBackendTests(unittest.TestCase):
    def _fake_response(self, status_code, chunks):
        class FakeResp:
            def __init__(self):
                self.status_code = status_code

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def iter_content(self, chunk_size=65536):
                yield from chunks

        return FakeResp()

    def test_fetch_memory_from_backend_uses_worker_session_and_include_document_false(self):
        seen_requests = []
        payload = json.dumps({"success": True, "memory": {"id": 42, "metadata": make_metadata()}}).encode("utf-8")

        def fake_get(url, headers=None, timeout=None, stream=False):
            seen_requests.append((url, headers, timeout, stream))
            return self._fake_response(200, [payload])

        with patch.object(source_server, "AGENTMEMORY_URL", "http://backend.test/"), \
             patch.object(source_server, "AGENTMEMORY_TOKEN", "secret-token"), \
             patch.object(worker.session, "get", fake_get):
            memory = source_server.fetch_memory_from_backend("42")

        self.assertEqual(memory, {"id": 42, "metadata": make_metadata()})
        self.assertEqual(len(seen_requests), 1)
        url, headers, _timeout, stream = seen_requests[0]
        self.assertEqual(url, "http://backend.test/memories/emails/42?include_document=false")
        self.assertEqual(headers.get("Authorization"), "Bearer secret-token")
        self.assertEqual(headers.get("Accept"), "application/json")
        self.assertTrue(stream)

    def test_fetch_memory_from_backend_returns_none_on_404(self):
        with patch.object(source_server, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(source_server, "AGENTMEMORY_TOKEN", "secret-token"), \
             patch.object(worker.session, "get", lambda *a, **k: self._fake_response(404, [])):
            self.assertIsNone(source_server.fetch_memory_from_backend("42"))

    def test_fetch_memory_from_backend_rejects_oversize_stream(self):
        with patch.object(source_server, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(source_server, "AGENTMEMORY_TOKEN", "secret-token"), \
             patch.object(source_server, "_MAX_BACKEND_RESPONSE_BYTES", 10), \
             patch.object(worker.session, "get", lambda *a, **k: self._fake_response(200, [b"123456", b"789012"])):
            with self.assertRaises(source_server.UpstreamError):
                source_server.fetch_memory_from_backend("42")


class SourceServerPoolAndCacheTests(unittest.TestCase):
    def setUp(self):
        source_server.close_pooled_connections()
        self.addCleanup(source_server.close_pooled_connections)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.accounts_path = Path(self.temp_dir.name) / "accounts.json"
        self.accounts_path.write_text(json.dumps([{
            "name": "acct", "host": "imap.example.test", "user": "u", "password": "p",
        }]), encoding="utf-8")
        patcher = patch.object(source_server, "ACCOUNTS_PATH", str(self.accounts_path))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _enable_pool_with_factory(self, factory):
        def open_fn(host, port, ssl=True, timeout=None, client_factory=None):
            return factory()

        patches = [
            patch.object(source_server, "_REAL_IMAPCLIENT", factory),
            patch.object(worker, "IMAPClient", factory),
            patch.object(source_server, "_REAL_OPEN_IMAP_CLIENT", open_fn),
            patch.object(worker, "open_imap_client", open_fn),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _make_pooled_fake_class(self):
        class PooledFakeIMAPClient(FakeIMAPClient):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.logins = 0
                self.noops = 0
                self.closed = False
                self.fail_noop = False

            def login(self, _user, _password):
                self.logins += 1
                return None

            def noop(self):
                self.noops += 1
                if self.fail_noop:
                    raise OSError("dead socket")
                return (b"OK", [])

            def __exit__(self, *_args):
                self.closed = True
                return False

        return PooledFakeIMAPClient

    def test_pool_reuses_connections_checks_noop_caps_at_two_and_expires_ttl(self):
        PooledFake = self._make_pooled_fake_class()
        created = []

        def make():
            inst = PooledFake()
            created.append(inst)
            return inst

        self._enable_pool_with_factory(make)
        metadata = make_metadata()

        # Sequential requests reuse the same pooled connection with NOOP liveness check.
        raw1, _msg1 = source_server.fetch_original(metadata)
        raw2, _msg2 = source_server.fetch_original(metadata)
        self.assertEqual(raw1, ORIGINAL)
        self.assertEqual(raw2, ORIGINAL)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].logins, 1)
        self.assertEqual(created[0].noops, 1)
        self.assertFalse(created[0].closed)

        # Max 2 idle connections per key; 3rd concurrent checkout closes excess on release.
        with source_server._imap_session(metadata) as (c1, _), \
             source_server._imap_session(metadata) as (c2, _), \
             source_server._imap_session(metadata) as (c3, _):
            self.assertEqual(len(created), 3)
            self.assertIsNot(c1, c2)
            self.assertIsNot(c2, c3)
        self.assertEqual(sum(1 for inst in created if inst.closed), 1)

        # Failing NOOP evicts and closes stale connections and opens a fresh one.
        for inst in created:
            if not inst.closed:
                inst.fail_noop = True
        with source_server._imap_session(metadata) as (replacement, _):
            self.assertIs(replacement, created[-1])
        self.assertTrue(all(inst.closed for inst in created[:-1]))
        self.assertFalse(created[-1].closed)

        # TTL expiry closes idle connection before checkout.
        fresh_inst = created[-1]
        with patch.object(source_server, "_POOL_IDLE_TTL_SECONDS", 0.0):
            with source_server._imap_session(metadata) as (after_ttl, _):
                self.assertIsNot(after_ttl, fresh_inst)
        self.assertTrue(fresh_inst.closed)

        # close_pooled_connections closes remaining idle connections.
        source_server.close_pooled_connections()
        self.assertTrue(all(inst.closed for inst in created))

    def test_pool_evicts_and_closes_on_session_error(self):
        PooledFake = self._make_pooled_fake_class()
        created = []

        def make():
            inst = PooledFake()
            created.append(inst)
            return inst

        self._enable_pool_with_factory(make)
        metadata = make_metadata()

        with self.assertRaises(source_server.UpstreamError):
            with source_server._imap_session(metadata):
                raise RuntimeError("boom")
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)

        # Next session opens a fresh connection instead of reusing the errored one.
        with source_server._imap_session(metadata) as (c2, _):
            self.assertIsNot(c2, created[0])
        self.assertEqual(len(created), 2)

    def test_pool_key_changes_when_credentials_rotate_and_old_key_expires(self):
        PooledFake = self._make_pooled_fake_class()
        created = []

        def make():
            inst = PooledFake()
            created.append(inst)
            return inst

        self._enable_pool_with_factory(make)
        metadata = make_metadata()
        now = [100.0]

        with patch.object(source_server, "time", SimpleNamespace(monotonic=lambda: now[0])), \
             patch.object(source_server, "_POOL_IDLE_TTL_SECONDS", 45.0):
            with source_server._imap_session(metadata) as (c1, _):
                self.assertIs(c1, created[0])
            self.assertEqual(len(created), 1)

            # Rotate password and let the old key's idle connection age past its TTL.
            st_before = os.stat(self.accounts_path)
            self.accounts_path.write_text(json.dumps([{
                "name": "acct", "host": "imap.example.test", "user": "u", "password": "new-password",
            }]), encoding="utf-8")
            os.utime(self.accounts_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000_000))
            now[0] += 46.0

            with source_server._imap_session(metadata) as (c2, _):
                self.assertIsNot(c2, created[0])
            self.assertEqual(len(created), 2)
            self.assertTrue(created[0].closed)

    def test_accounts_cache_hits_and_invalidates_on_mtime_change(self):
        load_calls = []
        real_load = worker.load_accounts

        def spy_load(path=None):
            load_calls.append(path)
            return real_load(path)

        identity = {"account": "acct"}
        with patch.object(source_server, "_REAL_LOAD_ACCOUNTS", spy_load), \
             patch.object(worker, "load_accounts", spy_load):
            acct1 = source_server._load_account(identity)
            acct2 = source_server._load_account(identity)
            self.assertEqual(acct1["password"], "p")
            self.assertEqual(acct2["password"], "p")
            self.assertEqual(len(load_calls), 1)

            # Updating file content + mtime invalidates the cache immediately.
            st_before = os.stat(self.accounts_path)
            self.accounts_path.write_text(json.dumps([{
                "name": "acct", "host": "imap.example.test", "user": "u", "password": "p2",
            }]), encoding="utf-8")
            os.utime(self.accounts_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000_000))

            acct3 = source_server._load_account(identity)
            self.assertEqual(acct3["password"], "p2")
            self.assertEqual(len(load_calls), 2)

            # Missing accounts.json still raises UpstreamError.
            self.accounts_path.unlink()
            with self.assertRaises(source_server.UpstreamError):
                source_server._load_account(identity)

    def test_bodystructure_fallback_runs_in_single_imap_session_with_post_uidvalidity(self):
        created = []

        def make(*_args, **_kwargs):
            inst = FakeIMAPClient(include_bodystructure=False)
            created.append(inst)
            return inst

        metadata = make_metadata()
        with patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "IMAPClient", make):
            listed = source_server.fetch_attachments_list(metadata)
            self.assertEqual(len(created), 1)
            self.assertEqual(listed, {
                "attachments": [{
                    "index": 0,
                    "name": "note.txt",
                    "size": len(ATTACHMENT_BODY),
                    "size_exact": True,
                }],
            })
            # Single session: 2 selects (before & after) and BODYSTRUCTURE + RFC822 fetches on same client.
            self.assertEqual(len(created[0].selects), 2)
            fetched_items = [item for _uids, items in created[0].fetches for item in items]
            self.assertIn("BODYSTRUCTURE", fetched_items)
            self.assertIn("RFC822.SIZE", fetched_items)
            self.assertIn("RFC822", fetched_items)

            created.clear()
            ctype, name, payload = source_server.fetch_attachment(metadata, 0)
            self.assertEqual(len(created), 1)
            self.assertEqual(ctype, "text/plain")
            self.assertEqual(name, "note.txt")
            self.assertEqual(payload, ATTACHMENT_BODY)
            self.assertEqual(len(created[0].selects), 2)

        # Post-yield UIDVALIDITY change during fallback still raises IdentityMismatch on the same session.
        created.clear()

        def make_changing_validity(*_args, **_kwargs):
            inst = FakeIMAPClient(validity=[99, 100], include_bodystructure=False)
            created.append(inst)
            return inst

        with patch.object(worker, "validate_imap_host", lambda host, port: host), \
             patch.object(worker, "IMAPClient", make_changing_validity):
            with self.assertRaises(source_server.IdentityMismatch):
                source_server.fetch_attachments_list(metadata)
            self.assertEqual(len(created), 1)
            self.assertEqual(len(created[0].selects), 2)

            created.clear()
            with self.assertRaises(source_server.IdentityMismatch):
                source_server.fetch_attachment(metadata, 0)
            self.assertEqual(len(created), 1)
            self.assertEqual(len(created[0].selects), 2)


if __name__ == "__main__":
    unittest.main()

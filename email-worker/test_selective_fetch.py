import base64
import email
from email.message import EmailMessage
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from imapclient.response_types import BodyData

import ingest_emails as worker
import mime_structure
from test_source_server import _build_bodystructure_and_sections


def _make_minimal_docx_bytes(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "word/document.xml",
            (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
            ),
        )
    return buf.getvalue()


def _make_minimal_pdf_bytes(text):
    # Minimal valid single-page PDF readable by pypdf.
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode("ascii")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        b"4 0 obj << /Length " + str(len(stream)).encode("ascii") + b" >> stream\n" + stream + b"endstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def _split_headers(raw_bytes):
    if b"\r\n\r\n" in raw_bytes:
        return raw_bytes.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
    if b"\n\n" in raw_bytes:
        return raw_bytes.split(b"\n\n", 1)[0] + b"\n\n"
    return raw_bytes


class SelectiveFakeIMAPClient:
    """IMAP double supporting BODYSTRUCTURE, BODY.PEEK[section], and RFC822 fallback."""

    def __init__(
        self,
        folders,
        raw_by_folder,
        *,
        include_bodystructure=True,
        bodystructure_overrides=None,
        fail_selective_uids=None,
        omit_section_uids=None,
    ):
        self.folders = folders
        self.raw_by_folder = raw_by_folder
        self.include_bodystructure = include_bodystructure
        self.bodystructure_overrides = dict(bodystructure_overrides or {})
        self.fail_selective_uids = set(fail_selective_uids or ())
        self.omit_section_uids = set(omit_section_uids or ())
        self.current_folder = None
        self.fetch_log = []
        self.bytes_transferred = 0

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
        return {b"UIDVALIDITY": 42}

    def search(self, _criteria):
        return sorted(self.raw_by_folder.get(self.current_folder, {}).keys())

    def fetch(self, uids, items):
        self.fetch_log.append((self.current_folder, list(uids), list(items)))
        folder_msgs = self.raw_by_folder.get(self.current_folder, {})
        is_selective = any(str(i).upper().startswith("BODY.PEEK[") for i in items)
        if is_selective and any(uid in self.fail_selective_uids for uid in uids):
            raise RuntimeError("simulated selective fetch error")

        result = {}
        for uid in uids:
            if uid not in folder_msgs:
                continue
            raw = folder_msgs[uid]
            bs, sections, _ = _build_bodystructure_and_sections(raw)
            if uid in self.bodystructure_overrides:
                bs = self.bodystructure_overrides[uid]
            row = {}
            for item in items:
                text = str(item)
                upper = text.upper()
                if upper == "RFC822.HEADER":
                    hdr = _split_headers(raw)
                    row[b"RFC822.HEADER"] = hdr
                    self.bytes_transferred += len(hdr)
                elif upper == "INTERNALDATE":
                    row[b"INTERNALDATE"] = "2026-01-01 00:00:00+00:00"
                elif upper == "RFC822.SIZE":
                    row[b"RFC822.SIZE"] = len(raw)
                elif upper == "BODYSTRUCTURE":
                    if self.include_bodystructure and bs is not None:
                        row[b"BODYSTRUCTURE"] = bs
                elif upper == "RFC822":
                    row[b"RFC822"] = raw
                    self.bytes_transferred += len(raw)
                elif upper.startswith("BODY.PEEK[") and upper.endswith("]"):
                    sec = text[len("BODY.PEEK["):-1]
                    if uid not in self.omit_section_uids and sec in sections:
                        payload = sections[sec]
                        row[f"BODY[{sec}]".encode("ascii")] = payload
                        self.bytes_transferred += len(payload)
            result[uid] = row
        return result


class SelectiveFetchEquivalenceTests(unittest.TestCase):
    def _assert_equivalent(self, raw_bytes, attachment_text_limit=50000):
        internaldate = "2026-01-01 00:00:00+00:00"
        expected = worker._parse_rfc822_email(
            {b"RFC822": raw_bytes, b"INTERNALDATE": internaldate},
            attachment_text_limit,
        )
        bs, sections, _ = _build_bodystructure_and_sections(raw_bytes)
        summary = worker.parse_message_headers(
            1,
            {
                b"RFC822.HEADER": _split_headers(raw_bytes),
                b"INTERNALDATE": internaldate,
                b"RFC822.SIZE": len(raw_bytes),
                b"BODYSTRUCTURE": bs,
            },
        )
        plan = worker.plan_message_selective_fetch(summary)
        self.assertIsNotNone(plan)
        section_row = {f"BODY[{sec}]".encode("ascii"): sections[sec] for sec in plan.sections}
        actual = worker._assemble_selective_email(summary, plan, section_row, attachment_text_limit)
        self.assertEqual(actual, expected)
        return plan, actual

    def test_plain_text_single_part(self):
        msg = EmailMessage()
        msg["Message-ID"] = "<plain@example.test>"
        msg["Subject"] = "Plain"
        msg["From"] = "alice@example.test"
        msg["To"] = "bob@example.test"
        msg["Date"] = "Thu, 01 Jan 2026 00:00:00 +0000"
        msg["In-Reply-To"] = "<parent@example.test>"
        msg["References"] = "<root@example.test> <parent@example.test>"
        msg.set_content("Hello plain world!\nSecond line.\n")
        plan, _ = self._assert_equivalent(msg.as_bytes())
        self.assertEqual(plan.sections, ("1",))

    def test_multipart_alternative_html_and_plain(self):
        msg = EmailMessage()
        msg["Message-ID"] = "<alt@example.test>"
        msg["Subject"] = "Alt"
        msg["From"] = "alice@example.test"
        msg["To"] = "bob@example.test"
        msg.set_content("Plain text body.")
        msg.add_alternative("<html><body><h1>HTML body</h1></body></html>", subtype="html")
        plan, _ = self._assert_equivalent(msg.as_bytes())
        # Only text/plain (section 1) is needed, not text/html (section 2).
        self.assertEqual(plan.sections, ("1",))

    def test_multipart_html_only(self):
        msg = EmailMessage()
        msg["Message-ID"] = "<html@example.test>"
        msg["Subject"] = "HTML only"
        msg["From"] = "alice@example.test"
        msg["To"] = "bob@example.test"
        msg.set_content("<html><body><p>Hello <b>HTML</b></p></body></html>", subtype="html")
        msg.add_attachment(b"\x89PNG\r\n\x1a\n" + b"\x00" * 1024, maintype="image", subtype="png", filename="pic.png")
        plan, actual = self._assert_equivalent(msg.as_bytes())
        self.assertEqual(plan.sections, ("1",))
        self.assertIn("Attachments: pic.png", actual["body"])

    def test_indexed_txt_pdf_docx_and_unindexed_binary_attachments(self):
        msg = EmailMessage()
        msg["Message-ID"] = "<atts@example.test>"
        msg["Subject"] = "Attachments"
        msg["From"] = "alice@example.test"
        msg["To"] = "bob@example.test"
        msg.set_content("See attached files.")
        msg.add_attachment(b"Hello from txt file " * 20, maintype="text", subtype="plain", filename="notes.txt")
        msg.add_attachment(_make_minimal_pdf_bytes("Quarterly PDF Revenue"), maintype="application", subtype="pdf", filename="report.pdf")
        msg.add_attachment(_make_minimal_docx_bytes("Project DOCX Plan"), maintype="application", subtype="vnd.openxmlformats-officedocument.wordprocessingml.document", filename="plan.docx")
        msg.add_attachment(b"\x89PNG" + b"\x00" * 50000, maintype="image", subtype="png", filename="huge.png")
        msg.add_attachment(b"PK\x03\x04" + b"\x01" * 50000, maintype="application", subtype="zip", filename="bundle.zip")

        # Verify both uncapped and attachment_text_limit capped output match byte-for-byte.
        plan, actual = self._assert_equivalent(msg.as_bytes(), attachment_text_limit=25)
        # Sections 1 (body), 2 (notes.txt), 3 (report.pdf), 4 (plan.docx) fetched; 5 (png) & 6 (zip) NOT fetched.
        self.assertEqual(plan.sections, ("1", "2", "3", "4"))
        self.assertIn("Attachments: notes.txt, report.pdf, plan.docx, huge.png, bundle.zip", actual["body"])
        self.assertIn("Quarterly PDF Revenue", actual["body"])
        self.assertIn("Project DOCX Plan", actual["body"])

    def test_rfc2231_and_rfc2047_filenames(self):
        # Build a message with an RFC 2231 UTF-8 filename and an RFC 2047 UTF-8 filename.
        raw_bytes = (
            b"Message-ID: <rfc2231@example.test>\r\n"
            b"Subject: Encoded filenames\r\n"
            b"From: alice@example.test\r\n"
            b"To: bob@example.test\r\n"
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="B2231"\r\n'
            b"\r\n"
            b"--B2231\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"\r\n"
            b"Body text.\r\n"
            b"--B2231\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Disposition: attachment; filename*=utf-8''r%C3%A9sum%C3%A9-2026.txt\r\n"
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(b"content") + b"\r\n"
            b"--B2231\r\n"
            b"Content-Type: image/png\r\n"
            b'Content-Disposition: attachment; filename="=?utf-8?B?0YTQvtGC0L7Qs9GA0LDQpNC40Y8ucG5n?="\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + base64.b64encode(b"\x89PNG\x00\x01") + b"\r\n"
            b"--B2231--\r\n"
        )
        internaldate = "2026-01-01 00:00:00+00:00"
        expected = worker._parse_rfc822_email(
            {b"RFC822": raw_bytes, b"INTERNALDATE": internaldate},
            50000,
        )
        bs = BodyData(([
            BodyData((b"TEXT", b"PLAIN", (b"CHARSET", b"utf-8"), None, None, b"7BIT", 10, 1, None, None, None, None)),
            BodyData((b"TEXT", b"PLAIN", None, None, None, b"BASE64", 12, 1, None,
                      (b"ATTACHMENT", (b"FILENAME*", b"utf-8''r%C3%A9sum%C3%A9-2026.txt")), None, None)),
            BodyData((b"IMAGE", b"PNG", None, None, None, b"BASE64", 8, None,
                      (b"ATTACHMENT", (b"FILENAME", b"=?utf-8?B?0YTQvtGC0L7Qs9GA0LDQpNC40Y8ucG5n?=")), None, None)),
        ], b"MIXED", (b"BOUNDARY", b"B2231"), None, None, None))
        summary = worker.parse_message_headers(
            1,
            {
                b"RFC822.HEADER": _split_headers(raw_bytes),
                b"INTERNALDATE": internaldate,
                b"RFC822.SIZE": len(raw_bytes),
                b"BODYSTRUCTURE": bs,
            },
        )
        plan = worker.plan_message_selective_fetch(summary)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.sections, ("1", "2"))
        actual = worker._assemble_selective_email(
            summary,
            plan,
            {b"BODY[1]": b"Body text.", b"BODY[2]": base64.b64encode(b"content")},
            50000,
        )
        self.assertEqual(actual, expected)
        self.assertIn("résumé-2026.txt", actual["body"])

    def test_calendar_invite_valid_and_oversized(self):
        # Valid calendar invite alongside an unindexed PNG attachment
        msg = EmailMessage()
        msg["Message-ID"] = "<cal@example.test>"
        msg["Subject"] = "Team Sync"
        msg["From"] = "org@example.test"
        msg["To"] = "me@example.test"
        msg.set_content("Join us.")
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\n"
            "BEGIN:VEVENT\r\nUID:evt-1@example.test\r\n"
            "DTSTART:20261102T120000Z\r\nDTEND:20261102T130000Z\r\n"
            "SUMMARY:Sync\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        msg.add_alternative(ics, subtype="calendar")
        msg.add_attachment(b"\x89PNG" + b"\x00" * 4096, maintype="image", subtype="png", filename="logo.png")
        plan, actual = self._assert_equivalent(msg.as_bytes())
        self.assertIn("calendar_invite", actual)
        self.assertNotIn("2", plan.sections)  # logo.png is section 2, never fetched

        # Oversized (> 65536 bytes, 7bit folded lines) text/calendar is NOT fetched
        big_msg = EmailMessage()
        big_msg["Message-ID"] = "<bigcal@example.test>"
        big_msg["Subject"] = "Huge Cal"
        big_msg["From"] = "org@example.test"
        big_msg["To"] = "me@example.test"
        big_msg.set_content("Body.")
        big_ics = (
            "BEGIN:VCALENDAR\nVERSION:2.0\nMETHOD:REQUEST\n"
            "BEGIN:VEVENT\nUID:evt-2@example.test\n"
            "DTSTART:20261102T120000Z\nDESCRIPTION:" + (("x" * 70 + "\n ") * 1000) + "\n"
            "END:VEVENT\nEND:VCALENDAR\n"
        )
        big_msg.add_alternative(big_ics, subtype="calendar", cte="7bit")
        big_plan, big_actual = self._assert_equivalent(big_msg.as_bytes())
        self.assertEqual(big_plan.sections, ("1",))
        self.assertNotIn("calendar_invite", big_actual)


class SelectiveFetchIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.temp_dir = Path(temp_dir)
        self.enterContext(patch.object(worker, "DEAD_LETTER_PATH", str(self.temp_dir / "dead-letter.json")))
        self.enterContext(patch.object(worker, "validate_imap_host", side_effect=lambda h, p: h))

    def _make_png_email(self, uid, png_size=1024 * 1024):
        msg = EmailMessage()
        msg["Message-ID"] = f"<png-{uid}@example.test>"
        msg["Subject"] = f"Photo {uid}"
        msg["From"] = "sender@example.test"
        msg["To"] = "recipient@example.test"
        msg["Date"] = "Thu, 01 Jan 2026 00:00:00 +0000"
        msg.set_content(f"Hello photo body {uid}.")
        msg.add_attachment(b"\x89PNG" + b"\x00" * (png_size - 4), maintype="image", subtype="png", filename=f"photo{uid}.png")
        return msg.as_bytes()

    def test_header_fetch_requests_bodystructure_and_never_fetches_binary_or_rfc822(self):
        self.assertIn("BODYSTRUCTURE", worker.HEADER_FETCH_ITEMS)

        # 20-message mixed batch: 5 x 5 MiB PNG (~33.8 MiB raw) + 15 plain text.
        raw_msgs = {}
        for uid in range(1, 21):
            if uid in (3, 7, 11, 15, 19):
                raw_msgs[uid] = self._make_png_email(uid, png_size=5 * 1024 * 1024)
            else:
                msg = EmailMessage()
                msg["Message-ID"] = f"<txt-{uid}@example.test>"
                msg["Subject"] = f"Text {uid}"
                msg["From"] = "sender@example.test"
                msg["To"] = "recipient@example.test"
                msg.set_content(f"Plain body {uid}.")
                raw_msgs[uid] = msg.as_bytes()

        fake_client = SelectiveFakeIMAPClient([("INBOX", [b"\\Inbox"])], {"INBOX": raw_msgs})
        pushed = []

        state_path = self.temp_dir / "state.json"
        with patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "save_status"), \
             patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
            self.assertTrue(worker.process_account(
                {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000},
            ))

        self.assertEqual(len(pushed), 20)
        # Verify Phase 1 fetched headers+BODYSTRUCTURE and Phase 2 packed all 20 messages
        # into ONE single BODY.PEEK[1] fetch, NEVER requesting RFC822 or BODY.PEEK[2]!
        body_fetches = [entry for entry in fake_client.fetch_log if entry[2] != worker.HEADER_FETCH_ITEMS]
        self.assertEqual(body_fetches, [("INBOX", list(range(1, 21)), ["BODY.PEEK[1]"])])
        for _folder, _uids, items in fake_client.fetch_log:
            self.assertNotIn("RFC822", items)
            self.assertNotIn("BODY.PEEK[2]", items)
        self.assertLess(fake_client.bytes_transferred, 128 * 1024)
        by_uid = {item["uid"]: item for item in pushed}
        self.assertIn("Attachments: photo3.png", by_uid[3]["body"])

    def test_fallbacks_for_missing_malformed_nested_rfc822_and_selective_error(self):
        # UID 1: missing BODYSTRUCTURE
        # UID 2: malformed BODYSTRUCTURE
        # UID 3: nested message/rfc822
        # UID 4: valid BODYSTRUCTURE, but selective BODY.PEEK fetch raises error
        # UID 5: valid BODYSTRUCTURE, but selective response omits BODY[1]
        raw_1 = self._make_png_email(1, png_size=2048)
        raw_2 = self._make_png_email(2, png_size=2048)

        outer = EmailMessage()
        outer["Message-ID"] = "<nested-3@example.test>"
        outer["Subject"] = "Forwarded"
        outer["From"] = "alice@example.test"
        outer["To"] = "bob@example.test"
        outer.set_content("See forwarded message.")
        inner = EmailMessage()
        inner["Subject"] = "Inner"
        inner.set_content("Inner body.")
        outer.add_attachment(inner)
        raw_3 = outer.as_bytes()

        raw_4 = self._make_png_email(4, png_size=2048)
        raw_5 = self._make_png_email(5, png_size=2048)

        raw_msgs = {1: raw_1, 2: raw_2, 3: raw_3, 4: raw_4, 5: raw_5}
        fake_client = SelectiveFakeIMAPClient(
            [("INBOX", [b"\\Inbox"])],
            {"INBOX": raw_msgs},
            bodystructure_overrides={
                1: None,
                2: ("BAD",),
            },
            fail_selective_uids={4},
            omit_section_uids={5},
        )
        pushed = []

        state_path = self.temp_dir / "state.json"
        with patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "STATE_PATH", str(state_path)), \
             patch.object(worker, "save_status"), \
             patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or True):
            self.assertTrue(worker.process_account(
                {"name": "test", "host": "imap.example.test", "user": "u", "password": "p"},
                {"batch_size": 200, "attachment_text_limit": 50000},
            ))

        self.assertEqual(sorted(item["uid"] for item in pushed), [1, 2, 3, 4, 5])
        # All 5 must match _parse_rfc822_email output exactly.
        for item in pushed:
            expected = worker._parse_rfc822_email(
                {b"RFC822": raw_msgs[item["uid"]], b"INTERNALDATE": "2026-01-01 00:00:00+00:00"},
                50000,
            )
            self.assertEqual(item["body"], expected["body"])
            self.assertEqual(item["subject"], expected["subject"])

    def test_dead_letter_replay_uses_selective_fetch_and_never_fetches_binary(self):
        accounts_path = self.temp_dir / "accounts.json"
        dl_path = self.temp_dir / "dead-letter.json"
        accounts_path.write_text(json.dumps([
            {"name": "acct", "host": "imap.example.test", "user": "u", "password": "p"},
        ]))
        ledger = {"version": 1, "accounts": {}}
        worker.record_dead_letter(
            ledger,
            account_name="acct",
            folder_name="INBOX",
            uidvalidity="42",
            uid=1,
            operation="ingest",
            error="HTTP 503",
        )
        worker.save_dead_letters(ledger, str(dl_path))

        raw_1 = self._make_png_email(1, png_size=1024 * 1024)
        fake_client = SelectiveFakeIMAPClient([("INBOX", [b"\\Inbox"])], {"INBOX": {1: raw_1}})
        pushed = []

        with patch.object(worker, "ACCOUNTS_PATH", str(accounts_path)), \
             patch.object(worker, "DEAD_LETTER_PATH", str(dl_path)), \
             patch.object(worker, "IMAPClient", return_value=fake_client), \
             patch.object(worker, "push_to_memory", side_effect=lambda data: pushed.append(data) or worker.PushResult(worker.PUSH_OK)):
            stats = worker.replay_dead_letters(dead_letter_path=str(dl_path))

        self.assertEqual(stats["replayed"], 1)
        self.assertEqual(len(pushed), 1)
        self.assertIn("Attachments: photo1.png", pushed[0]["body"])
        self.assertEqual(
            fake_client.fetch_log,
            [
                ("INBOX", [1], worker.HEADER_FETCH_ITEMS),
                ("INBOX", [1], ["BODY.PEEK[1]"]),
            ],
        )
        for _folder, _uids, items in fake_client.fetch_log:
            self.assertNotIn("RFC822", items)
            self.assertNotIn("BODY.PEEK[2]", items)
        self.assertLess(fake_client.bytes_transferred, 8 * 1024)


if __name__ == "__main__":
    unittest.main()

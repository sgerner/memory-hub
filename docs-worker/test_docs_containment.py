import errno
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import watch_docs


class FakeResponse:
    def __init__(self, memory_id):
        self._memory_id = memory_id

    def raise_for_status(self):
        return None

    def json(self):
        return {"memory": {"id": self._memory_id}}


class WatchDocsContainmentTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_tmp = self.temp_dir.name
        self.ingest_dir = os.path.join(self.base_tmp, "ingest")
        self.outside_dir = os.path.join(self.base_tmp, "outside")
        self.outside_cfg_dir = os.path.join(self.base_tmp, "outside_cfg")
        self.config_dir = os.path.join(self.base_tmp, "config")
        self.status_dir = os.path.join(self.base_tmp, "status")
        for path in (
            self.ingest_dir,
            self.outside_dir,
            self.outside_cfg_dir,
            self.config_dir,
            self.status_dir,
        ):
            os.makedirs(path, exist_ok=True)

        self.state_path = os.path.join(self.config_dir, "state.json")
        self.status_path = os.path.join(self.status_dir, "docs-worker.json")
        self.posted = []
        self._id_counter = 0

        self.patchers = [
            patch.object(watch_docs, "DOCS_DIR", self.ingest_dir),
            patch.object(watch_docs, "STATE_PATH", self.state_path),
            patch.object(watch_docs, "STATUS_PATH", self.status_path),
            patch.object(watch_docs.session, "post", side_effect=self._fake_post),
        ]
        for patcher in self.patchers:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temp_dir.cleanup()

    def _fake_post(self, url, json=None, timeout=None):
        self._id_counter += 1
        self.posted.append((url, json))
        return FakeResponse(f"mem-{self._id_counter}")

    def _write_file(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def test_skips_file_and_directory_symlinks_and_ingests_nested_files(self):
        outside_file = self._write_file(os.path.join(self.outside_dir, "secret.txt"), "TOP SECRET")
        outside_nested = self._write_file(os.path.join(self.outside_dir, "sub", "nested_secret.txt"), "SUB SECRET")
        normal_file = self._write_file(os.path.join(self.ingest_dir, "normal.txt"), "Normal document")
        nested_file = self._write_file(os.path.join(self.ingest_dir, "nested", "sub", "deep.txt"), "Nested document")
        spreadsheet = self._write_file(os.path.join(self.ingest_dir, "nested", "budget.xlsx"), "binary")

        os.symlink(outside_file, os.path.join(self.ingest_dir, "linked_canary.txt"))
        os.symlink(normal_file, os.path.join(self.ingest_dir, "internal_link.txt"))
        os.symlink(self.outside_dir, os.path.join(self.ingest_dir, "linked_dir"))
        os.symlink(os.path.dirname(outside_nested), os.path.join(self.ingest_dir, "nested", "linked_sub"))

        with self.assertLogs(watch_docs.logger, level="WARNING") as logs:
            watch_docs.scan_directory({"sleep_interval": 300, "content_limit": 100000, "source_paths": [""]})

        posted_paths = {payload["metadata"]["file_path"] for url, payload in self.posted if url.endswith("/remember")}
        self.assertEqual(posted_paths, {normal_file, nested_file, spreadsheet})
        for _, payload in self.posted:
            self.assertNotIn("SECRET", payload["content"])
        self.assertTrue(any("Skipping symlinked or out-of-root" in msg for msg in logs.output))

    def test_rejects_absolute_and_parent_traversing_source_paths(self):
        self._write_file(os.path.join(self.outside_cfg_dir, "cfg_canary.txt"), "OUTSIDE CFG SECRET")
        self._write_file(os.path.join(self.outside_dir, "traversed.txt"), "TRAVERSAL SECRET")
        normal_file = self._write_file(os.path.join(self.ingest_dir, "normal.txt"), "Allowed content")
        os.symlink(self.outside_cfg_dir, os.path.join(self.ingest_dir, "symlink_source"))

        settings = {
            "sleep_interval": 300,
            "content_limit": 100000,
            "source_paths": [
                "",
                self.outside_cfg_dir,
                "../outside",
                "nested/../../outside",
                "..\\outside",
                "symlink_source",
            ],
        }
        with self.assertLogs(watch_docs.logger, level="WARNING") as logs:
            watch_docs.scan_directory(settings)

        posted_paths = [payload["metadata"]["file_path"] for url, payload in self.posted if url.endswith("/remember")]
        self.assertEqual(posted_paths, [normal_file])
        self.assertTrue(any("Rejecting absolute configured path" in msg for msg in logs.output))
        self.assertTrue(any("Rejecting parent-traversing configured path" in msg for msg in logs.output))
        self.assertTrue(any("resolves outside or via symlink" in msg for msg in logs.output))

    def test_extract_text_revalidates_containment_for_txt_pdf_docx(self):
        outside_txt = self._write_file(os.path.join(self.outside_dir, "out.txt"), "OUTSIDE")
        outside_pdf = self._write_file(os.path.join(self.outside_dir, "out.pdf"), "%PDF-1.4")
        outside_docx = self._write_file(os.path.join(self.outside_dir, "out.docx"), "PK")
        link_pdf = os.path.join(self.ingest_dir, "link.pdf")
        link_docx = os.path.join(self.ingest_dir, "link.docx")
        os.symlink(outside_pdf, link_pdf)
        os.symlink(outside_docx, link_docx)

        valid_pdf = self._write_file(os.path.join(self.ingest_dir, "ok.pdf"), "%PDF-1.4")
        valid_docx = self._write_file(os.path.join(self.ingest_dir, "ok.docx"), "PK")

        fake_page = MagicMock()
        fake_page.extract_text.return_value = "PDF body"
        fake_reader = MagicMock(pages=[fake_page])

        with patch.object(watch_docs, "PdfReader", return_value=fake_reader) as mock_pdf, patch.object(
            watch_docs.docx2txt, "process", return_value="DOCX body"
        ) as mock_docx:
            self.assertIsNone(watch_docs.extract_text(outside_txt))
            self.assertIsNone(watch_docs.extract_text(outside_pdf))
            self.assertIsNone(watch_docs.extract_text(outside_docx))
            self.assertIsNone(watch_docs.extract_text(link_pdf))
            self.assertIsNone(watch_docs.extract_text(link_docx))
            mock_pdf.assert_not_called()
            mock_docx.assert_not_called()

            self.assertEqual(watch_docs.extract_text(valid_pdf), "PDF body")
            self.assertEqual(watch_docs.extract_text(valid_docx), "DOCX body")
            mock_pdf.assert_called_once_with(valid_pdf)
            mock_docx.assert_called_once_with(valid_docx)

    def test_read_safe_text_file_handles_eloop(self):
        valid_txt = self._write_file(os.path.join(self.ingest_dir, "race.txt"), "hello")
        with patch.object(watch_docs.os, "open", side_effect=OSError(errno.ELOOP, "Too many symbolic links")):
            self.assertIsNone(watch_docs.read_safe_text_file(self.ingest_dir, valid_txt))

    def test_acceptance_criteria_canary_scenario(self):
        outside_file = self._write_file(os.path.join(self.outside_dir, "canary.txt"), "CANARY_SECRET")
        self._write_file(os.path.join(self.outside_cfg_dir, "cfg_canary.txt"), "CFG_CANARY_SECRET")
        normal_file = self._write_file(os.path.join(self.ingest_dir, "normal.txt"), "Normal ingest content")
        os.symlink(outside_file, os.path.join(self.ingest_dir, "linked_canary.txt"))

        watch_docs.scan_directory(
            {"sleep_interval": 300, "content_limit": 100000, "source_paths": ["", self.outside_cfg_dir]}
        )

        remember_payloads = [payload for url, payload in self.posted if url.endswith("/remember")]
        self.assertEqual(len(remember_payloads), 1)
        self.assertEqual(remember_payloads[0]["metadata"]["file_path"], normal_file)
        self.assertEqual(remember_payloads[0]["category"], "documents")
        self.assertIn("Normal ingest content", remember_payloads[0]["content"])

        with open(self.state_path, "r", encoding="utf-8") as handle:
            saved_state = json.load(handle)
        self.assertEqual(list(saved_state.keys()), [normal_file])


if __name__ == "__main__":
    unittest.main()

import ctypes
import errno
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
import zipfile
from unittest.mock import MagicMock, patch

import watch_docs

_AT_FDCWD = -100
_RENAME_EXCHANGE = 2


def _get_renameat2():
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        fn = libc.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        return fn
    except (OSError, AttributeError):
        return None


def _write_minimal_docx(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return path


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
        pdf_args = []
        docx_args = []

        def fake_pdf_reader(arg):
            pdf_args.append((arg, arg.read() if hasattr(arg, "read") else None))
            return fake_reader

        def fake_docx_process(arg):
            docx_args.append((arg, arg.read() if hasattr(arg, "read") else None))
            return "DOCX body"

        with patch.object(watch_docs, "PdfReader", side_effect=fake_pdf_reader) as mock_pdf, patch.object(
            watch_docs.docx2txt, "process", side_effect=fake_docx_process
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
            self.assertEqual(len(pdf_args), 1)
            self.assertEqual(len(docx_args), 1)
            # Parsers must receive the pinned open file, never a path.
            self.assertIsInstance(pdf_args[0][0], io.IOBase)
            self.assertNotIsInstance(pdf_args[0][0], (str, bytes, os.PathLike))
            self.assertEqual(pdf_args[0][1], b"%PDF-1.4")
            self.assertIsInstance(docx_args[0][0], io.IOBase)
            self.assertNotIsInstance(docx_args[0][0], (str, bytes, os.PathLike))
            self.assertEqual(docx_args[0][1], b"PK")

    def test_read_safe_text_file_handles_eloop(self):
        valid_txt = self._write_file(os.path.join(self.ingest_dir, "race.txt"), "hello")
        with patch.object(watch_docs.os, "open", side_effect=OSError(errno.ELOOP, "Too many symbolic links")):
            self.assertIsNone(watch_docs.read_safe_text_file(self.ingest_dir, valid_txt))

    def test_extract_text_parses_real_docx_and_rejects_non_regular_files_and_path_errors(self):
        nested_docx = _write_minimal_docx(
            os.path.join(self.ingest_dir, "nested", "sub", "report.docx"),
            "Nested DOCX stream content",
        )
        self.assertEqual(watch_docs.extract_text(nested_docx), "Nested DOCX stream content")

        # Non-regular file: FIFO (must not block)
        fifo_path = os.path.join(self.ingest_dir, "pipe.txt")
        os.mkfifo(fifo_path)
        self.assertIsNone(watch_docs.read_safe_text_file(self.ingest_dir, fifo_path))
        self.assertIsNone(watch_docs.extract_text(fifo_path))

        # Non-regular file: Unix domain socket
        sock_path = os.path.join(self.ingest_dir, "sock.txt")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(sock_path)
            self.assertIsNone(watch_docs.read_safe_text_file(self.ingest_dir, sock_path))
        finally:
            sock.close()

        # ENOENT (missing file)
        missing_path = os.path.join(self.ingest_dir, "missing.txt")
        self.assertIsNone(watch_docs.read_safe_text_file(self.ingest_dir, missing_path))

        # ENOTDIR (regular file used as parent directory component)
        regular_file = self._write_file(os.path.join(self.ingest_dir, "not_a_dir"), "plain")
        self.assertIsNone(
            watch_docs.read_safe_text_file(self.ingest_dir, os.path.join(regular_file, "child.txt"))
        )

        # Parent symlink directory
        outside_sub = os.path.join(self.outside_dir, "sub")
        self._write_file(os.path.join(outside_sub, "secret.txt"), "PARENT_SYMLINK_CANARY")
        os.symlink(outside_sub, os.path.join(self.ingest_dir, "linked_parent"))
        self.assertIsNone(
            watch_docs.extract_text(os.path.join(self.ingest_dir, "linked_parent", "secret.txt"))
        )

    def test_concurrent_renameat2_swaps_never_return_outside_canary(self):
        renameat2 = _get_renameat2()
        if renameat2 is None:
            self.skipTest("renameat2 is only available on Linux")

        # 1. Directory swap: ingest/subdir <-> symlink(outside_dir)
        inside_subdir = os.path.join(self.ingest_dir, "subdir")
        swap_link = os.path.join(self.ingest_dir, "subdir_swap_link")
        inside_txt = self._write_file(os.path.join(inside_subdir, "doc.txt"), "INSIDE_DOC_CONTENT")
        self._write_file(os.path.join(self.outside_dir, "doc.txt"), "OUTSIDE_DIR_CANARY")
        os.symlink(self.outside_dir, swap_link)

        # 2. Leaf swap for .pdf
        inside_pdf = self._write_file(os.path.join(self.ingest_dir, "sample.pdf"), "INSIDE_PDF_BYTES")
        outside_pdf = self._write_file(os.path.join(self.outside_dir, "sample.pdf"), "OUTSIDE_PDF_CANARY")
        pdf_swap_link = os.path.join(self.ingest_dir, "sample_pdf_swap_link")
        os.symlink(outside_pdf, pdf_swap_link)

        # 3. Leaf swap for .docx
        inside_docx = _write_minimal_docx(os.path.join(self.ingest_dir, "sample.docx"), "INSIDE_DOCX_TEXT")
        outside_docx = _write_minimal_docx(os.path.join(self.outside_dir, "sample.docx"), "OUTSIDE_DOCX_CANARY")
        docx_swap_link = os.path.join(self.ingest_dir, "sample_docx_swap_link")
        os.symlink(outside_docx, docx_swap_link)

        stop_event = threading.Event()
        swap_pairs = [
            (inside_subdir.encode(), swap_link.encode()),
            (inside_pdf.encode(), pdf_swap_link.encode()),
            (inside_docx.encode(), docx_swap_link.encode()),
        ]

        def swapper():
            while not stop_event.is_set():
                for left, right in swap_pairs:
                    renameat2(_AT_FDCWD, left, _AT_FDCWD, right, _RENAME_EXCHANGE)

        def decode_pdf_stream(stream):
            self.assertIsInstance(stream, io.IOBase)
            page = MagicMock()
            page.extract_text.return_value = stream.read().decode("utf-8", errors="ignore")
            return MagicMock(pages=[page])

        worker_thread = threading.Thread(target=swapper, daemon=True)
        worker_thread.start()
        try:
            with patch.object(watch_docs, "PdfReader", side_effect=decode_pdf_stream):
                for _ in range(250):
                    txt_res = watch_docs.extract_text(inside_txt)
                    self.assertIn(txt_res, (None, "INSIDE_DOC_CONTENT"))

                    pdf_res = watch_docs.extract_text(inside_pdf)
                    self.assertIn(pdf_res, (None, "INSIDE_PDF_BYTES"))

                    docx_res = watch_docs.extract_text(inside_docx)
                    self.assertIn(docx_res, (None, "INSIDE_DOCX_TEXT"))
        finally:
            stop_event.set()
            worker_thread.join(timeout=5)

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

    def test_scan_skips_broken_symlinks_non_regular_files_and_vanished_entries(self):
        normal_file = self._write_file(os.path.join(self.ingest_dir, "keep.txt"), "Keep me")
        os.symlink(os.path.join(self.outside_dir, "does_not_exist.txt"), os.path.join(self.ingest_dir, "broken.txt"))
        os.symlink(os.path.join(self.outside_dir, "missing_dir"), os.path.join(self.ingest_dir, "broken_dir"))
        os.symlink(self.outside_dir, os.path.join(self.ingest_dir, "linked_dir"))

        fifo_path = os.path.join(self.ingest_dir, "pipe.txt")
        os.mkfifo(fifo_path)

        sock_path = os.path.join(self.ingest_dir, "sock.txt")
        vanished_dir = os.path.join(self.ingest_dir, "vanished_dir")
        os.makedirs(vanished_dir, exist_ok=True)
        vanished_file = self._write_file(os.path.join(self.ingest_dir, "vanished.txt"), "Gone mid-scan")

        orig_lstat = os.lstat

        def lstat_with_vanished(path, *args, **kwargs):
            if path in (vanished_dir, vanished_file):
                raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
            return orig_lstat(path, *args, **kwargs)

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(sock_path)
            with patch.object(watch_docs.os, "lstat", side_effect=lstat_with_vanished), self.assertLogs(
                watch_docs.logger, level="WARNING"
            ) as logs:
                watch_docs.scan_directory({"sleep_interval": 300, "content_limit": 100000, "source_paths": [""]})
        finally:
            sock.close()

        posted_paths = {payload["metadata"]["file_path"] for url, payload in self.posted if url.endswith("/remember")}
        self.assertEqual(posted_paths, {normal_file})
        self.assertTrue(any("Skipping symlinked or out-of-root directory" in msg for msg in logs.output))
        self.assertTrue(any("Error inspecting document directory" in msg for msg in logs.output))
        self.assertTrue(any("Skipping symlinked or out-of-root file" in msg for msg in logs.output))

    def test_idle_scan_uses_single_lstat_per_unchanged_file_across_depths(self):
        settings = {"sleep_interval": 300, "content_limit": 100000, "source_paths": [""]}
        depth_counts = {}

        for depth in (1, 5):
            # Reset ingest_dir and state for each depth measurement
            for entry in os.listdir(self.ingest_dir):
                full = os.path.join(self.ingest_dir, entry)
                if os.path.isdir(full):
                    for r, ds, fs in os.walk(full, topdown=False):
                        for f in fs:
                            os.unlink(os.path.join(r, f))
                        for d in ds:
                            os.rmdir(os.path.join(r, d))
                    os.rmdir(full)
                else:
                    os.unlink(full)

            leaf_dir = os.path.join(self.ingest_dir, *(f"lvl{i}" for i in range(1, depth + 1)))
            os.makedirs(leaf_dir, exist_ok=True)
            state = {}
            file_paths = []
            for idx in range(25):
                path = self._write_file(os.path.join(leaf_dir, f"doc_{idx}.txt"), f"Content {idx}")
                file_paths.append(path)
                state[path] = {"mtime": os.lstat(path).st_mtime, "id": f"mem-{idx}"}

            with open(self.state_path, "w", encoding="utf-8") as handle:
                json.dump(state, handle)

            orig_lstat = os.lstat
            per_path_calls = {}
            total_calls = 0

            def counting_lstat(path, *args, **kwargs):
                nonlocal total_calls
                total_calls += 1
                per_path_calls[path] = per_path_calls.get(path, 0) + 1
                return orig_lstat(path, *args, **kwargs)

            with patch("os.lstat", side_effect=counting_lstat):
                watch_docs.scan_directory(settings)

            for path in file_paths:
                self.assertEqual(per_path_calls.get(path, 0), 1, f"Expected 1 lstat for {path} at depth {depth}")
            depth_counts[depth] = total_calls

        # Depth 5 has only 4 extra directories compared to depth 1 (at most 2 lstats per extra dir:
        # 1 from os.walk(followlinks=False) and 1 from scan_directory, zero extra per file).
        self.assertLessEqual(depth_counts[5] - depth_counts[1], 8)


if __name__ == "__main__":
    unittest.main()

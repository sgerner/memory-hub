import errno
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


def _load_watch_docs():
    stubbed = []
    if "docx2txt" not in sys.modules:
        try:
            import docx2txt  # noqa: F401
        except ImportError:
            mod = types.ModuleType("docx2txt")
            mod.process = lambda _path: ""
            sys.modules["docx2txt"] = mod
            stubbed.append("docx2txt")

    if "pypdf" not in sys.modules:
        try:
            import pypdf  # noqa: F401
        except ImportError:
            mod = types.ModuleType("pypdf")

            class _DummyPdfReader:
                def __init__(self, _path):
                    self.pages = []

            mod.PdfReader = _DummyPdfReader
            sys.modules["pypdf"] = mod
            stubbed.append("pypdf")

    if "requests" not in sys.modules:
        try:
            import requests  # noqa: F401
        except ImportError:
            mod = types.ModuleType("requests")

            class _DummySession:
                def __init__(self):
                    self.headers = {}

                def post(self, *_args, **_kwargs):
                    raise RuntimeError("HTTP calls should be mocked in unit tests")

            mod.Session = _DummySession
            sys.modules["requests"] = mod
            stubbed.append("requests")

    spec = importlib.util.spec_from_file_location(
        "watch_docs_under_test", Path(__file__).with_name("watch_docs.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


worker = _load_watch_docs()


class _FakeResponse:
    def __init__(self, payload=None):
        self._payload = payload or {}

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakePage:
    def __init__(self, text):
        self._text = text

    def extract_text(self):
        return self._text


class _FakePdfReader:
    def __init__(self, texts):
        self.pages = [_FakePage(t) for t in texts]


class WatchDocsTests(unittest.TestCase):
    def _make_settings(self, source_paths):
        return {
            "sleep_interval": 300,
            "content_limit": 100000,
            "source_paths": source_paths,
        }

    def test_is_path_under_root_prevents_sibling_prefix_match(self):
        self.assertTrue(worker.is_path_under_root("/data/ingest/docs/a.txt", "/data/ingest/docs"))
        self.assertTrue(worker.is_path_under_root("/data/ingest/docs/sub/a.txt", "/data/ingest/docs/"))
        self.assertFalse(worker.is_path_under_root("/data/ingest/docs_backup/a.txt", "/data/ingest/docs"))
        self.assertFalse(worker.is_path_under_root("/data/ingest/other/a.txt", "/data/ingest/docs"))

    def test_missing_mount_preserves_tracked_memories_without_protecting_sibling_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            docs_backup = ingest_dir / "docs_backup"
            docs_backup.mkdir(parents=True)
            kept_backup = docs_backup / "keep.txt"
            kept_backup.write_text("still here", encoding="utf-8")

            missing_root_file = str(ingest_dir / "docs" / "report.txt")
            deleted_backup_file = str(docs_backup / "removed.txt")
            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"
            state_path.write_text(
                json.dumps(
                    {
                        missing_root_file: {"mtime": 100.0, "id": "mem-missing-root"},
                        str(kept_backup): {"mtime": os.path.getmtime(kept_backup), "id": "mem-keep"},
                        deleted_backup_file: {"mtime": 100.0, "id": "mem-deleted-sibling"},
                    }
                ),
                encoding="utf-8",
            )

            mock_post = MagicMock(return_value=_FakeResponse())
            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker.session, "post", mock_post):
                worker.scan_directory(self._make_settings(["docs", "docs_backup"]))

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(missing_root_file, saved_state)
            self.assertIn(str(kept_backup), saved_state)
            self.assertNotIn(deleted_backup_file, saved_state)

            # Only the deleted file in the healthy sibling root should be deleted via HTTP
            self.assertEqual(mock_post.call_count, 1)
            url, kwargs = mock_post.call_args.args[0], mock_post.call_args.kwargs
            self.assertTrue(url.endswith("/delete"))
            self.assertEqual(kwargs["json"]["id"], "mem-deleted-sibling")

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["items_deleted"], 1)
            self.assertEqual(
                status["details"]["skipped_roots"],
                [{"path": str(ingest_dir / "docs"), "reason": "missing"}],
            )
            self.assertEqual(status["details"]["protected_files"], 1)

    def test_empty_mountpoint_with_tracked_files_preserves_memories(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            gdrive_dir = ingest_dir / "gdrive"
            gdrive_dir.mkdir(parents=True)

            tracked_file = str(gdrive_dir / "contract.pdf")
            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"
            state_path.write_text(
                json.dumps({tracked_file: {"mtime": 200.0, "id": "mem-gdrive-1"}}),
                encoding="utf-8",
            )

            mock_post = MagicMock(return_value=_FakeResponse())
            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker.session, "post", mock_post):
                worker.scan_directory(self._make_settings(["gdrive"]))

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(tracked_file, saved_state)
            mock_post.assert_not_called()

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["items_deleted"], 0)
            self.assertEqual(
                status["details"]["skipped_roots"],
                [{"path": str(gdrive_dir), "reason": "empty"}],
            )
            self.assertEqual(status["details"]["protected_files"], 1)

    def test_unreadable_root_protects_tracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            docs_dir = ingest_dir / "docs"
            docs_dir.mkdir(parents=True)

            tracked_file = str(docs_dir / "secret.txt")
            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"
            state_path.write_text(
                json.dumps({tracked_file: {"mtime": 100.0, "id": "mem-secret"}}),
                encoding="utf-8",
            )

            mock_post = MagicMock(return_value=_FakeResponse())
            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker.os, "listdir", side_effect=PermissionError("permission denied")), \
                 patch.object(worker.session, "post", mock_post):
                worker.scan_directory(self._make_settings(["docs"]))

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(tracked_file, saved_state)
            mock_post.assert_not_called()

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(
                status["details"]["skipped_roots"],
                [{"path": str(docs_dir), "reason": "unreadable"}],
            )
            self.assertEqual(status["details"]["protected_files"], 1)

    def test_os_walk_oserror_protects_tracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            docs_dir = ingest_dir / "docs"
            docs_dir.mkdir(parents=True)
            (docs_dir / "placeholder.txt").write_text("hi", encoding="utf-8")

            tracked_file = str(docs_dir / "tracked.txt")
            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"
            state_path.write_text(
                json.dumps({tracked_file: {"mtime": 100.0, "id": "mem-tracked"}}),
                encoding="utf-8",
            )

            mock_post = MagicMock(return_value=_FakeResponse())
            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker.os, "walk", side_effect=OSError("stale mount")), \
                 patch.object(worker.session, "post", mock_post):
                worker.scan_directory(self._make_settings(["docs"]))

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(tracked_file, saved_state)
            mock_post.assert_not_called()

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(
                status["details"]["skipped_roots"],
                [{"path": str(docs_dir), "reason": "walk_error"}],
            )
            self.assertEqual(status["details"]["protected_files"], 1)

    def test_os_walk_onerror_callback_protects_tracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            docs_dir = ingest_dir / "docs"
            docs_dir.mkdir(parents=True)
            (docs_dir / "placeholder.txt").write_text("hi", encoding="utf-8")

            tracked_file = str(docs_dir / "sub" / "tracked.txt")
            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"
            state_path.write_text(
                json.dumps({tracked_file: {"mtime": 100.0, "id": "mem-sub"}}),
                encoding="utf-8",
            )

            def fake_walk(_root, followlinks=False, onerror=None):
                self.assertFalse(followlinks)
                if onerror is not None:
                    onerror(PermissionError("unreadable subdir"))
                return iter([])

            mock_post = MagicMock(return_value=_FakeResponse())
            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker.os, "walk", side_effect=fake_walk), \
                 patch.object(worker.session, "post", mock_post):
                worker.scan_directory(self._make_settings(["docs"]))

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(tracked_file, saved_state)
            mock_post.assert_not_called()

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(
                status["details"]["skipped_roots"],
                [{"path": str(docs_dir), "reason": "walk_error"}],
            )

    def test_child_dir_lstat_oserror_protects_tracked_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            docs_dir = ingest_dir / "docs"
            unavailable_dir = docs_dir / "unavailable"
            healthy_dir = docs_dir / "healthy"
            (unavailable_dir / "nested").mkdir(parents=True)
            healthy_dir.mkdir(parents=True)

            kept_file = healthy_dir / "kept.txt"
            kept_file.write_text("still here", encoding="utf-8")
            removed_file = str(healthy_dir / "removed.txt")
            tracked_direct = str(unavailable_dir / "doc1.txt")
            tracked_nested = str(unavailable_dir / "nested" / "doc2.txt")

            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"
            state_path.write_text(
                json.dumps(
                    {
                        str(kept_file): {"mtime": os.lstat(kept_file).st_mtime, "id": "mem-kept"},
                        removed_file: {"mtime": 100.0, "id": "mem-removed"},
                        tracked_direct: {"mtime": 100.0, "id": "mem-direct"},
                        tracked_nested: {"mtime": 100.0, "id": "mem-nested"},
                    }
                ),
                encoding="utf-8",
            )

            orig_lstat = os.lstat

            def lstat_with_dir_error(path, *args, **kwargs):
                if os.path.normpath(str(path)) == os.path.normpath(str(unavailable_dir)):
                    raise PermissionError(13, "Permission denied", str(unavailable_dir))
                return orig_lstat(path, *args, **kwargs)

            mock_post = MagicMock(return_value=_FakeResponse())
            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker.os, "lstat", side_effect=lstat_with_dir_error), \
                 patch.object(worker.session, "post", mock_post):
                worker.scan_directory(self._make_settings(["docs"]))

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(str(kept_file), saved_state)
            self.assertIn(tracked_direct, saved_state)
            self.assertIn(tracked_nested, saved_state)
            self.assertNotIn(removed_file, saved_state)

            self.assertEqual(mock_post.call_count, 1)
            self.assertTrue(mock_post.call_args.args[0].endswith("/delete"))
            self.assertEqual(mock_post.call_args.kwargs["json"]["id"], "mem-removed")

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["items_deleted"], 1)
            self.assertEqual(status["details"]["protected_files"], 2)
            self.assertEqual(
                status["details"]["skipped_roots"],
                [{"path": str(unavailable_dir), "reason": "walk_error"}],
            )

    def test_file_lstat_transient_oserror_protects_tracked_file(self):
        for err_no, err_msg in ((errno.EIO, "Input/output error"), (errno.ESTALE, "Stale file handle")):
            with self.subTest(errno=err_no):
                with tempfile.TemporaryDirectory() as tmp:
                    ingest_dir = Path(tmp) / "ingest"
                    docs_dir = ingest_dir / "docs"
                    docs_dir.mkdir(parents=True)

                    kept_file = docs_dir / "kept.txt"
                    kept_file.write_text("still here", encoding="utf-8")
                    flaky_file = docs_dir / "flaky.txt"
                    flaky_file.write_text("transient error", encoding="utf-8")

                    state_path = Path(tmp) / "state.json"
                    status_path = Path(tmp) / "status" / "docs-worker.json"
                    state_path.write_text(
                        json.dumps(
                            {
                                str(kept_file): {"mtime": os.lstat(kept_file).st_mtime, "id": "mem-kept"},
                                str(flaky_file): {"mtime": os.lstat(flaky_file).st_mtime, "id": "mem-flaky"},
                            }
                        ),
                        encoding="utf-8",
                    )

                    orig_lstat = os.lstat

                    def lstat_with_file_error(path, *args, **kwargs):
                        if os.path.normpath(str(path)) == os.path.normpath(str(flaky_file)):
                            raise OSError(err_no, err_msg, str(flaky_file))
                        return orig_lstat(path, *args, **kwargs)

                    mock_post = MagicMock(return_value=_FakeResponse())
                    with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                         patch.object(worker, "STATE_PATH", str(state_path)), \
                         patch.object(worker, "STATUS_PATH", str(status_path)), \
                         patch.object(worker.os, "lstat", side_effect=lstat_with_file_error), \
                         patch.object(worker.session, "post", mock_post):
                        worker.scan_directory(self._make_settings(["docs"]))

                    saved_state = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertIn(str(kept_file), saved_state)
                    self.assertIn(str(flaky_file), saved_state)
                    self.assertEqual(saved_state[str(flaky_file)]["id"], "mem-flaky")
                    mock_post.assert_not_called()

                    status = json.loads(status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["items_deleted"], 0)
                    self.assertEqual(status["details"]["protected_files"], 1)
                    self.assertEqual(status["details"]["skipped_roots"], [])

    def test_file_lstat_enoent_deletes_tracked_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            docs_dir = ingest_dir / "docs"
            docs_dir.mkdir(parents=True)

            kept_file = docs_dir / "kept.txt"
            kept_file.write_text("still here", encoding="utf-8")
            vanished_file = docs_dir / "vanished.txt"
            vanished_file.write_text("gone mid-scan", encoding="utf-8")

            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"
            state_path.write_text(
                json.dumps(
                    {
                        str(kept_file): {"mtime": os.lstat(kept_file).st_mtime, "id": "mem-kept"},
                        str(vanished_file): {"mtime": os.lstat(vanished_file).st_mtime, "id": "mem-vanished"},
                    }
                ),
                encoding="utf-8",
            )

            orig_lstat = os.lstat

            def lstat_with_enoent(path, *args, **kwargs):
                if os.path.normpath(str(path)) == os.path.normpath(str(vanished_file)):
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(vanished_file))
                return orig_lstat(path, *args, **kwargs)

            mock_post = MagicMock(return_value=_FakeResponse())
            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker.os, "lstat", side_effect=lstat_with_enoent), \
                 patch.object(worker.session, "post", mock_post):
                worker.scan_directory(self._make_settings(["docs"]))

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(str(kept_file), saved_state)
            self.assertNotIn(str(vanished_file), saved_state)

            self.assertEqual(mock_post.call_count, 1)
            self.assertTrue(mock_post.call_args.args[0].endswith("/delete"))
            self.assertEqual(mock_post.call_args.kwargs["json"]["id"], "mem-vanished")

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["items_deleted"], 1)
            self.assertEqual(status["details"]["protected_files"], 0)
            self.assertEqual(status["details"]["skipped_roots"], [])

    def test_healthy_single_file_deletion_removes_memory_and_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            docs_dir = ingest_dir / "docs"
            docs_dir.mkdir(parents=True)
            remaining = docs_dir / "remaining.txt"
            remaining.write_text("still active", encoding="utf-8")

            removed_path = str(docs_dir / "removed.txt")
            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"
            state_path.write_text(
                json.dumps(
                    {
                        str(remaining): {"mtime": os.path.getmtime(remaining), "id": "mem-keep"},
                        removed_path: {"mtime": 100.0, "id": "mem-remove"},
                    }
                ),
                encoding="utf-8",
            )

            mock_post = MagicMock(return_value=_FakeResponse())
            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker.session, "post", mock_post):
                worker.scan_directory(self._make_settings(["docs"]))

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(str(remaining), saved_state)
            self.assertNotIn(removed_path, saved_state)

            self.assertEqual(mock_post.call_count, 1)
            self.assertTrue(mock_post.call_args.args[0].endswith("/delete"))
            self.assertEqual(mock_post.call_args.kwargs["json"]["id"], "mem-remove")

            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["items_deleted"], 1)
            self.assertEqual(status["details"]["skipped_roots"], [])
            self.assertEqual(status["details"]["protected_files"], 0)

    def test_transient_pdf_reader_oserror_retries_on_next_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            docs_dir = ingest_dir / "docs"
            docs_dir.mkdir(parents=True)
            pdf_file = docs_dir / "invoice.pdf"
            pdf_file.write_bytes(b"%PDF-1.4 transient")

            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"

            mock_post = MagicMock(return_value=_FakeResponse({"memory": {"id": "mem-pdf-1"}}))
            pdf_reader_mock = MagicMock(
                side_effect=[OSError("transient I/O error"), _FakePdfReader(["Invoice total $42"])]
            )

            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker, "PdfReader", pdf_reader_mock), \
                 patch.object(worker.session, "post", mock_post):
                # First scan fails extraction; must NOT checkpoint mtime
                worker.scan_directory(self._make_settings(["docs"]))
                first_state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
                self.assertNotIn(str(pdf_file), first_state)
                mock_post.assert_not_called()

                # Second scan succeeds and stores the document
                worker.scan_directory(self._make_settings(["docs"]))
                second_state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertIn(str(pdf_file), second_state)
                self.assertEqual(second_state[str(pdf_file)]["id"], "mem-pdf-1")
                self.assertEqual(mock_post.call_count, 1)
                self.assertTrue(mock_post.call_args.args[0].endswith("/remember"))
                self.assertIn("Invoice total $42", mock_post.call_args.kwargs["json"]["content"])

    def test_empty_files_return_empty_string_and_are_checkpointed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ingest_dir = Path(tmp) / "ingest"
            docs_dir = ingest_dir / "docs"
            docs_dir.mkdir(parents=True)

            empty_txt = docs_dir / "empty.txt"
            empty_txt.write_text("", encoding="utf-8")
            empty_pdf = docs_dir / "empty.pdf"
            empty_pdf.write_bytes(b"%PDF-1.4")
            empty_docx = docs_dir / "empty.docx"
            empty_docx.write_bytes(b"PK")

            state_path = Path(tmp) / "state.json"
            status_path = Path(tmp) / "status" / "docs-worker.json"

            mock_post = MagicMock(return_value=_FakeResponse())
            with patch.object(worker, "DOCS_DIR", str(ingest_dir)), \
                 patch.object(worker, "STATE_PATH", str(state_path)), \
                 patch.object(worker, "STATUS_PATH", str(status_path)), \
                 patch.object(worker, "PdfReader", return_value=_FakePdfReader([""])), \
                 patch.object(worker.docx2txt, "process", return_value=None), \
                 patch.object(worker.session, "post", mock_post):
                self.assertEqual(worker.extract_text(str(empty_txt)), "")
                self.assertEqual(worker.extract_text(str(empty_pdf)), "")
                self.assertEqual(worker.extract_text(str(empty_docx)), "")

                worker.scan_directory(self._make_settings(["docs"]))

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            for path in (empty_txt, empty_pdf, empty_docx):
                self.assertIn(str(path), saved_state)
                self.assertIsNone(saved_state[str(path)]["id"])
                self.assertEqual(saved_state[str(path)]["mtime"], os.path.getmtime(path))
            mock_post.assert_not_called()


if __name__ == "__main__":
    unittest.main()

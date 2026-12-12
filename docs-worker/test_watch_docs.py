import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import watch_docs


class DocsWorkerTests(unittest.TestCase):
    def test_derive_source_from_source_path_and_relative_path(self):
        with patch.object(watch_docs, "DOCS_DIR", "/data/ingest"):
            self.assertEqual(
                watch_docs.derive_source("/data/ingest/gdrive/finance/q1.pdf", "gdrive"),
                "gdrive",
            )
            self.assertEqual(
                watch_docs.derive_source("/data/ingest/docs/manuals/guide.txt", "docs/manuals"),
                "docs",
            )
            self.assertEqual(
                watch_docs.derive_source("/data/ingest/gdrive/nested/report.txt", ""),
                "gdrive",
            )
            self.assertEqual(
                watch_docs.derive_source("/data/ingest/root_note.txt", ""),
                "documents",
            )

    def test_scan_directory_passes_derived_source_to_memory(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            (docs_dir / "gdrive" / "team").mkdir(parents=True)
            (docs_dir / "gdrive" / "team" / "plan.txt").write_text("Quarterly plan", encoding="utf-8")
            (docs_dir / "standalone.txt").write_text("Root file", encoding="utf-8")

            state_path = Path(tmpdir) / "state.json"
            status_path = Path(tmpdir) / "status.json"

            posted = []

            def fake_post(url, json=None, timeout=None):
                posted.append((url, json))
                response = MagicMock()
                response.raise_for_status.return_value = None
                response.json.return_value = {"memory": {"id": len(posted)}}
                return response

            with (
                patch.object(watch_docs, "DOCS_DIR", str(docs_dir)),
                patch.object(watch_docs, "STATE_PATH", str(state_path)),
                patch.object(watch_docs, "STATUS_PATH", str(status_path)),
                patch.object(watch_docs.session, "post", side_effect=fake_post),
            ):
                watch_docs.scan_directory(
                    {"sleep_interval": 300, "content_limit": 1000, "source_paths": []}
                )

            sources_by_title = {
                payload["metadata"]["title"]: payload["metadata"]["source"]
                for _url, payload in posted
            }
            self.assertEqual(sources_by_title, {"plan": "gdrive", "standalone": "documents"})

    def test_scan_directory_uses_configured_source_path_first_segment(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_dir = Path(tmpdir) / "ingest"
            (docs_dir / "docs" / "specs").mkdir(parents=True)
            (docs_dir / "docs" / "specs" / "architecture.txt").write_text("Design spec", encoding="utf-8")

            state_path = Path(tmpdir) / "state.json"
            status_path = Path(tmpdir) / "status.json"
            posted = []

            def fake_post(url, json=None, timeout=None):
                posted.append((url, json))
                response = MagicMock()
                response.raise_for_status.return_value = None
                response.json.return_value = {"memory": {"id": 101}}
                return response

            with (
                patch.object(watch_docs, "DOCS_DIR", str(docs_dir)),
                patch.object(watch_docs, "STATE_PATH", str(state_path)),
                patch.object(watch_docs, "STATUS_PATH", str(status_path)),
                patch.object(watch_docs.session, "post", side_effect=fake_post),
            ):
                watch_docs.scan_directory(
                    {
                        "sleep_interval": 300,
                        "content_limit": 1000,
                        "source_paths": ["docs/specs"],
                    }
                )

            self.assertEqual(len(posted), 1)
            self.assertEqual(posted[0][1]["metadata"]["source"], "docs")
            self.assertEqual(
                posted[0][1]["metadata"]["file_path"],
                os.path.join(str(docs_dir), "docs", "specs", "architecture.txt"),
            )


if __name__ == "__main__":
    unittest.main()

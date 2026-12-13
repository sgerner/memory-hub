import ctypes
import errno
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import watch_obsidian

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


class FakeResponse:
    def __init__(self, memory_id):
        self._memory_id = memory_id

    def raise_for_status(self):
        return None

    def json(self):
        return {"memory": {"id": self._memory_id}}


class WatchObsidianContainmentTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_tmp = self.temp_dir.name
        self.obsidian_dir = os.path.join(self.base_tmp, "obsidian")
        self.outside_dir = os.path.join(self.base_tmp, "outside")
        self.outside_cfg_dir = os.path.join(self.base_tmp, "outside_cfg")
        self.config_dir = os.path.join(self.base_tmp, "config")
        self.status_dir = os.path.join(self.base_tmp, "status")
        for path in (
            self.obsidian_dir,
            self.outside_dir,
            self.outside_cfg_dir,
            self.config_dir,
            self.status_dir,
        ):
            os.makedirs(path, exist_ok=True)

        self.state_path = os.path.join(self.config_dir, "state.json")
        self.status_path = os.path.join(self.status_dir, "obsidian-worker.json")
        self.posted = []
        self._id_counter = 0

        self.patchers = [
            patch.object(watch_obsidian, "OBSIDIAN_DIR", self.obsidian_dir),
            patch.object(watch_obsidian, "STATE_PATH", self.state_path),
            patch.object(watch_obsidian, "STATUS_PATH", self.status_path),
            patch.object(watch_obsidian.session, "post", side_effect=self._fake_post),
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
        return FakeResponse(f"note-{self._id_counter}")

    def _write_file(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def test_skips_file_and_directory_symlinks_and_ingests_nested_notes(self):
        outside_file = self._write_file(os.path.join(self.outside_dir, "secret.md"), "# Secret")
        outside_nested = self._write_file(os.path.join(self.outside_dir, "sub", "nested_secret.md"), "# Nested Secret")
        normal_file = self._write_file(os.path.join(self.obsidian_dir, "normal.md"), "# Normal note")
        nested_file = self._write_file(os.path.join(self.obsidian_dir, "projects", "2026", "plan.md"), "# Plan")

        os.symlink(outside_file, os.path.join(self.obsidian_dir, "linked_canary.md"))
        os.symlink(normal_file, os.path.join(self.obsidian_dir, "internal_link.md"))
        os.symlink(self.outside_dir, os.path.join(self.obsidian_dir, "linked_dir"))
        os.symlink(os.path.dirname(outside_nested), os.path.join(self.obsidian_dir, "projects", "linked_sub"))

        with self.assertLogs(watch_obsidian.logger, level="WARNING") as logs:
            watch_obsidian.scan_directory({"sleep_interval": 60, "content_limit": 100000, "vault_path": ""})

        posted_paths = {payload["metadata"]["file_path"] for url, payload in self.posted if url.endswith("/remember")}
        self.assertEqual(posted_paths, {normal_file, nested_file})
        for _, payload in self.posted:
            self.assertNotIn("Secret", payload["content"])
        self.assertTrue(any("Skipping symlinked or out-of-root" in msg for msg in logs.output))

    def test_rejects_absolute_traversal_and_symlink_vault_path(self):
        self._write_file(os.path.join(self.outside_cfg_dir, "cfg_canary.md"), "# Outside CFG")
        self._write_file(os.path.join(self.outside_dir, "traversed.md"), "# Traversed")
        os.symlink(self.outside_cfg_dir, os.path.join(self.obsidian_dir, "linked_vault"))

        for bad_vault_path in (
            self.outside_cfg_dir,
            "../outside",
            "nested/../../outside",
            "..\\outside",
            "linked_vault",
        ):
            with self.subTest(vault_path=bad_vault_path):
                with self.assertLogs(watch_obsidian.logger, level="WARNING"):
                    watch_obsidian.scan_directory(
                        {"sleep_interval": 60, "content_limit": 100000, "vault_path": bad_vault_path}
                    )
                self.assertEqual(self.posted, [])
                with open(self.status_path, "r", encoding="utf-8") as handle:
                    status = json.load(handle)
                self.assertEqual(status["status"], "waiting")
                self.assertIn("Invalid vault path", status["last_error"])

    def test_valid_relative_vault_path_ingests_correctly(self):
        note_in_vault = self._write_file(os.path.join(self.obsidian_dir, "my-vault", "daily", "today.md"), "Today")
        self._write_file(os.path.join(self.obsidian_dir, "other.md"), "Other")

        watch_obsidian.scan_directory({"sleep_interval": 60, "content_limit": 100000, "vault_path": "my-vault"})

        posted_paths = [payload["metadata"]["file_path"] for url, payload in self.posted if url.endswith("/remember")]
        self.assertEqual(posted_paths, [note_in_vault])

    def test_read_safe_text_file_handles_eloop(self):
        valid_md = self._write_file(os.path.join(self.obsidian_dir, "race.md"), "hello")
        with patch.object(watch_obsidian.os, "open", side_effect=OSError(errno.ELOOP, "Too many symbolic links")):
            self.assertIsNone(watch_obsidian.read_safe_text_file(self.obsidian_dir, valid_md))

    def test_read_safe_text_file_rejects_non_regular_files_and_path_errors(self):
        # Non-regular file: FIFO (must not block)
        fifo_path = os.path.join(self.obsidian_dir, "pipe.md")
        os.mkfifo(fifo_path)
        self.assertIsNone(watch_obsidian.read_safe_text_file(self.obsidian_dir, fifo_path))

        # Non-regular file: Unix domain socket
        sock_path = os.path.join(self.obsidian_dir, "sock.md")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(sock_path)
            self.assertIsNone(watch_obsidian.read_safe_text_file(self.obsidian_dir, sock_path))
        finally:
            sock.close()

        # ENOENT (missing file)
        self.assertIsNone(
            watch_obsidian.read_safe_text_file(self.obsidian_dir, os.path.join(self.obsidian_dir, "missing.md"))
        )

        # ENOTDIR (regular file used as parent directory component)
        regular_file = self._write_file(os.path.join(self.obsidian_dir, "not_a_dir"), "plain")
        self.assertIsNone(
            watch_obsidian.read_safe_text_file(self.obsidian_dir, os.path.join(regular_file, "note.md"))
        )

        # Symlinked parent directory
        outside_sub = os.path.join(self.outside_dir, "sub")
        self._write_file(os.path.join(outside_sub, "secret.md"), "PARENT_SYMLINK_CANARY")
        os.symlink(outside_sub, os.path.join(self.obsidian_dir, "linked_parent"))
        self.assertIsNone(
            watch_obsidian.read_safe_text_file(
                self.obsidian_dir, os.path.join(self.obsidian_dir, "linked_parent", "secret.md")
            )
        )

    def test_concurrent_renameat2_dir_swap_never_returns_outside_canary(self):
        renameat2 = _get_renameat2()
        if renameat2 is None:
            self.skipTest("renameat2 is only available on Linux")

        inside_subdir = os.path.join(self.obsidian_dir, "subdir")
        swap_link = os.path.join(self.obsidian_dir, "subdir_swap_link")
        inside_note = self._write_file(os.path.join(inside_subdir, "note.md"), "INSIDE_NOTE_CONTENT")
        self._write_file(os.path.join(self.outside_dir, "note.md"), "OUTSIDE_VAULT_CANARY")
        os.symlink(self.outside_dir, swap_link)

        stop_event = threading.Event()
        left = inside_subdir.encode()
        right = swap_link.encode()

        def swapper():
            while not stop_event.is_set():
                renameat2(_AT_FDCWD, left, _AT_FDCWD, right, _RENAME_EXCHANGE)

        worker_thread = threading.Thread(target=swapper, daemon=True)
        worker_thread.start()
        try:
            for _ in range(300):
                result = watch_obsidian.read_safe_text_file(self.obsidian_dir, inside_note)
                self.assertIn(result, (None, "INSIDE_NOTE_CONTENT"))
        finally:
            stop_event.set()
            worker_thread.join(timeout=5)

    def test_acceptance_criteria_canary_scenario(self):
        outside_file = self._write_file(os.path.join(self.outside_dir, "canary.md"), "CANARY_SECRET")
        self._write_file(os.path.join(self.outside_cfg_dir, "cfg_canary.md"), "CFG_CANARY_SECRET")
        normal_file = self._write_file(os.path.join(self.obsidian_dir, "normal.md"), "Normal note content")
        os.symlink(outside_file, os.path.join(self.obsidian_dir, "linked_canary.md"))

        watch_obsidian.scan_directory({"sleep_interval": 60, "content_limit": 100000, "vault_path": ""})
        watch_obsidian.scan_directory({"sleep_interval": 60, "content_limit": 100000, "vault_path": self.outside_cfg_dir})

        remember_payloads = [payload for url, payload in self.posted if url.endswith("/remember")]
        self.assertEqual(len(remember_payloads), 1)
        self.assertEqual(remember_payloads[0]["metadata"]["file_path"], normal_file)
        self.assertEqual(remember_payloads[0]["category"], "obsidian")
        self.assertIn("Normal note content", remember_payloads[0]["content"])

        with open(self.state_path, "r", encoding="utf-8") as handle:
            saved_state = json.load(handle)
        self.assertEqual(list(saved_state.keys()), [normal_file])


if __name__ == "__main__":
    unittest.main()

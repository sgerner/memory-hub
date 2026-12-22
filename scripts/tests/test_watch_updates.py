import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "watch-stack-updates.sh"


class PersonalHubUpdate(unittest.TestCase):
    def run_once(self, extra, fail_personal=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stubs = {
                # Remote and local revisions differ, so one rebuild runs.
                "git": 'case "$*" in *ls-remote*) echo new;; *"rev-parse HEAD"*) echo old;; '
                       '*--git-path*) echo "$STUB/pending";; esac',
                "docker": 'echo "$*" >>"$STUB/docker.log"; '
                          + ('case "$*" in *hub-personal*) exit 1;; esac' if fail_personal else ':'),
                "timeout": 'shift; exec "$@"',
            }
            for name, body in stubs.items():
                (root / name).write_text(f"#!/bin/sh\n{body}\n")
                (root / name).chmod(0o755)
            body = SCRIPT.read_text().replace("cd /app\n", "").replace('sleep "$interval"', "exit 0")
            env = {"PATH": f"{root}:{os.environ['PATH']}", "STUB": tmp,
                   "MEMORY_HUB_UPDATE_SERVICES": "gateway", **extra}
            out = subprocess.run(["sh", "-c", body], env=env, cwd=root, text=True,
                                 capture_output=True, check=True).stdout
            return out, (root / "docker.log").read_text(), (root / "pending").exists()

    def test_skipped_without_hub_home(self):
        _, calls, pending = self.run_once({})
        self.assertNotIn("hub-personal", calls)
        self.assertFalse(pending)

    def test_rebuilt_with_optional_vault(self):
        _, calls, _ = self.run_once({"HUB_HOME": "/h"})
        self.assertIn("-p hub-personal -f compose.personal.yml up -d --build --wait", calls)
        _, calls, _ = self.run_once({"HUB_HOME": "/h", "HUB_VAULT": "/my notes"})
        self.assertIn("-f compose.personal.yml -f compose.vault.yml up", calls)

    def test_failure_is_retried(self):
        out, _, pending = self.run_once({"HUB_HOME": "/h"}, fail_personal=True)
        self.assertIn("Update attempt failed", out)
        self.assertTrue(pending)


if __name__ == "__main__":
    unittest.main()

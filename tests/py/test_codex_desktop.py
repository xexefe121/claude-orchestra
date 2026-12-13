"""Offline tests for the Codex-led installer and local session records."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "codex/skills/orchestra"


class DesktopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="orchestra test ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "my project"
        self.project.mkdir()
        self.record = self.project / ".orchestra/runs/ORC-731.json"

    def track(self, status, *args, session="local_test-123", tag="ORC-731", success=True):
        proc = subprocess.run([sys.executable, str(SKILL / "scripts/desktop-state.py"),
                               "--project", str(self.project), "--tag", tag, "--session", session,
                               status, *args], capture_output=True, text=True)
        self.assertEqual(proc.returncode == 0, success, proc.stderr)
        if success:
            data = json.loads(self.record.read_text(encoding="utf-8"))
            self.assertEqual(data["status"], status)
            self.assertEqual(data["scope"], "profile parser")
            self.assertEqual(bool(data["finished"]), status in ("done", "failed", "stopped"))
            return data

    def test_resume_and_complete(self):
        first = self.track("running", "--title", "Profile", "--note", "profile parser")
        self.track("blocked", "--note", "Waiting")
        self.track("running")
        last = self.track("done", "--note", "Checks passed")
        self.assertEqual(first["started"], last["started"])
        self.assertEqual(last["note"], "Checks passed")
        self.assertEqual((self.record.parent.parent / ".gitignore").read_bytes(), b"*\n")

    def test_wrong_session_and_path(self):
        self.track("running", "--title", "Profile", "--note", "profile parser")
        before = self.record.read_bytes()
        self.track("stopped", session="local_different", success=False)
        self.track("done", tag="../escape", success=False)
        self.assertEqual(self.record.read_bytes(), before)

    @unittest.skipIf(os.name == "nt", "macOS shell installer")
    def test_install_update_and_remove(self):
        home = self.root / "codex home"
        env = dict(os.environ, CODEX_HOME=str(home), HOME=str(self.root))
        def install(*args):
            subprocess.run(["bash", str(ROOT / "install-codex.sh"), *args], check=True,
                           env=env, cwd=self.root, capture_output=True)
        install()
        dest = home / "skills/orchestra"
        link = self.root / ".agents/skills/orchestra"
        self.assertTrue(link.is_symlink() and link.samefile(dest))
        for file in ["SKILL.md", "agents/openai.yaml", "references/desktop.md",
                     "scripts/desktop-state.py", "scripts/neon-run.py"]:
            self.assertEqual((dest / file).read_bytes(), (SKILL / file).read_bytes())
        (dest / "previous").touch()
        install()
        self.assertFalse((dest / "previous").exists())
        self.assertEqual(len(list((home / "backups").glob("*/orchestra/previous"))), 1)
        install("--uninstall")
        self.assertFalse(dest.exists())
        self.assertFalse(link.is_symlink())
        self.assertEqual(len(list((home / "backups").glob("*/orchestra/SKILL.md"))), 2)
        self.assertFalse((self.root / ".claude").exists())
        link.mkdir()
        (link / "existing").touch()
        with self.assertRaises(subprocess.CalledProcessError):
            install()
        self.assertTrue((link / "existing").is_file())
        self.assertFalse(dest.exists())

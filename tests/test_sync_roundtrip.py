"""Exercise synchronization through a local bare remote and two isolated installations."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class SyncTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root / "remote.git"
        self.git(self.root, "init", "--bare", "--initial-branch=main", str(self.remote))
        self.a = self.root / "a"
        self.b = self.root / "b"
        for device in (self.a, self.b):
            shutil.copytree(SCRIPTS, device / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
            self.git(device, "clone", str(self.remote), "bank")
            self.git(device / "bank", "config", "user.name", "Memory Test")
            self.git(device / "bank", "config", "user.email", "test@example.invalid")
        (self.a / "bank/.gitignore").write_text("INDEX.db*\n", encoding="utf8")

    def command(self, cwd, args, ok=True):
        env = dict(os.environ, PYTHONUTF8="1", AGENTMEMORY_DAEMON_URL="http://127.0.0.1:1/memory",
                   GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, LC_ALL="C")
        r = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf8")
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        else:
            self.assertNotEqual(r.returncode, 0, r.stdout)
        return r.stdout

    def git(self, cwd, *args):
        return self.command(cwd, ["git", *args])

    def sync(self, device, mode, ok=True):
        return self.command(device, [sys.executable, "scripts/sync_memory.py", mode], ok)

    def search(self, word):
        out = self.command(self.b, [sys.executable, "scripts/memory_tool.py", "search", word, "--json"])
        return json.loads(out)

    def test_pull_reconciles_and_retries(self):
        directory = self.a / "bank/knowledge"
        directory.mkdir()
        entry = directory / "sample.md"
        def save(text):
            entry.write_text("---\ntitle: " + text + "\nstatus: active\ncategory: knowledge\n---\n" + text, encoding="utf8")

        save("Apricot")
        self.sync(self.a, "full")
        self.sync(self.b, "pull")
        self.assertEqual(len(self.search("Apricot")), 1)
        save("Orchard")
        self.sync(self.a, "full")
        self.sync(self.b, "pull")
        self.assertEqual(self.search("Apricot"), [])
        self.assertEqual(len(self.search("Orchard")), 1)
        entry.unlink()
        self.sync(self.a, "push")
        self.sync(self.b, "pull")
        self.assertEqual(self.search("Orchard"), [])
        with closing(sqlite3.connect(self.b / "bank/INDEX.db")) as conn:
            indexed = conn.execute("SELECT value FROM sync_state WHERE key='indexed_head'").fetchone()[0]
        self.assertEqual(indexed, self.git(self.b / "bank", "rev-parse", "HEAD").strip())

        # A local untracked, unreadable entry must not turn a failed index rebuild into success.
        bad = self.b / "bank/knowledge/unreadable.md"
        bad.parent.mkdir(exist_ok=True)
        bad.write_bytes(bytes([255]))
        self.sync(self.b, "pull", ok=False)
        bad.unlink()
        self.sync(self.b, "pull")
        self.git(self.b / "bank", "remote", "remove", "origin")
        self.sync(self.b, "pull", ok=False)
        self.sync(self.b, "full", ok=False)

    def test_conflict_is_reported_without_pushing(self):
        file = self.a / "bank/knowledge/note.md"
        file.parent.mkdir()
        file.write_text("---\ntitle: Common\nstatus: active\n---\nbase\n", encoding="utf8")
        self.sync(self.a, "full")
        self.sync(self.b, "pull")
        bfile = self.b / "bank/knowledge/note.md"
        bfile.write_text(bfile.read_text(encoding="utf8").replace("base", "local"), encoding="utf8")
        file.write_text(file.read_text(encoding="utf8").replace("base", "remote"), encoding="utf8")
        self.sync(self.a, "full")
        upstream = self.git(self.a / "bank", "rev-parse", "HEAD")
        self.sync(self.b, "full", ok=False)
        self.assertIn("knowledge/note.md", self.git(self.b / "bank", "diff", "--diff-filter=U", "--name-only"))
        self.assertEqual(self.git(self.root, "--git-dir", str(self.remote), "rev-parse", "main").strip(),
                         upstream.strip())


if __name__ == "__main__":
    unittest.main()

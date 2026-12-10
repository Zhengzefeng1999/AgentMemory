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
        (self.a / "bank/.gitignore").write_text("INDEX.db*\ninbox/\n", encoding="utf8")

    def command(self, cwd, args, ok=True):
        env = dict(os.environ, PYTHONUTF8="1", AGENTMEMORY_DAEMON_URL="http://127.0.0.1:1/memory",
                   GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, LC_ALL="C")
        r = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf8")
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        else:
            self.assertNotEqual(r.returncode, 0, r.stdout)
        return r.stdout if ok else r.stdout + r.stderr

    def git(self, cwd, *args):
        return self.command(cwd, ["git", *args])

    def sync(self, device, mode, ok=True):
        return self.command(device, [sys.executable, "scripts/sync_memory.py", mode], ok)

    def cli(self, device, *args):
        return self.command(device, [sys.executable, "scripts/memory_tool.py", *args])

    def search(self, word, device=None):
        return json.loads(self.cli(device or self.b, "search", word, "--json"))

    def remote_head(self):
        return self.git(self.root, "--git-dir", str(self.remote), "rev-parse", "main").strip()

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

    def test_corrected_shared_entry_and_reference_arrive_together(self):
        directory = self.a / "bank/knowledge"
        directory.mkdir()
        (directory / "original.md").write_text(
            "---\ntitle: Azure\ncategory: knowledge\nstatus: active\nupdated_at: 2000-01-01\n"
            "confidence: medium\n---\nOriginal synthetic reading\n", encoding="utf8")
        self.sync(self.a, "full")
        self.sync(self.b, "pull")
        original = self.search("Azure")[0]["path"]
        self.command(self.a, [sys.executable, "-c", """
import sys
from unittest.mock import patch
sys.path.insert(0, "scripts")
import consolidate
import memory_tool

old = sys.argv[1]
decay = consolidate.apply_decay
def finish_correction(candidates, verbose):
    assert any(candidate["entry"]["rel"] == old for candidate in candidates)
    memory_tool.capture_entry("New synthetic reading", title="Saffron", category="knowledge",
                              supersedes=old)
    return decay(candidates, verbose)

with patch.object(consolidate, "apply_decay", side_effect=finish_correction):
    consolidate.run_auto(verbose=False)
""", original])
        self.sync(self.a, "full")
        self.sync(self.b, "pull")
        self.assertEqual(self.search("Azure"), [])
        successor, = self.search("Saffron")
        snapshot = self.cli(self.b, "get", original)
        successor_id = next(line.split(": ", 1)[1] for line in snapshot.splitlines()
                            if line.startswith("superseded_by: "))
        self.assertEqual(self.cli(self.b, "get", successor_id),
                         self.cli(self.b, "get", successor["path"]))
        self.cli(self.a, "capture", "--title", "Unreviewed", "--body", "An unrelated draft")
        self.sync(self.a, "push")
        self.sync(self.b, "pull")
        self.assertEqual(self.search("Unreviewed"), [])

    def test_mutating_sync_requires_main(self):
        self.sync(self.a, "full")
        upstream = self.remote_head()
        bank = self.a / "bank"
        self.git(bank, "switch", "-c", "device-work")
        self.cli(self.a, "capture", "--title", "Offbranch", "--body", "Branch fixture",
                 "--category", "knowledge", "--stage", "curated")
        for action in ("pull", "full", "push"):
            self.assertIn("refs/heads/device-work", self.sync(self.a, action, ok=False))
        self.assertEqual(self.git(bank, "rev-parse", "HEAD").strip(), upstream)
        self.assertIn("?? knowledge/", self.git(bank, "status", "--porcelain"))
        self.git(bank, "switch", "--detach")
        self.assertIn("detached HEAD", self.sync(self.a, "push", ok=False))
        self.assertEqual(self.remote_head(), upstream)

    def test_incomplete_or_unreadable_publication_cannot_reach_remote(self):
        self.cli(self.a, "capture", "--title", "Seed", "--body", "Original synthetic record",
                 "--category", "knowledge", "--stage", "curated")
        self.sync(self.a, "full")
        original = self.search("Seed", self.a)[0]["path"]
        original_file = self.a / "bank" / original
        before = original_file.read_bytes()
        upstream = self.remote_head()
        self.cli(self.a, "capture", "--title", "Replacement", "--body", "Revised synthetic record",
                 "--category", "knowledge", "--supersedes", original)
        successor = self.search("Replacement", self.a)[0]["path"]
        successor_file = self.a / "bank" / successor
        inbox = self.a / "bank/inbox" / successor_file.name
        inbox.parent.mkdir(exist_ok=True)
        successor_file.rename(inbox)
        self.assertIn("更正后继未随条目发布", self.sync(self.a, "full", ok=False))
        self.assertEqual(self.remote_head(), upstream)
        inbox.rename(successor_file)
        corrected = original_file.read_bytes()
        original_file.write_bytes(before)
        self.assertIn("更正未完成", self.sync(self.a, "push", ok=False))
        self.assertEqual(self.remote_head(), upstream)
        original_file.write_bytes(corrected)
        bad = self.a / "bank/knowledge/bad.md"
        bad.write_bytes(bytes([255]))
        self.assertIn("UTF-8", self.sync(self.a, "push", ok=False))
        self.assertEqual(self.remote_head(), upstream)
        bad.unlink()
        self.sync(self.a, "full")
        self.sync(self.b, "pull")
        self.assertEqual(len(self.search("Replacement")), 1)


if __name__ == "__main__":
    unittest.main()

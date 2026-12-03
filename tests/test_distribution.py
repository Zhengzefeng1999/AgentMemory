#!/usr/bin/env python3
"""Exercise a freshly built package without reading or writing the user's installation."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from package_template import release_files, SAMPLE_BANK


class DistributionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="memory-release-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.source = self.base / "clean checkout"
        self.home = self.base / "home"
        self.home.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONUTF8="1",
                        AGENTMEMORY_DAEMON_URL="http://127.0.0.1:1/memory")
        self.env.pop("DEEPSEEK_API_KEY", None)
        for name in release_files(ROOT):
            dst = self.source / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, dst)

    def run_cmd(self, cwd, *cmd, ok=True):
        result = subprocess.run(cmd, cwd=cwd, env=self.env, capture_output=True,
                                encoding="utf-8", errors="replace", timeout=90)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result.stdout + result.stderr

    def install(self, cwd, agent="none", *other):
        output = self.run_cmd(cwd, sys.executable, "scripts/install.py", "--agent", agent,
                              "--json", *other)
        self.assertEqual(json.loads(output)["report"]["fail"], [])

    def test_zip_and_install(self):
        marker = uuid.uuid4().hex
        # The packager must use only declared source files and synthetic examples.
        for name in ("bank/private.md", "bank/user/_SAMPLE_profile.md", "config.json", ".env",
                     ".git/hooks/pre-commit", "scripts/local_only.py", "PRELOAD.md"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(marker, encoding="utf-8")

        out_dir = self.base / "dist"
        def build(ok=True):
            return self.run_cmd(self.source, sys.executable, "scripts/package_template.py",
                                "--out", str(out_dir), ok=ok)

        build()
        archive_path, = out_dir.glob("*.zip")
        digest = hashlib.sha256(archive_path.read_bytes()).digest()
        build()
        self.assertEqual(digest, hashlib.sha256(archive_path.read_bytes()).digest())
        installed = self.base / "unpacked 中文"
        with zipfile.ZipFile(archive_path) as archive:
            self.assertIsNone(archive.testzip())
            expected = set(release_files(ROOT)) | {"config.json", "INSTALL.md"}
            expected.update("bank/" + name for name in SAMPLE_BANK)
            self.assertCountEqual(archive.namelist(), expected)
            self.assertEqual(archive.read("config.json"), archive.read("config.example.json"))
            for name in archive.namelist():
                self.assertNotIn(marker.encode(), archive.read(name), name)
            archive.extractall(installed)
        (self.source / "hooks/pre-commit").unlink()
        self.assertIn("hooks/pre-commit", build(ok=False))
        self.assertEqual(digest, hashlib.sha256(archive_path.read_bytes()).digest())

        self.run_cmd(installed / "bank", "git", "init")
        self.install(installed, "codex")
        config = installed / "config.json"
        custom = json.loads(config.read_text(encoding="utf-8"))
        custom["device"]["name"] = "fixture"
        config.write_text(json.dumps(custom), encoding="utf-8")
        self.install(installed, "codex")
        self.assertEqual(json.loads(config.read_text(encoding="utf-8")), custom)
        self.assertEqual(sorted(p.relative_to(installed / "bank").as_posix()
                                for p in (installed / "bank").rglob("*.md")),
                         sorted(name for name in SAMPLE_BANK if name.endswith(".md")))
        for repo in [installed, installed / "bank"]:
            hook = repo / ".git/hooks/pre-commit"
            self.assertEqual(hook.read_bytes(), (installed / "hooks/pre-commit").read_bytes())
            # Invoke the actual installed hook via Git with a synthetic test credential.
            (repo / "hook-check.txt").write_text("sk-" + "sample" * 5, encoding="utf-8")
            self.run_cmd(repo, "git", "add", "hook-check.txt")
            self.assertIn("pre-commit blocked", self.run_cmd(repo, "git", "-c", "user.name=Test",
                          "-c", "user.email=test@example.invalid", "commit", "-m", "fixture", ok=False))
        cli = [sys.executable, "scripts/memory_tool.py"]
        self.run_cmd(installed, *cli, "capture", "--title", "ReleaseBeacon",
                     "--body", "ReleaseBeacon fixture", "--stage", "curated", "--category", "knowledge")
        result = json.loads(self.run_cmd(installed, *cli, "search", "ReleaseBeacon", "--json"))
        self.assertTrue(any(item["title"] == "ReleaseBeacon" for item in result))
        self.run_cmd(installed, sys.executable, "scripts/build_summary.py", "--offline")
        self.run_cmd(installed, sys.executable, "scripts/build_preload.py")
        self.assertIn("ReleaseBeacon", (installed / "PRELOAD_SUMMARY.md").read_text(encoding="utf-8"))

        # Validate every advertised registration using a scratch agent home.
        paths = {"pi": ".pi/agent/skills", "claude": ".claude/skills", "codebuddy": ".codebuddy/skills",
                 "codex": ".agents/skills", "dsh": ".agents/skills", "antigravity": ".gemini/config/skills"}
        for agent, rel in paths.items():
            self.install(installed, agent)
            entry = self.home / rel / "memory-bank/SKILL.md"
            text = entry.read_text(encoding="utf-8")
            self.assertIn(installed.resolve().as_posix(), text)
            self.assertNotIn("<MEMORY_ROOT>", text)
            self.assertIn("build_preload.py", text)
        self.assertTrue((installed / "integrations/codex/memory-bank/SKILL.md").is_file())
        self.assertEqual(list(self.home.rglob("*.bak-*")), [])

    def test_source_install_to_clean_target(self):
        self.assertFalse((self.source / "bank").exists())
        self.run_cmd(self.source, sys.executable, "scripts/memory_tool.py", "health")
        (self.source / "bank/private.md").write_text("private", encoding="utf-8")
        (self.source / "config.json").write_text('{"private": true}', encoding="utf-8")
        target = self.base / "target"
        self.install(self.source, "none", "--target", str(target))
        self.assertFalse((target / "bank/private.md").exists())
        self.assertTrue((target / "bank/INDEX.db").is_file())
        self.assertEqual((target / "config.json").read_bytes(), (target / "config.example.json").read_bytes())
        self.run_cmd(target, sys.executable, "scripts/memory_tool.py", "health")


if __name__ == "__main__":
    unittest.main()

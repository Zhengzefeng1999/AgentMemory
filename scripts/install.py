#!/usr/bin/env python3
"""Initialize AgentMemory in place or copy its public distribution to a target."""
import argparse
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from package_template import release_files, SAMPLE_BANK

ROOT = Path(__file__).resolve().parents[1]

AGENT_SKILL_DIRS = {
    "pi": ".pi/agent/skills",
    "claude": ".claude/skills",
    "codebuddy": ".codebuddy/skills",
    "dsh": ".agents/skills",
    "antigravity": ".gemini/config/skills",
    "codex": ".agents/skills",
}


def check_environment():
    if sys.version_info < (3, 8):
        raise RuntimeError("Python >=3.8 required")
    if not shutil.which("git"):
        raise RuntimeError("Git is required")
    release_files(ROOT)


def prepare_target(target):
    names = release_files(ROOT)
    if target != ROOT:
        for name in names:
            dst = target / name
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, dst)
        # Preserve the shipped synthetic examples when deploying from a ZIP.
        if (ROOT / "INSTALL.md").is_file():
            for name, content in SAMPLE_BANK.items():
                dst = target / "bank" / name
                if not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(content, encoding="utf-8")
    (target / "bank").mkdir(parents=True, exist_ok=True)
    config = target / "config.json"
    if not config.exists():
        shutil.copy2(target / "config.example.json", config)


def checked(cmd, cwd):
    result = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    if result.returncode:
        raise RuntimeError(result.stdout.strip() or f"{cmd[0]} exited {result.returncode}")
    return result.stdout.strip()


def install_hook(repo, template):
    # Git resolves linked worktrees and relative hooks directories here.
    rel = checked(["git", "rev-parse", "--git-path", "hooks/pre-commit"], repo)
    hook = (repo / rel).resolve()
    if hook.exists() and hook.read_bytes() != template.read_bytes():
        backup(hook)
    hook.parent.mkdir(parents=True, exist_ok=True)
    if not hook.exists() or hook.read_bytes() != template.read_bytes():
        shutil.copy2(template, hook)
    hook.chmod(0o755)


def backup(path):
    suffix = datetime.datetime.now().strftime(".bak-%Y%m%d%H%M%S%f")
    shutil.copy2(path, path.with_name(path.name + suffix))


def setup_git(target):
    if not (target / ".git").exists():
        checked(["git", "init"], target)
    hook = target / "hooks" / "pre-commit"
    install_hook(target, hook)
    bank = target / "bank"
    if (bank / ".git").exists():
        install_hook(bank, hook)


def register_skill(target, agent):
    if not agent:
        agent = next((name for name, path in AGENT_SKILL_DIRS.items()
                      if (Path.home() / path).is_dir()), None)
    if agent in (None, "none"):
        return "未注册"
    dest = Path.home() / AGENT_SKILL_DIRS[agent] / "memory-bank" / "SKILL.md"
    content = (target / "SKILL.md.template").read_text(encoding="utf-8")
    content = content.replace("<MEMORY_ROOT>", target.as_posix())
    destinations = [dest]
    if agent == "codex":
        destinations.insert(0, target / "integrations/codex/memory-bank/SKILL.md")
    for path in destinations:
        if path.is_file():
            if path.read_text(encoding="utf-8") == content:
                continue
            backup(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, default=ROOT)
    parser.add_argument("--agent", choices=[*AGENT_SKILL_DIRS, "none"])
    parser.add_argument("--check", action="store_true", help="检查环境与发布清单")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args()
    target = args.target.expanduser().resolve()
    report = {"ok": [], "warn": [], "fail": []}
    tasks = [("环境检查", check_environment)]
    if not args.check:
        tasks.extend([
            ("初始化数据目录和配置", lambda: prepare_target(target)),
            ("Git 和 pre-commit 钩子", lambda: setup_git(target)),
            ("索引构建", lambda: checked([sys.executable, "scripts/build_index.py"], target)),
            ("隔离自测", lambda: checked([sys.executable, "scripts/run_tests.py",
                                      "test_memory_tool.py", "test_consolidate.py", "test_v2.py"], target)),
            ("SKILL 注册", lambda: register_skill(target, args.agent)),
        ])
    for name, fn in tasks:
        try:
            result = fn()
        except (OSError, ValueError, RuntimeError) as err:
            report["fail"].append(f"{name}: {err}")
            break
        report["ok"].append(name)
        if not args.json:
            print(f"[OK] {name}" + (f" {result}" if name == "SKILL 注册" else ""))
    if args.json:
        print(json.dumps({"target": str(target), "report": report}, ensure_ascii=False))
    elif report["fail"]:
        print(report["fail"][0], file=sys.stderr)
    return int(bool(report["fail"]))


if __name__ == "__main__":
    sys.exit(main())

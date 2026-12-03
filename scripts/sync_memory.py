#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AgentMemory 多设备安全同步脚本
================================
用途: 在 4 台设备间共享 bank/ 记忆库, 防止一台设备的记忆覆盖其他设备。

安全铁律(本脚本强制):
  1. 先 pull --rebase, 再 commit, 再 push (顺序不可颠倒)
  2. 绝不使用 force push / push --force
  3. pull 若产生冲突: 立即中止并提示人工处理, 绝不自动覆盖
  4. 每个提交信息包含设备名+时间, 便于回溯
  5. 每台设备在写记忆前先同步一次, 写完后立即同步一次

工作区有未提交变更时, Git 会拒绝 pull --rebase (rc=128)。此时完整同步改为
"先提交本地变更 → 再拉取 → 再推送", 既保住铁律 1 的语义(pull 先行), 也不丢本地记忆。

用法:
  python scripts/sync_memory.py            # 拉取 + 提交本地 + 推送 (完整同步)
  python scripts/sync_memory.py pull       # 只拉取远端记忆 (写记忆前必做)
  python scripts/sync_memory.py push       # 只提交本地并推送 (写记忆后必做)
  python scripts/sync_memory.py status     # 查看 4 台设备的同步状态

前置条件:
  - bank/ 已 git init 并配置了远程仓库 (git remote add origin <私有仓库URL>)
  - git 已配置 user.name / user.email
"""

import argparse
import datetime
import os
import sqlite3
from contextlib import closing
import subprocess
import sys

# Windows 控制台默认 GBK，强制 UTF-8 输出避免 UnicodeEncodeError
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BANK_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bank")


def run_git(args, check=True, capture=True):
    """执行 git 命令, 返回 (returncode, stdout+stderr 合并文本)。

    合并 stderr: git 的失败详情几乎全在 stderr (pull 被拒 / 网络错误 / push 被拒),
    只回读 stdout 会得到空详情并且把失败原因藏掉 (2026-10-15 修)。
    """
    cmd = ["git", "-C", BANK_DIR] + args
    result = subprocess.run(
        cmd, capture_output=capture, text=True, encoding="utf-8", errors="replace",
        env=dict(os.environ, LC_ALL="C")
    )
    out = (result.stdout or "") + (result.stderr or "")
    if check and result.returncode != 0:
        print(f"❌ git {' '.join(args)} 失败:\n{out.strip() or '(无输出)'}")
        sys.exit(1)
    return result.returncode, out


def device_name():
    """生成设备标识: 优先读取 config.json 的 device.name（避免 Windows 默认 Administrator），缺省退回主机名。"""
    import memory_tool
    return memory_tool.get_device_name()


def reconcile_index():
    """Refresh the local derived data even when retrying an already completed pull."""
    import memory_tool as mt
    _, head = run_git(["rev-parse", "HEAD"])
    if mt._probe_confined():
        raise RuntimeError("索引为只读，无法写入")
    count = mt.rebuild_index(verbose=False, strict=True)
    mt.refresh_existing_preload()
    with closing(mt.get_conn()) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS sync_state (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT OR REPLACE INTO sync_state VALUES ('indexed_head', ?)", (head.strip(),))
    print(f"   索引已对账：{count} 条，提交 {head.strip()[:12]}")


def pull_summary(out):
    """从 pull 输出中取一行关键结果。

    合并 stderr 后输出含 fetch 进度等多行噪声, 只挑最相关的一行展示。
    """
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    if not lines:
        return ""
    for key in ("up to date", "up-to-date", "fast-forward", "updating ", "successfully"):
        for line in lines:
            if key in line.lower():
                return line[:200]
    return lines[0][:200]


def sync_pull(label="①"):
    """拉取远端。返回 "ok" / "dirty" / "fail"。

    "dirty" = 工作区有未提交变更, Git 拒绝 pull --rebase (rc=128)。
    这不是错误、也不丢数据, 由调用方决定是先提交再拉取(完整同步)还是提示用户。
    """
    print(f"{label} 拉取远端记忆 (pull --rebase)...")
    rc, out = run_git(["pull", "--rebase", "origin", "main"], check=False)
    low = out.lower()
    if rc == 0:
        summary = pull_summary(out)
        print(f"   拉取结果: {summary}" if summary else "   已是最新。")
        return "ok"
    # 良性情形: 本地有未提交变更(未暂存或已暂存), Git 拒绝 rebase
    if "cannot pull with rebase" in low:
        return "dirty"
    # 真正的合并冲突
    if "conflict" in low or "<<<<<<<" in out:
        print("⚠️ 检测到合并冲突! 请人工解决后重试:")
        print(f"   仓库: {os.path.abspath(BANK_DIR)}")
        print("   git status          # 查看冲突文件")
        print("   # 手动编辑冲突文件, 保留两边内容, 删除冲突标记")
        print("   解决冲突后 git add <文件>，再 git rebase --continue")
        sys.exit(2)
    print(f"⚠️ 拉取失败(网络/认证/未配置远程?)。详情:\n{out.strip() or '(无输出)'}")
    print("   - 未配置远程时，请先为 bank/ 配置 origin")
    return "fail"


def sync_commit(message=None):
    print("② 提交本地新增记忆...")
    # Filter the NUL-delimited list before staging: an ignored path named explicitly
    # in an add pathspec can make Git fail, even when the pathspec excludes that file.
    _, changed = run_git(["ls-files", "-z", "--modified", "--deleted", "--others", "--exclude-standard"])
    paths = sorted({path for path in changed.split("\0") if path and
                    path != "INDEX.db" and not path.startswith("INDEX.db-")})
    if paths:
        result = subprocess.run(["git", "-C", BANK_DIR, "--literal-pathspecs", "add", "-A",
                                 "--pathspec-from-file=-", "--pathspec-file-nul"],
                                input=("\0".join(paths) + "\0").encode("utf-8"))
        if result.returncode:
            sys.exit(result.returncode)
    _, staged = run_git(["diff", "--cached", "--name-only", "-z"])
    if any(path == "INDEX.db" or path.startswith("INDEX.db-") for path in staged.split("\0")):
        sys.exit("本机索引已暂存，请移出暂存区后重试。")
    status = staged
    if not status.strip():
        print("   本地无变更, 无需提交。")
        return False
    if message is None:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        message = f"sync [{device_name()}] {ts}"
    rc, out = run_git(["commit", "-m", message], check=False)
    if rc != 0:
        if "nothing to commit" in out:
            print("   本地无变更, 无需提交。")
            return False
        if "user.name" in out or "user.email" in out:
            print("❌ 请先配置 git 身份: git config --global user.name / user.email")
            sys.exit(1)
        print(f"❌ 提交失败:\n{out}")
        sys.exit(1)
    print(f"   已提交: {message}")
    return True


def sync_push():
    print("③ 推送至远端 (普通 push, 绝不 force)...")
    rc, out = run_git(["push", "origin", "main"], check=False)
    if rc != 0:
        low = out.lower()
        if "non-fast-forward" in low or "fetch first" in low or "rejected" in low:
            print("⚠️ 远端有新提交, 本机落后。禁止 force push!")
            print("   请重新运行完整同步: python scripts/sync_memory.py")
            print("   (会先 pull 合并远端变更, 再推送)")
            sys.exit(2)
        if "could not read" in low or "authentication" in low or "permission denied" in low:
            print("❌ 认证失败。请检查:")
            print("   - GitHub 仓库是否为私有且你有写权限")
            print("   - HTTPS: 已配置 token / SSH: 已配置密钥")
            sys.exit(1)
        print(f"❌ 推送失败:\n{out}")
        sys.exit(1)
    print("   ✓ 推送成功, 记忆已同步到远端。")
    return True


def cmd_status():
    rc, out = run_git(["log", "--oneline", "-15"], check=False)
    print("=== 最近 15 条记忆提交 (来自所有设备) ===")
    print(out)
    rc2, rem = run_git(["remote", "-v"], check=False)
    print("=== 远程仓库 ===")
    print(rem.strip() or "(未配置远程 — 执行 remote add origin <URL>)")


def main():
    parser = argparse.ArgumentParser(description="AgentMemory 多设备安全同步")
    parser.add_argument("cmd", nargs="?", default="full", choices=["full", "pull", "push", "status"])
    args = parser.parse_args()

    _, top = run_git(["rev-parse", "--show-toplevel"])
    if not os.path.samefile(top.strip(), BANK_DIR):
        parser.exit(1, "bank/ 需要自己的 Git 仓库。请先配置记忆仓库及其 origin。\n")
    if args.cmd == "status":
        cmd_status()
        return 0

    if args.cmd in ("pull", "full"):
        state = sync_pull()
        if state == "dirty" and args.cmd == "full":
            sync_commit()
            state = sync_pull(label="①′")
        if state != "ok":
            if state == "dirty":
                print("本地有未提交变更，请先提交，或运行 full。")
            if args.cmd == "full" and state == "fail":
                # Only bootstrap a remote that is reachable and genuinely has no refs.
                rc, refs = run_git(["ls-remote", "origin"], check=False)
                if rc == 0 and not refs.strip():
                    sync_commit()
                    sync_push()
                    return refresh_after_sync()
            return 1
    if args.cmd in ("full", "push"):
        sync_commit()
        sync_push()
    return refresh_after_sync()


def refresh_after_sync():
    try:
        reconcile_index()
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"Git 已同步，本地索引或预热仍待刷新：{exc}。可重试 pull。")
        return 1
    print(f"✓ 完成 [{device_name()}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())

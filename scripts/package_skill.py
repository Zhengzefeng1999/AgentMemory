#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AgentMemory 技能包构建器 —— 生成可上传到「规划院 skill 管理平台」的干净目录。

与 package_template.py 的区别：
  - 输出是**目录**（平台 upload 要求目录内含 SKILL.md），不是 zip
  - 不含任何个人记忆（bank/ 只有 _SAMPLE_ 占位）
  - 文本文件统一做「去个人化」替换：本机路径 / 用户名 / 主机名 / GitHub 账号

用法:
  python scripts/package_skill.py                 # 输出 dist/skill/agent-memory
  python scripts/package_skill.py --out E:/tmp/pkg
"""
import argparse
import json
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from package_template import SAMPLE_BANK  # noqa: E402  （示例骨架复用）

VERSION = "2.3.0"

# ---- 白名单：直接复用 template-files.txt 清单（唯一真源，防手工清单漂移）----
# 其余 .env / 真实 config.json / INDEX.db / PRELOAD.md / 日志 / .bak / 个人记忆一律不搬。
from package_template import release_files  # noqa: E402

FILES = release_files(ROOT)

TEXT_EXT = {".md", ".py", ".json", ".bat", ".ps1", ".txt", ".gitignore", ".example", ""}

# ---- 去个人化规则（顺序敏感：先长后短）----
SANITIZE = [
    # 本机记忆库根目录 → 占位符
    (r"D:\\{1,2}AgentMemory", "<MEMORY_ROOT>"),
    (r"D:/AgentMemory", "<MEMORY_ROOT>"),
    # 个人 GitHub 账号 / 仓库
    (r"Zhengzefeng1999", "<YOUR_GITHUB_ACCOUNT>"),
    # 本机用户名与主机名
    (r"C:\\{1,2}Users\\{1,2}Lenovo", "C:/Users/<you>"),
    (r"C:/Users/Lenovo", "C:/Users/<you>"),
    (r"C:\\{1,2}Users\\{1,2}32726", "C:/Users/<you>"),
    (r"\b32726\b", "<user>"),
    (r"F:\\{1,2}Anaconda3", "<PYTHON_HOME>"),
    (r"F:/Anaconda3", "<PYTHON_HOME>"),
    # 其他设备代号
    (r"\bzhengzefeng\b", "device-b"),
    (r"\bLenovo\b", "workstation"),
    (r"Jeff\s*的\s*4\s*台设备", "你的多台设备"),
    (r"郑泽锋", "<你的名字>"),
    # 个人邮箱 / git 身份 / 主机名 / 具体机型
    (r"1187254478@qq\.com", "<your-email>"),
    (r'"JeffZheng"', '"<your-git-name>"'),
    (r"hostname=ADMINISTRATOR", "hostname=<host-a>"),
    (r"hostname=device-b", "hostname=<host-b>"),
    (r"Ultra 9 285K 工作站（主力机，本机）", "工作站（主力机）"),
    (r"Lenovo ThinkBook 16\+ 笔记本", "ThinkBook 16+ 笔记本"),
    (r"（存量 device:device-b 已改名 thinkbook）", ""),
]

SAMPLE_CANDIDATES = """# Skill 候选清单（CANDIDATES）

> 由 `consolidate.py` 从 patterns.md 自动生成，人工登记。
> 同一模式出现 ≥ 5 次时，走 `skill_manage` 建 skill 流程。

| # | 模式 | 出现次数 | 建议 skill | 状态 |
|---|------|---------|-----------|------|
| 1 | （示例）同一类报错反复出现 3 次以上 | 5 | （待建） | 待评估 |
"""

SKILL_MD = """---
name: agent-memory
description: AgentMemory 持久记忆银行 —— 跨会话、跨 Agent 共享的本地记忆库（纯 Python 标准库，零 token 热路径，SQLite FTS 检索）。当用户提到"记忆""上次""以前做过""记住这个"，或需要沉淀踩坑/纠正/知识、跨设备同步记忆、把重复经验提炼成 skill 候选时使用。含三档检索、写前敏感拦截、条目类型冲突立场、更正流(--supersedes)、daemon 常驻服务与多设备 git 同步。
---

# AgentMemory 持久记忆银行 v2

本地运行的记忆库：把「事实 + 经验」写成 Markdown 条目，用 SQLite FTS 检索，
不污染上下文、不烧 token。pi / Claude Code / CodeBuddy 等多 Agent 共用同一套。

## 第一次使用：把 <MEMORY_ROOT> 换成你的路径

本 skill 被安装到某目录后，记忆库根目录默认是该 skill 目录本身；
若想放到别处（如 `<盘符>:/AgentMemory`），改 `config.json` 或直接用脚本的 `--root`。

```bash
python <MEMORY_ROOT>/scripts/build_index.py     # 建索引
python <MEMORY_ROOT>/scripts/memory_tool.py health
```

## 何时使用

- 用户提到「记忆」「上次」「以前做过」→ **先 search 再回答**，不要凭印象编
- 会话中自动捕获：完成重要工作、获得新知识、踩坑、被纠正、发现重复模式 →
  **不问用户，直接 capture**
- 接触新项目/新领域前，先检索是否已有相关记忆

## 命令速查

| 命令 | 用法 | 说明 |
|------|------|------|
| **capture** | `capture --body "内容"` | 自动捕获：type/category/tags 全自动推断，写前敏感拦截 |
| **add** | `add "一句话"` | 极简写入 |
| add（完整） | `--title --tags --category --type --confidence --secret` | 显式字段 |
| search | `search "关键词"` | 本地 FTS，零 token；支持 `--category/--tag/--limit/--json` |
| **search --synthesize** | `search "问题" --synthesize` | LLM 综合回答，结论带 `[来源:bank/...]`（冷路径，需 key） |
| get | `get <path>` | 读全文；secret 需 `--force` |
| update | `update <path> --type fact --pin true --invalidate --supersede bank/x.md` | 改类型/钉住/失效/沿革链 |
| archive | `archive <path>` | 归档（不进检索与 PRELOAD） |
| list / health | `list --category knowledge` / `health` | 列出 / 健康报告 |

**更正旧记忆**：不要只写新的，要一步闭环：

```bash
python <MEMORY_ROOT>/scripts/memory_tool.py capture \\
  --body "更正后的内容" --supersedes bank/lessons/failures/旧条目.md
```

## 条目类型与冲突立场（ADR-0001）

- `fact` 外部可验证 → 冲突时系统给依据，**由用户拍板**
- `belief` 你的理解/方法论 → 不纠正，新理解自动 `superseded_by` 保留沿革
- `preference` 喜好习惯 → 永不纠正、不触发冲突检测

## 分类

`user` / `projects` / `knowledge` / `lessons/failures` / `lessons/corrections` / `lessons/patterns`

## 会话启动预热

```bash
python <MEMORY_ROOT>/scripts/build_preload.py   # 然后读 PRELOAD.md（pinned + 近 7 天，≤200 行）
```

secret 条目永不进 PRELOAD；全文按需 `get`。

## 安全三道防线（ADR-0002）

1. 写前拦截：凭证类（sk-/AKIA/ghp_/私钥/Bearer）**拒绝写入**；敏感类（内网 IP/手机号/邮箱/Cookie）**自动标 secret**
2. 周扫补检：`consolidate --mode llm` 补扫近 7 天
3. 提交闸门：git pre-commit 全量扫描，Block 级命中拒绝提交
4. `.env` 里的 LLM key：永不读取/输出/提交

## 维护

```bash
python <MEMORY_ROOT>/scripts/consolidate.py --mode auto   # 每周，规则式，零成本
python <MEMORY_ROOT>/scripts/consolidate.py --mode llm    # 可选，LLM 提炼 + 冲突 + skill 候选
python <MEMORY_ROOT>/scripts/sync_memory.py               # 多设备 git 同步（pull --rebase → commit → push）
python <MEMORY_ROOT>/scripts/daemon.py                    # 常驻服务（~10ms），可选 --with-bridge 飞书桥
```

冲突卡在 `bank/CONFLICTS.md`，由用户拍板；SKILL 草稿在 `bank/candidates/<name>/SKILL.md`。

## 注意

- 写之前先 `search`，避免重复
- 记忆是「事实 + 经验」，不是任务待办
- **热路径零 LLM 零网络**（ADR-0005）：add/search/get 不调 LLM；synthesize 与 consolidate 才用
- 版本 v{VERSION}
"""

INSTALL_MD = """# 安装与自检

本包是从 AgentMemory 剥离出来的**纯架构模板**，不含任何个人记忆条目
（`bank/` 下只有 `_SAMPLE_` 占位样例，可删）。

## 1. 放置

把本目录放到任意位置（建议 `<盘符>:/AgentMemory`），路径可自定，脚本按自身位置推导根目录。

## 2. 自检

```bash
python scripts/build_index.py
python scripts/memory_tool.py health     # 应看到 4 个示例条目
python tests/test_memory_tool.py
python tests/test_consolidate.py
python tests/test_v2.py
python tests/test_v3_context.py
```

## 3. 可选配置

```bash
cp .env.example .env     # 只有 consolidate --mode llm / search --synthesize 需要 LLM key
```

## 4. 清掉示例条目

`bank/*/_SAMPLE*.md`、`bank/CANDIDATES.md` 都是占位，直接删；`build_index.py` 重建索引。

## 5. 文件说明

| 文件 | 说明 |
|------|------|
| `scripts/memory_tool.py` | 核心：add/capture/search/get/update/archive/list/health/consolidate |
| `scripts/build_index.py` | 重建 SQLite 索引（外部编辑记忆文件后跑） |
| `scripts/build_preload.py` | 生成 PRELOAD.md 预热索引 |
| `scripts/consolidate.py` | 合并重复 / 淘汰过期 / 提炼 skill 候选 |
| `scripts/sync_memory.py` | 多设备 git 同步 |
| `scripts/daemon.py` | 常驻服务 + 可选飞书桥 |
| `scripts/security_rules.py` | 敏感/凭证识别规则 |
| `config.json` | 检索阈值、三档模式、LLM 配置（无凭据） |
| `docs/adr/0001-0007` | 架构决策记录 |

## 6. 零依赖

纯 Python 标准库（3.8+），无第三方包。
"""


def sanitize(text: str) -> str:
    for pat, rep in SANITIZE:
        text = re.sub(pat, rep, text)
    return text


def is_text(path: str) -> bool:
    ext = os.path.splitext(path)[1].lower()
    if ext in {".md", ".py", ".json", ".bat", ".ps1", ".txt"}:
        return True
    return os.path.basename(path) in {".gitignore", ".env.example", "pre-commit"}


def build(out_dir: str) -> str:
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    copied, skipped = 0, []

    for rel in FILES:
        src = os.path.join(ROOT, rel.replace("/", os.sep))
        if not os.path.exists(src):
            skipped.append(rel)
            continue
        dst = os.path.join(out_dir, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if is_text(src):
            with open(src, encoding="utf-8", errors="replace") as f:
                data = sanitize(f.read())
            with open(dst, "w", encoding="utf-8", newline="") as f:
                f.write(data)
        else:
            shutil.copy2(src, dst)
        copied += 1

    # config.json 用 example 版（无凭据）
    with open(os.path.join(ROOT, "config.example.json"), encoding="utf-8") as f:
        cfg = json.loads(sanitize(f.read()))
    cfg.setdefault("device", {})["name"] = "workstation"
    with open(os.path.join(out_dir, "config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")

    # 示例记忆骨架（只有占位，没有个人记忆）
    for rel, content in SAMPLE_BANK.items():
        dst = os.path.join(out_dir, "bank", rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "w", encoding="utf-8", newline="") as f:
            f.write(content)
    with open(os.path.join(out_dir, "bank", "CANDIDATES.md"), "w", encoding="utf-8") as f:
        f.write(SAMPLE_CANDIDATES)

    with open(os.path.join(out_dir, "SKILL.md"), "w", encoding="utf-8", newline="") as f:
        f.write(SKILL_MD.format(VERSION=VERSION))
    with open(os.path.join(out_dir, "INSTALL.md"), "w", encoding="utf-8", newline="") as f:
        f.write(INSTALL_MD)

    return out_dir, copied, skipped


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    p = argparse.ArgumentParser(prog="package_skill")
    p.add_argument("--out", default=os.path.join(ROOT, "dist", "skill", "agent-memory"))
    args = p.parse_args()
    out, copied, skipped = build(args.out)
    total = sum(
        os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(out) for f in fs
    )
    print(f"[OK] skill 目录已生成: {out}")
    print(f"   文件数: {sum(len(fs) for _, _, fs in os.walk(out))}  大小: {total/1024:.0f} KB")
    print(f"   白名单命中 {copied} 项，缺失跳过: {skipped or '无'}")
    print("   不含: .env / 真实 config.json / INDEX.db / PRELOAD.md / 日志 / .bak / 个人记忆条目")
    return 0


if __name__ == "__main__":
    sys.exit(main())

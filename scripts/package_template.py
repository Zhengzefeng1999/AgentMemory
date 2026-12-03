#!/usr/bin/env python3
"""Build a redistributable AgentMemory ZIP from the public release manifest."""
import argparse
import datetime
import os
from pathlib import Path
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = "2.1.0"
MANIFEST = "template-files.txt"


def release_files(root):
    """Validate the entire manifest before copying or publishing anything."""
    root = Path(root).resolve()
    names = (root / MANIFEST).read_text(encoding="utf-8").splitlines()
    if MANIFEST not in names or len(names) != len(set(names)):
        raise ValueError("Invalid release manifest (missing manifest or duplicate file)")
    for name in names:
        path = root / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Missing or linked release file: {name}")
        if root not in path.parents or Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"Invalid release path: {name}")
    return names


SAMPLE_BANK = {
    "user/_SAMPLE_profile.md": """---
title: 用户档案（示例）
tags: [profile, persona]
category: user
confidence: medium
verified_at: 1970-01-01
hits: 0
status: active
source: "模板示例"
conflicts: []
---

# 用户档案（示例）

> 本文件只含身份、角色与偏好。技术环境细节放 knowledge/agent-environment.md。

## 身份
- 姓名：（你的名字）
- 单位：（你的单位）
- 岗位：（你的岗位）

## 沟通偏好
- 中文 / 英文
- 简洁、结构化
""",
    "projects/_SAMPLE_project.md": """---
title: 项目上下文（示例）
tags: [project, sample]
category: projects
confidence: medium
verified_at: 1970-01-01
hits: 0
status: active
source: "模板示例"
conflicts: []
---

# 项目（示例）

## 概述
（项目目标、范围）

## 关键信息
- （依赖、地址、约束）
""",
    "knowledge/_SAMPLE_topic.md": """---
title: 知识主题（示例）
tags: [knowledge, sample]
category: knowledge
confidence: medium
verified_at: 1970-01-01
hits: 0
status: active
source: "模板示例"
conflicts: []
---

# 知识主题（示例）

## 内容
（方法论、工具链、领域知识）
""",
    "lessons/failures/_SAMPLE.md": """---
title: "踩坑示例：xxx 报错"
tags: [tool, sample]
category: failures
confidence: high
verified_at: 1970-01-01
hits: 0
status: active
source: "模板示例"
conflicts: []
---

# 踩坑记录

## 现象
（报错信息、失败表现）

## 根因
（为什么失败）

## 解决
（怎么修好的）
""",
    "lessons/corrections/_SAMPLE.md": """---
title: "纠正示例：错误理解 xxx"
tags: [sample]
category: corrections
confidence: high
verified_at: 1970-01-01
hits: 0
status: active
source: "模板示例"
conflicts: []
---

# 被纠正的教训

## 原错误理解
（我之前理解成什么）

## 正确理解
（实际应该是什么）
""",
    "lessons/patterns/.gitkeep": "",
    "CANDIDATES.md": """# Skill 候选清单（CANDIDATES）

> 由 consolidate.py 从 patterns.md 提炼，或人工登记。
> 满 5 条时提醒用户审核，走 skill_manage 升级流程。

| # | 模式 | 出现次数 | 建议 skill | 状态 |
|---|------|---------|-----------|------|
""",
}

INSTALL_MD = """# AgentMemory 安装

在解压目录运行以下命令。需要 Git 和 Python。

```sh
python scripts/install.py --agent none
python scripts/memory_tool.py health
```

使用 Agent 时，把 `none` 换成 `pi`、`claude`、`codebuddy`、`codex`、`dsh` 或
`antigravity` 注册技能。默认设备名取本机主机名，可在 `config.json` 的 `device.name`
中指定稳定的名称。空库即可使用，示例文件位于 `bank/`。详见 `README_AI.md`。
"""


def build_zip(out_dir):
    names = release_files(ROOT)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.date.today().strftime("%Y%m%d")
    output = out_dir / f"AgentMemory-Template-v{VERSION}-{stamp}.zip"
    with tempfile.NamedTemporaryFile(dir=out_dir, suffix=".tmp", delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with zipfile.ZipFile(tmp, "w") as archive:
            def add(name, content):
                info = zipfile.ZipInfo(name)  # Fixed timestamp and permissions.
                info.create_system = 3
                info.external_attr = (0o100755 if name == "hooks/pre-commit" else 0o100644) << 16
                archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED)

            for name in names:
                add(name, (ROOT / name).read_bytes())
            add("config.json", (ROOT / "config.example.json").read_bytes())
            add("INSTALL.md", INSTALL_MD)
            for name, content in SAMPLE_BANK.items():
                add("bank/" + name, content)
        os.replace(tmp, output)
    finally:
        if tmp.exists():
            tmp.unlink()
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=ROOT / "dist")
    print(build_zip(parser.parse_args().out))

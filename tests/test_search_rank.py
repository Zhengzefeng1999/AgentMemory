#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检索排序回归测试（2026-10-19 重写检索打分后的防回退网）。

覆盖重写前实测到的问题：
  ① 多词不连续查询零结果（"同步 频率" 类）——旧实现 FTS 整串当 AND
  ② 2 字中文词零结果——trigram 分词对 2 字无效
  ③ 自然语言整句零结果
  ④ 覆盖率优先：命中更多查询词的条目应排在最前
  ⑤ 检索命中应计访问次数（此前只有 get 计数，排序用的 hits 恒为 0）

测试条目统一带 `排序回归` 标记，结束后物理删除 + 重建索引，不污染真实库。
"""
import json
from contextlib import redirect_stdout
from io import StringIO
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "scripts", "memory_tool.py")
BANK = os.path.join(ROOT, "bank")
MARK = "排序回归"

PASS = 0
FAIL = 0


def run(*args):
    r = subprocess.run([sys.executable, TOOL, *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return r.returncode, r.stdout, r.stderr


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def search(q, limit=10, tag=None):
    extra = ["--tag", tag] if tag is not None else []
    rc, out, err = run("search", q, "--json", "--limit", str(limit), *extra)
    if rc:
        raise RuntimeError(err or out)
    return json.loads(out)


def add(title, body, *extra):
    rc, out, err = run("capture", "--title", title, "--body", body, "--category", "knowledge",
                       "--type", "fact", "--confidence", "high", *extra)
    if rc:
        raise RuntimeError(err or out)


def cleanup():
    import glob
    n = 0
    for fp in glob.glob(os.path.join(BANK, "**", "*.md"), recursive=True):
        try:
            with open(fp, encoding="utf-8") as f:
                head = f.read(400)
        except Exception:
            continue
        if MARK in head:
            os.remove(fp)
            n += 1
    run("search", "warm")     # 触发索引重建入口
    from importlib import util
    spec = util.spec_from_file_location("mt", TOOL)
    mt = util.module_from_spec(spec)
    spec.loader.exec_module(mt)
    mt.rebuild_index(verbose=False)
    return n


def main():
    print("===== 检索排序回归 =====")
    add(f"{MARK}河湖断面排频计算规程",
        f"{MARK}标签：本条同时包含『断面』与『排频』两个词，是双词查询的期望第一。")
    add(f"{MARK}断面观测记录整理",
        f"{MARK}标签：本条只含『断面』一个词，用于验证覆盖率排序。")
    add(f"{MARK}完全无关的条目",
        f"{MARK}标签：本条只讲 Python 脚本打包，不含任何水文词。")

    # ① 多词不连续（旧实现零结果）
    r = search("断面 排频")
    check("多词不连续查询有结果", len(r) > 0, f"got {len(r)}")
    check("多词查询：双词覆盖条目排第一",
          bool(r) and MARK in r[0]["title"] and "排频" in r[0]["title"], f"top={r[0]['title'] if r else None}")

    # ② 2 字中文词（trigram 失效，靠 LIKE 兜底）
    r = search("排频")
    check("2 字中文词有结果", any("排频" in it["title"] for it in r), f"got {len(r)}")

    # ③ 自然语言整句
    r = search("河湖断面排频怎么做")
    check("自然语言整句有结果", len(r) > 0, f"got {len(r)}")
    check("整句查询：相关条目进前 3",
          any("排频" in it["title"] for it in r[:3]), f"top3={[x['title'] for x in r[:3]]}")

    # No contiguous three-character substring is shared with the relevant entry.
    r = search("断面怎么做排频")
    check("整句中的两个分散短词召回正确条目", bool(r) and "排频" in r[0]["title"], str(r[:1]))
    add(f"{MARK}灰度发布作业手册", "灰度发布作业手册")
    r = search("本月灰度发布的预算由哪位主管审批")
    check("同一主题但没有回答的问题不算强匹配", not r or r[0]["score"] < 50, str(r[:1]))

    main_project_title = f"{MARK}主项目验收流程"
    add(main_project_title, "直属团队使用甲清单", "--tags", "project:alpha,release%")
    add(f"{MARK}移动项目验收流程", "移动团队使用乙清单", "--tags", "project:alpha-mobile,release-mobile")
    for tag in ("project:alpha", "  PROJECT:ALPHA  "):
        r = search("验收流程", tag=tag)
        check(f"按完整标签匹配 {tag!r}",
              [h["title"] for h in r] == [main_project_title], str(r))
    r = search("验收流程", tag="release%")
    check("标签中的百分号按字面匹配", [h["title"] for h in r] == [main_project_title], str(r))

    # ④ 覆盖率：只含单词的条目应排在双词条目之后
    r = search("断面 排频", limit=10)
    titles = [it["title"] for it in r]
    i_both = next((i for i, t in enumerate(titles) if "排频" in t), None)
    i_one = next((i for i, t in enumerate(titles) if "断面观测" in t), None)
    check("覆盖率排序：双词条目在单词条目之前",
          i_both is not None and (i_one is None or i_both < i_one),
          f"双词@{i_both} 单词@{i_one}")

    # A search impression must never count as a successful full-text open.
    before = {it["path"]: it for it in search("断面 排频")}
    after = {it["path"]: it for it in search("断面 排频")}
    common = before.keys() & after.keys()
    check("检索只累加 shown", bool(common) and all(
        after[p]["shown"] == before[p]["shown"] + 1 and
        after[p]["opened"] == before[p]["opened"] for p in common))

    # ⑥ 分页与无命中
    check("limit 生效", len(search("断面", limit=1)) <= 1)
    # 词法检索无法证明"库中无此记忆"，因此不强求空结果，但必须判为弱命中
    r = search("zzzz不存在的词zzzz")
    check("无意义长句不会被当成强匹配", not r or r[0]["score"] < 55,
          f"top={r[0]['score'] if r else None}")

    # ⑦ 适用边界字段（--applies）写入 frontmatter 并在检索结果中可见
    run("capture", "--title", f"{MARK}带适用边界的经验", "--body", f"{MARK}仅在 GBK 控制台成立",
        "--category", "knowledge", "--applies", "Windows GBK 控制台")
    r = search("带适用边界的经验")
    check("applies_to 出现在检索结果", bool(r) and r[0].get("applies_to") == "Windows GBK 控制台",
          f"got={r[0].get('applies_to') if r else None}")
    hits_before = sum(it["hits"] for it in search("断面 排频"))
    # ⑧ 索引重建不能把访问反馈（hits）清零
    import importlib.util as _iu
    spec = _iu.spec_from_file_location("mt_rebuild", TOOL)
    _mt = _iu.module_from_spec(spec)
    spec.loader.exec_module(_mt)
    import daemon
    all_cards = search("验收流程")
    mobile = next(h for h in all_cards if "移动项目" in h["title"])
    check("来源卡片按当前元数据重新检查完整标签",
          _mt.public_card(mobile["path"], mobile["id"], 0, 1, tag="project:alpha") is None)
    r = daemon._daemon_search("验收流程", tag=" PROJECT:ALPHA ")
    check("daemon 同样按完整标签匹配", [h["title"] for h in r] == [main_project_title])
    args = SimpleNamespace(query="验收流程", limit=10, category="knowledge", tag=" PROJECT:ALPHA ",
                           device="all", json=True, synthesize=False)
    output = StringIO()
    # Use an unfiltered response to check that the sandboxed CLI still enforces the tag locally.
    with patch.object(_mt, "_probe_confined", return_value=True), \
            patch.object(_mt, "daemon_call", return_value={"hits": all_cards}) as daemon_call, \
            redirect_stdout(output):
        _mt.cmd_search(args)
    payload = daemon_call.call_args.args[0]
    check("只读 CLI 向 daemon 传递过滤条件并在本地复核",
          payload["tag"] == args.tag and payload["category"] == args.category
          and [h["title"] for h in json.loads(output.getvalue())] == [main_project_title])
    _mt.rebuild_index(verbose=False)
    hits_after = sum(it["hits"] for it in search("断面 排频"))
    check("索引重建保留 hits", hits_after >= hits_before, f"{hits_before} → {hits_after}")

    n = cleanup()
    print(f"  清理测试条目 {n} 个，索引已重建")
    print(f"\n===== 结果: {PASS} 通过 / {FAIL} 失败 =====")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()

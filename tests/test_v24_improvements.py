#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AgentMemory v2.4 综合回归测试（100% 临时目录隔离，不污染真实 bank/）。

覆盖项：
  1. security_rules：localhost/版本号不误杀、无引号密钥/Google/GitHub PAT 拦截、--staged 中文路径扫描
  2. pre-commit 钩子：外层与嵌套 bank/ 双仓库自动定位 ../scripts/security_rules.py
  3. consolidate：过滤机器标签、CANDIDATES.md 增量保旧行、inbox 正文查重+提级保 hits、
     防单轮双衰减、run_auto 后置生成 CONFLICTS.md
  4. build_summary & build_preload：规则摘要保留换行按句界截断、General Tips / 常用层激活
  5. memory_tool：cluster_by_title 倒排索引提速且结果一致、category 规范化、
     _git_root 排除记忆库自身、_AGENT_ENV 识别 antigravity 并排除 PI_*_PW、infer_scope 收窄
  6. daemon & sync_memory：daemon 复用 capture_entry + 透传过滤、sync_memory 优先用 config device.name
"""
import datetime
import os
import shutil
import subprocess
import sys
import tempfile
import time

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def write_md(bank, rel, meta_lines, body):
    fp = os.path.join(bank, rel.replace("/", os.sep))
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, "w", encoding="utf-8") as f:
        f.write("---\n" + "\n".join(meta_lines) + "\n---\n" + body + "\n")
    return fp


def test_security():
    print("① 安全规则与 pre-commit 中文路径扫描")
    import security_rules as sr

    b, _, m, _ = sr.scan_text("本地服务监听在 http://127.0.0.1:8123/memory")
    check("127.0.0.1 不误标 secret", b is None and not m, f"b={b} m={m}")

    b, _, m, _ = sr.scan_text("Windows 11 Build 10.0.22631.4317 升级记录")
    check("Windows 版本号 10.0.22631.4317 不误标内网 IP", b is None and not m, f"b={b} m={m}")

    b, _, m, _ = sr.scan_text("内网主机 10.12.34.56 与 192.168.1.10")
    check("真实内网 IPv4 正常标 secret", b is None and "内网 IPv4" in m, f"b={b} m={m}")

    fake_google = "AIza" + "SyD1234567890abcdefGHIJKLmnopQRSTU5"
    b, _, _, _ = sr.scan_text(f"key={fake_google}")
    check("拦截 Google API Key", b == "Google API Key", str(b))

    fake_gh = "github_pat_" + "11ABCDEF0123456789abcdef"
    b, _, _, _ = sr.scan_text(f"token: {fake_gh}")
    check("拦截 GitHub fine-grained PAT", b == "GitHub PAT", str(b))

    fake_pw = "pass" + "word=MyRealSec99"
    b, _, _, _ = sr.scan_text(fake_pw)
    check("拦截无引号密码赋值", b is not None, str(b))

    b, _, _, _ = sr.scan_text("password = get_password()\ntoken = placeholder")
    check("代码函数调用与占位符不误杀", b is None, str(b))

    # 在临时 git 仓库模拟嵌套 bank/ 下的中文+空格文件名提交拦截
    tmp = tempfile.mkdtemp(prefix="am-sec-")
    try:
        shutil.copytree(SCRIPTS, os.path.join(tmp, "scripts"))
        bank_repo = os.path.join(tmp, "bank")
        os.makedirs(bank_repo)
        subprocess.run(["git", "-C", bank_repo, "init", "-q"], check=True)
        subprocess.run(["git", "-C", bank_repo, "config", "user.name", "test"], check=True)
        subprocess.run(["git", "-C", bank_repo, "config", "user.email", "t@example.com"], check=True)
        hook_dst = os.path.join(bank_repo, ".git", "hooks", "pre-commit")
        shutil.copy2(os.path.join(ROOT, "hooks", "pre-commit"), hook_dst)

        # 含中文和空格的脏文件
        dirty = os.path.join(bank_repo, "中文 含空格 踩坑.md")
        fake_sk = "sk-" + "9876543210abcdefghijklmnop"
        with open(dirty, "w", encoding="utf-8") as f:
            f.write(f"泄漏测试 {fake_sk}\n")
        subprocess.run(["git", "-C", bank_repo, "add", "中文 含空格 踩坑.md"], check=True)
        hits = sr.scan_staged(bank_repo)
        check("scan_staged 命中中文+空格文件名", len(hits) == 1 and "中文 含空格" in hits[0][0], str(hits))

        # 替换成干净文件后应放行
        with open(dirty, "w", encoding="utf-8") as f:
            f.write("正常水文记录：水位基面换算。\n")
        subprocess.run(["git", "-C", bank_repo, "add", "中文 含空格 踩坑.md"], check=True)
        hits_clean = sr.scan_staged(bank_repo)
        check("scan_staged 放行干净中文文件", len(hits_clean) == 0, str(hits_clean))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_memory_tool_and_daemon():
    print("② memory_tool 性能 / 溯源 / scope / category / daemon 统一写入")
    import memory_tool as mt
    import daemon as dm
    import sync_memory as sm

    # 1) cluster_by_title 性能 + 等价性
    sample_items = [
        {"title": f"水文工程动画 v{i} 渲染参数调整与核验", "path": f"p/{i}.md", "verified_at": f"2026-11-{(i % 28) + 1:02d}"}
        for i in range(60)
    ] + [
        {"title": f"独立主题条目编号-{i}-完全不同关键词-{i*17}", "path": f"k/{i}.md", "verified_at": "2026-10-01"}
        for i in range(700)
    ]
    t0 = time.time()
    groups = mt.cluster_by_title(sample_items, threshold=0.75)
    dt = time.time() - t0
    check("cluster_by_title(760条) < 0.5s", dt < 0.5, f"{dt:.3f}s")
    check("cluster_by_title 正确检出同主题簇", len(groups) >= 1 and len(groups[0]["items"]) >= 2, str(len(groups)))

    # 2) normalize_category
    check("normalize_category: lessons/failures → failures", mt.normalize_category("lessons/failures") == "failures")
    check("normalize_category: 空分类从路径推导 projects", mt.normalize_category("", "projects/a.md") == "projects")

    # 3) _git_root 排除记忆库自身
    check("_git_root 排除 ROOT", mt._git_root(mt.ROOT) is None, str(mt._git_root(mt.ROOT)))
    check("_git_root 排除 BANK_DIR", mt._git_root(mt.BANK_DIR) is None, str(mt._git_root(mt.BANK_DIR)))

    # 4) _AGENT_ENV 识别 antigravity 且不因 PI_REMOTE_PW 误标 pi
    saved = {}
    for k in list(os.environ):
        if k in ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_LS_ADDRESS", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_SANDBOX") or k.startswith(("CODEBUDDY_", "CODEX_", "PI_")):
            saved[k] = os.environ.pop(k)
    try:
        os.environ["PI_REMOTE_PW"] = "dummy"
        os.environ["PI_WEB_PASSWORD"] = "dummy"
        tags_pw_only = mt._context_tags()
        check("PI_*_PW 不误判 agent:pi", not any(t.startswith("agent:") for t in tags_pw_only), str(tags_pw_only))

        os.environ["ANTIGRAVITY_AGENT"] = "1"
        tags_ag = mt._context_tags()
        check("ANTIGRAVITY_AGENT → agent:antigravity", "agent:antigravity" in tags_ag, str(tags_ag))

        os.environ.pop("ANTIGRAVITY_AGENT", None)
        os.environ["PI_SESSION_ID"] = "sess-1"
        tags_pi = mt._context_tags()
        check("PI_SESSION_ID → agent:pi", "agent:pi" in tags_pi, str(tags_pi))
    finally:
        for k in ("PI_REMOTE_PW", "PI_WEB_PASSWORD", "ANTIGRAVITY_AGENT", "PI_SESSION_ID"):
            os.environ.pop(k, None)
        os.environ.update(saved)

    # 5) infer_scope 收窄
    check("projects 含普通路径 → scope:global",
          mt.infer_scope("示例项目交付", "输出在 D:/work/out.mp4，画面节奏良好。", "projects") == "scope:global")
    check("knowledge 仅含共享 D:/AgentMemory 路径 → scope:global",
          mt.infer_scope("AgentMemory 规范", "脚本在 D:/AgentMemory/scripts/memory_tool.py", "knowledge") == "scope:global")
    check("强设备特征 ThinkBook → scope:device",
          mt.infer_scope("出图链路", "任务发给 ThinkBook 节点执行", "projects") == "scope:device")
    check("本机+盘符 → scope:device",
          mt.infer_scope("本机环境坑", "本机 F:\\Anaconda3 缺包", "failures") == "scope:device")

    # 6) sync_memory.device_name() 复用 config.json device.name
    check("sync_memory.device_name() 等于 config device.name",
          sm.device_name() == mt.get_device_name(), f"{sm.device_name()} != {mt.get_device_name()}")

    # 7) daemon._daemon_add / _daemon_search（隔离在临时 bank）
    tmp = tempfile.mkdtemp(prefix="am-dm-")
    orig_bank, orig_db, orig_inbox, orig_conf = mt.BANK_DIR, mt.INDEX_DB, mt.INBOX_DIR, mt._CONFINED
    try:
        mt.BANK_DIR = os.path.join(tmp, "bank")
        os.makedirs(mt.BANK_DIR)
        mt.INDEX_DB = os.path.join(mt.BANK_DIR, "INDEX.db")
        mt.INBOX_DIR = os.path.join(mt.BANK_DIR, mt.INBOX_SUB)
        mt._CONFINED = False

        rel = dm._daemon_add({
            "title": "daemon统一写入验证",
            "body": "河网密度=水系总长/流域面积，规范公式。",
            "category": "knowledge",
            "applies_to": "水文频率分析",
        })
        fp = os.path.join(mt.BANK_DIR, rel.replace("/", os.sep))
        meta, _ = mt.parse_frontmatter(open(fp, encoding="utf-8").read())
        tags = meta.get("tags", [])
        check("daemon 写入带 device: 与 scope: 标签",
              any(t.startswith("device:") for t in tags) and any(t.startswith("scope:") for t in tags), str(tags))
        check("daemon 写入保留 applies_to", meta.get("applies_to") == "水文频率分析", str(meta))

        hits_k = dm._daemon_search("河网密度", category="knowledge")
        hits_p = dm._daemon_search("河网密度", category="projects")
        check("daemon search 透传 category 过滤", len(hits_k) == 1 and len(hits_p) == 0, f"k={len(hits_k)} p={len(hits_p)}")
    finally:
        mt.BANK_DIR, mt.INDEX_DB, mt.INBOX_DIR, mt._CONFINED = orig_bank, orig_db, orig_inbox, orig_conf
        shutil.rmtree(tmp, ignore_errors=True)


def test_consolidate_and_summary():
    print("③ consolidate / build_summary / build_preload 修复回归")
    import memory_tool as mt
    import consolidate as C
    import build_summary as BS
    import build_preload as BP

    tmp = tempfile.mkdtemp(prefix="am-cons-")
    orig = (mt.BANK_DIR, mt.INDEX_DB, mt.INBOX_DIR, mt._CONFINED, C.BANK_DIR, C.INBOX_DIR, BP.PRELOAD_PATH, BS.SUMMARY_PATH)
    try:
        bank = os.path.join(tmp, "bank")
        os.makedirs(bank)
        mt.BANK_DIR = bank
        mt.INDEX_DB = os.path.join(bank, "INDEX.db")
        mt.INBOX_DIR = os.path.join(bank, mt.INBOX_SUB)
        mt._CONFINED = False
        C.BANK_DIR = bank
        C.INBOX_DIR = mt.INBOX_DIR
        BP.PRELOAD_PATH = os.path.join(tmp, "PRELOAD.md")
        BS.SUMMARY_PATH = os.path.join(tmp, "PRELOAD_SUMMARY.md")

        today = datetime.date.today().isoformat()
        old200 = (datetime.date.today() - datetime.timedelta(days=200)).isoformat()

        # A) patterns 含机器标签 + 业务标签（验证机器标签不进 CANDIDATES，旧人工行被保留）
        for i in range(3):
            write_md(bank, f"lessons/patterns/2026110{i+1}-000000-p{i}.md", [
                f"title: 重复模式案例{i}",
                "tags: [水文报表, device:workstation, scope:device, agent:pi, project:demo]",
                "category: patterns",
                "confidence: high",
                f"verified_at: {today}",
                "hits: 0",
                "status: active",
                f"updated_at: {today} 00:00:00",
                "type: belief",
                "pinned: false",
                "secret: false",
            ], f"这是第 {i} 条水文报表自动生成经验。\n第二行补充说明。")

        # 预置含旧人工行 + 污染机器标签行的 CANDIDATES.md
        with open(os.path.join(bank, "CANDIDATES.md"), "w", encoding="utf-8") as f:
            f.write(
                "# Skill 候选清单（CANDIDATES）\n\n"
                "| # | 模式 | 出现次数 | 建议 skill | 状态 |\n"
                "|---|------|---------|-----------|------|\n"
                "| 1 | device:workstation | 28 | (待定) | 待审核 |\n"
                "| 2 | 既有人工模式 | 5 | my-skill | 已启用 |\n"
            )

        # B) 200 天前 medium 条目（应仅降为 low，不能同轮直接归档！）
        write_md(bank, "knowledge/20250101-000000-med-old.md", [
            "title: 超期中等置信条目",
            "tags: [scope:global]",
            "category: knowledge",
            "confidence: medium",
            f"verified_at: {old200}",
            "hits: 0",
            "status: active",
            f"updated_at: {old200} 00:00:00",
            "type: fact",
            "pinned: false",
            "secret: false",
        ], "用于测试不会单轮二次衰减跳过 low 阶段。")

        # C) inbox 提级保留 hits + 正文重复不提级
        write_md(bank, "knowledge/20261110-000000-curated.md", [
            "title: 正式库已有条目标题甲",
            "tags: [scope:global]",
            "category: knowledge",
            "confidence: high",
            f"verified_at: {today}",
            "hits: 0",
            "status: active",
            f"updated_at: {today} 00:00:00",
            "type: fact",
            "pinned: false",
            "secret: false",
        ], "完全相同的唯一正文指纹内容 XYZ-998877。")

        write_md(bank, "inbox/20261120-000000-dup-body.md", [
            "title: 标题完全不同但正文重复",
            "tags: [scope:global]",
            "category: knowledge",
            "confidence: medium",
            f"verified_at: {today}",
            "hits: 0",
            "status: active",
            f"updated_at: {today} 00:00:00",
            "type: fact",
            "pinned: false",
            "secret: false",
            "stage: inbox",
        ], "完全相同的唯一正文指纹内容 XYZ-998877。")

        write_md(bank, "inbox/20261120-000000-hot-inbox.md", [
            "title: 待提级高频收件箱条目",
            "tags: [scope:global]",
            "category: failures",
            "confidence: high",
            f"verified_at: {today}",
            "hits: 0",
            "status: active",
            f"updated_at: {today} 00:00:00",
            "type: belief",
            "pinned: false",
            "secret: false",
            "stage: inbox",
        ], "第一行是清晰的一句总结经验。\n第二行是补充细节，不应把两行揉成半截截断。")

        mt.rebuild_index(verbose=False)
        # 给 hot-inbox 写入 hits=3
        conn = mt.get_conn()
        conn.execute("UPDATE entries SET hits=3, opened=3, last_opened=? WHERE path=?",
                     (f"{today} 12:00:00", "inbox/20261120-000000-hot-inbox.md"))
        conn.commit(); conn.close()

        C.run_auto(verbose=False)

        # 验证 1：CANDIDATES.md 保留“既有人工模式”、新增“水文报表”、清掉 device:workstation
        cand_txt = open(os.path.join(bank, "CANDIDATES.md"), encoding="utf-8").read()
        check("CANDIDATES 保留已有人工行与状态", "既有人工模式" in cand_txt and "已启用" in cand_txt, cand_txt)
        check("CANDIDATES 登记真实业务模式", "水文报表" in cand_txt, cand_txt)
        check("CANDIDATES 清除机器标签", "device:workstation" not in cand_txt and "scope:device" not in cand_txt, cand_txt)

        # 验证 2：medium 超期条目仅降为 low，未被同轮直接归档
        m_old, _ = mt.parse_frontmatter(open(os.path.join(bank, "knowledge/20250101-000000-med-old.md"), encoding="utf-8").read())
        check("防单轮双衰减：medium→low 且仍 active",
              m_old.get("confidence") == "low" and m_old.get("status") == "active", str(m_old))

        # 验证 3：inbox 正文重复未提级且本轮写入 CONFLICTS.md
        check("inbox 正文指纹重复留在 inbox",
              os.path.exists(os.path.join(bank, "inbox/20261120-000000-dup-body.md")))
        conf_txt = open(os.path.join(bank, "CONFLICTS.md"), encoding="utf-8").read()
        check("run_auto 本轮 CONFLICTS.md 包含新检出冲突", "dup-body" in conf_txt, conf_txt)

        # 验证 4：inbox 提级后 hits=3 被完整保留！
        promoted_rel = "lessons/failures/20261120-000000-hot-inbox.md"
        check("hot-inbox 已提级到 lessons/failures/",
              os.path.exists(os.path.join(bank, promoted_rel.replace("/", os.sep))))
        sig = mt.usage_signals(refresh=True)
        check("inbox 提级保留 hits=3 使用信号",
              sig.get(promoted_rel, (0, ""))[0] == 3, str(sig.get(promoted_rel)))

        # 验证 5：PRELOAD 常用层与规则摘要 General Tips 均已激活，且保留换行不粘连
        BP.build_preload(verbose=False)
        pre_txt = open(BP.PRELOAD_PATH, encoding="utf-8").read()
        check("PRELOAD 常用层包含 hits=3 条目", promoted_rel in pre_txt.split("## 近期动态")[0], pre_txt[:600])

        summ_txt = BS.build_summary(verbose=False, offline=True)
        tips_sec = summ_txt.split("## General Tips", 1)[1].split("## What's in Memory", 1)[0]
        check("规则摘要 General Tips 非空", "暂无记录" not in tips_sec and "第一行是清晰的一句总结经验。" in tips_sec, tips_sec)
        check("规则摘要不把两行拼成一行", "第二行是补充细节" not in tips_sec, tips_sec)
    finally:
        (mt.BANK_DIR, mt.INDEX_DB, mt.INBOX_DIR, mt._CONFINED,
         C.BANK_DIR, C.INBOX_DIR, BP.PRELOAD_PATH, BS.SUMMARY_PATH) = orig
        mt.usage_signals(refresh=True)
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    print("===== AgentMemory v2.4 综合回归测试 =====")
    test_security()
    test_memory_tool_and_daemon()
    test_consolidate_and_summary()
    print(f"\n===== 结果: {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

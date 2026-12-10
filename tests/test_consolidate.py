#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""consolidate.py regression checks for evidence selection and maintenance writes."""
import datetime
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

# Windows GBK 控制台兼容
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import consolidate as maintenance  # noqa: E402
import memory_tool as memory  # noqa: E402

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


def make_entry(title, updated_at, secret=False, category="patterns"):
    meta = {"title": title, "updated_at": updated_at, "category": category, "tags": []}
    if secret:
        meta["secret"] = True
    return {"path": title, "rel": title, "meta": meta, "body": "正文-" + title}


print("===== test_consolidate: collect_recent 窗口过滤 =====")

today = datetime.date.today()
td = datetime.timedelta(days=1)
entries = [
    make_entry("今天更新", today.isoformat()),
    make_entry("3天前", (today - 3 * td).isoformat()),
    make_entry("正好7天前", (today - 7 * td).isoformat()),
    make_entry("8天前", (today - 8 * td).isoformat()),
    make_entry("30天前", (today - 30 * td).isoformat()),
    make_entry("无日期", ""),
    make_entry("坏日期", "not-a-date"),
    make_entry("secret今天", today.isoformat(), secret=True),
    make_entry("secret8天前", (today - 8 * td).isoformat(), secret=True),
]

recent = maintenance.collect_recent(entries, window_days=7)
titles = [r["title"] for r in recent]

check("窗口内条目全部入选", {"今天更新", "3天前", "正好7天前"} <= set(titles), str(titles))
check("窗口外条目被排除", "8天前" not in titles and "30天前" not in titles, str(titles))
check("无日期条目被排除", "无日期" not in titles, str(titles))
check("坏日期条目被排除", "坏日期" not in titles, str(titles))
check("secret 条目永远被排除", "secret今天" not in titles and "secret8天前" not in titles, str(titles))
check("按更新时间新→旧排序", [r["updated_at"] for r in recent] == sorted([r["updated_at"] for r in recent], reverse=True), str([r["updated_at"] for r in recent]))
check("自定义窗口天数生效", set(t["title"] for t in maintenance.collect_recent(entries, window_days=30)) >= {"30天前"}, "")


def check_maintenance_writes(bank):
    old_date = (today - 220 * td).isoformat()

    def put(rel, title, updated_at=old_date, confidence="medium"):
        path = bank / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = {"title": title, "category": "knowledge", "status": "active",
                "verified_at": old_date, "updated_at": updated_at, "confidence": confidence}
        path.write_text(memory.build_frontmatter(meta, title), encoding="utf-8")

    def meta(rel):
        return memory.parse_frontmatter((bank / rel).read_text(encoding="utf-8"))[0]

    old = "knowledge/old.md"
    opened = "knowledge/opened.md"
    fresh = "knowledge/fresh.md"
    legacy = "knowledge/legacy.md"
    cold = "knowledge/cold.md"
    put(old, "Riverratingtable superseded")
    put(opened, "Topology diagrams")
    put(fresh, "Recent inspection", updated_at=today.isoformat(), confidence="low")
    put(legacy, "Inspectionprotocol superseded", updated_at="", confidence="low")
    put(cold, "Unused work order")
    memory.rebuild_index(verbose=False)

    apply_decay = maintenance.apply_decay
    find_stale = maintenance.find_stale

    def correct_before_decay(candidates, verbose):
        memory.capture_entry("Riverratingtable verified", category="knowledge", stage="curated", supersedes=old)
        memory.read_local_entry(opened)
        return apply_decay(candidates, verbose)

    def correct_after_legacy_selection(entries):
        candidates = find_stale(entries)
        assert any(e["rel"] == legacy for e in candidates)
        memory.capture_entry("Inspectionprotocol verified", category="knowledge", stage="curated", supersedes=legacy)
        return candidates

    with patch.object(maintenance, "apply_decay", side_effect=correct_before_decay), \
         patch.object(maintenance, "find_stale", side_effect=correct_after_legacy_selection):
        maintenance.run_auto(verbose=False)
    check("更正在衰减写回前完成时保留失效状态和后继", meta(old)["status"] == "invalidated" and bool(meta(old)["superseded_by"]))
    hits = memory.search_items("Riverratingtable", bump_hits=False)
    check("整理后可检索新结论且旧路径不再出现",
          bool(hits) and hits[0]["title"] == "Riverratingtable verified"
          and all(hit["path"] != old for hit in hits), str(hits))
    check("整理选中后有全文打开记录则保留置信度", meta(opened)["confidence"] == "medium")
    check("过期归档写回前完成的更正仍保持失效", meta(legacy)["status"] == "invalidated")
    check("近期编辑保护低置信度条目", meta(fresh)["status"] == "active")
    check("未发生变化的冷条目实际衰减", meta(cold)["confidence"] == "low")

    inbox = "inbox/withdrawn.md"
    put(inbox, "Recent equipment note", updated_at=today.isoformat())
    snapshots = maintenance.collect_entries()
    memory.mutate_entry(inbox, {"status": "invalidated"})
    maintenance.promote_inbox(snapshots, verbose=False)
    check("整理扫描后失效的收件箱条目保留原位置", (bank / inbox).exists())


with tempfile.TemporaryDirectory(prefix="am-maintenance-test-") as tmp:
    bank = Path(tmp) / "bank"
    with patch.multiple(memory, BANK_DIR=str(bank), INDEX_DB=str(bank / "INDEX.db"), _CONFINED=False), \
         patch.object(maintenance, "BANK_DIR", str(bank)), \
         patch.object(maintenance, "stale_thresholds", return_value=(90, 60)):
        check_maintenance_writes(bank)

print(f"\n===== 结果: {PASS} 通过 / {FAIL} 失败 =====")
sys.exit(1 if FAIL else 0)

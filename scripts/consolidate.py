#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AgentMemory consolidate — 记忆整理/淘汰/提炼工具 v2（每周后台，冷路径）

v2 新增（ADR-0002/0003/0005）:
  - 双信号衰减:    >90天未更新 且 >60天未读取 → confidence 降级 → 归档
  - 敏感补扫②:    近7天新增条目 LLM/规则补扫，命中自动标 secret
  - 类型复查:      LLM 检查近7天条目的 type 推断是否合理（只提示不改）
  - 冲突卡:        LLM 语义冲突检测 → 写 bank/CONFLICTS.md 决策单
  - SKILL 草稿:    CANDIDATES 命中 → LLM 生成 candidates/<name>/SKILL.md 草稿（Q11）

用法:
  python scripts/consolidate.py --mode auto    # 规则整理（零 LLM，每周跑）
  python scripts/consolidate.py --mode llm     # 规则 + DeepSeek 跨条目提炼/补扫/复查/草稿
  python scripts/consolidate.py --report       # 仅输出健康报告
"""
import argparse
import datetime
import json
import os
import re
from contextlib import closing
from pathlib import Path
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BANK_DIR = os.path.join(ROOT, "bank")
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)

from memory_tool import (  # noqa: E402
    BANK_DIR, INBOX_DIR, _body_hash, _move_inbox_to_curated, _refuse_write, _utf8, _write_markdown, all_entry_files,
    index_file, refresh_existing_preload, model_sources,
    apply_usage_signals, entry_rel_path, get_conn, init_schema, is_inbox,
    load_config, now_str, parse_frontmatter, read_entry_snapshot, rebuild_index,
    resolve_entry_path, title_similarity, usage_signals,
)
from security_rules import scan_text  # noqa: E402

# 机器溯源/维度标签前缀：不参与 Skill 候选模式统计
_MACHINE_TAG_PREFIXES = ("device:", "scope:", "agent:", "project:")


def _is_machine_tag(tag):
    return str(tag or "").strip().lower().startswith(_MACHINE_TAG_PREFIXES)

# 双信号参数（ADR-0003）
# 由 config.json 的 consolidate.stale_*_days 覆盖；缺省时用这里的兜底值。
_DEFAULT_STALE_UPDATED = 90   # 未更新阈值
_DEFAULT_STALE_READ = 60      # 未读取阈值


def _load_env():
    """读取 .env 中的 key"""
    env = {}
    p = os.path.join(ROOT, ".env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


# ---- 规则整理（零 LLM） ----

def collect_entries():
    entries = []
    # Lifecycle selection uses recorded opens from SQLite. Keep the disk metadata
    # as well so a write can detect edits since this scan.
    signals = usage_signals(refresh=True)
    for fp in all_entry_files():
        try:
            stored, body = parse_frontmatter(Path(fp).read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # A concurrent writer may have moved the entry.
        rel = entry_rel_path(fp)
        meta = apply_usage_signals(stored.copy(), rel, signals)
        entries.append({"path": fp, "rel": rel, "meta": meta, "body": body, "stored_meta": stored})
    return entries


def _read_unchanged(entry):
    try:
        meta, body = parse_frontmatter(Path(entry["path"]).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if meta == entry["stored_meta"] and body == entry["body"]:
        return meta, body
    return None


def _update_if_current(conn, entry, changes, *, check_opens=False):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _read_unchanged(entry)
        if current is None:
            return False
        if check_opens:
            signal = conn.execute("SELECT opened, last_opened FROM entries WHERE path=?",
                                  (entry["rel"],)).fetchone() or (0, "")
            snapshot = entry["meta"]
            if signal != (snapshot["hits"], snapshot["last_accessed"]):
                return False
        meta, body = current
        meta.update(changes, updated_at=now_str())
        _write_markdown(entry["path"], meta, body)
        index_file(conn, entry["path"], meta, body)
    return True


def find_duplicates(entries):
    """重复检测（v2.2 三路）：① title+tags 完全相同（原有）② frontmatter conflicts 非空
    ③ active 条目标题 2-gram 相似 ≥0.9（近同名）。返回 {组键: [条目]}。"""
    groups = {}
    # ① 完全相同 title+tags（v2.2 修复：仅 active——已归档/已收编的历史对不再重复报告，
    #    否则每次 consolidate 都把已处理过的对写进 CONFLICTS.md 噪音累积）
    for e in entries:
        if e["meta"].get("status") != "active":
            continue
        title = e["meta"].get("title", "").strip().lower()
        tags = ",".join(sorted(e["meta"].get("tags", []))).lower()
        key = ("exact", title, tags)
        groups.setdefault(key, []).append(e)
    exact = {k: v for k, v in groups.items() if len(v) > 1}
    # ② conflicts 字段非空 → 逐条成组（等 consolidate/LLM 或人工复核）
    flagged = {}
    for e in entries:
        cf = e["meta"].get("conflicts")
        paths = [p for p in (cf if isinstance(cf, list) else [cf] if isinstance(cf, str) and cf else []) if p]
        if paths and e["meta"].get("status") == "active":
            flagged[("conflicts", e["rel"])] = [e]
    # ③ 近同名（2-gram ≥0.9，仅 active，避免把已收编的 invalidated 再报一遍）
    active = [e for e in entries if e["meta"].get("status") == "active"]
    near = {}
    used = set()
    for i, a in enumerate(active):
        if a["rel"] in used:
            continue
        grp = [a]
        for b in active[i + 1:]:
            if b["rel"] in used:
                continue
            if title_similarity(a["meta"].get("title", ""), b["meta"].get("title", "")) >= 0.9:
                grp.append(b)
                used.add(b["rel"])
        if len(grp) > 1:
            used.add(a["rel"])
            near[("near", a["meta"].get("title", "")[:40])] = grp
    out = {}
    out.update(exact)
    out.update(near)
    out.update(flagged)
    return out

def write_conflicts_md(dups, verbose=True):
    """生成 bank/CONFLICTS.md 当前待办快照（整篇重写，幂等）。

    旧版每次运行追加一段带日期的内容 → 实测累积 27 段 / 1472 行，同一批待办重复 27 次；
    且多设备各跑一次 consolidate 就改同一处，必然产生 git 冲突（2026-10-19 实测卡住同步）。
    本文件是派生数据 → 改成每次重写 + 不入库（见 bank/.gitignore）。
    """
    path = os.path.join(BANK_DIR, "CONFLICTS.md")
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "# 待办冲突清单（CONFLICTS）\n",
        "\n> 由 `consolidate auto` 整篇重写（幂等）；派生数据，不入 git。\n",
        f"> 最后生成：{now}\n",
        "\n## 规则级重复 / 待复核项\n\n",
    ]
    n_groups = 0
    for k, v in sorted(dups.items(), key=lambda kv: (str(kv[0][0]), str(kv[0]))):
        if k[0] == "conflicts":
            lines.append(f"- **待复核 conflicts**：{v[0]['meta'].get('title', '')[:40]} ({v[0]['rel']})\n")
            n_groups += 1
        else:
            titles = "、".join(e["meta"].get("title", "")[:24] for e in v)
            lines.append(f"- **{'完全同名' if k[0] == 'exact' else '近同名'}重复 {len(v)} 条**：{titles}\n")
            for e in v:
                lines.append(f"  - {e['rel']}（验证={e['meta'].get('verified_at','')}）\n")
            n_groups += 1
    if n_groups == 0:
        lines.append("- 未发现规则级重复（语义冲突仍需 llm 模式复核）\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(lines))
    if verbose:
        print(f"  待办清单已重写 → bank/CONFLICTS.md（{n_groups} 组，幂等）")
    return n_groups


def _promote_linked_corrections(entries):
    """Repair pre-upgrade chains already linked from a shared, invalidated entry."""
    promoted = 0
    roots = [entry for entry in entries if not is_inbox(entry["rel"])
             and entry["meta"].get("status") == "invalidated"
             and entry["meta"].get("superseded_by")]
    if not roots:
        return promoted
    with closing(get_conn()) as conn:
        init_schema(conn)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for root in roots:
                current = _read_unchanged(root)
                if current is None:
                    continue
                ref = current[0]["superseded_by"]
                chain = {}
                while ref:
                    rel = resolve_entry_path(conn, ref)
                    if not rel or rel == root["rel"] or rel in chain:
                        break
                    if not is_inbox(rel):
                        ref = None
                        break
                    successor = read_entry_snapshot(rel)
                    if successor is None:
                        break
                    meta, body, _ = successor
                    chain[rel] = (meta, body)
                    ref = meta.get("superseded_by")
                if ref:
                    continue
                for rel, (meta, body) in reversed(list(chain.items())):
                    try:
                        _move_inbox_to_curated(conn, rel, meta, body)
                    except FileExistsError:
                        break
                    promoted += 1
    return promoted


def promote_inbox(entries, verbose=True):
    """收件箱提级：把 bank/inbox/ 下已消化的条目移进正式分类目录。

    这是「ad-hoc 通道」的出口（借鉴 Codex 的 extensions/ad_hoc/notes → Phase2 吸收）：
    agent 自动捕获先落 inbox，只有经过 consolidate 这一道才进 curated 层。

    去重规则（零 LLM，热路径语义）：
      - 正文指纹与 curated 条目完全相同 → 不提级，记入 conflicts 并计为 duplicate（不做 destructive 覆盖）
      - 标题与 curated 条目 2-gram 相似 ≥0.9 → **不提级**，写 conflicts 指过去，
        留给人工 --supersedes 或 llm 模式裁决（避免多版本并存继续累积）
      - 其余 → 移进对应 category 目录，stage 标记移除，并迁移 INDEX.db 中的 uid/path
        以保留 inbox 期间累计的 hits/last_accessed 使用信号
    """
    repaired = _promote_linked_corrections(entries) if any(is_inbox(e["rel"]) for e in entries) else 0
    if repaired:
        entries = collect_entries()
    curated = [e for e in entries if not is_inbox(e["rel"]) and e["meta"].get("status") == "active"]
    curated_hashes = {}
    for entry in curated:
        if entry["body"].strip():
            curated_hashes.setdefault(_body_hash(entry["body"]), []).append(entry)
    stats = {"promoted": repaired, "duplicate": 0, "conflict": 0}
    inbox = [e for e in entries if is_inbox(e["rel"])]
    if not inbox:
        if repaired:
            refresh_existing_preload()
        return stats

    with closing(get_conn()) as conn:
        init_schema(conn)
        for entry in inbox:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    meta, body = parse_frontmatter(Path(entry["path"]).read_text(encoding="utf-8"))
                except FileNotFoundError:
                    continue
                if meta.get("status") != "active":
                    continue
                bh = _body_hash(body) if body.strip() else ""
                duplicate = next((e for e in curated_hashes.get(bh, []) if _read_unchanged(e)), None)
                near = None
                if not duplicate:
                    near = next((e for e in curated
                                 if title_similarity(meta.get("title", ""), e["meta"].get("title", "")) >= 0.9
                                 and _read_unchanged(e)), None)
                other = duplicate or near
                if other:
                    conflicts = list(meta.get("conflicts") or [])
                    if other["rel"] not in conflicts:
                        meta["conflicts"] = conflicts + [other["rel"]]
                        _write_markdown(entry["path"], meta, body)
                        index_file(conn, entry["path"], meta, body)
                    stats["duplicate" if duplicate else "conflict"] += 1
                    if verbose:
                        print(f"  [inbox 留观] {entry['rel']} ≈ {other['rel']}（未提级）")
                    continue
                try:
                    new_rel = _move_inbox_to_curated(conn, entry["rel"], meta, body)
                except FileExistsError:
                    stats["duplicate"] += 1
                    continue
                path = Path(BANK_DIR, new_rel)
                stored, moved_body = parse_frontmatter(path.read_text(encoding="utf-8"))
            moved = {"path": path, "rel": new_rel, "meta": stored, "body": moved_body, "stored_meta": stored}
            curated.append(moved)
            if bh:
                curated_hashes.setdefault(bh, []).append(moved)
            stats["promoted"] += 1
            if verbose:
                print(f"  [inbox→提级] {entry['rel']} → {new_rel}")
    if stats["promoted"]:
        refresh_existing_preload()
    if verbose and any(stats.values()):
        print(f"  收件箱: 提级 {stats['promoted']} / 近同名留观 {stats['conflict']} / 重复跳过 {stats['duplicate']}")
    return stats


def stale_thresholds():
    """从 config.json 读双信号阈值（ADR-0003）。读不到时用兜底值。"""
    cfg = load_config().get("consolidate", {})
    try:
        u = int(cfg.get("stale_updated_days", _DEFAULT_STALE_UPDATED))
    except (TypeError, ValueError):
        u = _DEFAULT_STALE_UPDATED
    try:
        r = int(cfg.get("stale_read_days", _DEFAULT_STALE_READ))
    except (TypeError, ValueError):
        r = _DEFAULT_STALE_READ
    return u, r


def _days_since(value, today):
    try:
        return (today - datetime.date.fromisoformat(str(value or "")[:10])).days
    except ValueError:
        return None


def find_cold(entries, updated_days=None, read_days=None):
    """双信号冷条目（ADR-0003）：长期未更新 且 长期未读取。

    返回 [{entry, updated_ago, read_ago}]。
    """
    if updated_days is None or read_days is None:
        u_def, r_def = stale_thresholds()
        updated_days = u_def if updated_days is None else updated_days
        read_days = r_def if read_days is None else read_days
    today = datetime.date.today()
    cold = []
    for e in entries:
        meta = e["meta"]
        if meta.get("status") != "active" or meta.get("pinned"):
            continue  # pinned 永不衰减
        updated_ago = _days_since(meta.get("updated_at"), today)
        read_ago = _days_since(meta.get("last_accessed"), today)
        # 无读取记录视为从未读取（read_ago 为 None → 认为很旧）
        if updated_ago is not None and updated_ago > updated_days and (read_ago is None or read_ago > read_days):
            cold.append({"entry": e, "updated_ago": updated_ago, "read_ago": read_ago})
    return cold


def apply_decay(cold, verbose=True):
    """Apply the cold-entry transitions and return counts of changed and archived entries."""
    decayed = archived = 0
    if not cold:
        return decayed, archived
    next_confidence = {"high": "medium", "medium": "low"}
    with closing(get_conn()) as conn:
        init_schema(conn)
        for candidate in cold:
            entry = candidate["entry"]
            confidence = entry["meta"].get("confidence", "medium")
            changes = {"status": "archived"} if confidence == "low" else {
                "confidence": next_confidence.get(confidence, "low"),
            }
            if not _update_if_current(conn, entry, changes, check_opens=True):
                continue
            decayed += 1
            archived += confidence == "low"
            if verbose:
                action = "归档" if confidence == "low" else f"降级 {confidence}→{changes['confidence']}"
                print(f"  [{action}] {entry['rel']} （{candidate['updated_ago']}天未更新 / 读取{candidate['read_ago']}）")
    return decayed, archived


def find_stale(entries, months=6):
    """Legacy archival rule for old verification dates and unused, low-confidence entries."""
    today = datetime.date.today()
    updated_days, _ = stale_thresholds()
    stale = []
    for entry in entries:
        meta = entry["meta"]
        if meta.get("status") != "active" or meta.get("pinned") or meta.get("confidence") != "low":
            continue
        if int(meta.get("hits", 0)) > 0:
            continue
        updated_ago = _days_since(meta.get("updated_at"), today)
        verified_ago = _days_since(meta.get("verified_at"), today)
        if updated_ago is not None and updated_ago <= updated_days:
            continue
        if verified_ago is not None and verified_ago > months * 30:
            stale.append(entry)
    return stale


def count_patterns(entries):
    """统计活跃 patterns 分类中的模式出现次数（排除机器溯源标签）。"""
    counter = {}
    for e in entries:
        meta = e["meta"]
        if meta.get("status") != "active" or meta.get("category") != "patterns":
            continue
        for t in meta.get("tags", []):
            tag = str(t or "").strip()
            if not tag or _is_machine_tag(tag):
                continue
            counter[tag] = counter.get(tag, 0) + 1
    return counter


def update_candidates(patterns_counter, threshold=3):
    """Q11: 命中阈值模式 → CANDIDATES.md 登记（保留已有行、清除机器标签脏行）。返回新增候选 tag 列表。"""
    cand_path = os.path.join(BANK_DIR, "CANDIDATES.md")
    header = ["# Skill 候选清单（CANDIDATES）\n\n",
              "> 由 consolidate.py 从 patterns.md 提炼，或人工登记。\n",
              "> consolidate --mode llm 可自动生成 SKILL.md 草稿（candidates/ 目录），审阅后启用。\n\n",
              "| # | 模式 | 出现次数 | 建议 skill | 状态 |\n",
              "|---|------|---------|-----------|------|\n"]
    kept_rows = []
    seen_tags = set()
    dropped_machine = False
    if os.path.exists(cand_path):
        with open(cand_path, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^\|\s*\d+\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", line)
                if not m:
                    continue
                tag, cnt_s, skill_s, st_s = (g.strip() for g in m.groups())
                if _is_machine_tag(tag):
                    dropped_machine = True
                    continue
                seen_tags.add(tag.lower())
                # 同步刷新出现次数，保留人工编辑过的建议 skill 与状态
                cnt_out = patterns_counter.get(tag, cnt_s)
                kept_rows.append((tag, cnt_out, skill_s, st_s))
    new_tags = []
    for tag, cnt in sorted(patterns_counter.items(), key=lambda x: -x[1]):
        if cnt >= threshold and not _is_machine_tag(tag) and tag.lower() not in seen_tags:
            kept_rows.append((tag, cnt, "(待定)", "待审核"))
            seen_tags.add(tag.lower())
            new_tags.append(tag)
    if new_tags or dropped_machine:
        body_lines = [
            f"| {i} | {tag} | {cnt} | {skill_s} | {st_s} |\n"
            for i, (tag, cnt, skill_s, st_s) in enumerate(kept_rows, 1)
        ]
        with open(cand_path, "w", encoding="utf-8") as f:
            f.writelines(header + body_lines)
        if new_tags:
            print(f"  CANDIDATES.md 新增 {len(new_tags)} 条候选: {new_tags}")
        elif dropped_machine:
            print("  CANDIDATES.md 已清理机器溯源标签脏行")
    return new_tags


def run_auto(verbose=True):
    entries = collect_entries()
    cold = find_cold(entries)
    decayed_rels = {c["entry"]["rel"] for c in cold}
    decayed, archived_decay = apply_decay(cold, verbose)
    # Avoid a second lifecycle transition for the same entry in this pass.
    stale = [e for e in find_stale(entries) if e["rel"] not in decayed_rels]
    archived_old = 0
    if stale:
        with closing(get_conn()) as conn:
            init_schema(conn)
            archived_old = sum(_update_if_current(conn, entry, {"status": "archived"}, check_opens=True)
                               for entry in stale)

    if decayed or archived_old:
        entries = collect_entries()
    inbox_stats = promote_inbox(entries, verbose)
    rebuild_index(verbose=False)
    refresh_existing_preload()

    # 衰减/归档/提级全部落盘后再做重复检测与模式统计，保证 CONFLICTS.md 与 CANDIDATES.md 反映最新真相
    entries = collect_entries()
    dups = find_duplicates(entries)
    pats = count_patterns(entries)
    threshold = int(load_config().get("consolidate", {}).get("pattern_threshold", 3))
    new_cands = update_candidates(pats, threshold)
    write_conflicts_md(dups, verbose=verbose)

    if verbose:
        print("===== consolidate 规则整理结果 (v2) =====")
        print(f"  总条目      : {len(entries)}")
        print(f"  疑似重复    : {sum(len(v) for v in dups.values())} 条 / {len(dups)} 组")
        for k, v in dups.items():
            print(f"    [{k[0]}:{k[1][:30]}] → {len(v)} 条重复")
        print(f"  双信号冷条目: {len(cold)}（衰减: 降级 {decayed - archived_decay} / 归档 {archived_decay}）")
        print(f"  v1 过期归档  : {archived_old} 条")
        print(f"  模式统计    : {len(pats)} 个标签")
        print(f"  新增候选    : {new_cands}")
        print(f"  收件箱提级  : {inbox_stats['promoted']} 条")
    return {"dups": len(dups), "decayed": decayed, "archived": archived_decay + archived_old,
            "candidates": len(new_cands), "inbox_promoted": inbox_stats["promoted"]}


# ---- 安全网②：敏感补扫（ADR-0002 防线 2） ----

def run_security_rescan(verbose=True):
    """近 7 天新增条目规则补扫：命中 Mark 级自动标 secret（Block 级标 secret + 提示人工处理）。"""
    entries = collect_entries()
    today = datetime.date.today()
    changed = 0
    with closing(get_conn()) as conn:
        init_schema(conn)
        for e in entries:
            meta = e["meta"]
            if meta.get("secret"):
                continue
            u = str(meta.get("updated_at", ""))[:10]
            try:
                if u and (today - datetime.date.fromisoformat(u)).days > 7:
                    continue
            except ValueError:
                continue
            text = f"{meta.get('title', '')}\n{e['body']}"
            blocked, reason, marked, _ = scan_text(text)
            if (blocked or marked) and _update_if_current(conn, e, {"secret": True}):
                changed += 1
                if verbose:
                    print(f"  [补扫→secret] {e['rel']}  {reason or marked}")
    if changed:
        rebuild_index(verbose=False)
        refresh_existing_preload()
    if verbose:
        print(f"  敏感补扫：{changed} 条新标 secret")
    return changed


# ---- LLM 提炼 ----

def call_llm(api_key, base_url, model, prompt, max_tokens=2000):
    url = base_url.rstrip("/") + "/chat/completions"
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]
    except Exception as e:
        print(f"  [LLM 调用失败] {e}")
        return None


def collect_recent(entries, window_days=7):
    """筛选近 window_days 天内更新（updated_at）的非 secret 条目，按更新时间新→旧排序。"""
    cutoff = datetime.date.today() - datetime.timedelta(days=window_days)
    recent = []
    for e in entries:
        if e["meta"].get("secret"):
            continue
        u = e["meta"].get("updated_at", "")
        try:
            d = datetime.date.fromisoformat(u[:10]) if u else None
        except ValueError:
            d = None
        if d is None or d < cutoff:
            continue
        recent.append({"title": e["meta"].get("title", ""), "category": e["meta"].get("category", ""),
                       "type": e["meta"].get("type", ""), "body": e["body"][:500], "updated_at": u})
    return sorted(recent, key=lambda x: x["updated_at"], reverse=True)


def run_llm():
    cons_cfg = load_config()["consolidate"]
    cfg = cons_cfg["llm"]
    env = _load_env()
    api_key = env.get(cfg["env_key"], "")
    if not api_key or api_key.startswith("sk-在这里"):
        print("  ⚠️ 未配置 LLM key（.env 的 DEEPSEEK_API_KEY），跳过 LLM 相关步骤")
        return
    refs = ({"path": entry_rel_path(fp)} for fp in all_entry_files())
    entries = ({"meta": meta, "body": body} for _, meta, body in model_sources(refs))
    recent = collect_recent(entries, int(cons_cfg.get("llm_window_days", 7)))
    if len(recent) < 3:
        print("  条目太少，跳过 LLM 提炼")
        return

    # 综合 prompt：提炼 + 语义冲突 + 类型复查（一次调用三合一，省钱省时）
    prompt = (
        "你是记忆库整理助手。以下是近一周的 Agent 会话记忆条目（含 title/category/type/body）。\n"
        "请完成三件事：\n"
        "1) 【提炼】找出重复或高度重叠的条目；提炼 1-3 条跨条目的新洞察（方法论级别）。\n"
        "2) 【语义冲突】找出对同一主题持不同看法的条目对（这是 Q3 冲突检测的冷路径部分）。\n"
        "3) 【类型复查】检查每条 type(fact/belief/preference) 推断是否合理，只列出明显错误的。\n"
        "输出格式：\n"
        "## 重复清单\n...\n## 冲突清单（条目对 + 双方观点）\n...\n## 类型复查\n...\n## 新洞察\n...\n用中文。\n\n"
        + json.dumps(recent, ensure_ascii=False, indent=1)[:6000]
    )
    print("  调用 LLM 提炼/冲突检测/类型复查中...")
    result = call_llm(api_key, cfg["base_url"], cfg["model"], prompt)
    if result:
        stamp = datetime.date.today().isoformat().replace("-", "")
        out = os.path.join(BANK_DIR, "knowledge", f"insights-{stamp}.md")
        with open(out, "w", encoding="utf-8") as f:
            f.write(f"---\ntitle: 周度提炼 insights-{stamp}\ntags: [insights, weekly]\ncategory: knowledge\nconfidence: medium\nverified_at: {datetime.date.today().isoformat()}\nstatus: active\n---\n\n# 周度提炼 {stamp}\n\n" + result + "\n")
        print(f"  已写入: {entry_rel_path(out)}")
        # 冲突清单 → CONFLICTS.md 幂等替换 LLM 语义冲突段（跳过“无冲突/暂无”）
        seg = ""
        if "## 冲突清单" in result:
            seg = result.split("## 冲突清单", 1)[1]
            # 去掉标题余留括号说明行
            seg = seg.split("\n", 1)[1] if "\n" in seg else ""
            seg = seg.split("\n## ", 1)[0].strip()
        no_conflict = (not seg) or bool(re.fullmatch(r"[-*\s]*?(?:无|暂无|无冲突|未发现[^。\n]*)[。.]?", seg))
        if not no_conflict:
            conflicts_path = os.path.join(BANK_DIR, "CONFLICTS.md")
            marker = "\n## LLM 语义冲突（待你决策）\n"
            base_txt = ""
            if os.path.exists(conflicts_path):
                with open(conflicts_path, encoding="utf-8") as f:
                    base_txt = f.read()
                if marker in base_txt:
                    base_txt = base_txt.split(marker, 1)[0]
            with open(conflicts_path, "w", encoding="utf-8") as f:
                f.write(base_txt.rstrip() + "\n" + marker + f"\n> 提炼日期：{stamp}\n\n" + seg + "\n")
            print(f"  语义冲突已更新（幂等）: {entry_rel_path(conflicts_path)}（请审阅决策）")
        rebuild_index(verbose=False)

    # Q11: CANDIDATES → SKILL.md 草稿
    gen_drafts(api_key, cfg["base_url"], cfg["model"])


def gen_drafts(api_key, base_url, model, verbose=True):
    """Q11: CANDIDATES.md 中"待审核"的模式 → LLM 生成 candidates/<name>/SKILL.md 草稿。"""
    cand_path = os.path.join(BANK_DIR, "CANDIDATES.md")
    if not os.path.exists(cand_path):
        return
    # 收集 patterns 条目
    entries = collect_entries()
    patterns = [e for e in entries if e["meta"].get("category") == "patterns"]
    if not patterns:
        return
    candidates_dir = os.path.join(BANK_DIR, "candidates")
    os.makedirs(candidates_dir, exist_ok=True)
    # 从 CANDIDATES.md 提取已登记模式 tag
    tags = []
    with open(cand_path, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"\| \d+ \| ([^|]+) \|", line)
            if m:
                tags.append(m.group(1).strip())
    if not tags:
        return
    # 每个 tag 找相关 patterns 条目
    for tag in tags[:3]:  # 每轮最多 3 个，控制成本
        related = [e for e in patterns if tag in e["meta"].get("tags", [])]
        if not related:
            continue
        name = re.sub(r"[^\w\u4e00-\u9fff-]", "-", tag)
        draft_dir = os.path.join(candidates_dir, name)
        draft_path = os.path.join(draft_dir, "SKILL.md")
        if os.path.exists(draft_path):
            continue  # 已有草稿
        refs = ({"path": e["rel"]} for e in related)
        brief = [{"title": meta.get("title", ""), "body": body[:400]}
                 for _, meta, body in model_sources(refs)
                 if meta.get("category") == "patterns" and tag in (meta.get("tags") or [])][:5]
        if not brief:
            continue
        prompt = (
            f"基于以下 {len(brief)} 条模式记忆，为模式「{tag}」生成一份 SKILL.md 草稿。\n"
            "结构要求：## When to Use（何时使用）、## Procedure（步骤，编号列表）、## Pitfalls（常见坑）、## Verification（验证方法）。\n"
            "用中文。只输出 SKILL.md 正文，不要额外解释。\n\n"
            + json.dumps(brief, ensure_ascii=False, indent=1)[:4000]
        )
        draft = call_llm(api_key, base_url, model, prompt, max_tokens=1500)
        if draft:
            os.makedirs(draft_dir, exist_ok=True)
            with open(draft_path, "w", encoding="utf-8") as f:
                f.write(f"---\nname: {name}\ndescription: {tag} 模式自动化\n---\n\n" + draft + "\n")
            if verbose:
                print(f"  [草稿] {entry_rel_path(draft_path)}（审阅后可启用）")


def run_report():
    entries = collect_entries()
    conn = get_conn()
    init_schema(conn)
    total_hits = conn.execute("SELECT COALESCE(SUM(hits),0) FROM entries").fetchone()[0]
    active = conn.execute("SELECT COUNT(*) FROM entries WHERE status='active'").fetchone()[0]
    pinned = conn.execute("SELECT COUNT(*) FROM entries WHERE pinned=1").fetchone()[0]
    secret = conn.execute("SELECT COUNT(*) FROM entries WHERE secret=1").fetchone()[0]
    cold = find_cold(entries)
    conn.close()
    print("===== AgentMemory 记忆健康报告 (v2) =====")
    print(f"  总条目     : {len(entries)}")
    print(f"  活跃条目   : {active}")
    print(f"  钉住常驻   : {pinned} | 敏感标记 {secret}")
    print(f"  累计命中   : {total_hits}")
    print(f"  平均命中/条: {total_hits / max(len(entries), 1):.1f}")
    print(f"  双信号冷条目: {len(cold)}（建议 consolidate --mode auto 衰减）")
    if total_hits == 0:
        print("  ⚠️ 命中率为 0：检索可能未被触发，检查 pi 集成")


def refresh_summary(offline=True, verbose=True):
    """Refresh the local summary only from currently eligible evidence."""
    import build_summary
    summ_path = os.path.join(os.path.dirname(os.path.abspath(BANK_DIR)), "PRELOAD_SUMMARY.md")
    if offline:
        return build_summary.ensure_current_summary(summ_path)
    text = build_summary.build_summary(verbose=verbose, offline=False, path=summ_path)
    if text is None:
        return summ_path
    build_summary.write_summary(text, summ_path)
    if verbose:
        print(f"  摘要已写入: {summ_path}")
    return summ_path


def main():
    p = argparse.ArgumentParser(prog="consolidate")
    p.add_argument("--mode", choices=["auto", "llm"], default="auto")
    p.add_argument("--report", action="store_true")
    args = p.parse_args()
    _utf8("")
    if args.report:
        run_report()
        return 0
    if _refuse_write("consolidate"):
        return 1
    run_auto()
    if args.mode == "llm":
        run_security_rescan()
        run_llm()
    refresh_summary(offline=(args.mode != "llm"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

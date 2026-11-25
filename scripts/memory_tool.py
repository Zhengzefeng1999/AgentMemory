#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AgentMemory memory_tool — 记忆库读写检索工具 v2（纯 Python 标准库）

用法:
  add           添加记忆（支持极简降级: add "一句话"）
  capture       自动捕获（--auto 永不交互，agent 会话中调用）
  search        检索（本地 SQLite FTS，零 LLM token；--synthesize 综合回答）
  get           读取全文（secret 需 --force；同时刷新 last_accessed）
  update        更新条目（hits/status/confidence/type/pin/invalidate/supersede）
  archive       归档条目
  list          列出分类下条目
  health        记忆库健康报告
  consolidate   周整理入口（委托 scripts/consolidate.py，独立进程+超时防挂起）
  daemon        启动常驻本地服务（快速写入 + PRELOAD + 飞书桥）

v2 变更（见 docs/adr/）:
  - 条目类型 type: fact/belief/preference（Q4 自动推断，可覆盖）
  - 极简 add: 无参数时 title=首句、category/tags/type 自动推断（Q6）
  - capture --auto: 自动捕获，永不交互（Q2）
  - 写前敏感拦截: Block 拒绝 / Mark 自动标 secret（Q7 防线①）
  - 写入时本地相似度冲突检测（热路径零 LLM，Q3/Q5）
  - search --synthesize: LLM 综合回答 + 强制来源标注（Q8，冷路径）
  - get 刷新 last_accessed（Q9 双信号读取侧）

v2.1 变更:
  - 溯源标签: add/capture 自动附加 project:<git根目录> 与 agent:<来源>（纯本地 stat+env，零子进程，ADR-0005）
  - 更正流: capture/add --supersedes <旧条目id|path> 一步完成「写入新条目 + 旧条目标 invalidated+superseded_by」（ADR-0001 belief 演化路径）
  - consolidate 子命令: 从 memory_tool 同一入口跑周整理（auto=零LLM / llm=批量提炼），subprocess+timeout 永不挂起
"""
import argparse
import datetime
import json
import math
import os
import re
import sqlite3
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.json")
BANK_DIR = os.path.join(ROOT, "bank")
INDEX_DB = os.path.join(BANK_DIR, "INDEX.db")
# 受限沙箱（DSH workspace-write 等）里 bank/ 不可写：SQLite 建不出 INDEX.db-wal，
# 读写都改道——读走 immutable 只读连接，写交给沙箱外的常驻 daemon（2026-10-28）。
DAEMON_URL = os.environ.get("AGENTMEMORY_DAEMON_URL", "http://127.0.0.1:8123/memory")
DAEMON_TIMEOUT = float(os.environ.get("AGENTMEMORY_DAEMON_TIMEOUT", "10"))
_CONFINED = None   # None=未探测 / True=bank/ 不可写 / False=可写
SCRIPTS = os.path.join(ROOT, "scripts")
PRELOAD_PATH = os.path.join(ROOT, "PRELOAD.md")

sys.path.insert(0, SCRIPTS)
from security_rules import scan_text  # noqa: E402
from infer import infer_type, infer_category, infer_tags  # noqa: E402

CATEGORY_DIRS = {
    "user": ("user", "档案"),
    "projects": ("projects", "项目"),
    "knowledge": ("knowledge", "知识"),
    "failures": ("lessons/failures", "踩坑"),
    "corrections": ("lessons/corrections", "纠正"),
    "patterns": ("lessons/patterns", "模式"),
}

# ---- 基础 ----

def _utf8(s):
    """Windows GBK 控制台兼容输出"""
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    return s

def load_config():
    """读取 config.json；缺失/损坏时回退空配置（默认值生效），保证可移植性。"""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        print(f"⚠️ {CONFIG_PATH} 不是合法 JSON，已按默认配置运行")
        return {}

def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def slugify(title, maxlen=24):
    s = re.sub(r"[^\w\u4e00-\u9fff-]", "-", title.lower())
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:maxlen] or "untitled"

# ---- Frontmatter 解析 ----

def parse_frontmatter(text):
    """解析 --- yaml --- 头。返回 (meta dict, body str)。YAML 子集解析。

    注意：frontmatter 区域限制在文件前 200 行内寻找闭合 ---（v2 字段增多，
    不能再用 split(\n, 12) 截断——那会漏掉超长 frontmatter 的闭合行）。
    """
    meta, body = {}, ""
    if not text.startswith("---"):
        return meta, text
    lines = text.split("\n")
    end = None
    for i in range(1, min(len(lines), 200)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return meta, text
    fm = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1:])
    for line in fm.split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            k, v = k.strip(), v.strip()
            if v.startswith("[") and v.endswith("]"):
                meta[k] = [x.strip().strip('"\'') for x in v[1:-1].split(",") if x.strip()]
            elif v in ("true", "false"):
                meta[k] = v == "true"
            else:
                meta[k] = v.strip('"\'')
    return meta, body

def build_frontmatter(meta, body):
    out = ["---"]
    for k, v in meta.items():
        if isinstance(v, list):
            out.append(f"{k}: [{', '.join(str(x) for x in v)}]")
        elif isinstance(v, bool):
            out.append(f"{k}: {'true' if v else 'false'}")
        else:
            out.append(f"{k}: {v}")
    out.append("---")
    out.append(body.lstrip("\n"))
    return "\n".join(out) + "\n"

# ---- 文件与索引 ----

# ---- 收件箱（inbox）：agent 自动捕获的暂存区（借鉴 Codex 的 ad_hoc/notes 通道）----
# 背景（2026-11-13）：capture --auto 直接写进 curated 层（knowledge/lessons/...），等于把
# 「一次抽取」和「归并提炼」压成一步，噪声与多版本并存（health 报 20 组同主题多版本）都是
# 这么来的。Codex 的做法是：agent 只能往 extensions/ad_hoc/notes/ 追加，合并时才提级。
# 这里同理：capture 落 bank/inbox/（stage: inbox），consolidate 复查后才移进 curated 层。
INBOX_SUB = "inbox"
INBOX_DIR = os.path.join(BANK_DIR, INBOX_SUB)


def is_inbox(rel):
    """rel 是相对 bank/ 的路径。inbox 条目是原始捕获，不进 PRELOAD/摘要，但仍可检索。"""
    return str(rel or "").replace("\\", "/").startswith(INBOX_SUB + "/")


def all_entry_files(include_invalid=False):
    files = []
    for sub in (INBOX_SUB, "user", "projects", "knowledge", "lessons/failures", "lessons/corrections", "lessons/patterns"):
        d = os.path.join(BANK_DIR, sub)
        if os.path.isdir(d):
            for fn in sorted(os.listdir(d)):
                if fn.endswith(".md"):
                    files.append(os.path.join(d, fn))
    return files

def entry_rel_path(fp):
    return os.path.relpath(fp, BANK_DIR).replace("\\", "/")

# ---- 使用信号（hits / last_accessed）----
# ADR-0003 的双信号（更新 + 读取）真实数据只存在索引里：search/get 命中时只 UPDATE
# entries，从不回写 frontmatter（否则 600+ 文件反复改动、git 天天冲突）。因此任何
# 「按使用频率排序 / 衰减」的消费者都必须从这里取；直接 parse_frontmatter 拿到的是恒为 0
# 的死值（2026-11-13 实测：索引 417 条 hits>0，markdown 748 条 hits=0，导致 PRELOAD
# 的「常用层」永远为空、consolidate.find_cold 永远返回 0 条 —— ADR-0003 从未生效过）。
_USAGE_SIGNALS = None


def usage_signals(refresh=False):
    """从 INDEX.db 读 {rel_path: (hits, last_accessed)}。读不到时降级为空表并告警。"""
    global _USAGE_SIGNALS
    if _USAGE_SIGNALS is not None and not refresh:
        return _USAGE_SIGNALS
    out = {}
    try:
        conn = get_conn()
        for rel, hits, la in conn.execute(
                "SELECT path, COALESCE(hits, 0), COALESCE(last_accessed, '') FROM entries"):
            if rel:
                out[str(rel).replace("\\", "/")] = (int(hits or 0), str(la or ""))
        conn.close()
    except (sqlite3.Error, OSError) as exc:
        print(f"   ⚠️ 使用信号读取失败（本次按 0 处理）: {exc}")
    _USAGE_SIGNALS = out
    return out


def apply_usage_signals(meta, rel, signals=None):
    """把索引里的真实 hits/last_accessed 覆盖进 frontmatter meta（原地修改并返回）。"""
    sig = usage_signals() if signals is None else signals
    hit = sig.get(rel)
    if hit is None:
        return meta
    meta["hits"], la = hit
    if la:
        meta["last_accessed"] = la
    return meta

class _NullCursor:
    """只读降级下的写语句占位游标（读侧不受影响）。"""

    lastrowid = None
    rowcount = 0

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def fetchmany(self, *a):
        return []

    def __iter__(self):
        return iter(())


class _ReadOnlyConn:
    """只读连接包装：SELECT/WITH/PRAGMA 透传 immutable 连接，其余写语句降级为空操作。

    背景（2026-10-28）：agent 沙箱把工作区外目录设为只读时，SQLite 的 WAL 需要在 bank/
    建 INDEX.db-wal/-shm，于是 ``PRAGMA journal_mode=WAL`` 直接抛
    ``sqlite3.OperationalError: unable to open database file``；``mode=ro`` 同样失败，
    只有 ``immutable=1`` 可用。写入改由常驻 daemon（沙箱外进程）代劳，见 _daemon_write。
    """

    _READ_HEADS = ("SELECT", "WITH", "PRAGMA", "EXPLAIN")

    def __init__(self, conn):
        self._conn = conn

    @classmethod
    def _head(cls, sql):
        s = (sql or "").strip()
        return s.split(None, 1)[0].upper() if s else ""

    def execute(self, sql, params=()):
        if self._head(sql) in self._READ_HEADS:
            return self._conn.execute(sql, params)
        return _NullCursor()

    def executemany(self, sql, seq):
        if self._head(sql) in self._READ_HEADS:
            return self._conn.executemany(sql, seq)
        return _NullCursor()

    def executescript(self, script):
        return _NullCursor()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _probe_confined():
    """探测 bank/ 是否可写；不可写时进入只读降级（结果缓存，进程内只探测一次）。"""
    global _CONFINED
    if _CONFINED is not None:
        return _CONFINED
    if not os.path.exists(INDEX_DB):
        _CONFINED = False
        return False
    try:
        conn = sqlite3.connect(INDEX_DB)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        finally:
            conn.close()
        _CONFINED = False
    except sqlite3.OperationalError:
        _CONFINED = True
    return _CONFINED


def daemon_call(payload, timeout=None):
    """向常驻 daemon 发一条 JSON 命令；失败抛 RuntimeError，由调用方决定降级或报错。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        DAEMON_URL, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout or DAEMON_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:   # URLError / HTTPError / 超时 / 坏 JSON
        raise RuntimeError(f"daemon 不可用（{DAEMON_URL}）：{exc}") from exc


def _refuse_write(cmdname, hint=""):
    """受限沙箱下写会静默丢失（只读包装把 UPDATE 变空操作），宁可明确拒绝。"""
    if not _probe_confined():
        return False
    print(f"❌ {cmdname} 需要直写 bank/（frontmatter + 索引），当前环境 bank/ 不可写。")
    if hint:
        print(f"   {hint}")
    print("   可选：1) 在沙箱外终端执行该命令；2) 新增条目用 add/capture（自动走 daemon）。")
    return True


def get_conn():
    """可写 → 常规 WAL 连接；受限沙箱 → immutable 只读包装（写语句自动空操作）。"""
    if _probe_confined():
        raw = sqlite3.connect(f"file:{INDEX_DB}?mode=ro&immutable=1", uri=True)
        return _ReadOnlyConn(raw)
    conn = sqlite3.connect(INDEX_DB)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")  # WAL 下安全，减少 fsync（ADR-0004 性能）
    return conn

def init_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS entries(
        id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT UNIQUE, path TEXT, title TEXT, tags TEXT, category TEXT,
        confidence TEXT, verified_at TEXT, hits INTEGER DEFAULT 0,
        status TEXT DEFAULT 'active', source TEXT, updated_at TEXT, summary TEXT,
        secret INTEGER DEFAULT 0, type TEXT DEFAULT 'belief',
        pinned INTEGER DEFAULT 0, last_accessed TEXT DEFAULT '', superseded_by TEXT DEFAULT '',
        bodyhash TEXT DEFAULT '') """)
    # v2: 兼容旧库补列
    for col, ddl in [
        ("type", "TEXT DEFAULT 'belief'"),
        ("pinned", "INTEGER DEFAULT 0"),
        ("last_accessed", "TEXT DEFAULT ''"),
        ("superseded_by", "TEXT DEFAULT ''"),
        ("bodyhash", "TEXT DEFAULT ''"),
        ("applies_to", "TEXT DEFAULT ''"),
    ]:
        try:
            conn.execute(f"ALTER TABLE entries ADD COLUMN {col} {ddl}")
        except sqlite3.OperationalError:
            pass  # 列已存在
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(title, body, tokenize='trigram')")
    except sqlite3.OperationalError:
        try:
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(title, body)")
        except sqlite3.OperationalError:
            pass  # FTS5 不可用时退化

_CAT_PATH_PREFIXES = (
    ("lessons/failures/", "failures"),
    ("lessons/corrections/", "corrections"),
    ("lessons/patterns/", "patterns"),
    ("user/", "user"),
    ("projects/", "projects"),
    ("knowledge/", "knowledge"),
)


def normalize_category(cat, rel=""):
    """规范化分类名：兼容把子路径写进 category（如 lessons/failures）及空分类。"""
    c = str(cat or "").strip().replace("\\", "/")
    if c in CATEGORY_DIRS:
        return c
    if c.startswith("lessons/"):
        tail = c.split("/", 1)[1]
        if tail in CATEGORY_DIRS:
            return tail
    r = str(rel or "").replace("\\", "/")
    for pref, norm_cat in _CAT_PATH_PREFIXES:
        if r.startswith(pref):
            return norm_cat
    return c


def index_file(conn, fp, meta, body):
    rel = entry_rel_path(fp)
    uid = rel.replace("/", "__").replace(".md", "")
    summary = _make_summary(meta, body)
    tags = ",".join(meta.get("tags", []))
    secret = 1 if meta.get("secret") else 0
    category = normalize_category(meta.get("category", ""), rel)
    cur = conn.execute(
        "INSERT OR REPLACE INTO entries(uid, path, title, tags, category, confidence, verified_at, hits, status, source, updated_at, summary, secret, type, pinned, last_accessed, superseded_by, bodyhash, applies_to) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (uid, rel, meta.get("title", ""), tags, category,
         meta.get("confidence", "medium"), meta.get("verified_at", ""),
         int(meta.get("hits", 0)), meta.get("status", "active"),
         meta.get("source", ""), meta.get("updated_at", now_str()), summary, secret,
         meta.get("type", "belief"), 1 if meta.get("pinned") else 0,
         meta.get("last_accessed", ""), meta.get("superseded_by", ""), _body_hash(body),
         meta.get("applies_to", "")))
    rowid = cur.lastrowid
    try:
        conn.execute("DELETE FROM entries_fts WHERE rowid=?", (rowid,))
        conn.execute("INSERT INTO entries_fts(rowid, title, body) VALUES(?,?,?)",
                     (rowid, meta.get("title", ""), body))
    except sqlite3.OperationalError:
        pass
    return rowid

def _make_summary(meta, body):
    """首行非标题正文作为摘要"""
    for line in body.split("\n"):
        line = line.strip()
        if line and not line.startswith("#"):
            return line[:80]
    return ""

def rebuild_index(verbose=True):
    conn = get_conn()
    init_schema(conn)
    # 使用信号只存在索引里（不写 frontmatter，避免 600 个文件反复改动/冲突），
    # 重建前按 uid 备份 hits/last_accessed，重建后回填——否则每次重建都把访问反馈清零。
    try:
        keep = {u: (h, la) for u, h, la in conn.execute(
            "SELECT uid, hits, last_accessed FROM entries").fetchall()}
    except sqlite3.OperationalError:
        keep = {}
    conn.execute("DELETE FROM entries")
    try:
        # 旧版 unicode61 FTS 表不支持中文分词 → 重建为 trigram
        conn.execute("DROP TABLE IF EXISTS entries_fts")
    except sqlite3.OperationalError:
        pass
    init_schema(conn)  # 重新创建 trigram FTS 表
    n = 0
    for fp in all_entry_files():
        try:
            with open(fp, encoding="utf-8") as f:
                text = f.read()
            meta, body = parse_frontmatter(text)
            uid = entry_rel_path(fp).replace("/", "__").replace(".md", "")
            if uid in keep:
                meta["hits"], meta["last_accessed"] = keep[uid]
            index_file(conn, fp, meta, body)
            n += 1
        except Exception as e:
            print(f"  [skip] {fp}: {e}")
    conn.commit()
    conn.close()
    if verbose:
        print(f"索引重建完成：{n} 条记忆")
    return n

# ---- 安全网①：写前拦截（Q7） ----

def pre_write_security_check(title, body):
    """写前敏感拦截。返回 (ok, msg)。
    Block 级 → 拒绝写入；Mark 级 → 提示调用方自动标 secret。"""
    text = f"{title}\n{body}"
    blocked, reason, marked, _ = scan_text(text)
    if blocked:
        return False, f"已拦截：{reason}。请移除凭证内容后重试。"
    return True, ("; ".join(marked) if marked else "")

# ---- 冲突检测（热路径本地版，Q3；v2.2 升级） ----

def _norm(s):
    return re.sub(r"[\s，。！？、,.;:：()（）\-—_\"'《》<>]+", "", str(s).lower())

def _bigrams(s):
    """2-gram 集合。中文短标题的区分度显著优于字符集合（v2.2）。"""
    t = _norm(s)
    if len(t) < 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}

def title_similarity(a, b):
    """标题相似度：2-gram Jaccard；完全同名（normalize 后）直接 1.0。
    v2.2 修复：旧版把 `nt != ntitle`（完全同名）排除在冲突外，导致双轮批量导入的
    同名重复全部漏网——同名恰是最强重复信号，写入场景无自身可比，不应排除。"""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ga, gb = _bigrams(a), _bigrams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)

def title_containment(new, old):
    """宽松同主题度：共同 2-gram 占新标题 2-gram 总数（containment）。
    适用"同前缀不同后缀"的版本演进链——拦河坝2案例四版标题 Jaccard 仅 0.17~0.29，
    但共同主题前缀占新标题比例高，containment 可命中。仅作演进引导/聚类辅助，
    不单独作为重复判据（短标题易虚高）。"""
    g_new = _bigrams(new)
    if not g_new:
        return 0.0
    g_old = _bigrams(old)
    if not g_old:
        return 0.0
    return len(g_new & g_old) / len(g_new)

def _topic_peers(title, conn, threshold=0.3):
    """宽松同主题检索（containment）。返回同主题 active 条目，供演进引导。"""
    rows = conn.execute("SELECT path, title, status, tags FROM entries WHERE status='active'").fetchall()
    peers = []
    for path, t, status, tags in rows:
        c = title_containment(title, t)
        if c >= threshold:
            peers.append({"path": path, "title": t, "status": status, "tags": tags, "overlap": round(c, 2)})
    peers.sort(key=lambda x: -x["overlap"])
    return peers[:3]

def find_topic_peers_if_evolution(title, conn):
    """仅当标题含演进/更正触发词时才跑宽松同主题检索（v2.2）。
    避免普通写入付出 O(n) 额外扫描。"""
    if not _SUPERSEDE_HINT_RE.search(title or ""):
        return []
    return _topic_peers(title, conn)

def find_local_conflicts(title, body, conn, threshold=0.6):
    """本地相似度冲突检测：标题 2-gram Jaccard（v2.2）。返回候选条目列表。
    零 LLM、零网络（ADR-0005）。语义级检测留给 consolidate。"""
    ntitle = _norm(title)
    if len(ntitle) < 4:
        return []
    rows = conn.execute(
        "SELECT path, title, type, status, tags FROM entries WHERE status IN ('active','invalidated')"
    ).fetchall()
    cands = []
    for path, t, typ, status, tags in rows:
        sim = title_similarity(title, t)
        if sim >= threshold:
            cands.append({"path": path, "title": t, "type": typ, "status": status, "tags": tags, "overlap": round(sim, 2)})
    cands.sort(key=lambda x: -x["overlap"])
    return cands[:3]

# ---- v2.2 正文指纹（兜底批量导入跑两轮 / 完全重复写入） ----

def _body_hash(body):
    import hashlib
    return hashlib.sha256(str(body).encode("utf-8")).hexdigest()[:16]

def find_body_dup(body, conn):
    """正文 sha256 指纹精确查重（active）。完全相同正文 = 最强重复信号。"""
    h = _body_hash(body)
    rows = conn.execute(
        "SELECT path, title, status FROM entries WHERE bodyhash=? AND status='active'", (h,)
    ).fetchall()
    return [{"path": r[0], "title": r[1], "status": r[2]} for r in rows]

# ---- v2.2 设备标签解析（检索端标注 / PRELOAD 过滤 / supersedes 防跨设备共用） ----

def _tags_of(tags_str):
    """索引 tags 字符串（逗号分隔）→ set。"""
    return {t.strip() for t in (tags_str or "").split(",") if t.strip()}

def _device_view(tags_str):
    """→ (scope, device)：从 tags 提取 scope:device/scope:global 与 device:<name>。"""
    ts = _tags_of(tags_str)
    scope = next((t for t in ts if t.startswith("scope:")), "")
    dev = next((t for t in ts if t.startswith("device:")), "")
    return scope, (dev.split(":", 1)[1] if dev else "")

def _is_foreign_device(tags_str, local=None):
    """他机专属：scope:device 且来源设备≠本机（含无 device 标签的存量条目）。"""
    local = local or get_device_name()
    scope, dev = _device_view(tags_str)
    return scope == "scope:device" and dev != local

# ---- v2.2 更正流引导：把 --supersedes 从"靠素养"变"靠提示" ----

_SUPERSEDE_HINT_RE = re.compile(r"最终|定稿|更正|纠正|推翻|替代|收编|结论|批复|修订|更新版|新版|v\d+")

def suggest_supersedes(title, conflicts, local_device=None):
    """标题含演进/更正语义触发词 且 同主题已有 active 条目 → 返回引导文本；否则 None。
    背景：拦河坝2案例 29 分钟内连写 4 版"最终"结论互不收编，检索时并存矛盾数值。
    v2.2 设备防线：他机专属条目不参与收编建议——防跨设备伪冲突互相覆写
    （A 机验证发现 B 机经验"不对"→ 把 B 机正确经验改成 A 机事实）。"""
    if not conflicts or not _SUPERSEDE_HINT_RE.search(title or ""):
        return None
    local = local_device or get_device_name()
    actives = [c for c in conflicts
               if c.get("status") == "active" and not _is_foreign_device(c.get("tags", ""), local)]
    if not actives:
        return None
    tops = "、".join(f"{c['title'][:24]}" for c in actives[:2])
    return (f"💡 标题含演进/更正语义，同主题已有 active 条目：{tops}"
            f"{' 等' if len(actives) > 2 else ''}。若本条为替代/推翻，建议加 "
            f"--supersedes \"{actives[0]['path']}\" 一步收编旧条，避免新旧矛盾并存。"
            + ("（已排除他机专属条目）" if len(actives) < len([c for c in conflicts if c.get('status')=='active']) else ""))

# ---- v2.2 同主题多版本检测（检索端可见性 + health 统计共用） ----

def cluster_by_title(items, threshold=0.6, title_key="title", path_key="path"):
    """按标题 2-gram 相似度对条目聚类（v2.2 P2；v2.4 预计算 bigram + 倒排索引提速百倍）。
    相似度 = max(Jaccard, containment)——后者覆盖"同前缀不同后缀"的版本演进链。
    items: dict 列表（含 title/path/verified_at）；返回 [{items, latest}]，仅含 size>1 的组。"""
    groups = []
    bg_index = {}  # bigram -> [group_idx, ...]
    for it in items:
        t = it[title_key]
        na = _norm(t)
        ga = _bigrams(t)
        la = len(ga)
        placed = False
        if na and ga:
            cand_idxs = set()
            for b in ga:
                for gi in bg_index.get(b, ()):
                    cand_idxs.add(gi)
            for gi in sorted(cand_idxs):
                g = groups[gi]
                nb, gb = g["rep_norm"], g["rep_bg"]
                if na == nb:
                    score = 1.0
                else:
                    inter = len(ga & gb)
                    jacc = inter / (la + len(gb) - inter)
                    cont = inter / la
                    score = jacc if jacc >= cont else cont
                if score >= threshold:
                    g["items"].append(it)
                    placed = True
                    break
        if not placed:
            gi = len(groups)
            groups.append({"items": [it], "rep_norm": na, "rep_bg": ga})
            for b in ga:
                bg_index.setdefault(b, []).append(gi)
    multi = [g for g in groups if len(g["items"]) > 1]
    for g in multi:
        g["items"].sort(key=lambda x: str(x.get("verified_at", "")))  # 旧→新
        g["latest"] = g["items"][-1]
        g.pop("rep_norm", None)
        g.pop("rep_bg", None)
    return multi

# ---- 溯源标签（v2.1；纯本地：向上 stat 找 .git + 环境变量扫描，零子进程零网络，ADR-0005） ----

def _is_pi_env(env):
    """识别 pi 运行时环境变量，排除用户常驻的密码/凭据变量（如 PI_REMOTE_PW / PI_WEB_PASSWORD）。"""
    for k in env:
        if not k.startswith("PI_"):
            continue
        ku = k.upper()
        if ku.endswith(("_PW", "_PASSWORD", "_PASS", "_SECRET", "_TOKEN")):
            continue
        return True
    return False


_AGENT_ENV = [
    ("agent:antigravity", lambda e: "ANTIGRAVITY_AGENT" in e or "ANTIGRAVITY_LS_ADDRESS" in e),
    ("agent:claude-code", lambda e: "CLAUDECODE" in e or "CLAUDE_CODE_ENTRYPOINT" in e),
    ("agent:codebuddy",   lambda e: any(k.startswith("CODEBUDDY_") for k in e)),
    ("agent:codex",       lambda e: "CODEX_SANDBOX" in e or any(k.startswith("CODEX_") for k in e)),
    ("agent:pi",          _is_pi_env),
]

# ---- v2.2 设备维度（多设备共享库：设备经验互不适用/互相污染问题） ----

def get_device_name():
    """设备名：config.json device.name 优先（hostname 常为 ADMINISTRATOR 这类无意义默认值，
    必须在各设备显式配置）；缺省退化 COMPUTERNAME 小写。"""
    try:
        return str(load_config().get("device", {}).get("name", "")).strip().lower()
    except Exception:
        pass
    return os.environ.get("COMPUTERNAME", "unknown").strip().lower()

# 环境强相关特征（写入时自动判 scope；零 LLM；v2.4 收窄避免跨机项目/共享路径误杀）
_SHARED_PATH_RE = re.compile(r"[A-Za-z]:[/\\]+AgentMemory(?:[/\\][^\s，。；、）)]*)?", re.I)
_ENV_SCOPE_STRONG_RE = re.compile(
    r"ThinkBook|Thinkbook|285[Kk]|i5-?10400|工作机|Anaconda3|工号|电脑配置|主机名|hostname|"
    r"这台机|那台机|gpu-box|PagefileOnOsVolume",
    re.I,
)
_ENV_DRIVE_RE = re.compile(r"[A-Za-z]:[/\\]|C[:/\\]+Users[/\\]", re.I)
_ENV_LOCAL_WORD_RE = re.compile(r"本机|这台|那台")


def infer_scope(title, body, category=None):
    """适用范围推断：命中强设备特征 → scope:device，否则 scope:global。

    v2.4 收窄：先剔除各机共享的 AgentMemory 路径；user/projects 分类仅在命中强硬件/主机特征时
    才标 scope:device，避免项目交付总结仅因提到一个盘符就被隐藏出他机 PRELOAD。
    """
    text = _SHARED_PATH_RE.sub("", f"{title or ''}\n{body or ''}")
    if _ENV_SCOPE_STRONG_RE.search(text):
        return "scope:device"
    if category in ("user", "projects"):
        return "scope:global"
    has_drive = bool(_ENV_DRIVE_RE.search(text))
    has_local = bool(_ENV_LOCAL_WORD_RE.search(text))
    if has_drive and has_local:
        return "scope:device"
    return "scope:global"

def _git_root(start=None, max_up=12):
    """向上找 .git（目录或文件）返回仓库根；排除记忆库自身（ROOT/BANK_DIR），没有则 None。仅 stat 调用，µs 级。"""
    d = os.path.abspath(start or os.getcwd())
    excluded = {os.path.normcase(os.path.abspath(ROOT)), os.path.normcase(os.path.abspath(BANK_DIR))}
    for _ in range(max_up):
        if os.path.exists(os.path.join(d, ".git")):
            if os.path.normcase(d) in excluded:
                return None
            return d
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None

def _context_tags(cwd=None):
    """capture/add 自动附加的溯源标签：project:<git根目录名> + agent:<来源> + device:<设备名>。
    无 git 则不打 project 标签（避免把 repositories 这类杂目录名当项目）。"""
    tags = []
    root = _git_root(cwd)
    if root:
        name = os.path.basename(root).strip()
        if name:
            tags.append(f"project:{name}")
    env = os.environ
    for tag, test in _AGENT_ENV:
        try:
            if test(env):
                tags.append(tag)
                break
        except Exception:
            pass
    tags.append(f"device:{get_device_name()}")
    return tags

def _merge_context_tags(tags, cwd=None):
    """溯源标签并入 tags：去重、用户标签在前、溯源置尾。"""
    out = [t for t in (tags or []) if t and t.strip()]
    for ct in _context_tags(cwd=cwd):
        if ct not in out:
            out.append(ct)
    return out

# ---- 命令实现 ----

def _resolve_entry_path(ref):
    """<arg_value><b88a6f17>按 uid 或相对 path 解析条目文件绝对路径；找不到返回 None。零 LLM。"""
    conn = get_conn(); init_schema(conn)
    row = conn.execute("SELECT path FROM entries WHERE uid=? OR path=? LIMIT 1", (ref, ref)).fetchone()
    conn.close()
    if row:
        fp = os.path.join(BANK_DIR, row[0])
        return fp if os.path.exists(fp) else None
    # 文件系统兜底：手写/未重建索引的条目也能被 --supersedes 引用（防越界：必须仍在 bank 内）
    if isinstance(ref, str) and ref.strip() and not os.path.isabs(ref):
        fp = os.path.abspath(os.path.join(BANK_DIR, ref.replace("\\", "/")))
        if fp.startswith(os.path.abspath(BANK_DIR) + os.sep) and os.path.isfile(fp):
            return fp
    return None

def _apply_supersedes(old_ref, new_rel):
    """旧条目标记 invalidated + superseded_by=new_rel（ADR-0001 演化路径）。返回 (ok, msg)。"""
    if _probe_confined():
        return False, (
            f"受限环境 bank/ 不可写：新条目已写入，旧条目 {old_ref} 需在沙箱外执行 "
            f"update {old_ref} --invalidate --supersede {new_rel}"
        )
    fp = _resolve_entry_path(old_ref)
    if not fp:
        return False, f"未找到被替代条目: {old_ref}"
    with open(fp, encoding="utf-8") as f:
        text = f.read()
    meta, body = parse_frontmatter(text)
    meta["status"] = "invalidated"
    meta["superseded_by"] = new_rel
    meta["updated_at"] = now_str()
    with open(fp, "w", encoding="utf-8") as f:
        f.write(build_frontmatter(meta, body))
    conn = get_conn(); init_schema(conn)
    index_file(conn, fp, meta, body)
    conn.commit(); conn.close()
    return True, f"旧条目已失效并指向新条目: {entry_rel_path(fp)} → {new_rel}"

def _build_meta(title, tags, category, confidence, source, secret, mtype, pinned, applies_to=""):
    meta = {
        "title": title,
        "tags": tags,
        "category": category,
        "confidence": confidence,
        "verified_at": datetime.date.today().isoformat(),
        "hits": 0,
        "status": "active",
        "source": source or f"session@{datetime.date.today().isoformat()}",
        "updated_at": now_str(),
        "conflicts": [],
        "type": mtype,
        "pinned": bool(pinned),
        "secret": bool(secret),
        "last_accessed": "",
        "superseded_by": "",
    }
    if applies_to:
        meta["applies_to"] = applies_to    # 经验适用边界（不填则不写该字段，保持 frontmatter 精简）
    return meta

def _daemon_write(meta, body):
    """受限沙箱：把新增条目交给常驻 daemon 落盘（daemon 在沙箱外，能直写 bank/）。

    走的是 daemon 的 add 通道（与 CLI 同一套 _write_entry 语义：类型推断、敏感拦截、
    冲突记录），因此不会写出与 CLI 不同形状的条目。
    """
    payload = {
        "cmd": "add",
        "body": body,
        "title": meta.get("title", ""),
        "type": meta.get("type", ""),
        "category": meta.get("category", ""),
        "tags": ",".join(meta.get("tags") or []),
        "confidence": meta.get("confidence", "medium"),
        "source": meta.get("source", ""),
        "secret": bool(meta.get("secret")),
        "stage": meta.get("stage", INBOX_SUB),
        "applies_to": meta.get("applies_to", ""),
    }
    try:
        res = daemon_call(payload)
    except RuntimeError as exc:
        raise SystemExit(
            f"{exc}\n写入需要能写 bank/ 的环境：先启动 daemon "
            f"（`python {os.path.join(SCRIPTS, 'daemon.py')}`），或换到沙箱外终端执行。"
        ) from exc
    rel = (res or {}).get("path") or ""
    if not rel:
        raise SystemExit(f"daemon 未返回写入路径，写入失败：{res}")
    return rel


def _write_entry(meta, body):
    """落盘 + 索引。返回 rel_path。受限沙箱下改由 daemon 落盘。

    meta["stage"] == "inbox" → 落 bank/inbox/（暂存区），否则落 curated 的 category 目录。
    """
    if _probe_confined():
        return _daemon_write(meta, body)
    if meta.get("stage") == INBOX_SUB:
        sub = INBOX_SUB
    else:
        sub = CATEGORY_DIRS.get(meta["category"], ("lessons/patterns", "模式"))[0]
    d = os.path.join(BANK_DIR, sub)
    os.makedirs(d, exist_ok=True)
    # 毫秒级时间戳 + 短随机串，防止同秒多次写入互相覆盖（v2 自动捕获高频写入）
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    fn = f"{stamp}-{slugify(meta['title'])}.md"
    fp = os.path.join(d, fn)
    # 极端情况下仍冲突则追加随机后缀
    n = 0
    while os.path.exists(fp) and n < 10:
        fp = os.path.join(d, f"{stamp}-{n}-{slugify(meta['title'])}.md")
        n += 1
    with open(fp, "w", encoding="utf-8") as f:
        f.write(build_frontmatter(meta, body))
    conn = get_conn()
    init_schema(conn)
    index_file(conn, fp, meta, body)
    conn.commit()
    conn.close()
    return entry_rel_path(fp)

def cmd_add(args):
    """add — 支持极简降级: add "一句话"；低置信手动路径交互确认（Q6）。"""
    body = (args.body or args.text or "").strip()
    if not args.title and not body:
        print("错误：请提供正文（--body 或 stdin），或直接 add \"一句话\"")
        return 1

    title = args.title or ""
    if not title:
        # 极简降级：首句做 title
        first = next((l.strip() for l in body.split("\n") if l.strip()), "")
        title = first[:30] or "untitled"

    # 类型/分类/tags 各自独立推断（Q4/Q6）：显式指定优先，缺省自动
    if args.type:
        mtype = args.type
    else:
        mtype, tconf = infer_type(title, body, args.category)
        # Q6：低置信且手动路径（非 --auto）→ 交互确认一次
        if tconf == "low" and not args.auto and sys.stdin.isatty():
            try:
                r = input(f"推断类型 {mtype} 置信度低，确认? [fact/belief/preference/回车接受] ").strip()
                if r in ("fact", "belief", "preference"):
                    mtype = r
            except (EOFError, KeyboardInterrupt):
                pass
    category = normalize_category(args.category or infer_category(title, body))
    tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else infer_tags(title, body)
    tags = _merge_context_tags(tags)  # v2.1 溯源标签（project/agent）+ v2.2 device
    scope = getattr(args, "scope", None) or infer_scope(title, body, category)  # v2.2 适用范围
    if scope not in tags:
        tags.append(scope)

    # 安全网①：写前拦截（Q7）
    ok, mark_msg = pre_write_security_check(title, body)
    if not ok:
        print(mark_msg)
        return 1
    secret = args.secret or bool(mark_msg)  # Mark 级自动标 secret
    if mark_msg and not args.secret:
        print(f"ℹ️ 检测到敏感内容({mark_msg})，已自动标记 secret（摘要隐藏/不发给LLM/get需--force）")

    meta = _build_meta(title, tags, category, args.confidence, args.source, secret, mtype, False,
                       getattr(args, "applies", "") or "")
    if args.secret and category == "knowledge":
        print("⚠️ 提醒：secret 条目不会出现在检索摘要，也不会发给 LLM 提炼")

    # v2.1 更正流：--supersedes 先验后写（目标不存在则拒绝，避免写完接不上链）
    sup_ref = getattr(args, "supersedes", None)
    if sup_ref and not _resolve_entry_path(sup_ref):
        print(f"错误：--supersedes 指向的条目不存在: {sup_ref}")
        return 1

    # 热路径冲突检测（v2.2：2-gram + 同名命中 + 正文指纹 + 演进引导）
    conn = get_conn(); init_schema(conn)
    body_dups = find_body_dup(body, conn)
    conflicts = find_local_conflicts(title, body, conn)
    evo_peers = conflicts or find_topic_peers_if_evolution(title, conn)  # 宽松同主题（仅触发词标题）
    conn.close()
    if body_dups:
        dup = body_dups[0]
        print(f"⚠️ 正文指纹与已有条目完全相同：{dup['title']} ({dup['path']})")
        if not args.auto and sys.stdin.isatty():
            try:
                r = input("疑似重复写入，仍要写入? [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                r = "n"
            if r != "y":
                print("已取消写入（可用 update 补充旧条，或 --supersedes 走更正流）")
                return 2
    if conflicts:
        if not args.auto and sys.stdin.isatty():
            print("⚠️ 发现可能重复/冲突的已有条目:")
            for c in conflicts:
                print(f"   {c['overlap']:.0%}  {c['path']}  [{c['type']}] {c['title']}")
            hint = suggest_supersedes(title, conflicts)
            if hint:
                print(hint)
            try:
                r = input("仍要写入? [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                r = "n"
            if r != "y":
                print("已取消写入")
                return 2
        else:
            n_foreign = sum(1 for c in conflicts if _is_foreign_device(c.get("tags", "")))
            foreign_note = f"（含 {n_foreign} 条他机专属，不适用本地 --supersedes/archive）" if n_foreign else ""
            print(f"ℹ️ 发现 {len(conflicts)} 条可能重复条目（如: {conflicts[0]['path']}），语义冲突由 consolidate 复核{foreign_note}")
    hint = suggest_supersedes(title, conflicts or evo_peers)
    if hint:
        print(hint)

    rel = _write_entry(meta, body)
    print(f"已添加: {rel}  type={meta['type']} category={meta['category']}" + (" 🔒secret" if secret else ""))
    if sup_ref:
        ok, msg = _apply_supersedes(sup_ref, rel)
        print(("✓ " + msg) if ok else ("⚠️ " + msg))
    return 0

def capture_entry(body, title="", category=None, mtype=None, tags=None, confidence="medium",
                  source=None, secret=False, stage=INBOX_SUB, scope=None, applies_to="",
                  supersedes=None, cwd=None):
    """统一编程写入入口（供 daemon.py / MCP / 扩展复用，避免与 CLI 语义漂移）。

    完整保留：类型/分类/标签推断、溯源标签（project/agent/device）、scope 推断、
    写前安全拦截、正文指纹查重、本地冲突记录、applies_to、stage、supersedes 更正流。
    返回 dict；触发 Block 安全拦截或正文为空时抛 SystemExit。
    """
    body = (body or "").strip()
    title = (title or "").strip()
    if not body and not title:
        raise SystemExit("正文为空")
    if not title:
        first = next((l.strip() for l in body.split("\n") if l.strip()), "")
        title = first[:30] or "capture"
    category = normalize_category(category or infer_category(title, body))
    if not mtype:
        mtype, _ = infer_type(title, body, category)
    if isinstance(tags, str):
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    elif isinstance(tags, (list, tuple)):
        tag_list = [str(t).strip() for t in tags if str(t).strip()]
    else:
        tag_list = []
    if not tag_list:
        tag_list = infer_tags(title, body)
    tag_list = _merge_context_tags(tag_list, cwd=cwd)
    if not any(t.startswith("scope:") for t in tag_list):
        sc = scope or infer_scope(title, body, category)
        if sc not in tag_list:
            tag_list.append(sc)

    ok, mark_msg = pre_write_security_check(title, body)
    if not ok:
        raise SystemExit(f"capture 已拦截：{mark_msg}")
    is_secret = bool(secret) or bool(mark_msg)

    meta = _build_meta(title, tag_list, category, confidence or "medium", source,
                       is_secret, mtype, False, applies_to or "")
    meta["stage"] = "curated" if stage == "curated" else INBOX_SUB

    conn = get_conn(); init_schema(conn)
    body_dups = find_body_dup(body, conn)
    conflicts = find_local_conflicts(title, body, conn)
    conn.close()
    if conflicts:
        meta["conflicts"] = [c["path"] for c in conflicts]

    rel = _write_entry(meta, body)
    sup_res = None
    if supersedes:
        sup_ok, sup_msg = _apply_supersedes(supersedes, rel)
        sup_res = {"ok": sup_ok, "msg": sup_msg}
    return {
        "path": rel,
        "type": meta["type"],
        "category": meta["category"],
        "tags": tag_list,
        "secret": is_secret,
        "stage": meta["stage"],
        "conflicts": [c["path"] for c in conflicts],
        "body_dups": [d["path"] for d in body_dups],
        "supersedes": sup_res,
    }


def cmd_capture(args):
    """capture — 自动捕获（Q2）。--auto 永不交互；从参数/环境推断全部字段。"""
    body = (args.body or args.text or "").strip()
    if not body:
        print("错误：capture 需要正文（--body 或 stdin）")
        return 1
    title = args.title or next((l.strip() for l in body.split("\n") if l.strip()), "")[:30] or "capture"
    mtype, _ = infer_type(title, body, args.category)
    if args.type:
        mtype = args.type
    category = normalize_category(args.category or infer_category(title, body))
    tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else infer_tags(title, body)
    tags = _merge_context_tags(tags)  # v2.1 溯源标签（project/agent）+ v2.2 device
    scope = getattr(args, "scope", None) or infer_scope(title, body, category)  # v2.2 适用范围
    if scope not in tags:
        tags.append(scope)

    ok, mark_msg = pre_write_security_check(title, body)
    if not ok:
        print(f"capture 已拦截：{mark_msg}")
        return 1
    secret = args.secret or bool(mark_msg)

    meta = _build_meta(title, tags, category, args.confidence, args.source, secret, mtype, False,
                       getattr(args, "applies", "") or "")
    # 收件箱通道：agent 自动捕获先落 bank/inbox/，由 consolidate 复查后提级进 curated 层。
    # 直接进 curated 会把「抽取」和「归并」压成一步，噪声与多版本并存都是这么来的。
    if getattr(args, "stage", None) == "curated":
        meta["stage"] = "curated"
    else:
        meta["stage"] = INBOX_SUB
    # 热路径冲突检测：--auto 下仅提示不阻塞（ADR-0005）；v2.2 附正文指纹 + 演进引导
    conn = get_conn(); init_schema(conn)
    body_dups = find_body_dup(body, conn)
    conflicts = find_local_conflicts(title, body, conn)
    evo_peers = conflicts or find_topic_peers_if_evolution(title, conn)  # 宽松同主题（仅触发词标题）
    conn.close()
    if body_dups:
        print(f"⚠️ capture 正文指纹与已有条目完全相同：{body_dups[0]['title']} ({body_dups[0]['path']})——疑似重复导入，请复核")
    if conflicts:
        meta["conflicts"] = [c["path"] for c in conflicts]
        n_foreign = sum(1 for c in conflicts if _is_foreign_device(c.get("tags", "")))
        foreign_note = f"（含 {n_foreign} 条他机专属，不适用本地 --supersedes/archive）" if n_foreign else ""
        print(f"ℹ️ capture 发现 {len(conflicts)} 条可能重复（已记入 conflicts 字段，consolidate 复核）{foreign_note}")
    hint = suggest_supersedes(title, conflicts or evo_peers)
    if hint:
        print(hint)

    rel = _write_entry(meta, body)
    stage_note = " (inbox，待 consolidate 提级)" if meta.get("stage") == INBOX_SUB else ""
    print(f"已捕获: {rel}  type={meta['type']} category={meta['category']}"
          + (" 🔒secret" if secret else "") + stage_note)
    sup_ref = getattr(args, "supersedes", None)
    if sup_ref:
        ok, msg = _apply_supersedes(sup_ref, rel)
        print(("✓ " + msg) if ok else ("⚠️ " + msg))
    return 0

# ---------------- 检索：切词 + 多因子排序 ----------------
# 2026-10-19 重写（参照 Hy-Memory 的 相关/新鲜/重要/访问 四因子思路，
# 但把"语义相似"换成零成本的"词覆盖率 + bm25"，不引入向量库/LLM）。
# 旧实现：FTS5 整串当 AND + LIKE 连续子串 → 多词不连续即零结果，
#        trigram 对 2 字中文完全失效（实测 20 个真实查询 10 个零结果）。
# 新实现：切词 → 三字组 OR 取候选（含 2 字词 LIKE 兜底）→ 覆盖率×bm25 → 四因子加权。

_QUERY_SPLIT_RE = re.compile(r"[\s,\uff0c\u3001;\uff1b:\uff1a/|\\()\uff08\uff09\[\]\u3010\u3011{}<>\u300a\u300b\"'\u201c\u201d\u2018\u2019?\uff1f!\uff01\u3002.\u00b7~`@#$%^&*+=_\-]+")
_CONF_VAL = {"high": 1.0, "medium": 0.6, "low": 0.3}


def split_query(q):
    """按空白/标点切词。连续中文不强行切（自然语言整句交给三字组部分匹配）。"""
    return [t for t in _QUERY_SPLIT_RE.split((q or "").strip()) if t.strip()]


def query_trigrams(term):
    """term 的重叠三字组（trigram 索引可匹配的最小单位）。"""
    term = (term or "").strip()
    return [term[i:i + 3] for i in range(len(term) - 2)] if len(term) >= 3 else []


def build_fts_query(terms):
    """把词表转成 FTS5 查询串：各词三字组取并集（OR），实现"任一片段命中即候选"。"""
    toks = []
    for t in terms:
        for tg in dict.fromkeys(query_trigrams(t)):
            toks.append('"%s"' % tg.replace('"', ""))
    return " OR ".join(toks)


def _days_old(text):
    """从 '2026-09-30' 或 '2026-09-30 16:08:05' 算距今天数；解析失败返回 999。"""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text or "")
    if not m:
        return 999
    try:
        d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return 999
    return max(0, (datetime.date.today() - d).days)


def _trigram_weight(conn, tgs):
    """按稀有度给三字组算权重：log(1 + N/(1+df))。

    高频虚词片段（"多久""一次"）权重趋近 0，实义词片段（"记忆库""同步"）主导；
    零 LLM、无需停用词表。仅对长句（>=6 字）的覆盖率计分用。
    """
    try:
        total = conn.execute("SELECT count(*) FROM entries").fetchone()[0] or 1
    except sqlite3.Error:
        return {}
    w = {}
    for tg in dict.fromkeys(tgs):
        try:
            df = conn.execute(
                "SELECT count(*) FROM entries_fts WHERE entries_fts MATCH ?", ('"%s"' % tg,)
            ).fetchone()[0]
        except sqlite3.OperationalError:
            df = total
        w[tg] = math.log(1.0 + total / (1.0 + df))
    return w


def _long_term_profile(conn, term):
    """长句（>=6 字）的有效片段画像：2 字组 + 稀有度权重。

    关键：库中完全不存在的片段（跨词碎片如"库多久""步到远"）直接剔除，
    否则它们以 df=0 拿到最高权重、把分母揄大，真词组反而无法区分。
    返回 ([(unit, weight)], 片段总数)。权重已归一化；片段总数为原始去重后总数
    （含被剔除的 df=0 片段），用作"命中比例"门槛的分母——否则只剩一个常见片段时
    归一化会把它的覆盖率拉成 100%。
    """
    t = (term or "").strip()
    if len(t) < 6:
        return [], 0
    try:
        total = conn.execute("SELECT count(*) FROM entries").fetchone()[0] or 1
    except sqlite3.Error:
        return [], 0
    units = list(dict.fromkeys(t[i:i + 2] for i in range(len(t) - 1)))
    prof = []
    for u in units:
        try:
            df = conn.execute(
                "SELECT count(*) FROM entries_fts WHERE title LIKE ? OR body LIKE ?",
                ("%" + u + "%", "%" + u + "%"),
            ).fetchone()[0]
        except sqlite3.OperationalError:
            df = 0
        if df < 1:
            continue
        prof.append((u, math.log(1.0 + total / (1.0 + df))))
    s = sum(w for _, w in prof)
    return ([(u, w / s) for u, w in prof] if s else []), len(units)


def _rank_rows(conn, q, rows):
    """对已过滤行做多因子排序，返回 [(score, row)]；score 为 0-100 显示值。

    final = 0.60×相关 + 0.25×新鲜 + 0.10×重要度 + 0.05×访问次数
    相关 = 0.65×词覆盖率 + 0.35×bm25（归一化）
    """
    terms = split_query(q)
    if not terms:
        # 无查询词：保持原行为（按访问次数）
        return sorted(((r[6] * 0.1, r) for r in rows), key=lambda x: -x[0])

    allowed = {r[0] for r in rows}
    strength = {}   # rowid -> bm25 强度（越大越相关）
    fq = build_fts_query(terms)
    if fq:
        try:
            for rid, sc in conn.execute(
                "SELECT rowid, bm25(entries_fts) FROM entries_fts "
                "WHERE entries_fts MATCH ? ORDER BY bm25(entries_fts) LIMIT 400", (fq,)
            ):
                if rid in allowed:
                    strength[rid] = -float(sc)      # FTS5 bm25 越小越相关，取负
        except sqlite3.OperationalError:
            pass
    # 短词兜底：2 字中文在 trigram 下无法匹配，走 LIKE（同时兜住整词精确命中）
    for t in terms:
        pat = "%" + t.replace("%", "").replace("_", "") + "%"
        try:
            for (rid,) in conn.execute(
                "SELECT rowid FROM entries_fts WHERE title LIKE ? OR body LIKE ? LIMIT 400", (pat, pat)
            ):
                if rid in allowed:
                    strength.setdefault(rid, 0.0)
        except sqlite3.OperationalError:
            pass
    if not strength:
        return []

    # 只为候选取回标题/正文，算词覆盖率（不加载全库正文）
    texts = {}
    cand = list(strength.keys())
    for i in range(0, len(cand), 400):
        chunk = cand[i:i + 400]
        for rid, ttl, bd in conn.execute(
            "SELECT rowid, title, body FROM entries_fts WHERE rowid IN (%s)" % ",".join("?" * len(chunk)),
            chunk,
        ):
            texts[rid] = ((ttl or "").lower(), (bd or "").lower())

    lowered = [t.lower() for t in terms]
    # 长句画像（2 字组稀有度权重）预热一次：lt -> (prof, 片段总数)
    long_prof = {lt: _long_term_profile(conn, lt) for lt in lowered if len(lt) >= 6}
    scored = []
    for r in rows:
        rid = r[0]
        if rid not in strength:
            continue
        ttl, bd = texts.get(rid, ("", ""))
        acc = 0.0
        for lt in lowered:
            if not lt:
                continue
            if lt in ttl:
                acc += 1.2
            elif lt in bd:
                acc += 0.6
            elif long_prof.get(lt) and long_prof[lt][0]:
                # 自然语言整句：片段命中比例到达门槛才计分（标题命中比正文值钱）
                prof, n_units = long_prof[lt]
                matched_w, matched_n = 0.0, 0
                for u, wgt in prof:
                    if u in ttl:
                        matched_w += wgt
                        matched_n += 1
                    elif u in bd:
                        matched_w += wgt * 0.85
                        matched_n += 1
                # 门槛 25%（按稀有度加权）：只撞上一两个常见片段（如"存在"）的弱命中
                # 仍会进来，但得分不高——靠上层"相关度偏低"告警提醒 agent 换措辞。
                # 不用"命中片段数/总片段数"做门槛：会误杀真查询（实测
                # "怎么查某站的实时水位" 只有 2/9 片段命中，却是正确结果）。
                if matched_w >= 0.25:
                    acc += 0.8 * min(1.0, matched_w)
        if acc <= 0:
            continue    # 无任何真实命中：不靠弱碎片凑数
        coverage = min(1.0, acc / len(terms))

        hits = r[6] or 0
        days = _days_old(r[13] if len(r) > 13 else r[9])
        recency = 0.9 ** (days / 30.0)
        importance = min(1.0, _CONF_VAL.get(r[5], 0.6) + (0.2 if (len(r) > 12 and r[12]) else 0.0))
        access = min(1.0, math.log1p(hits) / math.log1p(20))
        # 相关性为主，新鲜/重要/访问只做放大器（0.75–1.15）。
        # 不能把四因子直接相加：无意义查询里"最好的那一条"也会因新鲜度拿到高分。
        mult = 0.75 + 0.25 * recency + 0.10 * importance + 0.05 * access
        final = min(1.0, coverage * mult)
        scored.append((round(final * 100, 1), strength.get(rid, 0.0), r))
    # 覆盖率优先，同分再看 bm25 词权重、再看访问次数
    scored.sort(key=lambda x: (-x[0], -x[1], -(x[2][6] or 0)))
    return [(s, r) for s, _bm, r in scored]


_SEARCH_SELECT = (
    "SELECT id, path, title, tags, category, confidence, hits, status, summary, verified_at, "
    "secret, type, pinned, updated_at, applies_to FROM entries WHERE status='active'"
)


def search_items(q, limit=10, category=None, tag=None, device="all", bump_hits=True):
    """检索核心：CLI（cmd_search）与 daemon（_daemon_search）共用同一套排序。

    2026-10-26 抽出：此前 daemon.py 复制粘贴了一份旧检索逻辑，改 CLI 不生效。
    """
    conn = get_conn()
    init_schema(conn)
    conn = rebuild_if_empty(conn)
    q = (q or "").strip()
    sql = _SEARCH_SELECT
    params = []
    if category:
        sql += " AND category=?"
        params.append(category)
    if tag:
        sql += " AND tags LIKE ?"
        params.append(f"%{tag}%")
    rows = conn.execute(sql, params).fetchall()
    scored = _rank_rows(conn, q, rows)
    # v2.2 设备过滤：local 只看本机专属+global+未知来源；<name> 看指定设备
    if device and device != "all":
        want = get_device_name() if device == "local" else device
        kept = []
        for s, r in scored:
            scope, dv = _device_view(r[3])          # r[3] = tags
            if scope == "scope:device" and dv not in ("", want):
                continue
            kept.append((s, r))
        scored = kept
    out = []
    for score, r in scored[:limit]:
        out.append({
            "id": r[0], "path": r[1], "title": r[2], "tags": r[3],
            "category": r[4], "confidence": r[5], "hits": r[6],
            "status": r[7], "summary": r[8], "verified_at": r[9], "secret": bool(r[10]),
            "type": r[11], "score": round(score, 1),
            "applies_to": (r[14] if len(r) > 14 else "") or "",
        })
    # P1：检索命中即计访问（此前仅 get 计数，排序/预热用的 hits 几乎恒为 0）
    if out and bump_hits:
        ids = [it["id"] for it in out]
        try:
            conn.execute(
                "UPDATE entries SET hits=hits+1, last_accessed=? WHERE id IN (%s)" % ",".join("?" * len(ids)),
                [now_str()] + ids,
            )
            conn.commit()
        except sqlite3.Error:
            pass    # 计分失败不影响检索结果
    conn.close()
    return out


def cmd_search(args):
    q = (args.query or "").strip()
    # 受限沙箱：索引是 immutable 快照（看不到未 checkpoint 的 WAL），优先问 daemon 取实时视图；
    # daemon 不可用则回落本地只读（daemon 每次写完即关连接，WAL 无残留时可等价）。
    out = None
    if _probe_confined() and not args.category and not args.tag:
        try:
            out = daemon_call({"cmd": "search", "query": q, "limit": args.limit}).get("hits")
        except RuntimeError:
            out = None
    if not out:
        out = search_items(q, limit=args.limit, category=args.category, tag=args.tag,
                           device=getattr(args, "device", None) or "all")
    for it in out:   # daemon JSON 与本地字典同源，这里只补键防 KeyError
        it.setdefault("verified_at", "")
        it.setdefault("tags", "")
        it.setdefault("type", "")
        it.setdefault("summary", "")
        it.setdefault("hits", 0)
        it.setdefault("secret", False)
    local_dev = get_device_name()      # 输出端设备标注用

    # Q8: synthesize 综合检索（冷路径，LLM；强制来源标注）
    if args.synthesize:
        if not out:
            print("记忆库无此记录。（synthesize: 无命中，禁止脑补）")
            return 0
        return _synthesize(q, out)

    # v2.2 P2：同主题多版本标注（版本演进歧义在读取端可见；阈值0.45覆盖"同前缀演进链"）
    multi_groups = cluster_by_title(out, threshold=0.45)
    cluster_info = {}   # path -> {size, is_latest, latest_path}
    for g in multi_groups:
        for it in g["items"]:
            cluster_info[it["path"]] = {
                "size": len(g["items"]),
                "is_latest": it is g["latest"],
                "latest_path": g["latest"]["path"],
                "latest_title": g["latest"]["title"],
            }

    if args.json:
        for it in out:
            it["cluster"] = cluster_info.get(it["path"])
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    if not out:
        print("(无匹配)")
        return 0
    # 弱命中告警：词法检索无法证明"库中无此记忆"，分数很低时提示换措辞或用 synthesize
    if out[0]["score"] < 50:
        print(f"⚠️ 相关度偏低（最高 {out[0]['score']}）：词法未找到可确认的记忆，"
              f"可能是措辞差异，建议换词重搜或加 --synthesize。")
    if multi_groups:
        print(f"⚠️ 检出 {len(multi_groups)} 组同主题多版本并存（最新已标 ✅，旧版建议 archive 或 --supersedes 收编）：")
        for g in multi_groups:
            print(f"   • {g['latest']['title'][:36]} ← 共 {len(g['items'])} 版（{g['items'][0]['verified_at']} → {g['latest']['verified_at']}）")
        print()
    for it in out:
        flag = {"high": "", "medium": "", "low": "⚠"}.get(it["confidence"], "")
        secret_flag = " 🔒secret" if it.get("secret") else ""
        ci = cluster_info.get(it["path"])
        ver_flag = ""
        if ci:
            ver_flag = " ✅最新" if ci["is_latest"] else f" 🕘旧版(最新: {ci['latest_title'][:24]})"
        # v2.2 设备标注：他机专属经验提示验证；来源不明的环境条目提示
        dev_flag = ""
        scope, dv = _device_view(it.get("tags", ""))
        if scope == "scope:device" and dv and dv != local_dev:
            dev_flag = f" 🖥️他机经验({dv})，请验证适用性"
        elif scope == "scope:device" and not dv:
            dev_flag = " 🖥️?来源不明(环境相关)"
        print(f"[{it['score']:>5}] {it['category']}/{it['title']} {flag}{secret_flag}{ver_flag}{dev_flag}")
        print(f"       tags={it['tags']} hits={it['hits']} 验证={it['verified_at']} type={it['type']}")
        if it.get("secret"):
            print(f"       (敏感条目，正文已隐藏；get 需 --force)")
        elif it["summary"]:
            print(f"       {it['summary'][:60]}")
        if it.get("applies_to"):
            print(f"       ⚠适用边界: {it['applies_to']}")
        print(f"       path={it['path']}")
    return 0

def _synthesize(q, hits):
    """LLM 综合回答。每条结论强制 [来源:path]；无命中在上层已拦截。"""
    cfg = load_config().get("synthesize", {})
    provider = cfg.get("llm", {})
    env = {}
    env_path = os.path.join(ROOT, ".env")
    if os.path.exists(env_path):
        for line in open(env_path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    api_key = env.get(provider.get("env_key", "DEEPSEEK_API_KEY"), "")
    if not api_key:
        print("⚠️ synthesize 需要 LLM 配置（config.json synthesize.llm + .env key）")
        print("降级为普通检索结果:")
        for it in hits:
            print(f"  [{it['score']:>5}] {it['category']}/{it['title']}  path={it['path']}")
        return 0
    brief = []
    for it in hits:
        fp = os.path.join(BANK_DIR, it["path"])
        try:
            with open(fp, encoding="utf-8") as f:
                body = f.read()
            _, body_txt = parse_frontmatter(body)
            brief.append({"path": it["path"], "title": it["title"], "body": body_txt[:500]})
        except OSError:
            brief.append({"path": it["path"], "title": it["title"], "body": "(读取失败)"})
    prompt = (
        "你是记忆库问答助手。基于以下记忆条目回答用户问题。\n"
        "硬性规则：\n"
        "1) 每条结论必须附 [来源:bank/xxx.md]；\n"
        "2) 记忆条目没有覆盖的部分，必须明确说'记忆库无此记录'，禁止脑补；\n"
        "3) 条目相互矛盾时，并列列出双方观点并标注类型(fact/belief)。\n"
        f"用户问题: {q}\n\n记忆条目:\n" + json.dumps(brief, ensure_ascii=False, indent=1)[:6000]
    )
    url = provider.get("base_url", "https://api.deepseek.com/v1").rstrip("/") + "/chat/completions"
    payload = json.dumps({
        "model": provider.get("model", "deepseek-chat"),
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": provider.get("max_tokens", 2000),
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={
        "Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            print(data["choices"][0]["message"]["content"])
    except Exception as e:
        print(f"synthesize 调用失败: {e}")
        return 1
    return 0

def rebuild_if_empty(conn):
    n = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    if n == 0:
        conn.close()
        rebuild_index(verbose=False)
        return get_conn()
    return conn

def cmd_consolidate(args):
    """consolidate — 周整理入口（委托 scripts/consolidate.py）。独立进程 + 超时，永不挂起（ADR-0005 批处理路径）。"""
    if _refuse_write("consolidate", "周整理会改写条目 frontmatter 与索引。"):
        return 1
    import subprocess as sp
    script = os.path.join(SCRIPTS, "consolidate.py")
    if not os.path.exists(script):
        print(f"未找到 {script}")
        return 1
    timeout = args.timeout or (900 if args.mode == "llm" else 180)
    cmd = [sys.executable, script, "--mode", args.mode]
    if args.report:
        cmd.append("--report")
    print(f"→ consolidate --mode {args.mode}（超时 {timeout}s；auto=零LLM 周整理 / llm=批量提炼冷路径）", flush=True)
    try:
        # 不捕获输出：子进程直接写终端，进度实时可见，避免“沉默等待像卡死”
        r = sp.run(cmd, cwd=ROOT, timeout=timeout)
    except sp.TimeoutExpired:
        print(f"⚠️ consolidate 超时（>{timeout}s）已终止。可加大 --timeout 重试，或单独运行 scripts/consolidate.py")
        return 3
    except FileNotFoundError:
        print(f"错误：无法启动 Python: {sys.executable}")
        return 1
    if r.returncode != 0:
        print(f"consolidate 退出码 {r.returncode}")
    return r.returncode

def cmd_get(args):
    conn = get_conn()
    init_schema(conn)
    row = conn.execute("SELECT path, secret, type, pinned, superseded_by, status FROM entries WHERE uid=? OR path=? LIMIT 1",
                       (args.id, args.id)).fetchone()
    if not row:
        print(f"未找到: {args.id}")
        return 1
    path, secret, mtype, pinned, superseded_by, status = row
    if secret and not args.force:
        print(f"🔒 敏感条目（secret），读取需确认: --force")
        print(f"   路径: {path}")
        return 2
    fp = os.path.join(BANK_DIR, path)
    with open(fp, encoding="utf-8") as f:
        text = f.read()
    # Q9: 读取信号（双信号之一）
    conn.execute("UPDATE entries SET hits=hits+1, last_accessed=? WHERE path=?", (now_str(), path))
    conn.commit()
    conn.close()
    print(text)
    if status == "invalidated":
        print(f"\n⚠️ 此条目已被标记失效（invalidated）")
    if superseded_by:
        print(f"\nℹ️ 此认知已被 {superseded_by} 替代（沿革链，见 ADR-0001）")
    if mtype:
        print(f"ℹ️ type={mtype}" + (" 📌pinned" if pinned else ""))
    return 0

def cmd_update(args):
    if _refuse_write("update"):
        return 1
    conn = get_conn()
    init_schema(conn)
    row = conn.execute("SELECT path FROM entries WHERE uid=? OR path=? LIMIT 1", (args.id, args.id)).fetchone()
    if not row:
        print(f"未找到: {args.id}")
        return 1
    fp = os.path.join(BANK_DIR, row[0])
    with open(fp, encoding="utf-8") as f:
        text = f.read()
    meta, body = parse_frontmatter(text)
    if args.hits:
        meta["hits"] = int(meta.get("hits", 0)) + 1
    if args.status:
        meta["status"] = args.status
    if args.confidence:
        meta["confidence"] = args.confidence
    if args.type:
        meta["type"] = args.type
    if args.pin is not None:
        meta["pinned"] = args.pin
    if args.invalidate:
        meta["status"] = "invalidated"
    if args.supersede:
        meta["superseded_by"] = args.supersede
    meta["updated_at"] = now_str()
    with open(fp, "w", encoding="utf-8") as f:
        f.write(build_frontmatter(meta, body))
    index_file(conn, fp, meta, body)
    conn.commit()
    conn.close()
    print(f"已更新: {entry_rel_path(fp)} (type={meta.get('type')}, status={meta.get('status')}, hits={meta.get('hits')})")
    return 0

def cmd_archive(args):
    if _refuse_write("archive"):
        return 1
    conn = get_conn()
    init_schema(conn)
    row = conn.execute("SELECT path FROM entries WHERE uid=? OR path=? LIMIT 1", (args.id, args.id)).fetchone()
    if not row:
        print(f"未找到: {args.id}")
        return 1
    fp = os.path.join(BANK_DIR, row[0])
    with open(fp, encoding="utf-8") as f:
        text = f.read()
    meta, body = parse_frontmatter(text)
    meta["status"] = "archived"
    meta["updated_at"] = now_str()
    with open(fp, "w", encoding="utf-8") as f:
        f.write(build_frontmatter(meta, body))
    index_file(conn, fp, meta, body)
    conn.commit()
    conn.close()
    print(f"已归档: {entry_rel_path(fp)}")
    return 0

def cmd_list(args):
    conn = get_conn()
    init_schema(conn)
    sql = "SELECT path, title, category, hits, status, verified_at, type, pinned FROM entries WHERE 1=1"
    params = []
    if args.category:
        sql += " AND category=?"
        params.append(args.category)
    if args.status:
        sql += " AND status=?"
        params.append(args.status)
    else:
        sql += " AND status IN ('active','invalidated')"
    sql += " ORDER BY hits DESC"
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    print(f"共 {len(rows)} 条:")
    for r in rows:
        pin = " 📌" if r[7] else ""
        print(f"  [{r[4]:>10}] {r[0]}  hits={r[3]}  验证={r[5]} type={r[6]}{pin}")
    return 0

def cmd_health(args):
    conn = get_conn()
    init_schema(conn)
    total = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    active = conn.execute("SELECT COUNT(*) FROM entries WHERE status='active'").fetchone()[0]
    invalidated = conn.execute("SELECT COUNT(*) FROM entries WHERE status='invalidated'").fetchone()[0]
    by_cat = conn.execute("SELECT category, COUNT(*) FROM entries GROUP BY category").fetchall()
    by_type = conn.execute("SELECT type, COUNT(*) FROM entries GROUP BY type").fetchall()
    total_hits = conn.execute("SELECT COALESCE(SUM(hits),0) FROM entries").fetchone()[0]
    low_conf = conn.execute("SELECT COUNT(*) FROM entries WHERE confidence='low' AND status='active'").fetchone()[0]
    pinned = conn.execute("SELECT COUNT(*) FROM entries WHERE pinned=1").fetchone()[0]
    secret = conn.execute("SELECT COUNT(*) FROM entries WHERE secret=1").fetchone()[0]
    # v2.2 一致性治理指标：同主题多版本组 + 待复核 conflicts + 他机环境条目
    active_rows = conn.execute("SELECT path, title, verified_at, tags FROM entries WHERE status='active'").fetchall()
    multi_groups = cluster_by_title([{"path": r[0], "title": r[1], "verified_at": r[2]} for r in active_rows], threshold=0.75)
    local_dev = get_device_name()
    foreign = sum(1 for r in active_rows if _is_foreign_device(r[3], local_dev))
    conflicts_pending = 0
    for fp in all_entry_files():
        try:
            with open(fp, encoding="utf-8") as f:
                meta, _ = parse_frontmatter(f.read())
            cf = meta.get("conflicts")
            if cf and meta.get("status") == "active" and (isinstance(cf, list) and len(cf) or isinstance(cf, str) and cf):
                conflicts_pending += 1
        except Exception:
            pass
    inbox_n = conn.execute("SELECT COUNT(*) FROM entries WHERE path LIKE 'inbox/%'").fetchone()[0]
    files = len(all_entry_files())
    print("===== AgentMemory 健康报告 (v2) =====")
    print(f"  记忆条目总数 : {files} (索引 {total})")
    if inbox_n:
        print(f"  收件箱待提级 : {inbox_n} 条（bank/inbox/，跑 consolidate auto 提级）")
    print(f"  活跃条目     : {active} | 失效 {invalidated} | 归档(索引外)")
    print(f"  钉住常驻     : {pinned} | 敏感标记 {secret}")
    print(f"  累计命中次数 : {total_hits}")
    never = conn.execute(
        "SELECT count(*) FROM entries WHERE status='active' AND COALESCE(hits,0)=0").fetchone()[0]     
    print(f"  从未被检索   : {never}/{active} 条活跃条目（占 {never*100//max(1,active)}%；"
          f"检索命中现会计数，可据此判断哪些记忆是死重）")
    print(f"  低置信度活跃 : {low_conf}")
    print(f"  当前设备     : {local_dev}")
    print(f"  同主题多版本 : {len(multi_groups)} 组（建议 archive 旧版或 --supersedes 收编）")
    print(f"  待复核冲突   : {conflicts_pending} 条（frontmatter conflicts 非空，跑 consolidate auto/llm 复核）")
    print(f"  他机环境条目 : {foreign} 条（scope:device 且来源≠本机；检索标 🖥，PRELOAD 已过滤）")
    print("  分类分布:")
    for c, n in by_cat:
        print(f"    {c:<12} {n}")
    print("  类型分布:")
    for t, n in by_type:
        print(f"    {t:<12} {n}")
    try:
        conn.close()
    except Exception:
        pass
    return 0

def main():
    p = argparse.ArgumentParser(prog="memory_tool", description="AgentMemory 记忆库工具 v2")
    sub = p.add_subparsers(dest="cmd")

    pa = sub.add_parser("add", help="添加记忆（支持极简降级: add \"一句话\"）")
    pa.add_argument("text", nargs="?", help="极简模式：一句话（用作正文，首句做标题）")
    pa.add_argument("--title", help="标题（缺省取正文首句）")
    pa.add_argument("--tags", default="")
    pa.add_argument("--category", choices=list(CATEGORY_DIRS), help="缺省自动推断")
    pa.add_argument("--type", choices=["fact", "belief", "preference"], help="缺省自动推断")
    pa.add_argument("--confidence", choices=["high", "medium", "low"], default="medium")
    pa.add_argument("--source")
    pa.add_argument("--body")
    pa.add_argument("--secret", action="store_true", help="标记为敏感条目")
    pa.add_argument("--auto", action="store_true", help="自动模式：永不交互（自动捕获用）")
    pa.add_argument("--supersedes", help="v2.1 更正流：被本条替代的旧条目 id/path（写入后自动标 invalidated+superseded_by）")
    pa.add_argument("--scope", choices=["scope:device", "scope:global"], help="v2.2 适用范围（缺省按正文环境特征自动推断）")
    pa.add_argument("--applies", help="经验适用边界（如 \"Windows GBK 控制台\"），写入 frontmatter applies_to")
    pa.set_defaults(func=cmd_add)

    pc = sub.add_parser("capture", help="自动捕获（agent 会话中调用，--auto 语义）")
    pc.add_argument("text", nargs="?", help="极简模式：一句话")
    pc.add_argument("--title")
    pc.add_argument("--tags", default="")
    pc.add_argument("--category", choices=list(CATEGORY_DIRS))
    pc.add_argument("--type", choices=["fact", "belief", "preference"])
    pc.add_argument("--confidence", choices=["high", "medium", "low"], default="medium")
    pc.add_argument("--source")
    pc.add_argument("--body")
    pc.add_argument("--secret", action="store_true")
    pc.add_argument("--auto", action="store_true", help="自动模式：永不交互（默认即此语义）")
    pc.add_argument("--supersedes", help="v2.1 更正流：被本条替代的旧条目 id/path（写入后自动标 invalidated+superseded_by）")
    pc.add_argument("--scope", choices=["scope:device", "scope:global"], help="v2.2 适用范围（缺省按正文环境特征自动推断）")
    pc.add_argument("--applies", help="经验适用边界（如 \"Windows GBK 控制台\"），写入 frontmatter applies_to")
    pc.add_argument("--stage", choices=["inbox", "curated"], default="inbox",
                    help="写入位置：inbox=收件箱（默认，由 consolidate 提级）/ curated=直接进正式库")
    pc.set_defaults(func=cmd_capture)

    ps = sub.add_parser("search", help="检索记忆")
    ps.add_argument("query", nargs="?")
    ps.add_argument("--category")
    ps.add_argument("--tag")
    ps.add_argument("--limit", type=int, default=20)
    ps.add_argument("--json", action="store_true")
    ps.add_argument("--synthesize", action="store_true", help="LLM 综合回答（冷路径，强制来源标注）")
    ps.add_argument("--device", default="all", help="v2.2 设备过滤：local=本机专属+global+未知来源；all=全部（默认）；或指定设备名")
    ps.set_defaults(func=cmd_search)

    pcon = sub.add_parser("consolidate", help="周整理（auto=零LLM规则整理 / llm=批量提炼；独立进程+超时防挂起）")
    pcon.add_argument("--mode", choices=["auto", "llm"], default="auto")
    pcon.add_argument("--report", action="store_true")
    pcon.add_argument("--timeout", type=int, default=0, help="秒；0=按模式取默认（auto 180 / llm 900）")
    pcon.set_defaults(func=cmd_consolidate)

    pg = sub.add_parser("get", help="读取全文")
    pg.add_argument("id")
    pg.add_argument("--force", action="store_true", help="读取 secret 条目时确认")
    pg.set_defaults(func=cmd_get)

    pu = sub.add_parser("update", help="更新")
    pu.add_argument("id")
    pu.add_argument("--hits", action="store_true")
    pu.add_argument("--status", choices=["active", "archived", "obsolete", "invalidated"])
    pu.add_argument("--confidence", choices=["high", "medium", "low"])
    pu.add_argument("--type", choices=["fact", "belief", "preference"])
    pu.add_argument("--pin", type=lambda x: x.lower() in ("1", "true", "yes", "y"), help="钉住常驻（PRELOAD 必含）")
    pu.add_argument("--invalidate", action="store_true", help="标记失效（认知被推翻）")
    pu.add_argument("--supersede", metavar="PATH", help="沿革链：本条目被 PATH 替代")
    pu.set_defaults(func=cmd_update)

    par_arch = sub.add_parser("archive", help="归档")
    par_arch.add_argument("id")
    par_arch.set_defaults(func=cmd_archive)
    par = sub.add_parser("list", help="列出")
    par.add_argument("--category")
    par.add_argument("--status")
    par.set_defaults(func=cmd_list)

    ph = sub.add_parser("health", help="健康报告")
    ph.set_defaults(func=cmd_health)

    args = p.parse_args()
    if not hasattr(args, "func"):
        p.print_help()
        return 1
    return args.func(args)

if __name__ == "__main__":
    _utf8("")
    sys.exit(main())

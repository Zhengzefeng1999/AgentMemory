# 🧠 AgentMemory · 记忆银行

> 可移植、零依赖、低成本、自进化的 Agent 会话记忆库。
> 突破 pi memory 5000 chars 限制，任何 Agent 客户端（pi / Claude Code / CodeBuddy）可读写同一套记忆。
> v2：自动捕获 + 类型体系 + 三层安全网 + 双信号生命周期 + 本地 daemon
> **v2.1：溯源标签（project/agent）+ 更正流（--supersedes）+ consolidate 统一入口**（架构决策见 `docs/adr/`）
> **v2.3：检索质量重写（零结果 8/16→0/16，召回@5 0.26→0.92）+ 治理清单幂等化 + 经验适用边界**

## 架构总览

```
┌─────────────────────────────────────────────────────────┐
│ L0 历史会话（session_search，无限，自动）               │ ← Agent 自带
│ L1 热记忆（Agent 内置 memory，小容量）                  │ ← Agent 自带
│ L2 本记忆库（bank/，磁盘无限）                         │ ← 本系统 ★
│ L3 Skill 库（可执行方法论）                            │ ← 接 skill_manage
│ L4 外部知识（外部知识库 / 规范 / 数据源，按需）     │ ← 已有 skill
└─────────────────────────────────────────────────────────┘
```

> 🧭 **交互式架构图**（含「写一条记忆 / 查一条记忆 / 何时才用大模型」三个引导视角）：[docs/architecture-diagram.html](docs/architecture-diagram.html) · 架构白皮书见 [docs/architecture.html](docs/architecture.html)
>
> 图源规格：[docs/architecture-diagram.json](docs/architecture-diagram.json)，架构变更后重新生成：
> `node ~/.pi/agent/skills/archify/bin/archify.mjs render architecture docs/architecture-diagram.json docs/architecture-diagram.html --quality showcase`

## 版本能力

### v2.3 新增（检索质量 + 治理卫生，2026-10-26）

> 背景：旧检索把整串查询当 FTS `AND`，且 trigram 分词对 2 字中文失效——**多词不连续、2 字词、自然语言整句一律零结果**（实测 20 个真实查询里 10 个查不到东西）。

| 能力 | 说明 |
|---|---|
| **检索打分重写**（ADR-0007） | 切词→逐词取候选（三字组 OR 走 `bm25` + 短词 `LIKE` 兜底）→ **词覆盖率**排序；自然语言整句按 2 字组**稀有度加权**算部分覆盖；相关性为主，新鲜/重要/访问只作放大器（0.75–1.15） |
| **实测提升** | 零结果 **8/16 → 0/16**、平均召回@5 **0.26 → 0.92**、top1 精确率 **5/16 → 14/16**；单次检索 0.3s（与改前持平） |
| **弱命中告警** | 最高分 <50 时显式提示“词法未找到可确认的记忆”，建议换词或 `--synthesize`（不假装命中） |
| **经验适用边界** | `--applies "Windows GBK 控制台"` → frontmatter `applies_to` → 检索显示 `⚠适用边界`；防止经验被照搬到不同环境 |
| **访问反馈闭环** | 检索命中即计 `hits`（此前只有 `get` 计数，排序用的信号几乎恒为 0）；`rebuild_index` 按 uid 备份并回填 `hits/last_accessed`（此前每次重建都清零） |
| **health 死重可见** | 新增“从未被检索 N/M 条”指标（当前 557/559），可据此判断哪些记忆是死重 |
| **治理清单幂等化** | `CONFLICTS.md` 从“每次追加”改“整篇重写”（实测 259,637 字节/2195 行 → 35 行），且不入库——多设备不再因追加型生成物冲突 |
| **检索单一真相源** | 抽出 `memory_tool.search_items()`，CLI 与 `daemon.py` 共用；此前 daemon 复制粘贴了一份旧逻辑，CLI 改进在 HTTP 路径不生效 |

> **已评估并放弃**：本地语义向量混合检索（fastembed + bge-small-zh）——实测召回@5 0.93→0.92、top1 14/16→13/16、4/4 改述查询排序不翻转、单次耗时 0.3s→3.3s 且增 91MB 模型，无增益故不上。详见 `lessons/patterns/20261026-110541-*`。

### v2.2 新增（一致性防线）

> 背景：2026-09-30 治理发现三类实损：双轮导入同名重复 ×11对、拦河坝2 案例同日 4 版"最终"结论并存矛盾数值、冷路径（consolidate）停转 50 天。

| 能力 | 说明 |
|---|---|
| **同名重复修复** | `find_local_conflicts` 移除 `nt != ntitle` 缺陷（完全同名恰是最强重复信号）；字符集 Jaccard 升级 2-gram |
| **演进引导** | 标题含「最终/定稿/更正/结论/批复/v\d+」等触发词时，宽松同主题检索（containment≥0.3）→ 引导 `--supersedes` 一步收编，把更正流从"靠素养"变"靠提示" |
| **正文指纹** | bodyhash（sha256 前 16 位）入索引，完全重复正文写入即警告（兜底批量导入跑两轮） |
| **检索端多版本标注** | search 结果同主题聚类（Jaccard∪containment），标 ✅最新/🕘旧版 + 最新指引；--json 附 cluster 字段 |
| **health 治理指标** | 新增「同主题多版本 N 组 / 待复核冲突 M 条」，脏数据率可见 |
| **consolidate 三路查重** | 完全同名 + 近同名（2-gram≥0.9）+ conflicts 字段非空；auto 模式也写 CONFLICTS.md（冷路径闭环，v2.3 起整篇重写+不入库） |
| **每周自动维护** | daemon 内置 maintenance 线程：每 7 天自动 consolidate auto，发现重复经飞书桥提醒 |
| **设备维度（多设备共享库）** | 写入自动打 `device:<设备名>`（config.json device.name）+ `scope:device/global`（按正文环境特征推断）；检索标注 🖥️他机经验/来源不明 + `--device local|<name>` 过滤；PRELOAD 过滤他机专属；supersede 建议排除他机条目（防跨设备伪冲突互相覆写）；存量迁移 `scripts/backfill_device_tags.py` |

### v2.1 新增

| 能力 | 说明 | 决策 |
|---|---|---|
| **溯源标签** | add/capture 自动附加 `project:<git根目录>` + `agent:<来源>`，检索 `--tag project:xxx` 精确过滤；零子进程零 LLM | ADR-0006 |
| **更正流** | `--supersedes <旧条目>` 一步完成写入新条 + 旧条目标失效并指回；检索不再返回错误旧条 | ADR-0006 |
| **consolidate 统一入口** | `memory_tool.py consolidate` 委托周整理，subprocess+超时有界执行，永不挂起 | ADR-0006 |

### v2 新增

| 能力 | 说明 | 决策 |
|---|---|---|
| **自动捕获** | agent 会话中自主 `capture` 写入，无需确认；安全网兜底 | ADR-0001/0002 |
| **条目类型** | fact / belief / preference 自动推断 + 可覆盖；冲突分层处理 | ADR-0001 |
| **三层安全网** | 写前拦截（Block 拒绝 / Mark 自动 secret）→ 周扫补检 → pre-commit 闸门 | ADR-0002 |
| **双信号生命周期** | 更新 + 读取双信号决定冷热；衰减归档、使用复活 | ADR-0003 |
| **本地 daemon** | 常驻 HTTP :8123，写入 ~100ms（v1 的 1.3s）；同时承载 PRELOAD + 飞书桥 | ADR-0004 |
| **PRELOAD 索引** | pinned 常驻 + **常用（按真实 hits 排序）** + 近 7 天动态，≤200 行 / ≤14 KB | ADR-0004 / 0008 |
| **常驻摘要** | `PRELOAD_SUMMARY.md`：`v1` + User Profile / preferences / General Tips / What's in Memory，≤9 KB，pi 扩展每轮自动注入；**计划任务每天 08:30 自动刷新**（`--if-stale` 无变化跳过） | ADR-0008 |
| **收件箱 inbox** | `capture`/daemon `add` 默认落 `bank/inbox/`，可检索不进注入层，`consolidate auto` 复查后提级 | ADR-0008 |
| **使用信号** | hits/last_accessed 真实值只在 `INDEX.db`，排序/衰减统一走 `usage_signals()` | ADR-0003 / 0008 |
| **综合检索** | `search --synthesize`：LLM 回答强制带 `[来源:path]`，无记录明说 | ADR-0005 |
| **Skill 草稿** | CANDIDATES 命中 → 自动生成 SKILL.md 草稿（candidates/），人工启用 | ADR-0001 |
| **溯源标签** | add/capture 自动附加 `project:<git根目录>` + `agent:<来源>`，检索 `--tag project:xxx` 精确过滤；零子进程零 LLM | ADR-0006 |
| **更正流** | `--supersedes <旧条目>` 一步完成写入新条 + 旧条目标失效并指回；检索不再返回错误旧条 | ADR-0006 |
| **consolidate 统一入口** | `memory_tool.py consolidate` 委托周整理，subprocess+超时有界执行，永不挂起 | ADR-0006 |

**性能红线**：热路径（add/search/get）零 LLM、零网络，仅本地正则/SQL；LLM 只出现在 consolidate 周整理与 synthesize 冷路径（ADR-0005）。

## 目录结构

```
AgentMemory\
  README.md              ← 本文件
  CONTEXT.md             ← 领域词汇表（canonical terms）
  config.json            ← 配置（daemon/synthesize/consolidate/feishu）
  .env                   ← LLM key（gitignore，勿提交）
  PRELOAD.md             ← 预热索引（自动生成，gitignore）
  PRELOAD_SUMMARY.md     ← 常驻蒸馏摘要（自动生成，gitignore）
  bank\                  ← ★ 记忆库（git 仓库，真相所在）
    user\ profile.md     ← 用户身份、偏好
    projects\ *.md       ← 项目上下文
    knowledge\ *.md      ← 领域知识、方法论
    lessons\             ← 经验层（failures / corrections / patterns）
    candidates\          ← SKILL.md 草稿（consolidate 生成，人工审阅）
    CANDIDATES.md        ← 待升级为 skill 的模式
    CONFLICTS.md         ← 待办冲突清单（consolidate 整篇重写，派生数据不入 git）
    INDEX.db             ← SQLite 索引（gitignore，可重建）
  scripts\               ← 纯 Python 标准库工具
    memory_tool.py       ← add/capture/search/get/update/archive/list/health/consolidate
    daemon.py            ← 本地常驻服务（快速写入 + PRELOAD + 飞书桥）
    build_preload.py     ← PRELOAD 索引生成器（pinned + 常用 + 近 7 天）
    build_summary.py     ← 常驻摘要生成器（LLM 冷路径；LLM 挂了保留旧文件）
    refresh-summary.bat  ← 定时任务入口（--if-stale + 重建索引）
    register-summary-task.ps1 ← 注册 AgentMemory-summary-refresh 计划任务（幂等）
    infer.py             ← 类型/分类/tags 启发式推断（热路径零 LLM）
    security_rules.py    ← 敏感规则库（Block/Mark 两级，三层防线共用）
    consolidate.py       ← 周整理：双信号衰减/去重/补扫/冲突/草稿
    build_index.py       ← 重建 SQLite 索引
    install.py           ← 一键部署 + 自测 + 注册 SKILL
    package_template.py  ← 分发模板打包
  docs\adr\              ← 架构决策记录（0001~0005）
  docs\architecture.html ← 架构白皮书（静态文档）
  docs\architecture-diagram.html ← 交互式架构图（archify 生成，含引导视角）
  docs\architecture-diagram.json ← 架构图源规格（改此文件后重新渲染）
  hooks\pre-commit       ← 提交前敏感闸门
  tests\                 ← 自测（28 项）
```

## 快速开始

首次安装可运行 `python scripts/install.py --agent none`。完整隔离回归入口为 `python scripts/run_tests.py`。

```bash
# 健康状态
python scripts/memory_tool.py health

# 极简写入（一句话降级：title=首句，type/category/tags 自动推断）
python scripts/memory_tool.py add "河网密度=水系总长/流域面积，规范公式"

# 自动捕获（agent 会话中用；永不交互，写前安全拦截；自动附 project/agent 溯源标签）
python scripts/memory_tool.py capture --body "今天踩坑：Excel 打开大断面 CSV 时编码要用 utf-8-sig"

# 更正旧记忆（发现以前记错了：写更正 + 旧条自动标失效并指回，检索不再返回错误旧条）
python scripts/memory_tool.py capture --body "更正：xxx 实际是 yyy" --supersedes lessons/failures/旧条目.md

# 记录经验适用边界（防照搬到不同环境）
python scripts/memory_tool.py capture --body "GBK 控制台 print('✓') 会崩" --applies "Windows GBK 控制台"

# 搜索（本地词法检索，零 token、零 LLM）
python scripts/memory_tool.py search "水位基面"
python scripts/memory_tool.py search "基面 换算 水位"        # 多词不连续也命中（不必词序相邻）
python scripts/memory_tool.py search "水位基面换算怎么做" --synthesize   # 综合回答（LLM，结论带来源）

# 读取全文（刷新 last_accessed；secret 需 --force）
python scripts/memory_tool.py get bank/knowledge/xxx.md

# 更新：改类型 / 钉住常驻 / 失效 / 沿革链
python scripts/memory_tool.py update <path> --type fact --pin true --invalidate --supersede bank/xxx.md

# 本地 daemon（推荐常驻：写入 ~100ms，替代每次 1.3s 的进程启动）
python scripts/daemon.py --port 8123
curl -X POST http://127.0.0.1:8123/memory -H "Content-Type: application/json" -d '{"cmd":"add","body":"...","auto":true}'

# 注入层（会话启动由 pi 扩展自动完成；以下仅调试/手动补跑时用）
python scripts/build_summary.py        # 常驻摘要（--offline 强制规则版；--if-stale 无变化跳过）
python scripts/build_preload.py        # 预热索引
cmd /c scripts\refresh-summary.bat     # 定时任务同款：摘要(if-stale) + 索引

# 每周整理（auto=规则零成本；llm=提炼/冲突/补扫/草稿）
# v2.1 起从 memory_tool 统一入口进（subprocess+超时，永不挂起）
python scripts/memory_tool.py consolidate --mode auto
python scripts/memory_tool.py consolidate --mode llm
```

## 配置

见 `config.json`：

- `consolidate.llm` — 周整理 LLM（DeepSeek，key 放 `.env` 的 `DEEPSEEK_API_KEY`）
- `synthesize.llm` — 综合检索 LLM（可复用同一 key）
- `daemon` — 端口 / PRELOAD 预算（默认 :8123 / 200 行 / 7 天）；摘要预算走环境变量
  `AGENTMEMORY_SUMMARY_BUDGET_BYTES`（默认 9000）、`AGENTMEMORY_INJECT_INDEX=0` 只注入摘要
- `feishu` — 飞书桥（app_id / app_secret / chat_id；配好后 `daemon --with-bridge` 启用，飞书里发 `记：xxx` / `查：xxx`）

## 安全说明（三道防线，ADR-0002）

1. **写前拦截**：凭证类（`sk-`/`AKIA`/`ghp_`/私钥/Bearer）→ **拒绝写入**；敏感类（内网 IP/手机号/邮箱/Cookie）→ **自动标记 secret**（摘要隐藏、get 需 `--force`、不发给 LLM、不进 PRELOAD）
2. **周扫补检**：`consolidate --mode llm` 对近 7 天条目规则补扫，漏网的自动标 secret
3. **提交闸门**：git pre-commit 钩子全量扫描，Block 级命中拒绝提交；误报时 `git commit --no-verify` 绕过
4. `.env` 已三重防护：gitignore + 权限收紧 + 代码不打印 key；同步/备份时排除 `.env`
5. **LLM 数据边界**：secret 条目绝不发送给 LLM；`--mode llm` 只发送近 7 天非 secret 条目

## 可移植性

- 纯 Python 标准库（sqlite3 / json / 自写 markdown 解析），Python 3.8+ 即可
- 脚本用自身位置推导根目录，无绝对路径依赖
- `bank/` 是 git 仓库：可回滚、可 clone、可局域网共享
- 迁移：整个目录复制到新机器 → `python scripts/build_index.py` 重建索引
- 分发：`python scripts/package_template.py` 生成不含个人记忆的模板 zip

有关跨版本升级、使用统计和回退，请参阅[记忆库升级与验证](docs/lifecycle-upgrade.md)。

## 恢复指南

1. `git clone <备份位置> bank`（或直接复制）
2. `python scripts/build_index.py` 重建索引
3. `python scripts/memory_tool.py health` 验证

## 设计立场（不是应声虫）

记忆系统**不讨好用户**：事实类冲突附外部依据、认知类保留演化沿革（superseded_by）、错误不被当真理反复注入。你检索时会撞见自己的认知历史，而不是一个自我重复的回声室。详见 `CONTEXT.md` 与 ADR-0001。

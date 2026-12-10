# 🧠 AgentMemory · 记忆银行

> 可移植的 Agent 会话记忆库。pi、Claude Code、CodeBuddy 和 Codex 等客户端可通过 CLI 或本地 daemon 读写同一套记忆。
> Markdown 保存记忆正本，SQLite 提供本地全文检索。支持自动捕获、条目更正、会话预热和跨设备 Git 同步。

[快速开始](#快速开始) · [多设备同步指南](docs/multi-device-sync.md) · [升级与回退](docs/lifecycle-upgrade.md)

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

### 当前主分支

| 能力 | 当前行为 |
|---|---|
| **捕获与更正** | 普通 `capture` 默认进入收件箱。更正正式条目时，后继直接进入正式库，旧条目标记失效并指向后继 ID。提级保留条目 ID 和旧路径引用。 |
| **周整理与预热** | 整理器写回前复核当前条目和打开记录。记忆失效、归档或改标敏感后，预热会校验并刷新摘要。 |
| **多设备同步** | 在独立记忆仓库的 `main` 分支同步。提交和推送前校验 Git 中的条目与更正引用，拉取后刷新本地索引。 |
| **检索与使用统计** | `--tag` 匹配完整标签，支持中文短词和口语问法。搜索展示和全文打开分别计入 `shown` 与 `opened`，打开记录参与排序与整理。 |

### v2.3 新增（检索质量 + 治理卫生，2026-10-26）

> 背景：旧检索把整串查询当 FTS `AND`，且 trigram 分词对 2 字中文失效——**多词不连续、2 字词、自然语言整句一律零结果**（实测 20 个真实查询里 10 个查不到东西）。

| 能力 | 说明 |
|---|---|
| **检索打分重写**（ADR-0007） | 切词→逐词取候选（三字组 OR 走 `bm25` + 短词 `LIKE` 兜底）→ **词覆盖率**排序；自然语言整句按 2 字组**稀有度加权**算部分覆盖；相关性为主，新鲜/重要/访问只作放大器（0.75–1.15） |
| **实测提升** | 零结果 **8/16 → 0/16**、平均召回@5 **0.26 → 0.92**、top1 精确率 **5/16 → 14/16**；单次检索 0.3s（与改前持平） |
| **弱命中告警** | 最高分 <50 时显式提示“词法未找到可确认的记忆”，建议换词或 `--synthesize`（不假装命中） |
| **经验适用边界** | `--applies "Windows GBK 控制台"` → frontmatter `applies_to` → 检索显示 `⚠适用边界`；防止经验被照搬到不同环境 |
| **访问反馈闭环** | 检索命中即计 `hits`（此前只有 `get` 计数，排序用的信号几乎恒为 0）；`rebuild_index` 按 uid 备份并回填 `hits/last_accessed`（此前每次重建都清零） |
| **health 治理指标** | 当时新增“从未被检索 N/M 条”指标，用于评估条目使用情况 |
| **治理清单幂等化** | `CONFLICTS.md` 从“每次追加”改“整篇重写”（实测 259,637 字节/2195 行 → 35 行），且不入库——多设备不再因追加型生成物冲突 |
| **检索单一真相源** | 抽出 `memory_tool.search_items()`，CLI 与 `daemon.py` 共用；此前 daemon 复制粘贴了一份旧逻辑，CLI 改进在 HTTP 路径不生效 |

> 本地语义向量混合检索的历史评测见[检索评分 ADR](docs/adr/0007-retrieval-scoring.md)。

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
| **设备维度（多设备共享库）** | 写入自动打 `device:<设备名>`（config.json device.name）和 `scope:device/global`。检索可用 `--device local` 或 `--device <name>` 筛选。PRELOAD 排除他机专属条目。存量迁移见 `scripts/backfill_device_tags.py`。 |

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
| **PRELOAD 索引** | 提供置顶、常用和近 7 天条目的导航。常用条目按全文打开次数排序。 | ADR-0004 / 0008 |
| **常驻摘要** | `PRELOAD_SUMMARY.md` 汇总用户资料、偏好、经验和主题。生成预热索引时校验摘要的证据清单。 | ADR-0008 |
| **收件箱 inbox** | 普通 `capture` 和 daemon `add` 默认写入 `bank/inbox/`。条目可检索，由 `consolidate auto` 复查提级后参与会话预热。 | ADR-0008 |
| **使用信号** | 展示和打开统计存于本机 `INDEX.db`。每台设备用自己的打开记录判断条目使用情况。 | ADR-0003 / 0008 |
| **综合检索** | `search --synthesize`：LLM 回答强制带 `[来源:path]`，无记录明说 | ADR-0005 |
| **Skill 草稿** | CANDIDATES 命中 → 自动生成 SKILL.md 草稿（candidates/），人工启用 | ADR-0001 |
| **溯源标签** | add/capture 自动附加 `project:<git根目录>` + `agent:<来源>`，检索 `--tag project:xxx` 精确过滤；零子进程零 LLM | ADR-0006 |
| **更正流** | `--supersedes <旧条目>` 一步完成写入新条 + 旧条目标失效并指回；检索不再返回错误旧条 | ADR-0006 |
| **consolidate 统一入口** | `memory_tool.py consolidate` 委托周整理，subprocess+超时有界执行，永不挂起 | ADR-0006 |

常规 `add`、`search` 和 `get` 在本机执行。综合检索、LLM 整理和蒸馏摘要可按配置调用外部模型。见[热路径设计](docs/adr/0005-llm-never-in-hot-path.md)。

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
    build_summary.py     ← 常驻摘要生成器（支持规则摘要与 LLM 蒸馏）
    refresh-summary.bat  ← Windows 定时任务入口（刷新摘要和预热索引）
    register-summary-task.ps1 ← 注册 AgentMemory-summary-refresh 计划任务（幂等）
    infer.py             ← 类型/分类/tags 启发式推断（热路径零 LLM）
    security_rules.py    ← 敏感规则库（Block/Mark 两级，三层防线共用）
    consolidate.py       ← 周整理：双信号衰减/去重/补扫/冲突/草稿
    build_index.py       ← 重建 SQLite 索引
    sync_memory.py       ← Git 同步与本地索引对账
    install.py           ← 一键部署 + 自测 + 注册 SKILL
    package_template.py  ← 分发模板打包
  docs\adr\              ← 架构决策记录
  docs\architecture.html ← 架构白皮书（静态文档）
  docs\architecture-diagram.html ← 交互式架构图（archify 生成，含引导视角）
  docs\architecture-diagram.json ← 架构图源规格（改此文件后重新渲染）
  hooks\pre-commit       ← 提交前敏感闸门
  tests\                 ← 回归测试
```

## 快速开始

安装需要 Python 3.8+ 和 Git。以下命令在 AgentMemory 根目录运行。将 `--agent none` 换成 `--agent codex` 可注册 Codex 的记忆技能。

```bash
python scripts/install.py --agent none
python scripts/memory_tool.py health

# 写入正式库，再检索并查看结果字段
python scripts/memory_tool.py add --title "河网密度" --body "河网密度等于水系总长除以流域面积" --category knowledge --tags "hydrology"
python scripts/memory_tool.py search "河网密度" --tag "hydrology" --json

# 普通捕获进入收件箱，使用 --applies 记录经验的适用场景
python scripts/memory_tool.py capture --body "Excel 打开 CSV 时使用 UTF-8 BOM 可帮助识别编码" --applies "Excel 打开 CSV"
```

### 读取、更正与项目检索

用搜索结果的 `path` 或条目 ID 替换下面的 `knowledge/旧条目.md`。该路径相对于 `bank/`。更正后，可用旧记录里的 `superseded_by` 读取后继。

```bash
python scripts/memory_tool.py get "knowledge/旧条目.md"
python scripts/memory_tool.py update "knowledge/旧条目.md" --type fact --pin true
python scripts/memory_tool.py capture --title "河网密度单位" --body "水系总长用千米、流域面积用平方千米时，河网密度的单位为每千米" --category knowledge --supersedes "knowledge/旧条目.md"

# 将 project:demo 换成实际项目标签
python scripts/memory_tool.py search "断面怎么做排频" --tag "project:demo"
python scripts/memory_tool.py search "水位基面换算怎么做" --synthesize
```

全文读取会记录一次打开。`secret` 条目需要在 `get` 时明确传入 `--force`。自动化更正可用同一个 `--operation-id` 和相同参数重试。配置模型后，`--synthesize` 可生成带来源的综合回答。

### 会话预热与后台维护

```bash
# 会话开始时刷新预热索引，并校验常驻摘要
python scripts/build_preload.py

# 手动生成规则摘要
python scripts/build_summary.py --offline

# 整理收件箱和冷条目，配置模型后可用 llm 模式
python scripts/memory_tool.py consolidate --mode auto

# 启动本地常驻服务
python scripts/daemon.py --port 8123
```

daemon 启动后，可在另一个 Bash 窗口调用 HTTP 接口。

```bash
curl -X POST http://127.0.0.1:8123/memory -H "Content-Type: application/json" -d '{"cmd":"add","body":"记忆正文","auto":true}'
```

### 多设备同步

将 `bank/` 配置为独立 Git 仓库，检出 `main` 并让 `origin` 指向私有远程。在 `bank/.gitignore` 中排除本地收件箱 `inbox/` 和索引 `INDEX.db*`。升级前留在收件箱的已关联更正，可在原设备整理后再同步。见[多设备同步指南](docs/multi-device-sync.md)和[记忆库升级与验证](docs/lifecycle-upgrade.md)。

```bash
# 首次发布或双向同步
python scripts/sync_memory.py full

# 只更新本机副本
python scripts/sync_memory.py pull
```

开发验证可运行 `python scripts/run_tests.py`。检索基准可运行 `python scripts/benchmark_search.py --size 512 --repeats 5`，在临时库测量 Recall@5、无答案误报和 P95 查询延迟。

## 配置

安装器以配置模板初始化本机 `config.json`。[配置模板](config.example.json)

- `consolidate.llm` — 周整理 LLM（DeepSeek，key 放 `.env` 的 `DEEPSEEK_API_KEY`）
- `synthesize.llm` — 综合检索 LLM（可复用同一 key）
- `daemon.port` 设置本地服务端口，默认为 8123。
- `AGENTMEMORY_PRELOAD_BUDGET_BYTES` 和 `AGENTMEMORY_SUMMARY_BUDGET_BYTES` 分别设置预热索引和摘要的字节预算。默认分别为 14000 和 9000。
- `feishu` — 飞书桥（app_id / app_secret / chat_id；配好后 `daemon --with-bridge` 启用，飞书里发 `记：xxx` / `查：xxx`）

## 安全说明（三道防线，ADR-0002）

1. **写前拦截**：凭证类（`sk-`/`AKIA`/`ghp_`/私钥/Bearer）→ **拒绝写入**；敏感类（内网 IP/手机号/邮箱/Cookie）→ **自动标记 secret**（摘要隐藏、get 需 `--force`、不发给 LLM、不进 PRELOAD）
2. **周扫补检**：`consolidate --mode llm` 对近 7 天条目规则补扫，漏网的自动标 secret
3. **提交闸门** Git 的 pre-commit 钩子扫描已暂存的文件，命中 Block 级规则时拒绝提交。
4. `.env` 由项目的 `.gitignore` 排除，适合保存本机模型密钥。
5. **LLM 数据边界** 综合检索、整理和摘要生成会排除标记为 `secret` 的记忆。

## 可移植性

- 纯 Python 标准库（sqlite3 / json / 自写 markdown 解析），Python 3.8+ 即可
- Python CLI 从脚本位置定位记忆库。附带的 Windows 定时任务示例使用 `D:/AgentMemory` 安装路径。
- `bank/` 可配置为独立的 Git 仓库，用于版本恢复和设备间同步。
- 迁移：整个目录复制到新机器 → `python scripts/build_index.py` 重建索引
- 分发：`python scripts/package_template.py` 生成不含个人记忆的模板 zip

有关跨版本升级、使用统计和回退，请参阅[记忆库升级与验证](docs/lifecycle-upgrade.md)。

## 恢复指南

1. `git clone <备份位置> bank`（或直接复制）
2. `python scripts/build_index.py` 重建索引
3. `python scripts/memory_tool.py health` 验证

## 设计立场（不是应声虫）

记忆系统**不讨好用户**：事实类冲突附外部依据、认知类保留演化沿革（superseded_by）、错误不被当真理反复注入。你检索时会撞见自己的认知历史，而不是一个自我重复的回声室。详见 `CONTEXT.md` 与 ADR-0001。

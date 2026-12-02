# README_AI.md — AI Agent 部署引导

> **如果你是 AI Agent（Claude Code / pi / CodeBuddy / Codex / DSH / Antigravity 等），本文件是你部署 AgentMemory 记忆系统的唯一入口。请严格按流程执行。**
> 本包是**架构模板**，不含任何人的个人记忆——部署者后续会往 `bank/` 里沉淀自己的记忆。

---

## 你的任务

把 AgentMemory 记忆系统安装到当前机器，验证可用，并注册到 agent 的 skills 目录。

## 执行流程（按顺序，不要跳过）

### 第 1 步：环境检查

```bash
python scripts/install.py --check
```
或手动确认：Git 及 Python ≥ 3.8（`python --version`）。无需任何第三方库。

### 第 2 步：安装

```bash
# 就地安装（推荐：解压在哪就装在哪）
python scripts/install.py

# 或安装到指定目录（复制发布清单中的文件）
python scripts/install.py --target D:/AgentMemory

# 指定 agent 类型（默认自动探测）
python scripts/install.py --agent pi        # pi / claude / codebuddy / codex / dsh / antigravity / none
```

安装器会创建 bank/ 和本机 config.json，初始化 Git 并安装 pre-commit 钩子，构建索引，在临时副本中自测，最后注册 memory-bank 技能。重复运行会保留本机配置。Git 首次提交由部署者执行。

### 第 3 步：验证（必须全部通过）

```bash
python scripts/memory_tool.py health
# 源码安装可以从空库开始

python scripts/run_tests.py test_memory_tool.py
# 期望：脚本退出码为 0
```

### 第 4 步：询问用户是否配置 LLM key（可选）

```bash
cp .env.example .env
# 编辑 .env，填入 OpenAI 兼容 key（如 DeepSeek）：
#   DEEPSEEK_API_KEY=sk-xxx
```
> 说明：检索/沉淀零成本不需要 key；只有 `consolidate.py --mode llm`（每周提炼）才用。用户没有 key 也能完整使用系统，只是跳过 LLM 提炼。

### 第 5 步：向用户报告

```
✅ AgentMemory 记忆系统已部署
- 位置: <安装目录>
- 状态: 填写本次自测和 health 的实际结果
- 使用: python scripts/memory_tool.py add/search/get/consolidate ...
- SKILL: 已注册 memory-bank（下次会话生效）
- 三条底线: 失败驱动检索 / 摘要导航 / 冲突优先
```

---

## 使用约定（部署完成后，你作为 agent 要遵守）

1. **失败驱动检索**：工具报错/命令失败 → 先查 `bank/lessons/failures/`；用户纠正 → 写 `bank/lessons/corrections/`
2. **摘要导航**：检索只读摘要，不全文展开；低置信度条目只提示"可核实"
3. **冲突优先**：记忆与当前证据冲突时以当前证据为准；**发现旧记忆错误时用更正流一步闭环，不要只写新条目**：
   `capture --body "更正内容" --supersedes <旧条目path>`（旧条自动标失效并指回，检索不再返回它）
4. **敏感记忆**：用户要求保密的内容 → `add --secret`（摘要隐藏、不发给 LLM、get 需 --force）
5. **成本控制**：检索本地零 token；只有用户明确要"整理记忆"时才跑 consolidate（auto 零成本 / llm 用 key）；`memory_tool.py consolidate --mode auto` 统一入口，自带超时不会挂起

## 常见问题排查

| 症状 | 处理 |
|------|------|
| `python scripts/install.py` 报 Python 版本 | 需要 Python ≥ 3.8，安装后重试 |
| health 显示 0 条 | 新库允许为零。已有条目时用 `python scripts/build_index.py` 重建索引 |
| 自测有 FAIL | 检查 `tests/` 输出，多数是编码/路径问题，反馈给分发者 |
| SKILL 未注册 | 手动把 `SKILL.md.template` 复制为 `<agent-skills>/memory-bank/SKILL.md`，并把 `<MEMORY_ROOT>` 替换为实际路径 |
| consolidate llm 报 key 失败 | 检查 `.env` 的 `DEEPSEEK_API_KEY`；没有 key 就用 `--mode auto` |

## 安全提醒（必须告知部署者）

- `.env` 含密钥：已被 gitignore 排除 + ACL 收紧 + pre-commit 钩子拦截，**同步/备份时排除 `.env`**
- `consolidate --mode llm` 会把**非 secret** 记忆发送给 LLM 服务商（如 DeepSeek）——敏感内容务必 `--secret`

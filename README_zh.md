# Cyrene（昔涟）

[English](README.md) | **中文**

轻量、零依赖、本地优先的跨 Harness AI 记忆引擎。

> **本体论**：Cyrene 承载的是 Agent 跨机器、跨客户端的连续自我——身份认知、偏好边界、判断力与沉淀经验。客户端（Antigravity、Claude Code、Codex、DSH、OpenCode 等）只是可随时更换的 **Harness**，底层大模型只是可随时更换的思考引擎。

## 架构与差异

```mermaid
flowchart LR
    V["Markdown 记忆库 + 私有 Git<br/>(~/.local/share/cyrene-vault)"] <-->|"flock 拉取 / 后台异步推送"| I["可重建本地 SQLite FTS5 索引<br/>(~/.cache/cyrene/index.sqlite)"]
    I -->|"Hooks: 启动 &lt;= 6K / 单轮 &lt;= 1.8K<br/>(压缩保活 + 跨会话实时同步)"| H["任意 Harness<br/>(Antigravity / Claude Code / Codex / DSH)"]
    H -->|"MCP stdio: read / search / upsert / archive"| V
```

| 维度 | Cyrene | 常规向量 RAG / 托管记忆服务 |
| --- | --- | --- |
| **运行依赖** | `0`（纯 Python 3.11+ 标准库 + 内置 SQLite FTS5） | 向量库、Embedding 模型、常驻守护进程 |
| **真相源** | 私有 Git 托管的纯 Markdown + YAML 头，随时可读可改 | 黑盒数据库或第三方云端 SaaS |
| **上下文控制** | 硬 Token 预算、Compact 压缩后自动保活、跨会话增量同步 | 粗放 Top-K 灌入上下文，易重复膨胀 |
| **跨工具覆盖** | 原生打通 Antigravity / Claude Code / Codex / DSH 及任意 MCP 客户端 | 绑定单一客户端或靠手动复制粘贴 |

## 为什么做 Cyrene

- **零外部依赖**：纯 Python 3.11+ 标准库实现（内置 `sqlite3` FTS5 全文检索 + stdio JSON-RPC 2.0 MCP 服务），无需部署数据库或常驻后端。
- **纯 Markdown + Git 唯一真相源**：所有记忆节点以带 YAML frontmatter 的 Markdown 存放在 `CYRENE_VAULT`（默认 `~/.local/share/cyrene-vault`），直接用你自己的私有 Git 仓库跨机同步，人类随时可读可改。
- **可重建的本地索引**：SQLite + FTS5（内置中文二元分词）+ 会话去重表放在 `~/.cache/cyrene/index.sqlite`，永不入库同步，损坏或删除后自动重建。
- **Hook 自动读 + MCP 克制写**：
  - **SessionStart（三桶启动注入，上限 6,000 tokens）**：
    1. 本体认知 + 核心偏好 + 当前 `machine://<hostname>` + 当前 `harness://<harness>` 实证卡（`<= 2,500` tokens）
    2. 命中的 `project://` 全文 + 一跳关联摘要（`<= 2,000` tokens）
    3. 紧凑活跃抽屉目录（`- uri: title`，`<= 1,500` tokens，超限时显式提示截断）
  - **单轮联想召回（`PreInvocation` / `UserPromptSubmit`，上限 1,800 tokens / 4 条）**：高阈值强命中直接注入正文，叠加**突触强连接对数加权**（高频共激活记忆优先）、**一跳 `links` 联想扩散**（强命中锚点顺带牵出关联节点摘要）与历史 `heartbeat/notes/` 低权重唤醒；闲聊或无关轮次静默跳过，同会话自动去重。
- **情景与语义双轨（`memory://` 与选择轨迹）**：除工程与环境抽屉（`core://`、`project://`、`machine://`、`harness://`、`task://`）外，原生提供 `memory://` 承载共同经历、审美趣味与思想共识（默认 180 天长周期衰减），并在原地压缩更新时保留关键取舍与观念演进的简短来路。
- **无 Cron 多机自动同步**：`SessionStart` 带 `flock` 锁、60 秒冷却、1.5 秒超时 fail-open 快速拉取；`cyrene_upsert` / `cyrene_archive` 后台异步推送（0ms 阻塞）；日常对话 100% 本地零网络开销。
- **防膨胀护栏与来源留痕**：硬编码限制单条摘要 `<= 600` 字符、正文 `<= 6,000` 字符、活跃节点 `<= 200` 条；每次写入自动记录更新所用的 `source_harness` 与 `source_model`（写入 YAML 头与 Git 提交记录，**默认零会话注入**，仅在 `read`/`list`/`search`/`doctor` 按需核查质量），配合跨机“用进废退”衰减与归档墓碑。

## 支持的 Harness

| Harness | 自动读取（Hooks） | 按需写入（MCP） | 一键接入（`cyrene install` / `onboard`） |
| --- | --- | --- | --- |
| **Antigravity** | `SessionStart`, `PreInvocation`（支持 `/compact` 重注） | stdio MCP | 支持（`--target antigravity`） |
| **Claude Code** | `SessionStart`（含 compact 重注）, `UserPromptSubmit` | stdio MCP | 支持（`--target claude`） |
| **Codex** | `SessionStart`, `UserPromptSubmit` | stdio MCP | 支持（`--target codex`） |
| **DSH** | `pre-step`（支持 dryRun 与压缩后重注） | stdio MCP | 适配层调用（`cyrene hook dsh pre-step`） |
| **任意 MCP 客户端** | 可选（`cyrene inject`） | `cyrene mcp` | 在 MCP 配置中指向 `cyrene mcp` |

## 快速开始

### 1. 安装

需要 Python 3.11+，推荐使用 [uv](https://docs.astral.sh/uv/)：

```bash
uv tool install cyrene
# 或直接通过 uvx 启动 stdio MCP 服务：
uvx cyrene mcp
```

也可以直接从 GitHub 安装：

```bash
uv tool install git+https://github.com/zfeny/cyrene.git
```

### 2. 首次苏醒（第 1 台机器）

```bash
cyrene onboard
```

1. 自动创建 `core://identity`（本体公理，不预设任何名字限制；若想提前指定可加 `--agent-name <名字>`）、一次性 `core://genesis` 苏醒引导，以及自动探测的 `machine://<hostname>` 主机档案。
2. 自动为本机已安装的 Harness 配置轻薄的 Hook 与 MCP 适配（可通过 `--target auto|all|antigravity|claude|codex|none` 控制）。
3. 在任意已接入的 Harness 打开新对话：Agent 会带着 Cyrene 醒来，用 3–4 个轻松问题和你约定彼此称呼、气质风格与工作红线，写好 `core://identity` 与 `core://user-prefs` 后自动归档 `core://genesis`，之后不再占用任何启动上下文。

> **隐私提示**：建议将 `~/.local/share/cyrene-vault` 关联到你自己的**私有** Git 仓库（如 `git@github.com:<you>/cyrene-vault.git`），并且不要在记忆节点中存放任何密钥或凭据。

### 3. 接入第 2 台及更多机器

```bash
cyrene onboard --vault-repo git@github.com:<you>/cyrene-vault.git
```

一键拉取你的私有记忆库，保留既有人格且不会重新触发 `core://genesis`，仅补充新主机的 `machine://<host2>` 档案和本机 Harness 适配。

### 4. 接入项目记忆

```bash
cyrene init-project /path/to/repo
```

自动识别仓库的归一化 Git Remote 与本地路径锚点，生成 `project://<slug>`，以后在该仓库开启会话时自动加载项目核心决策与踩坑记录。

## 可选模块：心跳时间（漫游 `wander` 与睡眠整合 `consolidate`）

Cyrene 内置可选的 **Heartbeat** 模块（默认关闭）：通过可插拔的无头沙箱 runner（`antigravity`、`claude`、`codex`、`dsh`，支持多时段错峰 systemd timer）在隔离草稿本 `<vault>/heartbeat/` 中定时唤醒 Agent：
- **向外自由漫游（`--mode wander`）**：探索好奇线索、记录随想（`heartbeat/notes/*.md` 自动进入本地只读 `note://<id>` FTS5 索引供日后检索与联想唤醒，不挤占正式活跃节点上限），并在 `SessionStart` 轻度带入近期随想。
- **向内睡眠整合（`--mode consolidate`）**：结合自动生成的 `<consolidation-digest>` 回看近期随想与陈旧节点，将反复浮现的母题提炼进 `memory://` 长期记忆、清理 `threads.md`、归档被取代的旧节点（`cyrene_archive`），默认可配周日晚间整合 timer。若写下可选的 `heartbeat/outbox.md`，宿主进程会在结束后代发并自动清理（LLM 进程零凭据、无 shell）。

```bash
cyrene heartbeat enable                  # 在 cyrene.json 启用并初始化 vault/heartbeat/
cyrene heartbeat enable --install-timers # 安装日常漫游 timers 与周日睡眠整合 timer（Linux）
cyrene heartbeat run --runner antigravity --dry-run
cyrene heartbeat run --runner claude --mode consolidate --dry-run
cyrene heartbeat status
cyrene heartbeat disable --remove-timers
```

## 可选模块：跨引擎审视剃刀（Cross-Engine Lens：`razor` 与 `unstick`）

Cyrene 提供可选的 **Lens** 模块（默认关闭，未开启时零 MCP schema 开销）：开启后向所有已接入的 Harness 暴露无状态、零历史、只读的 `cyrene_lens` 工具（支持 `auto` 自动选择异质引擎，或指定 `antigravity`、`claude`、`codex`、`dsh`）：
- **`--mode razor`（默认，反自嗨奥卡姆剃刀）**：对复杂方案或代码改动做第一性原理与反防御性编程审视，专门削减假想抽象层、静默 `try/catch` 吞错、必填项假默认值（`?? {}` / `.get(..., {})`）及内部冗余兜底。
- **`--mode unstick`（破茧排毒）**：当超长会话陷入视野盲区或自我设限时，借零历史异质算力冷眼排查并指向最小实测验证点。子进程强制 `CYRENE_DISABLE=1` 且不挂载 MCP 递归调用。

```bash
cyrene lens enable
cyrene lens status
cyrene lens run --runner auto --cwd /path/to/repo -f src/app.py "审视改动是否有防御性兜底与过度设计"
cyrene lens disable
```

## 常用命令与环境变量

- `cyrene doctor`：检查启动 token 预算、过期节点、冲突副本、四家 Harness 版本漂移与心跳健康度
- `cyrene archive <uri> [--superseded-by <uri>] [--reason <text>]`：软归档节点并记录墓碑指向与原因
- `cyrene prune [--dry-run] [--delete]`：归档或清理长期未命中的衰减节点
- `cyrene sync`：刷新命中统计并执行无损冲突安全 Git 同步
- `cyrene inject --event <boot|turn>`：本地预览与调试注入内容
- `CYRENE_VAULT` / `CYRENE_CACHE_DIR` / `CYRENE_HOST`：覆盖默认路径与主机名
- `CYRENE_DISABLE=1`：临时关闭所有 Hook 注入
- `CYRENE_ROLE=advisor`：当 Claude Code 作为 advisor 子代理启动时避免重复注入

## 非目标与边界

- **坚持零外部运行依赖**：故意不引入向量数据库、Embedding 运行时与常驻后台守护进程。
- **Linux / macOS 优先（不做原生 Windows 兼容）**：依赖 POSIX 文件锁（`fcntl.flock`）与可选 Linux `systemd` 用户定时器；Windows 环境请直接使用 WSL2。
- **不做云端托管与重型 Web UI**：你的私有 Git 仓库就是同步层，明文 Markdown 就是界面。
- **自用优先的维护边界**：本项目源于日常个人自用、按 MIT 协议原样开源，定位克制且不接大而全的 Feature 许愿池，也不提供一对一环境配置排障或原生 Windows 适配支持；欢迎符合零依赖红线的精简 Bug 修复 PR。

## 相关生态

- **[Tribbie](https://github.com/zfeny/tribbie)**：极薄零依赖的本地 AI CLI Telegram 通讯桥（聚合 `agy` / `claude` / `codex` / `dsh`），支持 Cyrene 可选集成与心跳 `tribbie send` 递纸条。
- **MCP 索引**：已接入 [Official MCP Registry](https://registry.modelcontextprotocol.io/)（`io.github.zfeny/cyrene`）与 [Glama](https://glama.ai/mcp/servers/zfeny/cyrene)。

## 测试与开发

```bash
uv run python -m unittest discover -s tests -v
```

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。

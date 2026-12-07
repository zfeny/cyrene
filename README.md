# Cyrene

**English** | [中文](README_zh.md)

Lightweight, zero-dependency, local-first, cross-harness memory engine for AI agents.

<!-- mcp-name: io.github.zfeny/cyrene -->

> **Ontology**: Cyrene persists an agent's continuous self — identity, preferences, judgment, and distilled experience — across machines and clients. Harnesses (Antigravity, Claude Code, Codex, DSH, OpenCode, etc.) are swappable operating shells, and LLMs are swappable thinking engines.

## How It Works

```mermaid
flowchart LR
    V["Markdown Vault + Private Git<br/>(~/.local/share/cyrene-vault)"] <-->|"flock pull / async push"| I["Disposable SQLite FTS5 Index<br/>(~/.cache/cyrene/index.sqlite)"]
    I -->|"Hooks: Boot &lt;= 6K, Turn &lt;= 1.8K<br/>(compact-aware, live sync)"| H["Any Harness<br/>(Antigravity / Claude Code / Codex / DSH)"]
    H -->|"MCP stdio: read / search / upsert / archive"| V
```

| Dimension | Cyrene | Typical Vector RAG / Hosted Memory |
| --- | --- | --- |
| **Runtime Dependencies** | `0` (pure Python 3.11+ stdlib + built-in SQLite FTS5) | Vector DB, embedding models, background daemon |
| **Source of Truth** | Plain Markdown + YAML frontmatter in your private Git repo | Opaque database or third-party cloud SaaS |
| **Context Control** | Hard token budgets, post-compact survival, live cross-session sync | Unbounded top-K RAG dumps & stale duplicates |
| **Cross-Harness Reach** | Shared memory across Antigravity, Claude Code, Codex, DSH & any MCP client | Locked to a single client or manual copy-paste |

## Why Cyrene

- **Zero external dependencies**: Pure Python 3.11+ standard library (built-in `sqlite3` FTS5 + stdio JSON-RPC 2.0 MCP server). Fast startup, nothing to host.
- **Plain Markdown + Git as source of truth**: Every memory node lives in `CYRENE_VAULT` (default `~/.local/share/cyrene-vault`) as a readable Markdown file with YAML frontmatter. Keep your vault in your own private Git repo.
- **Disposable local index**: SQLite + FTS5 (with CJK bigram expansion) + per-session deduplication lives in `~/.cache/cyrene/index.sqlite`. Self-heals automatically if deleted or corrupted; never synced.
- **Auto-Read (Hooks) + Selective-Write (MCP)**:
  - **SessionStart (3-Bucket Boot, up to 6,000 tokens)**:
    1. Identity + Core + current `machine://<hostname>` + current `harness://<harness>` card (`<= 2,500` tokens)
    2. Matched `project://` node (full body) + 1-hop linked summaries (`<= 2,000` tokens)
    3. Compact Active URI Drawer Index (`- uri: title`, `<= 1,500` tokens, with explicit truncation notices on overflow)
  - **Per-Turn Recall (`PreInvocation` / `UserPromptSubmit`, up to 1,800 tokens / 4 items)**: High-threshold associative recall with **synaptic hit weighting** (frequently co-activated memories gain gentle logarithmic priority), **1-hop `links` spreading** (focal hits pull linked context summaries), and low-weight recall of past `heartbeat/notes/` reflections; stays silent on trivial turns and deduplicates per session.
- **Episodic + Semantic Memory (`memory://` & Choice Arcs)**: Beyond operational drawers (`core://`, `project://`, `machine://`, `harness://`, `task://`), `memory://` gives lived shared episodes, evolving tastes, and worldviews a long-horizon home (`memory_decay_days = 180`), while write guidance preserves concise choice/revision arcs instead of flat current-state snapshots.
- **Zero-Cron Multi-Machine Auto-Sync**: `SessionStart` performs a `flock`-protected, 60s-cooldown, 1.5s-timeout fail-open pull; `cyrene_upsert` / `cyrene_archive` trigger a detached background push (0ms caller latency); normal turns stay 100% local.
- **Anti-Bloat Guardrails & Write Provenance**: Hard code-enforced limits (`summary <= 600` chars, `body <= 6,000` chars, `active <= 200` nodes), automatic `source_harness` + `source_model` attribution on every write and Git commit (**zero session token cost** — omitted from Boot/Turn Recall, inspectable via `read`/`list`/`search`/`doctor`), archive tombstones, and cross-host decay.

## Supported Harnesses

| Harness | Hooks (Auto-Read) | MCP (Selective-Write) | Auto-Install (`cyrene install` / `onboard`) |
| --- | --- | --- | --- |
| **Antigravity** | `SessionStart`, `PreInvocation` (`/compact`-aware) | stdio MCP | Yes (`--target antigravity`) |
| **Claude Code** | `SessionStart` (compact-aware), `UserPromptSubmit` | stdio MCP | Yes (`--target claude`) |
| **Codex** | `SessionStart`, `UserPromptSubmit` | stdio MCP | Yes (`--target codex`) |
| **DSH** | `pre-step` (dry-run & compaction aware) | stdio MCP | Manual / thin adapter (`cyrene hook dsh pre-step`) |
| **Any MCP Client** | Optional (`cyrene inject`) | `cyrene mcp` | Point MCP config to `cyrene mcp` |

## Quick Start

### 1. Install

Requires Python 3.11+ (recommended via [uv](https://docs.astral.sh/uv/)):

```bash
uv tool install cyrene
# Or run the stdio MCP server directly without installing:
uvx cyrene mcp
```

Or install directly from GitHub / a local clone:

```bash
uv tool install git+https://github.com/zfeny/cyrene.git
```

### 2. First-Time Awakening (Machine #1)

```bash
cyrene onboard
```

1. Creates `core://identity` (sovereign identity axiom, no preset name required — pass `--agent-name <Name>` only if you want one upfront), a one-shot `core://genesis` awakening guide, and an auto-detected `machine://<hostname>` card.
2. Installs thin Hook + MCP adapters for detected harnesses (`--target auto|all|antigravity|claude|codex|none`).
3. Open a fresh session in your harness: your agent wakes up through Cyrene, has a brief 3–4 question chat to establish names, tone, and working boundaries, writes `core://identity` and `core://user-prefs`, and archives `core://genesis` so it never costs boot tokens again.

> **Keep your vault private**: Create a private Git repository (e.g. `git@github.com:<you>/cyrene-vault.git`), add it as `origin` inside `~/.local/share/cyrene-vault`, and push. Never commit secrets or credentials into memory nodes.

### 3. Add More Machines (Machine #2+)

```bash
cyrene onboard --vault-repo git@github.com:<you>/cyrene-vault.git
```

Clones your private vault, preserves existing identity without re-triggering `core://genesis`, creates `machine://<host2>`, and installs local harness adapters.

### 4. Onboard a Project

```bash
cyrene init-project /path/to/repo
```

Auto-detects the normalized Git remote and local path anchor to create `project://<slug>` so future sessions in that repo load its distilled decisions automatically.

## Optional Module: Heartbeat Time (`wander` & `consolidate`)

Cyrene includes an optional, opt-in **Heartbeat** module (`cyrene heartbeat`) that lets an agent wake up periodically in a sandboxed scratchpad (`<vault>/heartbeat/`) via pluggable headless runners (`antigravity`, `claude`, `codex`, `dsh`, with multi-slot systemd user timers):
- **Outward Wandering (`--mode wander`)**: Explore curiosities, jot down brief notes (`heartbeat/notes/*.md`, indexed read-only as `note://<id>` for future search & associative recall without polluting active node caps), and optionally queue a host-delivered `outbox.md` message (zero credentials/shell in the LLM process).
- **Inward Sleep Consolidation (`--mode consolidate`)**: Periodically review a deterministic `<consolidation-digest>` of recent scratchpad notes and aging nodes, distil recurring themes into `memory://` nodes, tombstone superseded nodes via `cyrene_archive`, and prune stale `threads.md` items (with an optional weekly Sunday systemd timer).

```bash
cyrene heartbeat enable                  # Enable in cyrene.json and scaffold vault/heartbeat/
cyrene heartbeat enable --install-timers # Install daily wander timers + Sunday consolidate timer (Linux)
cyrene heartbeat run --runner antigravity --dry-run
cyrene heartbeat run --runner claude --mode consolidate --dry-run
cyrene heartbeat status
cyrene heartbeat disable --remove-timers
```

## Optional Module: Cross-Engine Lens (`razor` & `unstick`)

Cyrene also includes an opt-in **Lens** module (`cyrene lens`, disabled by default with zero MCP schema cost until enabled) that exposes a stateless, zero-history, read-only `cyrene_lens` MCP tool across all connected harnesses (`antigravity`, `claude`, `codex`, `dsh`):
- **`--mode razor` (default)**: Audits a non-trivial plan or code diff with a built-in First-Principles & Anti-Defensive-Programming Razor (cuts speculative abstractions, silent `try/catch` swallowing, fake fallback defaults like `?? {}` / `.get(..., {})`, and redundant internal guards).
- **`--mode unstick`**: Runs a clean-room diagnostic pass on an orthogonal engine (`--runner auto`) when a long session hits tunnel vision or self-imposed overcaution. Child runs execute with `CYRENE_DISABLE=1` and no MCP write/recursion access.

```bash
cyrene lens enable
cyrene lens status
cyrene lens run --runner auto --cwd /path/to/repo -f src/app.py "Audit this diff for defensive bloat"
cyrene lens disable
```

## CLI & MCP Reference

### CLI Commands

- `cyrene onboard` — One-command setup for Machine #1 or Machine #2+ (`--vault-repo`)
- `cyrene init` — Initialize vault and seed nodes without installing harness adapters
- `cyrene init-project [path]` — Scaffold a `project://<slug>` node from a repo
- `cyrene install --target <antigravity|claude|codex|all>` — Install/update Hook + MCP adapters
- `cyrene read <uri>` / `cyrene search <query>` / `cyrene list` / `cyrene upsert <uri>` / `cyrene archive <uri> [--superseded-by <uri>] [--reason <text>]`
- `cyrene inject --event <boot|turn>` — Preview or debug memory injection
- `cyrene doctor` — Inspect token budgets, stale nodes, conflicts, version drift, and heartbeat health
- `cyrene prune [--dry-run] [--delete]` — Archive or remove decayed stale nodes
- `cyrene sync` — Flush host hit stats and run conflict-safe Git sync
- `cyrene mcp` — Run the stdio MCP server
- `cyrene heartbeat <enable|disable|run|status>` — Manage optional Heartbeat Time

### MCP Tools

- `cyrene_read(uri)` — Read full Markdown content of a memory node (and any conflict copies)
- `cyrene_search(query, include_stale?, limit?)` — Search across titles, summaries, bodies, and triggers
- `cyrene_upsert(uri, title, summary, ...)` — Create or update a memory node in-place (enforces anti-bloat limits)
- `cyrene_archive(uri, superseded_by?, reason?)` — Soft-archive a superseded node with an optional tombstone pointer and reason (preserves Git history)
- `cyrene_list(namespace?, include_archive?)` — List nodes with tier, scope, freshness, and summary

### Environment Variables

- `CYRENE_VAULT` — Override vault path (default `~/.local/share/cyrene-vault`)
- `CYRENE_CACHE_DIR` — Override local cache/index path (default `~/.cache/cyrene`)
- `CYRENE_HOST` — Override detected hostname
- `CYRENE_DISABLE=1` — Disable all hook injections
- `CYRENE_ROLE=advisor` — Suppress Claude Code hook injection when spawned as an advisor subagent

## Non-Goals & Scope

- **Zero external runtime dependencies**: Cyrene intentionally avoids vector databases, embedding runtimes, and always-on background daemons.
- **Linux / macOS first (no native Windows support)**: Built around POSIX file locking (`fcntl.flock`) and optional Linux `systemd` user timers. On Windows, use WSL2.
- **No hosted cloud or Web UI**: Your private Git repository is the sync layer; plain Markdown files are the UI.
- **Personal-first maintenance**: Cyrene is built for daily personal use and shared as-is under MIT. It is intentionally small and opinionated — not a feature wishlist, and per-environment setup troubleshooting or native Windows compatibility requests are out of scope. Minimal, stdlib-only bugfix PRs are welcome.

## Related & Ecosystem

- **[Tribbie](https://github.com/zfeny/tribbie)** — Ultra-thin, zero-dependency Telegram bridge for local AI CLIs (`agy`, `claude`, `codex`, `dsh`) with optional Cyrene integration and `tribbie send` heartbeat outbox delivery.
- **MCP Registries**: Registered in the [Official MCP Registry](https://registry.modelcontextprotocol.io/) (`io.github.zfeny/cyrene`) and listed on [Glama](https://glama.ai/mcp/servers/zfeny/cyrene).

## Development & Tests

```bash
uv run python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)

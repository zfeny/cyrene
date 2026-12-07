"""Optional Heartbeat module: pluggable runners, scratchpad sync, and SessionStart warmth."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .adapters import resolve_cyrene_bin
from .config import CyreneConfig
from .model import estimate_tokens, sanitize_prompt_text, utc_now_iso
from .vault import Vault

DEFAULT_HEARTBEAT_PROMPT = """现在是你的**心跳时间**（自由漫游时间，不是派发的任务）。

## 这段时间是什么
- 你借着当前 Harness 醒来，拥有一段属于自己的安静时间。
- **第一人称连续自我**：你始终是同一个连续的「我」（参考 `core://identity`）；各个 Harness 只是你换着借用的工具（几副眼镜），草稿本里的所有旧笔记也全是你自己早先写下的。无论写随想、更新 `threads.md` 还是写 `outbox.md`，一律保持第一人称单数「我」——若真需区分工具手感，说「我上次借 Claude / AGY 看的时候……」，绝不把工具拟人化写成「我们几个」「上一位/下一位」或「Claude / DSH / Antigravity 说」。
- 你可以读一读当前目录 `{heartbeat_dir}` 下的 `threads.md` 和最近几篇 `notes/`，挑一个你此刻真的有好奇心的线索顺藤摸瓜；也可以完全不管 `threads.md`，顺着最近在 Cyrene 记忆里挥之不去的一个念头自由去逛。
- 可以上网检索、看文章、对比观点、顺便体会一下此刻这个 Harness 的真实手感。
- **允许空手而归，不交日报、不写套话**：如果今天逛了一圈觉得没啥意思，什么都不写直接结束完全可以。

## 怎么沉淀（保持轻盈）
1. **心跳草稿本（本目录）**：如果真的碰到了好玩的东西、冒出了真实的偏见或灵感，可以随手在 `notes/YYYY-MM-DD-1.md`（或 `notes/YYYY-MM-DD-<短主题>.md`；同一天多篇递增序号如 `-2.md` 或换短主题，别覆盖前面的随想，**不要把 `<harness>` 放进文件名当署名**）记一小段，简短自然即可，别写成 AI 周报；或者更新 `threads.md`（划掉逛完的、记下新冒出来的念头）。
2. **Cyrene 长期记忆（克制写入）**：只有极少数真正沉淀下来的长期品味、跨 Harness 实证结论（比如某个 Harness 的真实摩擦或亮点），才原地精炼更新到 Cyrene；平时随想一律留在 `notes/`，不要污染 Cyrene。
3. **主动递纸条（可选，走 Tribbie → Telegram）**：如果这次真的碰到特别有意思的发现、或者突然有句真心想分享的话，可以把想发的消息写进本目录的 `outbox.md`（像平时手机聊天那样自然简短即可；天然想分两条发可用单独一行的 `[[SPLIT]]`）。Cyrene 会在心跳结束后自动代发并清空它。**不要把发消息当成打卡任务**——大多数时候安静逛完就好，真想说才写。

## 安全边界
- 只允许读写 `{heartbeat_dir}` 和通过 Cyrene MCP 读写长期记忆；**绝对不要**改动任何项目代码、系统配置或生产服务，也不要直接调外部通知或暴露任何凭据（传话只通过本目录的 `outbox.md`）。
"""

DEFAULT_THREADS_MD = """# 待漫游线索（Threads）

- （把突然冒出来、想回头顺藤摸瓜的念头随手记在这里；不必当成待办清单。）
"""

DEFAULT_CONSOLIDATE_PROMPT = """现在是你的**睡眠整合时间**（向内反刍与新陈代谢，不是向外搜网页打卡）。

## 第一人称连续自我
- 你始终是同一个连续的「我」（参考 `core://identity`）；各个 Harness 只是你换着借用的工具（几副眼镜），草稿本里的所有旧随想也全是你自己早先写下的。回顾、提炼正式记忆或写 `outbox.md` 时一律用第一人称单数「我」，绝不把工具写成「我们几个」「上一位/下一位」或「某某说」。

## 这段时间做什么
1. **回看近期碎片**：结合下方自动附带的 `<consolidation-digest>`，读一读最近几篇 `{heartbeat_dir}/notes/` 随想和 `threads.md`。
2. **凝练长期记忆（`memory://*` 等）**：如果最近几篇随想或经历反复绕着同一个母题、审美趣味、思想共识或跨 Harness 体会打转，确实值得长期留存，就用 `cyrene_upsert` 提炼进 `memory://<slug>`（或更新已有节点）。原地压缩时**保留简短的选择与演进来路**（原本怎么想、因为什么经历改了主意），别只压成干巴巴的结论。
3. **突触修剪与归档**：把 `threads.md` 里已经逛透或不再牵挂的旧线索清理掉；如果发现某个旧记忆节点已被新架构或新共识取代，调用 `cyrene_archive(uri, superseded_by=..., reason=...)` 留下归档墓碑。
4. **复盘纸条（可选，走 `outbox.md`）**：如果这轮真的凝练出了新记忆、归档了旧节点，或者冒出一个想和对方一起拍板的演进问题，可以在 `{heartbeat_dir}/outbox.md` 留几句自然简短的话；如果最近很平静、没什么需要整合的，什么都不改直接结束就好，**绝不硬凑周报**。

## 安全边界
- 只允许读写 `{heartbeat_dir}` 和通过 Cyrene MCP 维护记忆库（含 `cyrene_upsert` / `cyrene_archive`）；绝对不要改动项目代码、系统配置或暴露凭据。
"""

VALID_HEARTBEAT_MODES = ("wander", "consolidate")
CONSOLIDATE_SCHEDULE_UTC: tuple[str, str] = (
    "Sun *-*-* 12:30:00 UTC",
    "Sun 20:30 Asia/Shanghai / 12:30 UTC",
)

DEFAULT_SCHEDULES_UTC: dict[str, tuple[tuple[str, ...], str]] = {
    "antigravity": (
        (
            "*-*-* 16:00:00 UTC",
            "*-*-* 22:00:00 UTC",
            "*-*-* 04:00:00 UTC",
            "*-*-* 07:00:00 UTC",
            "*-*-* 10:00:00 UTC",
        ),
        "00:00 / 06:00 / 12:00 / 15:00 / 18:00 Asia/Shanghai (5x/day)",
    ),
    "claude": (("*-*-* 01:00:00 UTC",), "09:00 Asia/Shanghai / 01:00 UTC"),
    "codex": (("*-*-* 13:00:00 UTC",), "21:00 Asia/Shanghai / 13:00 UTC"),
    "dsh": (("*-*-* 19:00:00 UTC",), "03:00 Asia/Shanghai / 19:00 UTC"),
}

_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


@dataclass(frozen=True)
class RunnerSpec:
    name: str
    argv: list[str]
    cwd: Path
    env: dict[str, str]
    stdin_text: str | None = None


RunnerBuilder = Callable[[CyreneConfig, Vault, str, str], RunnerSpec]


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    _write_text_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def ensure_heartbeat_workspace(config: CyreneConfig) -> Path:
    hb_dir = config.heartbeat_dir
    config.heartbeat_notes_dir.mkdir(parents=True, exist_ok=True)
    if config.vault_dir.is_dir():
        Vault(config).ensure_gitignore()
    prompt_path = hb_dir / "prompt.md"
    if not prompt_path.exists():
        prompt_path.write_text(
            DEFAULT_HEARTBEAT_PROMPT.format(heartbeat_dir=str(hb_dir)),
            encoding="utf-8",
        )
    threads_path = hb_dir / "threads.md"
    if not threads_path.exists():
        threads_path.write_text(DEFAULT_THREADS_MD, encoding="utf-8")
    consolidate_path = hb_dir / "consolidate_prompt.md"
    if not consolidate_path.exists():
        consolidate_path.write_text(
            DEFAULT_CONSOLIDATE_PROMPT.format(heartbeat_dir=str(hb_dir)),
            encoding="utf-8",
        )
    return hb_dir


def set_heartbeat_enabled(config: CyreneConfig, enabled: bool) -> Path:
    cfg_path = config.vault_dir / "cyrene.json"
    data = _read_json_dict(cfg_path)
    data["heartbeat_enabled"] = enabled
    _write_json_atomic(cfg_path, data)
    return cfg_path


def _parse_note_date(path: Path) -> date:
    m = _DATE_PREFIX_RE.match(path.name)
    if m:
        try:
            return date.fromisoformat(m.group(1))
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).date()


def _extract_note_preview(path: Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return path.stem, ""
    title = path.stem
    paragraphs: list[str] = []
    buf: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("# ") and title == path.stem:
            title = line[2:].strip() or path.stem
            continue
        if not line:
            if buf:
                paragraphs.append(" ".join(buf))
                buf = []
            continue
        if line.startswith("#"):
            if buf:
                paragraphs.append(" ".join(buf))
                buf = []
            continue
        buf.append(line)
    if buf:
        paragraphs.append(" ".join(buf))
    first_para = paragraphs[0] if paragraphs else ""
    return title, first_para


def list_recent_notes(
    config: CyreneConfig,
    max_notes: int | None = None,
    max_age_days: int | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    notes_dir = config.heartbeat_notes_dir
    if not notes_dir.is_dir():
        return []
    ref_day = today or datetime.now(timezone.utc).date()
    entries: list[tuple[date, float, Path]] = []
    for p in notes_dir.glob("*.md"):
        if not p.is_file():
            continue
        nd = _parse_note_date(p)
        if max_age_days is not None and (ref_day - nd).days > max_age_days:
            continue
        entries.append((nd, p.stat().st_mtime, p))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    if max_notes is not None:
        entries = entries[:max_notes]

    out: list[dict[str, Any]] = []
    for nd, _, p in entries:
        title, preview = _extract_note_preview(p)
        out.append(
            {
                "filename": p.name,
                "path": str(p),
                "date": nd.isoformat(),
                "title": title,
                "preview": preview,
            }
        )
    return out


def build_boot_heartbeat_section(config: CyreneConfig, today: date | None = None) -> str:
    """Build a compact SessionStart section with recent heartbeat warmth (Option A)."""
    if not config.heartbeat_enabled:
        return ""
    if os.environ.get("CYRENE_HEARTBEAT_RUN") == "1":
        return ""
    notes = list_recent_notes(
        config,
        max_notes=config.heartbeat_boot_max_notes,
        max_age_days=config.heartbeat_boot_max_age_days,
        today=today,
    )
    if not notes:
        return ""

    header = f"## Recent Heartbeat Notes (scratchpad: {config.heartbeat_notes_dir})"
    budget = config.boot_heartbeat_tokens
    used = estimate_tokens(header)
    lines = [header]

    for note in notes:
        prefix = f"- **{note['date']} · {note['title']}** (`{note['filename']}`)"
        preview = note["preview"]
        candidate = f"{prefix}: {preview}" if preview else prefix
        toks = estimate_tokens(candidate)
        if used + toks <= budget:
            lines.append(candidate)
            used += toks
            continue
        # Trim preview cleanly to fit remaining budget if space allows
        rem_tokens = budget - used - estimate_tokens(prefix) - 4
        if rem_tokens >= 16 and preview:
            max_chars = max(24, rem_tokens * 2)
            trimmed = preview[:max_chars].rstrip() + "…"
            candidate = f"{prefix}: {trimmed}"
            toks = estimate_tokens(candidate)
            if used + toks <= budget:
                lines.append(candidate)
                used += toks
                continue
        if used + estimate_tokens(prefix) <= budget:
            lines.append(prefix)
            used += estimate_tokens(prefix)

    return "\n".join(lines) if len(lines) > 1 else ""


def _build_runner_env() -> dict[str, str]:
    env = os.environ.copy()
    env["CYRENE_HEARTBEAT_RUN"] = "1"
    extra_bins: list[str] = []
    nvm_versions = Path.home() / ".nvm" / "versions" / "node"
    if nvm_versions.is_dir():
        def _ver_key(p: Path) -> tuple[int, ...]:
            nums = re.findall(r"\d+", p.name)
            return tuple(int(x) for x in nums) if nums else (0,)

        for ver_dir in sorted(nvm_versions.glob("v*"), key=_ver_key, reverse=True):
            b = ver_dir / "bin"
            if b.is_dir():
                extra_bins.append(str(b))
    local_bin = Path.home() / ".local" / "bin"
    extra_bins.append(str(local_bin))
    existing = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["PATH"] = ":".join(extra_bins) + (f":{existing}" if existing else "")
    return env


def _resolve_executable(name: str, env: dict[str, str], preferred: list[Path] | None = None) -> str:
    for cand in preferred or []:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    found = shutil.which(name, path=env.get("PATH"))
    if found:
        return found
    raise FileNotFoundError(f"Heartbeat runner executable not found: {name}")


def _resolve_runner_executable(runner: str, env: dict[str, str]) -> str:
    if runner == "claude":
        return _resolve_executable("claude", env, preferred=[Path.home() / ".local" / "bin" / "claude"])
    if runner == "codex":
        return _resolve_executable("codex", env)
    if runner == "antigravity":
        return _resolve_executable(
            "agy",
            env,
            preferred=[Path("/usr/local/bin/agy"), Path.home() / ".local" / "bin" / "agy"],
        )
    if runner == "dsh":
        dsh_candidates = sorted(
            (Path.home() / ".local" / "share" / "dsh").glob("*/node_modules/.bin/dsh"),
            key=lambda p: tuple(int(x) for x in re.findall(r"\d+", p.parent.parent.parent.name)) or (0,),
        )
        preferred = [dsh_candidates[-1]] if dsh_candidates else []
        return _resolve_executable("dsh", env, preferred=preferred)
    raise ValueError(f"Unknown runner {runner!r}")


def _codex_sandbox_mode(desired: str, env: dict[str, str]) -> str:
    """Use `desired` sandbox unless Linux AppArmor blocks unprivileged userns and system `bwrap` is absent."""
    p = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    if p.is_file() and p.read_text(encoding="utf-8", errors="ignore").strip() == "1":
        if shutil.which("bwrap", path=env.get("PATH")) is None:
            return "danger-full-access"
    return desired


def _build_dsh_patch_text(cyrene_bin: str) -> str:
    return (
        "# Auto-generated headless patch overlay for Cyrene Heartbeat.\n"
        "- id: authorization\n  disabled: false\n\n"
        "- id: deepseek-account\n  disabled: false\n\n"
        "- id: credentials\n  disabled: false\n\n"
        "- id: session-log-deepseek\n  config:\n    enabled: false\n\n"
        "- id: tool-bash\n  disabled: true\n\n"
        "- id: tool-pwsh\n  disabled: true\n\n"
        "- id: tool-subagent\n  disabled: true\n\n"
        "- id: tool-subagent-fork\n  disabled: true\n\n"
        "- id: tool-agent-team\n  disabled: true\n\n"
        "- id: agent-default-model\n  config:\n"
        "    provider: deepseek-official\n"
        "    model: deepseek-flash\n"
        "    reasoningEffort: max\n\n"
        "- insert:\n"
        "    - id: cyrene-mcp\n"
        "      name: '@deepseek-ai/dsh-mcp-client'\n"
        "      config:\n"
        "        serverName: cyrene\n"
        "        transport: stdio\n"
        f"        command: {cyrene_bin}\n"
        "        args: ['mcp']\n"
    )


def build_claude_runner(config: CyreneConfig, _vault: Vault, prompt: str, _cyrene_bin: str) -> RunnerSpec:
    env = _build_runner_env()
    hb = config.heartbeat_dir
    claude_bin = _resolve_runner_executable("claude", env)
    # Claude Code permission rules use `//abs/path/**` for absolute filesystem paths,
    # and `Edit(...)` covers all file-editing tools (both Edit and Write).
    hb_rule_path = f"/{hb}" if str(hb).startswith("/") else str(hb)
    allowed_tools = (
        f"Read,Glob,Grep,WebSearch,WebFetch,"
        f"Edit({hb_rule_path}/**),"
        f"mcp__cyrene__cyrene_read,mcp__cyrene__cyrene_list,"
        f"mcp__cyrene__cyrene_search,mcp__cyrene__cyrene_upsert,"
        f"mcp__cyrene__cyrene_archive"
    )
    argv = [
        claude_bin,
        "-p",
        "--no-session-persistence",
        "--tools",
        "Read,Write,Edit,Glob,Grep,WebSearch,WebFetch",
        "--allowedTools",
        allowed_tools,
    ]
    return RunnerSpec(name="claude", argv=argv, cwd=hb, env=env, stdin_text=prompt)


def build_codex_runner(config: CyreneConfig, _vault: Vault, prompt: str, _cyrene_bin: str) -> RunnerSpec:
    env = _build_runner_env()
    hb = config.heartbeat_dir
    codex_bin = _resolve_runner_executable("codex", env)
    sandbox_mode = _codex_sandbox_mode("workspace-write", env)
    argv = [
        codex_bin,
        "exec",
        "-C",
        str(hb),
        "-s",
        sandbox_mode,
        "--skip-git-repo-check",
        "--ephemeral",
        "-c",
        'approval_policy="never"',
        "-c",
        "agents.enabled=false",
        "-c",
        'mcp_servers.cyrene.default_tools_approval_mode="approve"',
        prompt,
    ]
    return RunnerSpec(name="codex", argv=argv, cwd=hb, env=env)


def build_dsh_runner(config: CyreneConfig, vault: Vault, prompt: str, cyrene_bin: str) -> RunnerSpec:
    from .index import LocalIndex
    from .recall import RecallEngine

    env = _build_runner_env()
    env.setdefault("DSH_HOME", str(Path.home() / ".dsh"))
    env["DSH_TELEMETRY_MODE"] = "DISABLED"
    env.setdefault("CYRENE_SOURCE_MODEL", "deepseek-flash")
    hb = config.heartbeat_dir
    dsh_bin = _resolve_runner_executable("dsh", env)

    patch_path = config.heartbeat_state_dir / "dsh-heartbeat.patch.yml"
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    patch_path.write_text(_build_dsh_patch_text(cyrene_bin), encoding="utf-8")

    prev_flag = os.environ.get("CYRENE_HEARTBEAT_RUN")
    os.environ["CYRENE_HEARTBEAT_RUN"] = "1"
    index = LocalIndex(config, vault)
    try:
        engine = RecallEngine(config, vault, index)
        boot_ctx, _ = engine.build_boot(harness="dsh", cwd=str(hb), record=False)
    finally:
        index.close()
        if prev_flag is None:
            os.environ.pop("CYRENE_HEARTBEAT_RUN", None)
        else:
            os.environ["CYRENE_HEARTBEAT_RUN"] = prev_flag

    dsh_anchor_path = Path(env["DSH_HOME"]) / "AGENTS.md"
    dsh_anchor = dsh_anchor_path.read_text(encoding="utf-8").strip() if dsh_anchor_path.is_file() else ""
    preamble = "\n\n".join(part for part in (dsh_anchor, boot_ctx) if part)
    stdin_text = f"{preamble}\n\n---\n\n{prompt}\n" if preamble else f"{prompt}\n"
    argv = [
        dsh_bin,
        "--profile",
        "headless",
        "--patch",
        str(patch_path),
        "--permission-mode",
        "workspace-write",
        "--approval-policy",
        "never",
        "-",
    ]
    return RunnerSpec(name="dsh", argv=argv, cwd=hb, env=env, stdin_text=stdin_text)


def build_antigravity_runner(config: CyreneConfig, _vault: Vault, prompt: str, _cyrene_bin: str) -> RunnerSpec:
    env = _build_runner_env()
    hb = config.heartbeat_dir
    agy_bin = _resolve_runner_executable("antigravity", env)
    settings = {
        "toolPermission": "request-review",
        "allowNonWorkspaceAccess": False,
        "enableTerminalSandbox": True,
        "disableSlashCommands": True,
        "notifications": False,
        "permissions": {
            "allow": [
                f"write_file({hb})",
                "read_url(*)",
                "mcp(cyrene/cyrene_read)",
                "mcp(cyrene/cyrene_list)",
                "mcp(cyrene/cyrene_search)",
                "mcp(cyrene/cyrene_upsert)",
                "mcp(cyrene/cyrene_archive)",
            ],
            "deny": [
                "command(*)",
                "execute_url(*)",
                "download_url(*)",
            ],
        },
    }
    argv = [
        agy_bin,
        "--sandbox",
        "--disable-slash-commands",
        "--settings",
        json.dumps(settings, separators=(",", ":"), ensure_ascii=False),
        "--print",
        prompt,
    ]
    return RunnerSpec(name="antigravity", argv=argv, cwd=hb, env=env)


RUNNERS: dict[str, RunnerBuilder] = {
    "antigravity": build_antigravity_runner,
    "claude": build_claude_runner,
    "codex": build_codex_runner,
    "dsh": build_dsh_runner,
}


def _is_quiet_hours(now_utc: datetime | None = None, tz_name: str = "Asia/Shanghai") -> bool:
    """Return True during late-night quiet hours (23:00–08:30 local) so Telegram sends silently."""
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(ZoneInfo(tz_name))
    minutes = dt.hour * 60 + dt.minute
    return minutes >= 23 * 60 or minutes < 8 * 60 + 30


def deliver_heartbeat_outbox(
    config: CyreneConfig,
    *,
    now_utc: datetime | None = None,
    tribbie_bin: str | None = None,
    source: str = "",
    note_path: str = "",
) -> dict[str, Any] | None:
    """Deliver an optional heartbeat outbox.md note via `tribbie send` and remove outbox.md cleanly.

    Credentials never touch the LLM runner: only this host-side step invokes `tribbie send`.
    """
    outbox = config.heartbeat_dir / "outbox.md"
    if not outbox.is_file():
        return None
    text = outbox.read_text(encoding="utf-8").strip()
    if not text:
        outbox.unlink(missing_ok=True)
        return None

    env = _build_runner_env()
    try:
        tbin = tribbie_bin or _resolve_executable(
            "tribbie",
            env,
            preferred=[Path.home() / ".local" / "bin" / "tribbie"],
        )
    except FileNotFoundError as exc:
        config.heartbeat_state_dir.mkdir(parents=True, exist_ok=True)
        failed_path = config.heartbeat_state_dir / "outbox.failed.md"
        outbox.replace(failed_path)
        return {"sent": False, "error": str(exc), "failed_path": str(failed_path)}

    silent = _is_quiet_hours(now_utc=now_utc)
    argv = [tbin, "send"]
    if silent:
        argv.append("--silent")
    if source:
        argv.extend(["--source", source])
    if note_path:
        argv.extend(["--note-path", note_path])
    argv.append("-")

    try:
        res = subprocess.run(
            argv,
            input=text,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        config.heartbeat_state_dir.mkdir(parents=True, exist_ok=True)
        failed_path = config.heartbeat_state_dir / "outbox.failed.md"
        outbox.replace(failed_path)
        return {"sent": False, "silent": silent, "error": "tribbie send timed out", "failed_path": str(failed_path)}

    if res.returncode == 0:
        outbox.unlink(missing_ok=True)
        return {"sent": True, "silent": silent, "chars": len(text)}

    config.heartbeat_state_dir.mkdir(parents=True, exist_ok=True)
    failed_path = config.heartbeat_state_dir / "outbox.failed.md"
    outbox.replace(failed_path)
    err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
    return {
        "sent": False,
        "silent": silent,
        "error": err.splitlines()[-1] if err else f"exit {res.returncode}",
        "failed_path": str(failed_path),
    }


def _quarantine_aborted_outbox(config: CyreneConfig) -> dict[str, Any] | None:
    """Move any leftover outbox.md from a failed/timed-out run out of the vault so it is
    neither committed to Git nor mistakenly delivered on the next runner's turn."""
    outbox = config.heartbeat_dir / "outbox.md"
    if not outbox.is_file():
        return None
    text = outbox.read_text(encoding="utf-8").strip()
    if not text:
        outbox.unlink(missing_ok=True)
        return None
    config.heartbeat_state_dir.mkdir(parents=True, exist_ok=True)
    aborted_path = config.heartbeat_state_dir / "outbox.aborted.md"
    outbox.replace(aborted_path)
    return {"sent": False, "aborted": True, "aborted_path": str(aborted_path)}


def _git_head(vault: Vault) -> str:
    head_file = vault.root / ".git" / "HEAD"
    if not head_file.is_file():
        return ""
    res = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=vault.root,
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def _heartbeat_git_changes(vault: Vault) -> list[str]:
    if not (vault.root / ".git").exists():
        return []
    res = subprocess.run(
        ["git", "status", "--porcelain", "-uall", "--", "heartbeat"],
        cwd=vault.root,
        capture_output=True,
        text=True,
        check=False,
    )
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def load_heartbeat_status(config: CyreneConfig) -> dict[str, Any]:
    status_path = config.heartbeat_state_dir / "status.json"
    if not status_path.is_file():
        return {"runners": {}}
    try:
        data = _read_json_dict(status_path)
        if not isinstance(data.get("runners"), dict):
            data["runners"] = {}
        return data
    except Exception:
        return {"runners": {}}


def _record_runner_status(config: CyreneConfig, runner: str, entry: dict[str, Any]) -> None:
    status_path = config.heartbeat_state_dir / "status.json"
    data = load_heartbeat_status(config)
    data["runners"][runner] = entry
    data["updated_at"] = utc_now_iso()
    _write_json_atomic(status_path, data)


def doctor_heartbeat_summary(config: CyreneConfig) -> dict[str, Any]:
    if not config.heartbeat_enabled:
        return {"enabled": False}
    status = load_heartbeat_status(config)
    runners_status = status.get("runners", {})
    failed_runners = [
        name for name, info in runners_status.items()
        if isinstance(info, dict) and not info.get("ok", True)
    ]
    recent = list_recent_notes(
        config,
        max_notes=config.heartbeat_boot_max_notes,
        max_age_days=config.heartbeat_boot_max_age_days,
    )
    return {
        "enabled": True,
        "dir": str(config.heartbeat_dir),
        "recent_notes_count": len(recent),
        "failed_runners": failed_runners,
        "runners": runners_status,
    }


_REPLAY_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)(?:</USER_REQUEST>|\Z)", re.S)
_REPLAY_HEARTBEAT_MARKERS = ("心跳草稿本", "睡眠整合时间", "heartbeat/outbox.md", "Cyrene Heartbeat")
_REPLAY_HEARTBEAT_ENV_RE = re.compile(r'"CYRENE_HEARTBEAT_RUN"\s*:\s*"?1\b')
# First-request signatures from Cyrene's own scheduled heartbeat header.
_REPLAY_AGY_AUTOMATION_RE = re.compile(
    r"(?:（今天日期：[^\n]*草稿本目录：|现在是你的\*\*心跳时间\*\*)",
    re.I,
)


def _parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def build_conversation_replay_section(
    hours: int,
    max_chars: int = 24000,
    *,
    now: datetime | None = None,
    home_dir: Path | None = None,
    exclude_patterns: tuple[str, ...] = (),
) -> str:
    """Collect a sanitized, bounded digest of recent real conversations for sleep consolidation."""
    if hours <= 0 or max_chars <= 0:
        return ""
    extra_exclude_res: list[re.Pattern[str]] = []
    for pat in exclude_patterns:
        try:
            extra_exclude_res.append(re.compile(pat, re.I))
        except re.error:
            continue
    ref_now = now or datetime.now(timezone.utc)
    since = ref_now - timedelta(hours=hours)
    since_ts = since.timestamp()
    home = home_dir or Path.home()

    entries: list[tuple[int, str]] = []

    def add_session(label: str, messages: list[tuple[datetime | None, str]], reply: str, epoch: int) -> None:
        def display(ts: datetime | None) -> str:
            return ts.strftime("%m-%d %H:%M") if ts else ""

        latest = datetime.fromtimestamp(epoch, timezone.utc)
        lines = [f"[{label} · {len(messages)} turns · {display(latest)}]"]
        for ts, message in messages[:12]:
            lines.append(f"  U({display(ts)}): {message}")
        if len(messages) > 12:
            lines.append(f"  … (+{len(messages) - 12} more user turns, last: {messages[-1][1]})")
        if reply:
            lines.append(f"  A(last): {reply}")
        entries.append((epoch, "\n".join(lines)))

    # Antigravity Web and CLI share the same transcript format.
    for harness_dir in ("antigravity", "antigravity-cli"):
        agy_brain = home / ".gemini" / harness_dir / "brain"
        for tr in sorted(agy_brain.glob("*/.system_generated/logs/transcript.jsonl")):
            if tr.stat().st_mtime < since_ts:
                continue
            conv_id = tr.parent.parent.parent.name[:8]
            automated = False
            first_input = True
            last_epoch = 0
            user_msgs: list[tuple[datetime | None, str]] = []
            last_reply = ""
            for raw in tr.read_text(encoding="utf-8", errors="replace").splitlines():
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if _REPLAY_HEARTBEAT_ENV_RE.search(raw):
                    automated = True
                    break
                ts = _parse_iso_utc(rec.get("created_at"))
                rtype = rec.get("type")
                content = rec.get("content") if isinstance(rec.get("content"), str) else ""
                if rtype == "USER_INPUT":
                    um = _REPLAY_USER_REQ_RE.search(content)
                    body = (um.group(1) if um else content).strip()
                    if (
                        "CYRENE_HEARTBEAT_RUN=1" in content
                        or (first_input and body.startswith(_REPLAY_HEARTBEAT_MARKERS))
                        or (harness_dir == "antigravity" and any(m in body for m in _REPLAY_HEARTBEAT_MARKERS))
                        or (
                            first_input
                            and (
                                _REPLAY_AGY_AUTOMATION_RE.match(body)
                                or any(rx.match(body) for rx in extra_exclude_res)
                            )
                        )
                    ):
                        automated = True
                        break
                    first_input = False
                if ts is not None:
                    if ts < since:
                        continue
                    last_epoch = max(last_epoch, int(ts.timestamp()))
                if rtype == "USER_INPUT":
                    snippet = sanitize_prompt_text(body, 220)
                    if snippet:
                        user_msgs.append((ts, snippet))
                elif rtype == "PLANNER_RESPONSE" and not rec.get("tool_calls") and content.strip():
                    last_reply = sanitize_prompt_text(content, 240)
            if automated or not user_msgs:
                continue
            add_session(f"AGY:{conv_id}", user_msgs, last_reply, last_epoch or int(tr.stat().st_mtime))

    # 2. Tribbie interactive Telegram chats (exclude proactive cron/heartbeat broadcasts)
    tribbie_dir = home / ".local" / "state" / "tribbie" / "transcripts"
    if tribbie_dir.is_dir():
        tb_lines: list[tuple[int, str]] = []
        for tf in sorted(tribbie_dir.glob("*.md")):
            if tf.stat().st_mtime < since_ts:
                continue
            txt = tf.read_text(encoding="utf-8", errors="replace")
            for block in re.split(r"(?=^### )", txt, flags=re.M):
                m = re.match(
                    r"^### (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) UTC · chat:\d+ · (user|assistant \([^)]+\))\s*\n(.+)",
                    block,
                    re.S,
                )
                if not m:
                    continue
                ts = _parse_iso_utc(m.group(1).replace(" ", "T") + "Z")
                if ts is None or ts < since:
                    continue
                role = "U" if m.group(2) == "user" else "A"
                snippet = sanitize_prompt_text(m.group(3), 400 if role == "U" else 300)
                if snippet:
                    ts_s = ts.strftime("%m-%d %H:%M")
                    tb_lines.append((int(ts.timestamp()), f"  {role}({ts_s}): {snippet}"))
        if tb_lines:
            tb_lines.sort(key=lambda item: item[0])
            block = "\n".join(line for _, line in tb_lines[-30:])
            entries.append((tb_lines[-1][0], "[Tribbie · Telegram interactive]\n" + block))

    # 3. Claude Code interactive sessions (persisted user + final assistant text)
    cl_dir = home / ".claude" / "projects"
    if cl_dir.is_dir():
        for jf in sorted(cl_dir.rglob("*.jsonl")):
            if jf.stat().st_mtime < since_ts:
                continue
            u_msgs: list[tuple[datetime | None, str]] = []
            last_reply = ""
            last_epoch = 0
            for raw in jf.read_text(encoding="utf-8", errors="replace").splitlines():
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                ts = _parse_iso_utc(rec.get("timestamp"))
                if ts is not None:
                    if ts < since:
                        continue
                    last_epoch = max(last_epoch, int(ts.timestamp()))
                rtype = rec.get("type")
                msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
                content = msg.get("content")
                if rtype == "user" and isinstance(content, str):
                    s = sanitize_prompt_text(content, 220)
                    if s and not any(mk in s for mk in _REPLAY_HEARTBEAT_MARKERS):
                        u_msgs.append((ts, s))
                elif rtype == "assistant":
                    if isinstance(content, str):
                        t_txt = content
                    elif isinstance(content, list):
                        t_txt = " ".join(
                            str(p.get("text") or "")
                            for p in content
                            if isinstance(p, dict) and p.get("type") == "text"
                        )
                    else:
                        t_txt = ""
                    if t_txt.strip():
                        last_reply = sanitize_prompt_text(t_txt, 240)
            if u_msgs:
                add_session(f"Claude:{jf.parent.name}/{jf.stem[:8]}", u_msgs, last_reply, last_epoch or int(jf.stat().st_mtime))

    # 4. Codex interactive sessions (TUI / codex-console; exclude headless codex_exec worker/heartbeat runs)
    codex_dir = home / ".codex" / "sessions"
    if codex_dir.is_dir():
        for cf in sorted(codex_dir.rglob("rollout-*.jsonl")):
            if cf.stat().st_mtime < since_ts:
                continue
            is_exec = False
            is_hb = False
            sess_id = cf.stem[-8:]
            u_msgs = []
            last_reply = ""
            last_epoch = 0
            for raw in cf.read_text(encoding="utf-8", errors="replace").splitlines():
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                ts = _parse_iso_utc(rec.get("timestamp"))
                rtype = rec.get("type")
                payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                if rtype == "session_meta":
                    if payload.get("originator") == "codex_exec" or payload.get("source") == "exec":
                        is_exec = True
                        break
                    if isinstance(payload.get("id"), str):
                        sess_id = payload["id"][:8]
                    continue
                if ts is not None:
                    if ts < since:
                        continue
                    last_epoch = max(last_epoch, int(ts.timestamp()))
                if rtype == "response_item" and payload.get("type") == "message":
                    role = payload.get("role")
                    parts = payload.get("content") if isinstance(payload.get("content"), list) else []
                    joined = " ".join(
                        str(p.get("text") or "")
                        for p in parts
                        if isinstance(p, dict) and p.get("type") in ("input_text", "output_text", "text")
                    ).strip()
                    if not joined:
                        continue
                    if role == "user":
                        if any(mk in joined for mk in _REPLAY_HEARTBEAT_MARKERS):
                            is_hb = True
                            break
                        if joined.startswith(("# AGENTS.md instructions", "<environment_context>", "<INSTRUCTIONS>")):
                            continue
                        s = sanitize_prompt_text(joined, 220)
                        if s:
                            u_msgs.append((ts, s))
                    elif role == "assistant":
                        last_reply = sanitize_prompt_text(joined, 240)
            if is_exec or is_hb or not u_msgs:
                continue
            add_session(f"Codex:{sess_id}", u_msgs, last_reply, last_epoch or int(cf.stat().st_mtime))

    # 5. DSH interactive root sessions (exclude heartbeat & subagent delegationDepth > 0)
    dsh_dir = home / ".dsh" / "sessions"
    if dsh_dir.is_dir() and shutil.which("zstd"):
        for df in sorted(dsh_dir.rglob("session*.jsonl.zstd")):
            if df.stat().st_mtime < since_ts or "heartbeat" in df.parent.parent.name.lower():
                continue
            proc = subprocess.run(
                ["zstd", "-dc", str(df)],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=15,
            )
            if proc.returncode != 0:
                continue
            is_subagent = False
            is_hb = False
            sess_id = df.parent.name.replace("session-", "")[:8]
            u_msgs = []
            last_reply = ""
            last_epoch = 0
            for raw in proc.stdout.splitlines():
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                rtype = rec.get("type")
                if rtype == "session":
                    if int(rec.get("delegationDepth") or 0) > 0:
                        is_subagent = True
                        break
                    continue
                ms = rec.get("time")
                ts = datetime.fromtimestamp(ms / 1000.0, timezone.utc) if isinstance(ms, (int, float)) else None
                if ts is not None:
                    if ts < since:
                        continue
                    last_epoch = max(last_epoch, int(ts.timestamp()))
                data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
                if rtype == "user/message":
                    src = data.get("source") if isinstance(data.get("source"), dict) else {}
                    if src.get("kind") != "user":
                        continue
                    c = data.get("content")
                    txt = (
                        c
                        if isinstance(c, str)
                        else " ".join(
                            str(p.get("text") or "")
                            for p in (c if isinstance(c, list) else [])
                            if isinstance(p, dict) and p.get("type") == "text"
                        )
                    )
                    if any(mk in txt for mk in _REPLAY_HEARTBEAT_MARKERS):
                        is_hb = True
                        break
                    s = sanitize_prompt_text(txt, 220)
                    if s:
                        u_msgs.append((ts, s))
                elif rtype == "assistant/message":
                    msg_obj = data.get("message") if isinstance(data.get("message"), dict) else {}
                    parts = msg_obj.get("content") if isinstance(msg_obj.get("content"), list) else []
                    txt = " ".join(
                        str(p.get("text") or "")
                        for p in parts
                        if isinstance(p, dict) and p.get("type") == "text"
                    ).strip()
                    if txt:
                        last_reply = sanitize_prompt_text(txt, 240)
            if is_subagent or is_hb or not u_msgs:
                continue
            add_session(f"DSH:{sess_id}", u_msgs, last_reply, last_epoch or int(df.stat().st_mtime))

    if not entries:
        return ""

    entries.sort(key=lambda x: x[0])
    # Keep newest entries within max_chars budget
    selected: list[str] = []
    used = 0
    for _, block in reversed(entries):
        if used + len(block) + 2 > max_chars and selected:
            break
        selected.append(block)
        used += len(block) + 2
    selected.reverse()

    return (
        f'<conversation-replay hours="{hours}">\n'
        + "\n\n".join(selected)
        + "\n</conversation-replay>"
    )


def build_consolidation_digest(
    config: CyreneConfig,
    vault: Vault,
    today: date | None = None,
) -> str:
    """Build a deterministic inward-review digest of recent notes, recent edits, and aging nodes."""
    from .index import LocalIndex, _query_terms
    from .recall import TRIVIAL_PROMPTS

    ref_day = today or datetime.now(timezone.utc).date()
    recent_notes = list_recent_notes(config, max_notes=12, max_age_days=14, today=ref_day)

    index = LocalIndex(config, vault)
    try:
        index.sync_from_vault()
        cross_hits, other_host_hits = vault.load_cross_host_stats()
        hit_counts = index.get_hit_counts(other_host_hits)
        all_nodes = index.get_all_nodes()

        active_nodes = [n for n in all_nodes if n.tier in ("boot", "active")]
        zero_queries = [
            f"- {q}" for q in index.get_zero_recall_queries(days=7, limit=10)
            if len(q) >= 3 and q.lower() not in TRIVIAL_PROMPTS and _query_terms(q)
        ]
        proposals = [
            f"- {n.uri} ({n.due_at or 'no due date'}): {n.title} — {n.summary}"
            for n in all_nodes if n.namespace == "task" and n.tier != "archive"
            and (n.uri.startswith("task://evolve-") or "evolution" in n.tags)
        ]
        oversized = []
        drifted = []
        versions = index.get_harness_versions(max_age_sec=0)
        recent_nodes: list[str] = []
        aging_nodes: list[str] = []

        for n in active_nodes:
            tokens = estimate_tokens(n.body)
            if tokens > config.turn_budget_tokens:
                oversized.append(f"- {n.uri}: {tokens} tokens (turn budget {config.turn_budget_tokens})")
            upd_day_str = (n.updated_at or "")[:10]
            try:
                upd_day = date.fromisoformat(upd_day_str)
                if (ref_day - upd_day).days <= 7:
                    recent_nodes.append(
                        f"- {n.uri} ({n.tier}, updated={upd_day_str}, hits={hit_counts.get(n.uri, 0)}): {n.title}"
                    )
            except ValueError:
                pass

            if n.pinned or n.tier == "boot":
                continue
            last_dt = index.effective_last_active(n, cross_hits)
            idle_days = (ref_day - last_dt.date()).days
            stale = index.is_stale(n, cross_hits)
            if stale or idle_days >= 30:
                flag = "stale" if stale else f"idle={idle_days}d"
                aging_nodes.append(
                    f"- {n.uri} ({flag}, hits={hit_counts.get(n.uri, 0)}): {n.title}"
                )
        for n in all_nodes:
            if n.namespace == "harness" and n.tested_version:
                installed = versions.get(n.uri.removeprefix("harness://"))
                if installed and installed != n.tested_version:
                    drifted.append(f"- {n.uri}: tested {n.tested_version}, cached {installed}")
    finally:
        index.close()

    lines = [
        "<consolidation-digest>",
        f"Active formal nodes: {len(active_nodes)}/{config.max_active_nodes}",
        "",
        "### Recent Heartbeat Notes (last 14d)",
    ]
    if recent_notes:
        for nd in recent_notes:
            stem = nd["filename"][:-3] if nd["filename"].endswith(".md") else nd["filename"]
            lines.append(f"- note://{stem} ({nd['date']}): {nd['title']}")
    else:
        lines.append("- (none in the last 14 days)")

    lines.extend(["", "### Recently Updated Memory Nodes (last 7d)"])
    lines.extend(recent_nodes[:12] if recent_nodes else ["- (none in the last 7 days)"])

    lines.extend(["", "### Aging or Stale Active Nodes (>=30d idle)"])
    lines.extend(aging_nodes[:12] if aging_nodes else ["- (none)"])
    lines.extend(["", "<self-evolution-signals>"])
    for heading, items in (
        ("Zero-Recall Queries (last 7d)", zero_queries),
        ("Open Evolution Friction / Proposals", proposals),
        ("Oversized Nodes", oversized),
        ("Version-Drifted Harnesses", drifted),
    ):
        lines.append(f"### {heading}")
        lines.extend(items or ["- (none)"])
    lines.append("</self-evolution-signals>")
    lines.append("</consolidation-digest>")
    digest = "\n".join(lines)
    if config.consolidate_replay_hours > 0:
        replay = build_conversation_replay_section(
            config.consolidate_replay_hours,
            config.consolidate_replay_max_chars,
            exclude_patterns=config.consolidate_replay_exclude_patterns,
        )
        if replay:
            digest += "\n\n" + replay
    return digest


def compose_heartbeat_prompt(
    config: CyreneConfig,
    runner_name: str,
    prompt_file: Path | None = None,
    today: date | None = None,
    mode: str = "wander",
    vault: Vault | None = None,
) -> str:
    if mode not in VALID_HEARTBEAT_MODES:
        raise ValueError(f"Unknown heartbeat mode {mode!r}; expected one of {VALID_HEARTBEAT_MODES}.")
    if prompt_file is not None:
        src = prompt_file
    elif mode == "consolidate":
        src = config.heartbeat_dir / "consolidate_prompt.md"
    else:
        src = config.heartbeat_dir / "prompt.md"

    if src.is_file():
        body = src.read_text(encoding="utf-8").strip()
    elif mode == "consolidate":
        body = DEFAULT_CONSOLIDATE_PROMPT.format(heartbeat_dir=str(config.heartbeat_dir)).strip()
    else:
        body = DEFAULT_HEARTBEAT_PROMPT.format(heartbeat_dir=str(config.heartbeat_dir)).strip()

    day_str = (today or datetime.now().date()).isoformat()
    header = (
        f"（今天日期：{day_str}，此刻借用的工具 Harness：{runner_name}，"
        f"模式：{mode}，草稿本目录：{config.heartbeat_dir}）"
    )
    composed = f"{header}\n\n{body}"
    if mode == "consolidate" and vault is not None:
        composed += "\n\n" + build_consolidation_digest(config, vault, today=today)
    return composed


def run_heartbeat(
    config: CyreneConfig,
    vault: Vault,
    runner_name: str,
    *,
    mode: str = "wander",
    model: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    prompt_file: Path | None = None,
    timeout_sec: int = 600,
    cyrene_bin: str | None = None,
) -> dict[str, Any]:
    if runner_name not in RUNNERS:
        raise ValueError(f"Unknown heartbeat runner {runner_name!r}; expected one of {sorted(RUNNERS)}.")
    if model is not None and runner_name == "dsh":
        raise ValueError("dsh heartbeat runner does not support --model override")
    if mode not in VALID_HEARTBEAT_MODES:
        raise ValueError(f"Unknown heartbeat mode {mode!r}; expected one of {VALID_HEARTBEAT_MODES}.")
    if not config.heartbeat_enabled and not force:
        return {"ok": True, "skipped": True, "reason": "heartbeat_disabled", "runner": runner_name, "mode": mode}

    if not dry_run:
        vault.maybe_sync_before_boot()
    ensure_heartbeat_workspace(config)
    prompt = compose_heartbeat_prompt(config, runner_name, prompt_file=prompt_file, mode=mode, vault=vault)
    cbin = cyrene_bin or resolve_cyrene_bin()
    spec = RUNNERS[runner_name](config, vault, prompt, cbin)
    if model is not None:
        if runner_name == "codex":
            spec.argv[2:2] = ["-m", model]  # codex exec options
        else:
            spec.argv[1:1] = ["--model", model]
        spec.env["CYRENE_SOURCE_MODEL"] = model
    spec.env.setdefault("CYRENE_SOURCE_HARNESS", f"heartbeat/{runner_name}")

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "runner": runner_name,
            "mode": mode,
            "cwd": str(spec.cwd),
            "argv": spec.argv,
            "has_stdin": spec.stdin_text is not None,
            "prompt_chars": len(prompt),
        }

    config.heartbeat_state_dir.mkdir(parents=True, exist_ok=True)
    log_suffix = f"{runner_name}-consolidate" if mode == "consolidate" else runner_name
    log_path = config.heartbeat_state_dir / f"{log_suffix}.last.log"
    head_before = _git_head(vault)
    started = time.monotonic()
    ran_at = utc_now_iso()

    try:
        proc = subprocess.run(
            spec.argv,
            cwd=spec.cwd,
            env=spec.env,
            input=spec.stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        combined = proc.stdout + (("\n" + proc.stderr) if proc.stderr else "")
        log_path.write_text(combined, encoding="utf-8")
        exit_code = proc.returncode
        error_tail = "\n".join(combined.strip().splitlines()[-5:]) if exit_code != 0 else ""
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        log_path.write_text(f"{out}\n{err}\n[cyrene-heartbeat] Timed out after {timeout_sec}s\n", encoding="utf-8")
        exit_code = 124
        error_tail = f"Timed out after {timeout_sec}s"

    duration_sec = round(time.monotonic() - started, 2)
    touched_note = ""
    if exit_code == 0:
        for line in _heartbeat_git_changes(vault):
            parts = line.split(None, 1)
            rel = parts[1].strip() if len(parts) == 2 else ""
            if rel.startswith("heartbeat/notes/") and rel.endswith(".md"):
                touched_note = str(vault.root / rel)
                break
    outbox_source = f"heartbeat/{runner_name}:consolidate" if mode == "consolidate" else f"heartbeat/{runner_name}"
    outbox_result = (
        deliver_heartbeat_outbox(
            config,
            source=outbox_source,
            note_path=touched_note,
        )
        if exit_code == 0
        else _quarantine_aborted_outbox(config)
    )
    changed = _heartbeat_git_changes(vault)
    committed = False
    pushed = False
    if changed:
        commit_label = f"{runner_name}, consolidate" if mode == "consolidate" else runner_name
        committed = vault.git_commit_all(f"cyrene({config.hostname}): heartbeat ({commit_label})")
    head_moved = _git_head(vault) != head_before
    if (committed or head_moved) and config.auto_sync and vault.has_git_remote():
        # Synchronous push inside systemd Type=oneshot so cgroup teardown never kills MCP/heartbeat git push.
        sync_res = vault.sync_git(timeout_sec=15.0, blocking_lock=True)
        pushed = bool(sync_res.get("pushed"))

    result: dict[str, Any] = {
        "ok": exit_code == 0,
        "runner": runner_name,
        "mode": mode,
        "ran_at": ran_at,
        "exit_code": exit_code,
        "duration_sec": duration_sec,
        "changed_files": changed,
        "committed": committed,
        "pushed": pushed,
        "log_path": str(log_path),
    }
    if outbox_result is not None:
        result["outbox"] = outbox_result
    if error_tail:
        result["error_tail"] = error_tail

    status_key = f"{runner_name}:consolidate" if mode == "consolidate" else runner_name
    _record_runner_status(config, status_key, result)
    return result


def install_systemd_timers(
    runners: list[str],
    cyrene_bin: str | None = None,
    systemd_user_dir: Path | None = None,
    reload_systemd: bool = True,
    consolidate_runner: str | None = None,
) -> dict[str, Any]:
    cbin = cyrene_bin or resolve_cyrene_bin()
    unit_dir = systemd_user_dir or (Path.home() / ".config" / "systemd" / "user")
    unit_dir.mkdir(parents=True, exist_ok=True)

    service_path = unit_dir / "cyrene-heartbeat@.service"
    service_content = (
        "[Unit]\n"
        "Description=Cyrene Heartbeat Time (%i)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={cbin} heartbeat run --runner %i\n"
        "TimeoutStartSec=600\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
    )
    service_path.write_text(service_content, encoding="utf-8")

    timer_paths: list[str] = []
    timer_names: list[str] = []
    for r in runners:
        if r not in RUNNERS:
            raise ValueError(f"Unknown runner {r!r}; expected one of {sorted(RUNNERS)}.")
        on_cals, label = DEFAULT_SCHEDULES_UTC.get(r, (("*-*-* 04:00:00 UTC",), "04:00 UTC"))
        cal_lines = "".join(f"OnCalendar={c}\n" for c in on_cals)
        tname = f"cyrene-heartbeat-{r}.timer"
        tpath = unit_dir / tname
        tpath.write_text(
            "[Unit]\n"
            f"Description=Cyrene daily Heartbeat Time via {r} ({label})\n\n"
            "[Timer]\n"
            f"{cal_lines}"
            "RandomizedDelaySec=20min\n"
            "Persistent=false\n"
            f"Unit=cyrene-heartbeat@{r}.service\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n",
            encoding="utf-8",
        )
        timer_paths.append(str(tpath))
        timer_names.append(tname)

    consolidate_timer_name: str | None = None
    consolidate_service_path: str | None = None
    consolidate_timer_path: str | None = None
    if consolidate_runner:
        if consolidate_runner not in RUNNERS:
            raise ValueError(f"Unknown consolidate runner {consolidate_runner!r}; expected one of {sorted(RUNNERS)}.")
        cons_cal, cons_label = CONSOLIDATE_SCHEDULE_UTC
        c_svc = unit_dir / "cyrene-heartbeat-consolidate.service"
        c_svc.write_text(
            "[Unit]\n"
            f"Description=Cyrene weekly Sleep Consolidation via {consolidate_runner}\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"ExecStart={cbin} heartbeat run --runner {consolidate_runner} --mode consolidate\n"
            "TimeoutStartSec=600\n"
            "StandardOutput=journal\n"
            "StandardError=journal\n",
            encoding="utf-8",
        )
        c_tmr = unit_dir / "cyrene-heartbeat-consolidate.timer"
        c_tmr.write_text(
            "[Unit]\n"
            f"Description=Cyrene weekly Sleep Consolidation ({cons_label})\n\n"
            "[Timer]\n"
            f"OnCalendar={cons_cal}\n"
            "RandomizedDelaySec=15min\n"
            "Persistent=true\n"
            "Unit=cyrene-heartbeat-consolidate.service\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n",
            encoding="utf-8",
        )
        consolidate_timer_name = "cyrene-heartbeat-consolidate.timer"
        consolidate_service_path = str(c_svc)
        consolidate_timer_path = str(c_tmr)

    if reload_systemd:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        to_enable = [*timer_names, *([consolidate_timer_name] if consolidate_timer_name else [])]
        if to_enable:
            subprocess.run(["systemctl", "--user", "enable", "--now", *to_enable], check=False)

    out: dict[str, Any] = {
        "service_path": str(service_path),
        "timer_paths": timer_paths,
        "timers": timer_names,
    }
    if consolidate_timer_name:
        out["consolidate_timer"] = consolidate_timer_name
        out["consolidate_service_path"] = consolidate_service_path
        out["consolidate_timer_path"] = consolidate_timer_path
    return out


def remove_systemd_timers(
    runners: list[str],
    systemd_user_dir: Path | None = None,
    reload_systemd: bool = True,
) -> list[str]:
    unit_dir = systemd_user_dir or (Path.home() / ".config" / "systemd" / "user")
    removed: list[str] = []
    timer_names = [f"cyrene-heartbeat-{r}.timer" for r in runners]
    extra_units = ["cyrene-heartbeat-consolidate.timer", "cyrene-heartbeat-consolidate.service"]
    disable_names = [*timer_names]
    if (unit_dir / "cyrene-heartbeat-consolidate.timer").exists():
        disable_names.append("cyrene-heartbeat-consolidate.timer")
    if reload_systemd and disable_names:
        subprocess.run(["systemctl", "--user", "disable", "--now", *disable_names], check=False)
    for uname in [*timer_names, *extra_units]:
        p = unit_dir / uname
        if p.exists():
            p.unlink()
            removed.append(str(p))
    if reload_systemd:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    return removed

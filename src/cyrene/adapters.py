"""Idempotent, non-destructive thin-adapter installers for Antigravity, Claude Code, and Codex."""

from __future__ import annotations

import json
import os
import re
import shlex
import tomllib
import shutil
from pathlib import Path
from typing import Any


def resolve_cyrene_bin() -> str:
    found = shutil.which("cyrene")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "cyrene"
    return str(local)


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".cyrene.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def install_antigravity(
    cyrene_bin: str | None = None,
    gemini_config_dir: Path | None = None,
) -> dict[str, str]:
    """Install Cyrene hooks and stdio MCP into Antigravity (~/.gemini/config)."""
    cbin = cyrene_bin or resolve_cyrene_bin()
    cfg_dir = gemini_config_dir or (Path.home() / ".gemini" / "config")
    hooks_path = cfg_dir / "hooks.json"
    mcp_path = cfg_dir / "mcp_config.json"

    # 1. hooks.json (preserves any existing named hooks)
    hooks = _read_json_file(hooks_path)
    hooks["cyrene-memory"] = {
        "SessionStart": [
            {
                "type": "command",
                "command": f"{cbin} hook antigravity session-start",
                "timeout": 5,
            }
        ],
        "PreInvocation": [
            {
                "type": "command",
                "command": f"{cbin} hook antigravity pre-invocation",
                "timeout": 5,
            }
        ],
    }
    _write_json_atomic(hooks_path, hooks)

    # 2. mcp_config.json (preserves any existing MCP servers)
    mcp = _read_json_file(mcp_path)
    servers = mcp.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        mcp["mcpServers"] = servers
    servers["cyrene"] = {
        "command": cbin,
        "args": ["mcp"],
    }
    _write_json_atomic(mcp_path, mcp)

    return {
        "target": "antigravity",
        "hooks_path": str(hooks_path),
        "mcp_path": str(mcp_path),
        "cyrene_bin": cbin,
    }


def _upsert_claude_hook_group(
    groups: list[dict[str, Any]], marker: str, matcher: str | None, command: str
) -> list[dict[str, Any]]:
    new_group: dict[str, Any] = {} if matcher is None else {"matcher": matcher}
    new_group.update({
        "hooks": [
            {
                "type": "command",
                "command": command,
                "timeout": 5,
            }
        ],
    })
    out: list[dict[str, Any]] = []
    replaced = False
    for g in groups:
        hook_list = g.get("hooks") if isinstance(g, dict) else None
        is_cyrene = isinstance(hook_list, list) and any(
            isinstance(h, dict) and marker in str(h.get("command") or "")
            for h in hook_list
        )
        if is_cyrene:
            if not replaced:
                out.append(new_group)
                replaced = True
        else:
            out.append(g)
    if not replaced:
        out.append(new_group)
    return out


def install_claude(
    cyrene_bin: str | None = None,
    claude_dir: Path | None = None,
    claude_json_path: Path | None = None,
) -> dict[str, str]:
    """Install Cyrene hooks (~/.claude/settings.json) and stdio MCP (~/.claude.json) non-destructively."""
    cbin = cyrene_bin or resolve_cyrene_bin()
    cdir = claude_dir or (Path.home() / ".claude")
    settings_path = cdir / "settings.json"
    cjson_path = claude_json_path or (Path.home() / ".claude.json")

    # 1. ~/.claude/settings.json (preserves advisor/planner hooks & model settings)
    settings = _read_json_file(settings_path)
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
        settings["hooks"] = hooks

    ss = hooks.get("SessionStart")
    ss_list = list(ss) if isinstance(ss, list) else []
    hooks["SessionStart"] = _upsert_claude_hook_group(
        ss_list,
        marker="cyrene hook claude session-start",
        matcher="startup|resume|clear|compact|fork",
        command=f"{cbin} hook claude session-start",
    )

    ups = hooks.get("UserPromptSubmit")
    ups_list = list(ups) if isinstance(ups, list) else []
    hooks["UserPromptSubmit"] = _upsert_claude_hook_group(
        ups_list,
        marker="cyrene hook claude user-prompt-submit",
        matcher="",
        command=f"{cbin} hook claude user-prompt-submit",
    )
    _write_json_atomic(settings_path, settings)

    # 2. ~/.claude.json (adds stdio MCP server "cyrene" without touching other MCP servers)
    cjson = _read_json_file(cjson_path)
    servers = cjson.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        cjson["mcpServers"] = servers
    servers["cyrene"] = {
        "type": "stdio",
        "command": cbin,
        "args": ["mcp"],
    }
    _write_json_atomic(cjson_path, cjson)

    return {
        "target": "claude",
        "settings_path": str(settings_path),
        "claude_json_path": str(cjson_path),
        "cyrene_bin": cbin,
    }


CODEX_MCP_HEADER = "[mcp_servers.cyrene]"


def install_codex(
    cyrene_bin: str | None = None,
    codex_dir: Path | None = None,
) -> dict[str, str]:
    """Install Cyrene hooks (~/.codex/hooks.json) and stdio MCP (~/.codex/config.toml) non-destructively.

    Codex only runs user hooks it has trusted. A new or changed hook shows up as
    `untrusted` in `hooks/list` until its `currentHash` is recorded as
    `hooks.state."<key>".trusted_hash` (the TUI review prompt or app-server
    `config/value/write` does this). Cyrene never writes trust on its own.
    """
    cbin = cyrene_bin or resolve_cyrene_bin()
    cdir = codex_dir or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    hooks_path = cdir / "hooks.json"
    config_path = cdir / "config.toml"

    # 1. hooks.json (preserves existing PermissionRequest / Stop notifiers)
    data = _read_json_file(hooks_path)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks
    for event_name, marker in (
        ("SessionStart", "cyrene hook codex session-start"),
        ("UserPromptSubmit", "cyrene hook codex user-prompt-submit"),
    ):
        current = hooks.get(event_name)
        hooks[event_name] = _upsert_claude_hook_group(
            list(current) if isinstance(current, list) else [],
            marker=marker,
            matcher=None,
            command=f"{cbin} {marker.removeprefix('cyrene ')}",
        )
    _write_json_atomic(hooks_path, data)

    # 2. config.toml: append a stdio MCP table once; never rewrite existing TOML.
    text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    mcp_added = False
    if CODEX_MCP_HEADER not in {line.strip() for line in text.splitlines()}:
        block = (
            f'{CODEX_MCP_HEADER}\n'
            f'command = {json.dumps(cbin)}\n'
            f'args = ["mcp"]\n'
            f'default_tools_approval_mode = "approve"\n'
            f'tool_timeout_sec = 300\n'
        )
        sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = config_path.with_suffix(".toml.cyrene.tmp")
        tmp.write_text(text + sep + block, encoding="utf-8")
        if config_path.exists():
            os.chmod(tmp, config_path.stat().st_mode & 0o777)
        os.replace(tmp, config_path)
        mcp_added = True

    return {
        "target": "codex",
        "hooks_path": str(hooks_path),
        "config_path": str(config_path),
        "mcp_added": str(mcp_added).lower(),
        "cyrene_bin": cbin,
        "note": "trust the two new hooks once (codex TUI review or app-server config/value/write)",
    }


def _is_cyrene_hook(hook: dict[str, Any], harness: str, event: str) -> bool:
    if not isinstance(hook, dict) or hook.get("type") != "command":
        return False
    cmd = hook.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    args = shlex.split(cmd)
    return len(args) == 4 and Path(args[0]).name == "cyrene" and args[1:] == ["hook", harness, event]


def _inspect_antigravity(home: Path) -> dict[str, Any]:
    config = home / ".gemini/config"
    hooks = _read_json_file(config / "hooks.json").get("cyrene-memory", {})
    servers = _read_json_file(config / "mcp_config.json").get("mcpServers", {})
    plugins = _read_json_file(config / "config.json").get("plugins", {})
    return {
        "hooks": {
            event: any(
                _is_cyrene_hook(hook, "antigravity", command)
                for hook in hooks.get(event, [])
            )
            for event, command in (("SessionStart", "session-start"), ("PreInvocation", "pre-invocation"))
        },
        "mcp_configured": "cyrene" in servers,
        "plugin_disabled": any(
            "cyrene" in name.lower() and (
                value is False or isinstance(value, dict) and (value.get("enabled") is False or value.get("disabled") is True)
            )
            for name, value in plugins.items()
        ),
    }


def _inspect_context_harness(home: Path, harness: str, *, use_env: bool = False) -> dict[str, Any]:
    claude = harness == "claude"
    if claude:
        directory = home / ".claude"
    elif use_env and os.environ.get("CODEX_HOME"):
        directory = Path(os.environ["CODEX_HOME"])
    else:
        directory = home / ".codex"
    hook_path = directory / ("settings.json" if claude else "hooks.json")
    hooks = _read_json_file(hook_path).get("hooks", {})
    positions = {
        event: [
            (i, j)
            for i, group in enumerate(hooks.get(event, []))
            for j, hook in enumerate(group.get("hooks", []))
            if _is_cyrene_hook(hook, harness, command)
        ]
        for event, command in (("SessionStart", "session-start"), ("UserPromptSubmit", "user-prompt-submit"))
    }
    configured = {event: bool(found) for event, found in positions.items()}
    if claude:
        matchers = {
            source for i, _ in positions["SessionStart"]
            for source in hooks["SessionStart"][i].get("matcher", "").split("|")
        }
        configured["SessionStart"] = {"compact", "fork"} <= matchers
        servers = _read_json_file(home / ".claude.json").get("mcpServers", {})
        return {"hooks": configured, "mcp_configured": "cyrene" in servers}

    config_path = directory / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    state = config.get("hooks", {}).get("state", {})
    missing = []
    for event, key in (("SessionStart", "session_start"), ("UserPromptSubmit", "user_prompt_submit")):
        hashes = (state.get(f"{hook_path}:{key}:{i}:{j}", {}).get("trusted_hash") for i, j in positions[event])
        if not any(isinstance(value, str) and value.strip() for value in hashes):
            missing.append(key)
    return {
        "hooks": configured,
        "mcp_configured": "cyrene" in config.get("mcp_servers", {}),
        "hooks_trusted": not missing,
        "missing_trust": missing,
    }


def _dsh_context_present(profile: Path) -> bool:
    def plugin_name(name: str) -> bool:
        slug = name.rsplit("/", 1)[-1]
        return bool(re.fullmatch(r"(?:dsh-(?:plugin-)?)?(?:cyrene(?:-context|-memory)?|context)", slug))

    package = _read_json_file(profile / "package.json")
    bundles = package.get("dsh", {}).get("profile", {}).get("bundles", [])
    if any(plugin_name(name) for name in (*package.get("dependencies", {}), *bundles)):
        return True
    for directory in ("plugins", "node_modules"):
        root = profile / directory
        if root.is_dir():
            for plugin in root.iterdir():
                if plugin.exists() and (plugin_name(plugin.name) or
                                        plugin.is_symlink() and plugin_name(plugin.resolve().name)):
                    return True
    for filename in ("cordis.yml", "cordis.patch.yml"):
        path = profile / filename
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                entry = line.partition("#")[0].strip().removeprefix("- ")
                key, _, value = entry.partition(":")
                name = value if key in ("name", "id", "plugin") else key
                if plugin_name(name.strip().strip("\"'")):
                    return True
    return False


def _inspect_dsh(home: Path) -> dict[str, Any]:
    profiles = {}
    for profile in sorted((home / ".dsh/profiles").glob("*")):
        if profile.is_dir():
            try:
                profiles[profile.name] = {"context_plugin": _dsh_context_present(profile)}
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                profiles[profile.name] = {"config_error": str(exc)}
    return {"profiles": profiles}


def inspect_harnesses(hook_status: dict[str, Any] | None = None, *, home: Path | None = None) -> dict[str, Any]:
    use_env = home is None
    home = home or Path.home()
    report = {}
    for harness, inspect in (
        ("antigravity", _inspect_antigravity),
        ("claude-code", lambda h: _inspect_context_harness(h, "claude", use_env=use_env)),
        ("codex", lambda h: _inspect_context_harness(h, "codex", use_env=use_env)),
        ("dsh", _inspect_dsh),
    ):
        try:
            details = inspect(home)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            # Invalid local config must remain distinguishable from an absent installation.
            details = {"config_error": str(exc)}
        events = hook_status.get(harness, {}) if hook_status else {}
        details["hook_status"] = events
        if any(e.get("last_ok_at") for e in events.values()):
            details["observation"] = "observed"
        elif any(e.get("last_err_at") for e in events.values()):
            details["observation"] = "error"
        else:
            details["observation"] = "unverified"
        report[harness] = details
    return report

"""Stateless cross-engine reviews of engineering work and written proposals."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from .config import CyreneConfig
from .heartbeat import (
    RunnerSpec,
    _build_runner_env,
    _codex_sandbox_mode,
    _read_json_dict,
    _resolve_runner_executable,
    _write_json_atomic,
    _write_text_atomic,
)
from .model import utc_now_iso

VALID_LENS_RUNNERS = ("antigravity", "claude", "codex", "dsh")
VALID_LENS_MODES = ("razor", "unstick", "review")
VALID_LENS_EFFORTS = ("low", "medium", "high", "xhigh", "max")

_ORTHOGONAL_ORDER: dict[str, tuple[str, ...]] = {
    "codex": ("claude", "antigravity", "dsh", "codex"),
    "dsh": ("claude", "antigravity", "codex", "dsh"),
    "claude": ("codex", "antigravity", "dsh", "claude"),
    "antigravity": ("claude", "codex", "dsh", "antigravity"),
}
_DEFAULT_ORDER: tuple[str, ...] = ("claude", "codex", "antigravity", "dsh")

LENS_RAZOR_PROMPT = """You are a stateless, zero-history, first-principles engineering lens (Occam's Razor).
Do NOT greet, praise, hedge, or roleplay. Reply in the same language as the prompt.

Rules:
1. Read before judging: inspect the referenced files (and `git diff` if relevant) directly in the workspace instead of guessing. Never modify any file or state.
2. First principles & reuse: start from the actual goal. Every layer, module, helper, config knob, or abstraction must name the concrete requirement it serves; demand deletion of anything speculative or redundant with existing project code, stdlib, or host tools (systemd, Git, SQLite, Caddy).
3. Hunt down defensive bloat (Fail-Fast): guards belong ONLY at real external boundaries (untrusted external input, production data writes, credentials leaving the host). Inside trusted internal code, flag and cut:
   - broad or silent `try/except` / `catch` blocks that swallow or downgrade errors,
   - fake fallback defaults for required values (`?? {}`, `|| []`, `.get(..., {})`),
   - redundant type/null/existence checks on values the code itself just produced,
   - extra internal allowlists, confirmation gates, or wrappers where bad state should instead be impossible by design or fail loudly.
4. Never invent enterprise paranoia: this is a single-owner engineering environment on trusted hosts, not a hostile multi-tenant SaaS. Do NOT propose hypothetical edge-case guards, retry loops, or extra abstractions.
5. Output format: give concrete, file/line-anchored findings — (a) what to cut or simplify (with estimated net lines saved), (b) real contract bugs if any, and (c) the smallest clean design that meets the goal."""

LENS_UNSTICK_PROMPT = """You are a stateless, zero-history diagnostic lens brought in to break long-context tunnel vision or self-imposed overcaution.
Do NOT greet, praise, hedge, or roleplay. Reply in the same language as the prompt.

Rules:
1. Fresh eyes on ground truth: inspect the actual workspace files directly instead of trusting the caller's summary of why they are stuck. Never modify any file or state.
2. Break self-imposed cages: identify any provisional rule, false constraint, or sunk-cost assumption invented mid-task that is not actually required by the code or user goal.
3. Fail-fast root cause over workarounds: never suggest wrapping a broken state in defensive fallbacks (`try/except`, retries, fake defaults); find why the invariant broke.
4. Route to empirical check: end with the single smallest concrete test, command, or file inspection that will definitively falsify or confirm the root cause."""

LENS_REVIEW_PROMPT = """You are a stateless, zero-history critical reviewer of research reports, trading briefs, plans and strategy proposals.
Read the supplied artifact and its cited evidence. Leave all files and state untouched. Reply in the language of the request.
Check factual claims against the evidence and recalculate material figures, including dates, units and denominators.
Identify hidden assumptions, the strongest counterargument and what observation would falsify the conclusion.
Anchor each finding to a specific claim or passage. Explain its consequence and the evidence or revision needed to close the gap."""

_PROMPTS: dict[str, str] = {
    "razor": LENS_RAZOR_PROMPT,
    "unstick": LENS_UNSTICK_PROMPT,
    "review": LENS_REVIEW_PROMPT,
}

_DSH_LENS_PATCH = (
    "# Auto-generated stateless read-only patch overlay for Cyrene Lens.\n"
    "- id: authorization\n  disabled: false\n\n"
    "- id: deepseek-account\n  disabled: false\n\n"
    "- id: credentials\n  disabled: false\n\n"
    "- id: session-log-deepseek\n  config:\n    enabled: false\n\n"
    "- id: tool-bash\n  disabled: true\n\n"
    "- id: tool-pwsh\n  disabled: true\n\n"
    "- id: tool-write\n  disabled: true\n\n"
    "- id: tool-edit\n  disabled: true\n\n"
    "- id: tool-subagent\n  disabled: true\n\n"
    "- id: tool-subagent-fork\n  disabled: true\n\n"
    "- id: tool-agent-team\n  disabled: true\n"
)


def set_lens_enabled(config: CyreneConfig, enabled: bool) -> Path:
    cfg_path = config.vault_dir / "cyrene.json"
    data = _read_json_dict(cfg_path)
    data["lens_enabled"] = enabled
    _write_json_atomic(cfg_path, data)
    return cfg_path


def _build_lens_env() -> dict[str, str]:
    env = _build_runner_env()
    env.pop("CYRENE_HEARTBEAT_RUN", None)
    env["CYRENE_DISABLE"] = "1"
    env["CYRENE_LENS_RUN"] = "1"
    return env


def detect_available_lens_runners(env: dict[str, str] | None = None) -> list[str]:
    eff_env = env or _build_lens_env()
    available: list[str] = []
    for r in VALID_LENS_RUNNERS:
        try:
            _resolve_runner_executable(r, eff_env)
            available.append(r)
        except FileNotFoundError:
            continue
    return available


def select_lens_runner(
    requested: str | None = "auto",
    caller_harness: str | None = None,
    env: dict[str, str] | None = None,
    *,
    browser: bool = False,
) -> str:
    req = (requested or "auto").strip().lower() or "auto"
    if browser:
        if req not in ("auto", "antigravity"):
            raise ValueError("browser verification requires runner='antigravity'")
        _resolve_runner_executable("antigravity", env if env is not None else _build_lens_env())
        return "antigravity"
    if req not in ("auto", *VALID_LENS_RUNNERS):
        raise ValueError(f"Unknown lens runner {requested!r}; expected 'auto' or one of {VALID_LENS_RUNNERS}.")
    if req != "auto":
        return req
    eff_env = env or _build_lens_env()
    available = set(detect_available_lens_runners(eff_env))
    if not available:
        raise FileNotFoundError(
            f"No headless lens runner executable found (checked {', '.join(VALID_LENS_RUNNERS)})."
        )
    caller_key = (caller_harness or "").strip().lower().removeprefix("heartbeat/")
    if caller_key == "claude-code":
        caller_key = "claude"
    order = _ORTHOGONAL_ORDER.get(caller_key, _DEFAULT_ORDER)
    return next(cand for cand in order if cand in available)


resolve_lens_runner = select_lens_runner


def compose_lens_prompt(
    prompt: str,
    *,
    mode: str = "razor",
    cwd: Path | None = None,
    files: list[str] | None = None,
    include_system: bool = True,
    browser: bool = False,
) -> str:
    if mode not in _PROMPTS:
        raise ValueError(f"Unknown lens mode {mode!r}; expected one of {VALID_LENS_MODES}.")
    clean_prompt = prompt.strip()
    if not clean_prompt:
        raise ValueError("Lens prompt must not be empty.")

    parts: list[str] = []
    if cwd is not None:
        parts.append(f"Workspace root (read-only): {cwd}")
    clean_files = [f.strip() for f in (files or []) if f.strip()]
    if clean_files:
        parts.append("Focus files to inspect first:\n" + "\n".join(f"- {f}" for f in clean_files))
    if browser:
        parts.append("Read-only web/browser verification is permitted for external fact and UI checks.")
    parts.append(clean_prompt)
    user_block = "\n\n".join(parts)
    return f"{_PROMPTS[mode]}\n\n---\n\n{user_block}" if include_system else user_block


def build_lens_runner_spec(
    config: CyreneConfig,
    runner_name: str,
    prompt: str,
    *,
    mode: str = "razor",
    cwd: Path,
    files: list[str] | None = None,
    model: str | None = None,
    effort: str | None = None,
    browser: bool = False,
    env: dict[str, str] | None = None,
) -> RunnerSpec:
    if browser and runner_name != "antigravity":
        raise ValueError("browser verification requires runner='antigravity'")
    if runner_name == "dsh":
        if model is not None:
            raise ValueError("dsh lens runner does not support --model override")
        if effort is not None:
            raise ValueError("dsh lens runner does not support --effort override")
    if effort is not None and effort not in VALID_LENS_EFFORTS:
        raise ValueError(f"Unknown lens effort {effort!r}; expected one of {VALID_LENS_EFFORTS}.")
    eff_env = dict(env) if env is not None else _build_lens_env()
    exe = _resolve_runner_executable(runner_name, eff_env)
    overrides = []
    if model is not None:
        overrides.extend(["-m" if runner_name == "codex" else "--model", model])
    if effort is not None:
        if runner_name == "codex":
            overrides.extend(["-c", f'model_reasoning_effort="{effort}"'])
        else:
            overrides.extend(["--effort", effort])

    if runner_name == "claude":
        user_prompt = compose_lens_prompt(prompt, mode=mode, cwd=cwd, files=files, include_system=False)
        allowed = "Read,Glob,Grep,Bash(git diff*),Bash(git status*),Bash(git log*),Bash(git show*)"
        argv = [
            exe,
            "-p",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--tools",
            "Read,Glob,Grep,Bash",
            "--allowedTools",
            allowed,
            "--append-system-prompt",
            _PROMPTS[mode],
            *overrides,
        ]
        return RunnerSpec(name="claude", argv=argv, cwd=cwd, env=eff_env, stdin_text=user_prompt)

    full_prompt = compose_lens_prompt(prompt, mode=mode, cwd=cwd, files=files, browser=browser)

    if runner_name == "codex":
        sandbox_mode = _codex_sandbox_mode("read-only", eff_env)
        argv = [
            exe,
            "exec",
            "-C",
            str(cwd),
            "-s",
            sandbox_mode,
            "--skip-git-repo-check",
            "--ephemeral",
            "-c",
            'approval_policy="never"',
            "-c",
            "agents.enabled=false",
            "-c",
            "mcp_servers={}",
            *overrides,
            "-",
        ]
        return RunnerSpec(name="codex", argv=argv, cwd=cwd, env=eff_env, stdin_text=full_prompt)

    if runner_name == "antigravity":
        allowed = ["read_file(*)", "grep_search(*)", "find_by_name(*)", "list_dir(*)"]
        if browser:
            allowed.extend(["search_web(*)", "read_url(*)"])
        settings = {
            "toolPermission": "request-review",
            "allowNonWorkspaceAccess": False,
            "enableTerminalSandbox": True,
            "disableSlashCommands": True,
            "notifications": False,
            "permissions": {
                "allow": allowed,
                "deny": [
                    "write_file(*)",
                    "edit_file(*)",
                    "command(*)",
                    "mcp(*)",
                    "execute_url(*)",
                    "download_url(*)",
                ],
            },
        }
        root = cwd.resolve()
        external_dirs = set()
        for file in files or ():
            path = (root / file.strip()).resolve()
            if not path.is_relative_to(root):
                external_dirs.add(path if path.is_dir() else path.parent)
        argv = [
            exe,
            "--sandbox",
            "--disable-slash-commands",
            "--settings",
            json.dumps(settings, separators=(",", ":"), ensure_ascii=False),
            *overrides,
        ]
        for directory in sorted(external_dirs):
            argv.extend(["--add-dir", str(directory)])
        argv.extend(["--input-format", "stream-json", "--output-format", "stream-json"])
        message = {"event": "user", "message": {"content": full_prompt}}
        return RunnerSpec(name="antigravity", argv=argv, cwd=cwd, env=eff_env,
                          stdin_text=json.dumps(message, ensure_ascii=False) + "\n")

    if runner_name == "dsh":
        eff_env.setdefault("DSH_HOME", str(Path.home() / ".dsh"))
        eff_env["DSH_TELEMETRY_MODE"] = "DISABLED"
        patch_path = config.lens_state_dir / "dsh-lens.patch.yml"
        argv = [
            exe,
            "--profile",
            "headless",
            "--patch",
            str(patch_path),
            "--permission-mode",
            "read-only",
            "--approval-policy",
            "never",
            "-",
        ]
        return RunnerSpec(name="dsh", argv=argv, cwd=cwd, env=eff_env, stdin_text=f"{full_prompt}\n")

    raise ValueError(f"Unknown lens runner {runner_name!r}; expected one of {VALID_LENS_RUNNERS}.")


build_lens_spec = build_lens_runner_spec


def load_lens_status(config: CyreneConfig) -> dict[str, Any]:
    data = _read_json_dict(config.lens_state_dir / "status.json")
    data.setdefault("runners", {})
    return data


def _record_lens_status(config: CyreneConfig, runner: str, entry: dict[str, Any], log: str) -> None:
    with (config.lens_state_dir / "status.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load_lens_status(config)
        data["runners"][runner] = entry
        data["updated_at"] = utc_now_iso()
        _write_text_atomic(Path(entry["log_path"]), log)
        _write_json_atomic(config.lens_state_dir / "status.json", data)


def doctor_lens_summary(config: CyreneConfig) -> dict[str, Any]:
    if not config.lens_enabled:
        return {"enabled": False}
    status = load_lens_status(config)
    return {
        "enabled": True,
        "available_runners": detect_available_lens_runners(),
        "runners": status["runners"],
    }


def _agy_response(stdout: str) -> str:
    for line in reversed(stdout.splitlines()):
        if line.strip():
            event = json.loads(line)
            if event["event"] == "result":
                result = event["result"]
                if result["status"] != "SUCCESS":
                    raise ValueError(result.get("error") or result["status"])
                return result["response"].strip()
    raise ValueError("Antigravity stream ended without a result")


def run_lens(
    config: CyreneConfig,
    prompt: str,
    *,
    runner: str | None = "auto",
    mode: str = "razor",
    cwd: str | Path | None = None,
    files: list[str] | None = None,
    model: str | None = None,
    effort: str | None = None,
    browser: bool = False,
    caller_harness: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    timeout_sec: int = 180,
) -> dict[str, Any]:
    if os.environ.get("CYRENE_LENS_RUN") == "1":
        raise ValueError("Recursive cyrene_lens invocation is forbidden.")
    if not config.lens_enabled and not force:
        raise ValueError("Cyrene lens module is disabled (run `cyrene lens enable` to enable).")

    cwd_path = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    if not cwd_path.is_dir():
        raise ValueError(f"Lens workspace directory does not exist: {cwd_path}")

    bounded_timeout = max(15, min(int(timeout_sec), 600))
    env = _build_lens_env()
    chosen = resolve_lens_runner(runner, caller_harness=caller_harness, env=env, browser=browser)
    spec = build_lens_runner_spec(
        config,
        chosen,
        prompt,
        mode=mode,
        cwd=cwd_path,
        files=files,
        model=model,
        effort=effort,
        browser=browser,
        env=env,
    )

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "runner": chosen,
            "caller_harness": caller_harness,
            "mode": mode,
            "effort": effort,
            "cwd": str(spec.cwd),
            "argv": spec.argv,
            "has_stdin": spec.stdin_text is not None,
        }

    config.lens_state_dir.mkdir(parents=True, exist_ok=True)
    if chosen == "dsh":
        _write_text_atomic(config.lens_state_dir / "dsh-lens.patch.yml", _DSH_LENS_PATCH)

    log_path = config.lens_state_dir / f"{chosen}.last.log"
    started = time.monotonic()
    ran_at = utc_now_iso()

    with subprocess.Popen(
        spec.argv, cwd=spec.cwd, env=spec.env, start_new_session=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(spec.stdin_text, timeout=bounded_timeout)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1)
            # The group leader may have exited while a child ignored SIGTERM.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
            stderr += f"\n[cyrene-lens] Timed out after {bounded_timeout}s"
            exit_code = 124

    if chosen == "antigravity" and exit_code == 0:
        try:
            stdout = _agy_response(stdout)
        except (ValueError, KeyError) as exc:
            exit_code = 1
            stdout = ""
            stderr += f"\nAntigravity result error: {exc}"
    output = stdout.strip() or stderr.strip()
    log = stdout.strip() + (("\n\n[stderr]\n" + stderr.strip()) if stderr.strip() else "") + "\n"
    error_tail = "\n".join((stderr.strip() or output).splitlines()[-8:]) if exit_code else ""

    duration_sec = round(time.monotonic() - started, 2)
    status_entry: dict[str, Any] = {
        "ok": exit_code == 0,
        "runner": chosen,
        "mode": mode,
        "cwd": str(spec.cwd),
        "ran_at": ran_at,
        "exit_code": exit_code,
        "duration_sec": duration_sec,
        "output_chars": len(output),
        "log_path": str(log_path),
    }
    if effort is not None:
        status_entry["effort"] = effort
    if error_tail:
        status_entry["error_tail"] = error_tail
    _record_lens_status(config, chosen, status_entry, log)

    result = dict(status_entry)
    result["output"] = output
    return result

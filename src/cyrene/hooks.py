"""Fail-open hook runners for Antigravity, Claude Code, Codex, and DSH."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from .config import CyreneConfig, load_config
from .index import LocalIndex, write_hook_error
from .recall import RecallEngine
from .vault import Vault


def _read_stdin_json() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _is_disabled(harness: str) -> bool:
    if os.environ.get("CYRENE_DISABLE") == "1":
        return True
    # Avoid double memory injection when an orchestrator spawns Claude Code as an advisor subagent.
    if harness == "claude" and os.environ.get("CYRENE_ROLE") == "advisor":
        return True
    return False


@contextmanager
def _hook_index(
    cfg: CyreneConfig, vault: Vault, harness: str, event: str, data: dict[str, Any]
) -> Iterator[LocalIndex]:
    with closing(LocalIndex(cfg, vault)) as index, index.conn:
        if hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
            # Amortize last-connection checkpoints across short-lived hooks.
            # Keep small WALs for the next hook; SQLite checkpoints larger ones on close.
            try:
                wal_bytes = os.stat(f"{index.db_path}-wal").st_size
            except FileNotFoundError:
                wal_bytes = 0
            index.conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, wal_bytes < 1024 * 1024)
        yield index
        if harness == "dsh" and data.get("dryRun"):
            return
        index.record_hook_ok(harness, event, commit=False)
        # Commit observed model, recall, and per-session bookkeeping together.
        model = str(data.get("model") or data.get("modelName") or "").strip()
        if model:
            index.set_active_model(harness, model, commit=False)


def _record_hook_failure(
    vault_override: str | None, harness: str, event: str, exc: Exception, data: dict[str, Any] | None = None,
) -> None:
    """Best effort at the fail-open boundary, including when the database itself failed."""
    try:
        message = str(exc)
        if data:
            for field in ("prompt", "userPrompt", "lastUserInput", "query"):
                prompt = data.get(field)
                if isinstance(prompt, str) and (
                    (len(prompt.strip()) >= 4 and prompt.strip() in message)
                    or any(len(token) >= 6 and token in message for token in prompt.split())
                ):
                    message = "[redacted]"
                    break
        cfg = load_config(vault_override=vault_override)
        db = cfg.index_db_path.absolute().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(db, uri=True, timeout=0.1)) as conn, conn:
            write_hook_error(conn, harness, event, f"{type(exc).__name__}: {message}")
    except Exception:
        # The diagnostic store can be the source of the original failure.
        return


def _latest_antigravity_checkpoint_step(data: dict[str, Any]) -> int:
    if data.get("transcriptPath"):
        path = Path(data["transcriptPath"])
    elif data.get("artifactDirectoryPath"):
        path = Path(data["artifactDirectoryPath"]) / ".system_generated" / "logs" / "transcript.jsonl"
    else:
        return -1
    latest = -1
    try:
        if path.is_file():
            with path.open("rb") as transcript:
                for line in transcript:
                    if b'"CHECKPOINT"' not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict) and record.get("type") == "CHECKPOINT":
                        step = record.get("step_index")
                        if type(step) is int:
                            latest = max(latest, step)
    except OSError:
        return -1
    return latest


def _parse_compact_input(raw_input: str) -> tuple[bool, str]:
    """Detect `/compact` turns in Antigravity/ACP and extract any trailing user prompt."""
    stripped = (raw_input or "").lstrip()
    low = stripped.lower()
    if low == "/compact" or low.startswith("/compact ") or low.startswith("/compact\n"):
        if "\n\n" in stripped:
            _, remainder = stripped.split("\n\n", 1)
            return True, remainder.strip()
        return True, ""
    return False, (raw_input or "")


def run_antigravity_hook(event: str, payload: dict[str, Any] | None = None, vault_override: str | None = None) -> dict[str, Any]:
    """Run an Antigravity lifecycle hook (`session-start` or `pre-invocation`). Fail-open."""
    if event not in ("session-start", "pre-invocation") or _is_disabled("antigravity"):
        return {}
    if event == "pre-invocation" and os.environ.get("CYRENE_HEARTBEAT_RUN") == "1":
        return {}
    data = payload
    try:
        if data is None:
            data = _read_stdin_json()
        cfg = load_config(vault_override=vault_override)
        if not cfg.vault_dir.exists():
            return {}
        vault = Vault(cfg)
        with _hook_index(cfg, vault, "antigravity", event, data) as index:
            engine = RecallEngine(cfg, vault, index)
            session_id = str(data.get("conversationId") or "")
            cwd = data.get("cwd")
            ws_paths = data.get("workspacePaths")
            workspace_paths = [str(p) for p in ws_paths] if isinstance(ws_paths, list) else None

            latest_cp = _latest_antigravity_checkpoint_step(data)
            if event == "session-start":
                vault.maybe_sync_before_boot()
                index.clear_session_dedup("antigravity", session_id, commit=False)
                index.pop_pending_reboot("antigravity", session_id, commit=False)
                text, _ = engine.build_boot(
                    harness="antigravity",
                    session_id=session_id,
                    cwd=cwd,
                    workspace_paths=workspace_paths,
                    record=True,
                    commit=False,
                )
                if session_id:
                    index.set_last_checkpoint_step("antigravity", session_id, latest_cp, commit=False)
            else:
                raw_query = str(data.get("lastUserInput") or "")
                is_compact, effective_query = _parse_compact_input(raw_query)

                if is_compact and not effective_query:
                    # Pure `/compact` command: reset dedup and defer Boot re-injection to the post-compact turn.
                    index.clear_session_dedup("antigravity", session_id, commit=False)
                    index.set_pending_reboot("antigravity", session_id, commit=False)
                    return {}

                pending_reboot = index.has_pending_reboot("antigravity", session_id)
                checkpoint_compacted = bool(
                    session_id and latest_cp > index.get_last_checkpoint_step("antigravity", session_id)
                )
                # Boot if SessionStart didn't fire (resumed old session) or right after `/compact`.
                injected = index.get_injected_uris("antigravity", session_id)
                need_boot = is_compact or pending_reboot or checkpoint_compacted or (
                    not injected and int(data.get("invocationNum") or 0) <= 1
                )
                if session_id:
                    query_hash = hashlib.sha256(effective_query.strip().encode()).hexdigest()
                    if not need_boot and query_hash == index.get_last_recall_query("antigravity", session_id):
                        index.sync_from_vault(commit=False)
                        if not index.get_stale_injected_uris("antigravity", session_id):
                            return {}
                if need_boot:
                    vault.maybe_sync_before_boot()
                    if is_compact or pending_reboot or checkpoint_compacted:
                        index.clear_session_dedup("antigravity", session_id, commit=False)
                    if pending_reboot:
                        index.pop_pending_reboot("antigravity", session_id, commit=False)
                    boot_text, boot_uris = engine.build_boot(
                        harness="antigravity",
                        session_id=session_id,
                        cwd=cwd,
                        workspace_paths=workspace_paths,
                        record=True,
                        commit=False,
                    )
                    if session_id and latest_cp >= 0:
                        index.set_last_checkpoint_step("antigravity", session_id, latest_cp, commit=False)
                else:
                    boot_text, boot_uris = "", []

                recall_text, _ = engine.build_turn_recall(
                    query=effective_query,
                    harness="antigravity",
                    session_id=session_id,
                    cwd=cwd,
                    workspace_paths=workspace_paths,
                    commit=False,
                    record=True,
                    exclude_uris=set(boot_uris) if boot_uris else None,
                )
                if session_id:
                    index.set_last_recall_query("antigravity", session_id, query_hash, commit=False)
                text = "\n\n".join(part for part in (boot_text, recall_text) if part)

            if not text:
                return {}
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": text,
                        }
                    }
                ]
            }
    except Exception as exc:
        _record_hook_failure(vault_override, "antigravity", event, exc, data)
        return {}


def _run_context_hook(
    harness: str,
    harness_label: str,
    event: str,
    payload: dict[str, Any] | None,
    vault_override: str | None,
) -> dict[str, Any]:
    """Shared SessionStart / UserPromptSubmit runner for harnesses whose hooks
    accept `hookSpecificOutput.additionalContext` (Claude Code, Codex). Fail-open."""
    if event == "user-prompt-submit" and os.environ.get("CYRENE_HEARTBEAT_RUN") == "1":
        return {}
    if event not in ("session-start", "user-prompt-submit") or _is_disabled(harness):
        return {}
    data = payload
    try:
        if data is None:
            data = _read_stdin_json()
        cfg = load_config(vault_override=vault_override)
        if not cfg.vault_dir.exists():
            return {}
        vault = Vault(cfg)
        with _hook_index(cfg, vault, harness_label, event, data) as index:
            engine = RecallEngine(cfg, vault, index)
            session_id = str(data.get("session_id") or data.get("sessionId") or "")
            cwd = data.get("cwd")

            if event == "session-start":
                source = str(data.get("source") or "").lower()
                vault.maybe_sync_before_boot()
                if source in ("compact", "clear", "fork"):
                    index.clear_session_dedup(harness_label, session_id, commit=False)
                text, _ = engine.build_boot(
                    harness=harness_label,
                    session_id=session_id,
                    cwd=cwd,
                    record=True,
                    commit=False,
                )
                event_name = "SessionStart"
            else:
                query = str(data.get("prompt") or data.get("userPrompt") or "")
                boot_text, boot_uris = "", []
                if session_id and not (
                    index.get_injected_uris(harness_label, session_id)
                    or index.get_stale_injected_uris(harness_label, session_id)
                ):
                    vault.maybe_sync_before_boot()
                    boot_text, boot_uris = engine.build_boot(harness_label, session_id, cwd, commit=False)
                recall_text, _ = engine.build_turn_recall(
                    query=query,
                    exclude_uris=set(boot_uris),
                    harness=harness_label,
                    session_id=session_id,
                    cwd=cwd,
                    commit=False,
                    record=True,
                )
                text = "\n\n".join(part for part in (boot_text, recall_text) if part)
                event_name = "UserPromptSubmit"

            if not text:
                return {}
            return {
                "hookSpecificOutput": {
                    "hookEventName": event_name,
                    "additionalContext": text,
                }
            }
    except Exception as exc:
        _record_hook_failure(vault_override, harness_label, event, exc, data)
        return {}


def run_claude_hook(event: str, payload: dict[str, Any] | None = None, vault_override: str | None = None) -> dict[str, Any]:
    """Run a Claude Code lifecycle hook (`session-start` or `user-prompt-submit`). Fail-open."""
    return _run_context_hook("claude", "claude-code", event, payload, vault_override)


def run_codex_hook(event: str, payload: dict[str, Any] | None = None, vault_override: str | None = None) -> dict[str, Any]:
    """Run a Codex CLI / app-server lifecycle hook (`session-start` or `user-prompt-submit`). Fail-open.

    Codex hooks mirror Claude Code's contract: JSON on stdin with `session_id`, `cwd`,
    `source` / `prompt`, and `hookSpecificOutput.additionalContext` on stdout.
    """
    return _run_context_hook("codex", "codex", event, payload, vault_override)


def run_dsh_hook(
    event: str,
    payload: dict[str, Any] | None = None,
    vault_override: str | None = None,
) -> dict[str, Any]:
    """Run a DSH thin-adapter hook (`pre-step`). Fail-open, dry-run and compaction aware."""
    if event != "pre-step" or _is_disabled("dsh"):
        return {}
    data = payload
    try:
        if data is None:
            data = _read_stdin_json()
        cfg = load_config(vault_override=vault_override)
        if not cfg.vault_dir.exists():
            return {}
        vault = Vault(cfg)
        with _hook_index(cfg, vault, "dsh", event, data) as index:
            engine = RecallEngine(cfg, vault, index)
            session_id = str(data.get("sessionId") or data.get("session_id") or "")
            cwd = data.get("cwd")
            query = str(data.get("query") or "")
            dry_run = bool(data.get("dryRun"))

            if "needsBoot" in data:
                needs_boot = bool(data.get("needsBoot"))
            else:
                needs_boot = not (
                    index.get_injected_uris("dsh", session_id) or index.get_stale_injected_uris("dsh", session_id)
                )

            if needs_boot:
                if not dry_run:
                    vault.maybe_sync_before_boot()
                    index.clear_session_dedup("dsh", session_id, commit=False)
                boot_session = "" if dry_run else session_id
                boot_text, boot_uris = engine.build_boot(
                    harness="dsh",
                    session_id=boot_session,
                    cwd=cwd,
                    record=not dry_run,
                    commit=False,
                )
            else:
                boot_text, boot_uris = "", []

            recall_session = "" if (dry_run and needs_boot) else session_id
            recall_text, recall_uris = engine.build_turn_recall(
                query=query,
                harness="dsh",
                session_id=recall_session,
                cwd=cwd,
                commit=False,
                record=not dry_run,
                exclude_uris=set(boot_uris) if boot_uris else None,
            )

            text = "\n\n".join(part for part in (boot_text, recall_text) if part)
            uris = boot_uris + [u for u in recall_uris if u not in boot_uris]
            if not text:
                return {}
            return {
                "text": text,
                "uris": uris,
                "boot": bool(boot_text),
                "recall": bool(recall_text),
            }
    except Exception as exc:
        if not (isinstance(data, dict) and data.get("dryRun")):
            _record_hook_failure(vault_override, "dsh", event, exc, data)
        return {}

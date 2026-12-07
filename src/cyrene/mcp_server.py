"""Zero-dependency stdio MCP JSON-RPC 2.0 server for Cyrene."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import load_config
from .index import LocalIndex
from .model import (
    MemoryNode,
    default_tier,
    format_archive_badge,
    format_provenance_badge,
    parse_note_uri,
    render_node,
)
from .recall import keyword_matches_query, scope_matches_host
from .vault import LimitExceededError, Vault


def _normalize_harness_name(raw: str) -> str | None:
    low = raw.lower().strip()
    if not low:
        return None
    if low.startswith("heartbeat/"):
        return raw.strip()
    if "claude" in low:
        return "claude-code"
    if "codex" in low:
        return "codex"
    if "dsh" in low or "deepseek" in low:
        return "dsh"
    if "antigravity" in low or "agy" in low or "language_server" in low:
        return "antigravity"
    if "opencode" in low:
        return "opencode"
    return raw.strip()


def _detect_parent_harness(client_name: str = "") -> str | None:
    """Auto-detect which harness spawned `cyrene mcp` (env -> MCP clientInfo -> /proc parent chain)."""
    env_h = os.environ.get("CYRENE_SOURCE_HARNESS")
    if env_h and env_h.strip():
        return _normalize_harness_name(env_h)
    if client_name:
        norm = _normalize_harness_name(client_name)
        if norm in ("antigravity", "claude-code", "codex", "dsh", "opencode") or (norm and norm.startswith("heartbeat/")):
            return norm
    # Fast (<0.1ms) Linux /proc parent inspection without spawning ps
    pid = os.getppid()
    for _ in range(3):
        if pid <= 1:
            break
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            for token in ("claude", "codex", "dsh", "antigravity", "agy-server", "/agy "):
                if token in cmdline.lower():
                    return _normalize_harness_name(token)
            stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_txt.rfind(")")
            pid = int(stat_txt[rparen + 2 :].split()[1]) if rparen != -1 else 0
        except Exception:
            break
    return _normalize_harness_name(client_name) if client_name else None


def _fallback_configured_model(harness: str | None) -> str | None:
    """Best-effort fallback to local harness config when neither tool args nor hook supplied a model."""
    if not harness:
        return None
    base = harness.removeprefix("heartbeat/")
    home = Path.home()
    try:
        if base in ("claude", "claude-code"):
            p = home / ".claude" / "settings.json"
            if p.is_file():
                m = json.loads(p.read_text(encoding="utf-8")).get("model")
                return str(m).strip() if m else None
        if base == "codex":
            p = home / ".codex" / "config.toml"
            if p.is_file():
                for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    m_re = re.match(r'^\s*model\s*=\s*"([^"]+)"', line)
                    if m_re:
                        return m_re.group(1).strip()
                    if line.strip().startswith("["):
                        break
    except Exception:
        return None
    return None


def _format_commit_actor(hostname: str, harness: str | None, model: str | None) -> str:
    if harness and model:
        return f"{hostname} · {harness}/{model}"
    if harness:
        return f"{hostname} · {harness}"
    return hostname

TOOLS: list[dict[str, Any]] = [
    {
        "name": "cyrene_read",
        "description": (
            "Read the full Markdown content of one of your own long-term memory nodes by URI "
            "(e.g. 'memory://late-night-snow', 'project://my-app', 'core://user-prefs', 'note://2026-11-28-codex-3'). "
            "Also returns any active conflict copies if present."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "uri": {
                    "type": "string",
                    "description": (
                        "Memory URI (<namespace>://<slug> in core|memory|project|machine|harness|task, "
                        "or note://<id> for a heartbeat scratchpad note)."
                    ),
                }
            },
            "required": ["uri"],
        },
    },
    {
        "name": "cyrene_search",
        "description": (
            "Search your own long-term memories (and optionally heartbeat scratchpad notes) across titles, summaries, bodies, and triggers. "
            "Returns concise matches with URIs so you can call cyrene_read(uri) only when needed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords, project name, or concept to search."},
                "include_stale": {
                    "type": "boolean",
                    "description": "Include decayed/archived nodes (default false).",
                    "default": False,
                },
                "include_notes": {
                    "type": "boolean",
                    "description": "Also search heartbeat scratchpad notes under heartbeat/notes/ (default true).",
                    "default": True,
                },
                "limit": {"type": "integer", "description": "Max results (default 8).", "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "cyrene_upsert",
        "description": (
            "Create or update one of your own long-term memory nodes IN-PLACE. Use selectively: store durable user preferences, "
            "lived shared episodes & evolving tastes/views (memory://), verified architecture/ops conclusions, real pitfalls, or versioned harness comparisons. "
            "Preserve Choice & Evolution Arcs: when revising a belief, preference, or design in-place, keep a concise 1-2 line causal trace "
            "(what pitfall/experience happened and why X was chosen over Y) rather than flattening everything into a sterile current-state manual. "
            "NEVER store secrets/tokens, raw logs, or single-repo daily TODO progress. "
            "Hard anti-bloat limits enforced: summary <= 600 chars, body <= 6000 chars — edit/compress instead of appending."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "uri": {
                    "type": "string",
                    "description": (
                        "Target URI (core|memory|project|machine|harness|task)://<slug>. "
                        "Use memory:// for shared lived episodes, aesthetic/intellectual tastes, and non-repo milestones."
                    ),
                },
                "title": {"type": "string", "description": "Short descriptive title."},
                "summary": {"type": "string", "description": "Concise <=600 char summary used for auto-injection."},
                "body": {
                    "type": "string",
                    "description": "Detailed <=6000 char Markdown body (retain concise choice/pitfall causality when revising prior views).",
                    "default": "",
                },
                "tier": {
                    "type": "string",
                    "enum": ["boot", "active", "ephemeral", "archive"],
                    "description": "boot=always loaded on session start; active=associative recall; ephemeral=triggered or due tasks (default for new task:// nodes).",
                },
                "scope": {
                    "type": "string",
                    "description": "'global' or 'machine:<hostname>'.",
                    "default": "global",
                },
                "pinned": {"type": "boolean", "description": "If true, immune to auto-decay.", "default": False},
                "git_remotes": {"type": "array", "items": {"type": "string"}},
                "paths": {"type": "array", "items": {"type": "string"}},
                "keywords": {"type": "array", "items": {"type": "string"}},
                "links": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
                "due_at": {"type": "string", "description": "UTC due date (YYYY-MM-DD), or an empty string to clear."},
                "ttl_days": {"type": "integer", "description": "Optional custom decay TTL in days."},
                "tested_version": {"type": "string", "description": "For harness:// cards: verified CLI/tool version."},
                "tested_model": {"type": "string", "description": "For harness:// cards: model paired during observation."},
                "source_harness": {"type": "string", "description": "Harness writing this node (auto-detected if omitted)."},
                "source_model": {
                    "type": "string",
                    "description": (
                        "Active LLM model writing this memory (e.g. 'Gemini 4 Carbon', 'claude-opus-5-5', 'gpt-6-astra'). "
                        "Pass your current model name for quality/provenance tracking (never injected into session boot)."
                    ),
                },
                "superseded_by": {"type": "string", "description": "Optional URI of the newer node replacing an archived node."},
                "archive_reason": {"type": "string", "description": "Optional concise reason why this node was archived."},
            },
            "required": ["uri", "title", "summary"],
        },
    },
    {
        "name": "cyrene_archive",
        "description": (
            "Soft-archive one of your superseded or obsolete memory nodes (removes it from active recall while preserving Git history "
            "and recording an optional tombstone pointer/reason)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "uri": {"type": "string", "description": "URI of the node to archive."},
                "superseded_by": {
                    "type": "string",
                    "description": "Optional URI of the newer node that replaced this one (e.g. 'machine://devbox').",
                },
                "reason": {
                    "type": "string",
                    "description": "Optional concise explanation of why this node was archived.",
                },
                "source_model": {
                    "type": "string",
                    "description": "Optional active LLM model performing this archive.",
                },
            },
            "required": ["uri"],
        },
    },
    {
        "name": "cyrene_list",
        "description": "List your own long-term memory nodes with their tier, scope, freshness, writer provenance (harness/model), and summary.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "namespace": {
                    "type": "string",
                    "enum": ["core", "memory", "project", "machine", "harness", "task"],
                },
                "include_archive": {"type": "boolean", "default": False},
                "source_harness": {"type": "string", "description": "Optional substring filter on source_harness."},
                "source_model": {"type": "string", "description": "Optional substring filter on source_model."},
            },
        },
    },
]

LENS_TOOL: dict[str, Any] = {
    "name": "cyrene_lens",
    "description": (
        "Run a stateless, zero-history, read-only pass on another local thinking engine "
        "('auto', 'claude', 'codex', 'antigravity', 'dsh') with a built-in First-Principles & Anti-Defensive-Programming Razor. "
        "Do NOT call for facts verifiable by running tests or commands directly. "
        "Use selectively (cold start ~15-60s) to: "
        "(1) mode='razor' (default): audit a non-trivial plan or code diff to strip speculative abstractions, "
        "silent try/catch swallowing, fake fallback defaults (?? {}, .get(..., {})), and redundant internal guards. "
        "(2) mode='unstick': break out of long-context tunnel vision or self-imposed overcaution. "
        "(3) mode='review': critically assess research reports, trading briefs, plans or strategy proposals. "
        "Pass a concise 3-15 line problem/plan summary and target `files`/`cwd` — never paste long chat transcripts."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Concise 3-15 line problem statement, design proposal, or stuck symptom (do not paste full chat history).",
            },
            "runner": {
                "type": "string",
                "enum": ["auto", "claude", "codex", "antigravity", "dsh"],
                "default": "auto",
                "description": "Target thinking engine ('auto' selects an installed engine orthogonal to the current harness).",
            },
            "mode": {
                "type": "string",
                "enum": ["razor", "unstick", "review"],
                "default": "razor",
                "description": "Use razor for engineering audits, unstick for deadlock diagnosis, and review to challenge claims, numbers and assumptions.",
            },
            "cwd": {
                "type": "string",
                "description": "Workspace root directory for read-only inspection (defaults to current working directory).",
            },
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of key file paths for the engine to inspect first.",
            },
            "effort": {
                "type": "string",
                "enum": ["low", "medium", "high", "xhigh", "max"],
                "description": "Override reasoning effort for Antigravity, Claude, or Codex.",
            },
            "model": {
                "type": "string",
                "description": "Override the model for Antigravity, Claude, or Codex.",
            },
            "browser": {
                "type": "boolean",
                "default": False,
                "description": "Permit read-only web/browser verification. Selects Antigravity when runner is auto.",
            },
            "timeout_sec": {
                "type": "integer",
                "default": 150,
                "description": "Execution timeout in seconds (15..600, default 150 to fit three-minute MCP client deadlines).",
            },
        },
        "required": ["prompt"],
    },
}


class CyreneMCPServer:
    def __init__(self, vault_override: str | None = None):
        self.vault_override = vault_override
        self.client_name = ""

    def _resolve_provenance(self, index: LocalIndex, args: dict[str, Any]) -> tuple[str | None, str | None]:
        raw_h = str(args.get("source_harness") or "").strip()
        harness = _normalize_harness_name(raw_h) if raw_h else _detect_parent_harness(self.client_name)

        raw_m = str(args.get("source_model") or os.environ.get("CYRENE_SOURCE_MODEL") or "").strip()
        if raw_m and raw_m.lower() not in ("auto", "default", "inherit", "unknown"):
            model: str | None = raw_m
        else:
            model = index.get_active_model(harness) or _fallback_configured_model(harness)
        return harness, model

    def _active_tools(self) -> list[dict[str, Any]]:
        cfg = load_config(vault_override=self.vault_override)
        if cfg.lens_enabled and os.environ.get("CYRENE_LENS_RUN") != "1":
            return [*TOOLS, LENS_TOOL]
        return TOOLS

    def _open(self) -> tuple[Vault, LocalIndex]:
        cfg = load_config(vault_override=self.vault_override)
        vault = Vault(cfg)
        vault.init(init_git=False)
        index = LocalIndex(cfg, vault)
        index.sync_from_vault()
        return vault, index

    def call_tool(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        if name == "cyrene_lens":
            from .lens import run_lens

            cfg = load_config(vault_override=self.vault_override)
            caller = _detect_parent_harness(self.client_name)
            raw_files = args.get("files")
            if raw_files is not None and not isinstance(raw_files, list):
                return "Validation error: `files` must be a list of file paths.", True
            files = [str(f) for f in raw_files] if raw_files is not None else None
            browser = args.get("browser", False)
            if not isinstance(browser, bool):
                return "Validation error: `browser` must be a boolean.", True
            model = args.get("model")
            if model is not None and not isinstance(model, str):
                return "Validation error: `model` must be a string.", True
            try:
                res = run_lens(
                    cfg,
                    str(args.get("prompt") or ""),
                    runner=str(args.get("runner") or "auto"),
                    mode=str(args.get("mode") or "razor"),
                    cwd=args.get("cwd"),
                    files=files,
                    model=model,
                    effort=args.get("effort"),
                    browser=browser,
                    caller_harness=caller,
                    timeout_sec=int(args.get("timeout_sec", 150)),
                )
            except (ValueError, FileNotFoundError) as exc:
                return f"Validation error: {exc}", True
            except Exception as exc:
                return f"Internal error: {exc}", True

            effort_tag = f" · effort={res['effort']}" if res.get("effort") else ""
            header = f"[cyrene_lens · runner={res['runner']} · mode={res['mode']}{effort_tag} · {res['duration_sec']}s]"
            if not res["ok"]:
                detail = res.get("error_tail") or res.get("output") or f"exit {res['exit_code']}"
                return f"{header} failed (exit {res['exit_code']}):\n{detail}", True
            return f"{header}\n\n{res['output']}", False

        vault, index = self._open()
        try:
            if name == "cyrene_read":
                uri = str(args.get("uri") or "").strip()
                note_id = parse_note_uri(uri)
                if note_id is not None:
                    note = vault.read_heartbeat_note(note_id)
                    if note is None:
                        return f"Heartbeat note not found: {uri}", True
                    header = (
                        "---\n"
                        f"uri: {note['uri']}\n"
                        f"date: {note['date']}\n"
                        f"title: {json.dumps(note['title'], ensure_ascii=False)}\n"
                        f"relpath: {note['relpath']}\n"
                        "---\n\n"
                    )
                    return header + note["body"] + "\n", False
                node = vault.read(uri)
                if node is None:
                    return f"Memory not found: {uri}", True
                index.record_hits([uri])
                out = render_node(node)
                if node.tier == "archive":
                    out += f"\n---\n# Archive Notice\n- {format_archive_badge(node)}\n"
                # Append conflict copies if any exist for this URI
                conflicts = [
                    p for p in vault.iter_conflict_files()
                    if f"uri: {uri}" in p.read_text(encoding="utf-8", errors="ignore")
                ]
                if conflicts:
                    out += "\n---\n# Active Conflict Copies\n"
                    for cp in conflicts:
                        out += f"\n## {cp.name}\n{cp.read_text(encoding='utf-8')}\n"
                return out, False

            if name == "cyrene_search":
                query = str(args.get("query") or "").strip()
                include_stale = bool(args.get("include_stale", False))
                include_notes = bool(args.get("include_notes", True))
                limit = max(1, min(int(args.get("limit", 8)), 25))
                cross_hits = vault.load_cross_host_hits()
                node_map = {n.uri: n for n in index.get_all_nodes()}
                hits = index.fts_search(query, limit=limit * 2)

                # Also catch direct URI/keyword substring hits not scored by FTS5
                q_low = query.lower()
                seen = {u for u, _ in hits}
                for n in node_map.values():
                    if n.uri in seen:
                        continue
                    if (
                        q_low in n.uri.lower()
                        or q_low in n.title.lower()
                        or any(keyword_matches_query(k, q_low) for k in n.keywords)
                    ):
                        hits.append((n.uri, 1.0))

                lines: list[str] = []
                matched_uris: list[str] = []
                for uri, _ in hits:
                    n = node_map.get(uri)
                    if not n:
                        continue
                    stale = index.is_stale(n, cross_hits)
                    if not include_stale and (stale or n.tier == "archive"):
                        continue
                    badges: list[str] = []
                    prov = format_provenance_badge(n)
                    if prov:
                        badges.append(prov)
                    if n.tier == "archive":
                        badges.append(format_archive_badge(n))
                    elif stale:
                        badges.append("stale")
                    tag = f" [{' | '.join(badges)}]" if badges else ""
                    lines.append(f"- {n.uri} ({n.tier}, {n.scope}){tag}: {n.title}\n  {n.summary}")
                    matched_uris.append(uri)
                    if len(lines) >= limit:
                        break
                if matched_uris:
                    index.record_hits(matched_uris)

                if include_notes and len(lines) < limit:
                    rem = limit - len(lines)
                    note_hits = index.fts_search_notes(query, limit=rem)
                    seen_notes = {nd["note_id"] for nd, _ in note_hits}
                    if len(note_hits) < rem and q_low:
                        for row in index.conn.execute(
                            "SELECT note_id, relpath, note_date, title, preview, body FROM heartbeat_notes ORDER BY note_date DESC"
                        ):
                            nid = row["note_id"]
                            if nid in seen_notes:
                                continue
                            if q_low in nid.lower() or q_low in row["title"].lower() or q_low in row["body"].lower():
                                note_hits.append((index._row_to_note_dict(row), 1.0))
                                if len(note_hits) >= rem:
                                    break
                    for nd, _ in note_hits[:rem]:
                        preview_line = f"\n  {nd['preview']}" if nd["preview"] else ""
                        lines.append(f"- {nd['uri']} (heartbeat-note, {nd['date']}): {nd['title']}{preview_line}")

                return ("\n".join(lines) if lines else f"No memories matched {query!r}."), False

            if name == "cyrene_upsert":
                uri = str(args.get("uri") or "").strip()
                existing = vault.read(uri)
                src_harness, src_model = self._resolve_provenance(index, args)
                node = MemoryNode(
                    uri=uri,
                    title=str(args.get("title") or (existing.title if existing else uri)),
                    summary=str(args.get("summary") or (existing.summary if existing else "")),
                    body=str(args["body"]) if "body" in args else (existing.body if existing else ""),
                    tier=str(args.get("tier") or (existing.tier if existing else default_tier(uri))),
                    scope=str(args.get("scope") or (existing.scope if existing else "global")),
                    pinned=bool(args["pinned"]) if "pinned" in args else (existing.pinned if existing else False),
                    git_remotes=list(args["git_remotes"]) if "git_remotes" in args else (existing.git_remotes if existing else []),
                    paths=list(args["paths"]) if "paths" in args else (existing.paths if existing else []),
                    keywords=list(args["keywords"]) if "keywords" in args else (existing.keywords if existing else []),
                    links=list(args["links"]) if "links" in args else (existing.links if existing else []),
                    tags=list(args["tags"]) if "tags" in args else (existing.tags if existing else []),
                    due_at=args.get("due_at", existing.due_at if existing else None),
                    ttl_days=args.get("ttl_days", existing.ttl_days if existing else None),
                    tested_version=args.get("tested_version", existing.tested_version if existing else None),
                    tested_model=args.get("tested_model", existing.tested_model if existing else None),
                    source_harness=src_harness,
                    source_model=src_model,
                    source_host=vault.config.hostname,
                    superseded_by=args.get("superseded_by", existing.superseded_by if existing else None),
                    archive_reason=args.get("archive_reason", existing.archive_reason if existing else None),
                )
                path = vault.upsert(node)
                index.sync_from_vault()
                index.record_hits([uri])
                if node.tier != "archive":
                    index.log_recall_event(src_harness or "mcp", f"[upsert] {node.title}", [uri], direct=True)
                actor = _format_commit_actor(vault.config.hostname, src_harness, src_model)
                vault.git_commit_all(f"cyrene({actor}): upsert {uri}")
                vault.spawn_background_sync()
                prov = format_provenance_badge(node)
                prov_str = f", {prov}" if prov else ""
                return f"Saved {uri} ({path.relative_to(vault.root)}, summary={len(node.summary)}c, body={len(node.body)}c{prov_str}).", False

            if name == "cyrene_archive":
                uri = str(args.get("uri") or "").strip()
                superseded_by = str(args["superseded_by"]).strip() if args.get("superseded_by") else None
                reason = str(args["reason"]).strip() if args.get("reason") else None
                src_harness, src_model = self._resolve_provenance(index, args)
                archived = vault.archive(
                    uri,
                    superseded_by=superseded_by,
                    archive_reason=reason,
                    source_harness=src_harness,
                    source_model=src_model,
                )
                if archived is None:
                    return f"Memory not found: {uri}", True
                index.sync_from_vault()
                actor = _format_commit_actor(vault.config.hostname, src_harness, src_model)
                vault.git_commit_all(f"cyrene({actor}): archive {uri}")
                vault.spawn_background_sync()
                badge = format_archive_badge(archived)
                return f"Archived {uri} ({badge}).", False

            if name == "cyrene_list":
                ns = args.get("namespace")
                include_archive = bool(args.get("include_archive", False))
                f_harness = str(args.get("source_harness") or "").strip().lower()
                f_model = str(args.get("source_model") or "").strip().lower()
                cross_hits = vault.load_cross_host_hits()
                lines = []
                for n in index.get_all_nodes():
                    if ns and n.namespace != ns:
                        continue
                    if not include_archive and n.tier == "archive":
                        continue
                    if f_harness and f_harness not in (n.source_harness or "").lower():
                        continue
                    if f_model and f_model not in (n.source_model or "").lower():
                        continue
                    stale = index.is_stale(n, cross_hits)
                    host_ok = scope_matches_host(n.scope, vault.config.hostname)
                    flags = []
                    if n.pinned:
                        flags.append("pinned")
                    prov = format_provenance_badge(n)
                    if prov:
                        flags.append(prov)
                    if n.tier == "archive":
                        flags.append(format_archive_badge(n))
                    elif stale:
                        flags.append("stale")
                    if not host_ok:
                        flags.append("other-host")
                    flag_str = f" [{', '.join(flags)}]" if flags else ""
                    lines.append(f"- {n.uri} ({n.tier}){flag_str}: {n.title} — {n.summary}")
                return ("\n".join(lines) if lines else "No memory nodes found."), False

            return f"Unknown tool: {name}", True
        except (ValueError, LimitExceededError) as exc:
            return f"Validation error: {exc}", True
        except Exception as exc:
            return f"Internal error: {exc}", True
        finally:
            index.close()

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        # Notifications have no id and require no response
        if req_id is None:
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "2024-11-05")
            cinfo = params.get("clientInfo")
            if isinstance(cinfo, dict) and cinfo.get("name"):
                self.client_name = str(cinfo["name"])
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "cyrene", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self._active_tools()}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            text, is_error = self.call_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": is_error,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue
            resp = self.handle_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()

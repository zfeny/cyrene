"""Cyrene command-line interface (with zero-overhead fast path for per-turn hooks)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__

if TYPE_CHECKING:
    import argparse
    from .vault import Vault

_VALID_HOOK_HARNESSES = ("antigravity", "claude", "codex", "dsh")
_VALID_HOOK_EVENTS = ("session-start", "pre-invocation", "user-prompt-submit", "pre-step")


def _dispatch_hook(harness: str, event: str, vault_override: str | None) -> int:
    from .hooks import run_antigravity_hook, run_claude_hook, run_codex_hook, run_dsh_hook

    if harness == "antigravity":
        out = run_antigravity_hook(event, vault_override=vault_override)
    elif harness == "claude":
        out = run_claude_hook(event, vault_override=vault_override)
    elif harness == "codex":
        out = run_codex_hook(event, vault_override=vault_override)
    elif harness == "dsh":
        out = run_dsh_hook(event, vault_override=vault_override)
    else:
        out = {}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


def _try_fast_path(argv: list[str]) -> int | None:
    """Bypass argparse and unrelated module imports on latency-critical `hook` and `mcp` invocations."""
    if not argv or any(a in ("-h", "--help", "--version") for a in argv):
        return None
    vault_override: str | None = None
    rest = argv
    if len(rest) >= 2 and rest[0] == "--vault":
        vault_override = rest[1]
        rest = rest[2:]
    elif rest[0].startswith("--vault="):
        vault_override = rest[0].split("=", 1)[1]
        rest = rest[1:]

    if len(rest) == 3 and rest[0] == "hook" and rest[1] in _VALID_HOOK_HARNESSES and rest[2] in _VALID_HOOK_EVENTS:
        return _dispatch_hook(rest[1], rest[2], vault_override)
    if len(rest) == 1 and rest[0] == "mcp":
        from .mcp_server import CyreneMCPServer

        CyreneMCPServer(vault_override=vault_override).serve_stdio()
        return 0
    return None


def _split_csv(val: str | None) -> list[str]:
    if not val:
        return []
    return [x.strip() for x in val.split(",") if x.strip()]


def _seed_initial_nodes(
    vault: Vault,
    agent_name: str | None = None,
    skip_genesis: bool = False,
) -> list[str]:
    """Create identity + one-shot genesis (only on fresh vault) and host profile (if absent)."""
    from .genesis import (
        build_default_genesis_node,
        build_default_identity_node,
        build_detected_machine_node,
    )

    created: list[str] = []
    is_fresh_identity = vault.read("core://identity") is None
    if is_fresh_identity:
        vault.upsert(build_default_identity_node(agent_name=agent_name, hostname=vault.config.hostname))
        created.append("core://identity")
        if not skip_genesis and vault.read("core://genesis") is None:
            vault.upsert(build_default_genesis_node(agent_name=agent_name, hostname=vault.config.hostname))
            created.append("core://genesis")

    host_uri = f"machine://{vault.config.hostname}"
    if vault.read(host_uri) is None:
        vault.upsert(build_detected_machine_node(vault.config.hostname))
        created.append(host_uri)

    return created


def cmd_init(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    vault.init(init_git=not args.no_git)
    created = _seed_initial_nodes(
        vault,
        agent_name=args.agent_name,
        skip_genesis=args.skip_genesis,
    )
    index = LocalIndex(cfg, vault)
    index.sync_from_vault()
    index.close()
    if created and not args.no_git:
        vault.git_commit_all(f"cyrene({cfg.hostname}): init ({', '.join(created)})")
    print(
        json.dumps(
            {
                "vault_dir": str(cfg.vault_dir),
                "hostname": cfg.hostname,
                "created_nodes": created,
                "genesis_active": vault.read("core://genesis") is not None
                and vault.read("core://genesis").tier == "boot",  # type: ignore[union-attr]
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_onboard(args: argparse.Namespace) -> int:
    """One-command setup for both brand-new users (Machine #1) and returning users (Machine #2+)."""
    cfg = load_config(vault_override=args.vault)
    cloned = False
    if args.vault_repo:
        if not cfg.vault_dir.exists() or not any(cfg.vault_dir.iterdir()):
            cfg.vault_dir.parent.mkdir(parents=True, exist_ok=True)
            res = subprocess.run(
                ["git", "clone", args.vault_repo, str(cfg.vault_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                sys.stderr.write(f"Failed to clone vault repo {args.vault_repo}: {res.stderr.strip()}\n")
                return 1
            cloned = True
            # Reload config in case cloned vault carries custom cyrene.json budgets
            cfg = load_config(vault_override=args.vault)
        elif (cfg.vault_dir / ".git").exists():
            # Existing git vault: sync latest before onboarding this host
            Vault(cfg).sync_git()
            cfg = load_config(vault_override=args.vault)

    vault = Vault(cfg)
    vault.init(init_git=not args.no_git)
    created = _seed_initial_nodes(
        vault,
        agent_name=args.agent_name,
        skip_genesis=args.skip_genesis,
    )
    if created and not args.no_git:
        vault.git_commit_all(f"cyrene({cfg.hostname}): onboard ({', '.join(created)})")

    detected = detect_harnesses()
    if args.target == "none":
        targets: list[str] = []
    elif args.target == "auto":
        targets = []
        if "antigravity" in detected:
            targets.append("antigravity")
        if "claude-code" in detected:
            targets.append("claude")
        if "codex" in detected:
            targets.append("codex")
    elif args.target == "all":
        targets = ["antigravity", "claude", "codex"]
    else:
        targets = [args.target]

    installed = []
    for t in targets:
        if t == "antigravity":
            installed.append(install_antigravity(cyrene_bin=args.bin))
        elif t == "claude":
            installed.append(install_claude(cyrene_bin=args.bin))
        elif t == "codex":
            installed.append(install_codex(cyrene_bin=args.bin))

    sync_result = None
    if args.vault_repo and not args.no_push:
        sync_result = vault.sync_git()

    index = LocalIndex(cfg, vault)
    try:
        index.sync_from_vault()
        engine = RecallEngine(cfg, vault, index)
        boot_text, _, truncations = engine.build_boot_detailed(harness="onboard", record=False)
        boot_tokens = estimate_tokens(boot_text)
    finally:
        index.close()

    genesis_node = vault.read("core://genesis")
    print(
        json.dumps(
            {
                "vault_dir": str(cfg.vault_dir),
                "cloned_from": args.vault_repo if cloned else None,
                "hostname": cfg.hostname,
                "created_nodes": created,
                "detected_harnesses": detected,
                "installed_adapters": installed,
                "sync_result": sync_result,
                "boot_tokens_est": f"{boot_tokens}/{cfg.boot_hard_ceiling_tokens}",
                "boot_truncations": truncations,
                "next_step": (
                    "Open a new session in Antigravity or Claude Code to complete the 1-minute first awakening dialogue."
                    if genesis_node and genesis_node.tier == "boot"
                    else "Ready! Open any connected harness; your agent will wake up with their existing identity via Cyrene."
                ),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_init_project(args: argparse.Namespace) -> int:
    """Scaffold a project://<slug> node with auto-detected normalized git remote and path anchor."""
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    vault.init(init_git=False)

    target_dir = Path(args.path or os.getcwd()).expanduser().resolve()
    raw_name = args.name or target_dir.name
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw_name).strip("-").lower() or "project"
    uri = args.uri or f"project://{slug}"

    if vault.read(uri) is not None and not args.force:
        sys.stderr.write(f"Node already exists: {uri} (use --force to overwrite or `cyrene upsert` to update)\n")
        return 1

    remote = detect_git_remote(str(target_dir))
    remotes = [f"*{remote.split('/')[-1]}*"] if remote else []
    if remote:
        # Prefer owner/repo glob when available (e.g. */owner/repo*)
        parts = remote.split("/")
        if len(parts) >= 2:
            remotes = [f"*/{parts[-2]}/{parts[-1]}*"]

    title = args.title or f"{raw_name} 项目记忆"
    summary = args.summary or f"项目 {raw_name}（本地路径 {target_dir}）；请补充核心架构决策、关键踩坑与验收入口。"
    body = (
        f"## 定位与入口\n"
        f"- 本地路径：`{target_dir}`\n"
        + (f"- Git Remote：`{remote}`\n" if remote else "")
        + "\n## 关键决策与红线\n- （待补充：只记长期复利的架构取舍、踩坑因果与测试/发布红线；改写旧结论时保留简短来路，不记每日 TODO。）"
    )
    node = MemoryNode(
        uri=uri,
        title=title,
        summary=summary,
        body=body,
        tier="active",
        scope="global",
        git_remotes=remotes,
        paths=[f"{target_dir}*"],
        keywords=[raw_name, slug] if slug != raw_name else [slug],
        source_harness="init-project",
        source_host=cfg.hostname,
    )
    path = vault.upsert(node)
    index = LocalIndex(cfg, vault)
    index.sync_from_vault()
    index.close()
    vault.git_commit_all(f"cyrene({cfg.hostname}): init-project {uri}")
    print(f"Created {uri} -> {path}")
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    return _dispatch_hook(args.harness, args.event, args.vault)


def cmd_inject(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    index = LocalIndex(cfg, vault)
    try:
        engine = RecallEngine(cfg, vault, index)
        if args.event == "boot":
            text, uris = engine.build_boot(
                harness=args.harness,
                session_id=args.session or "",
                cwd=args.cwd,
                record=not args.dry_run,
            )
        else:
            text, uris = engine.build_turn_recall(
                query=args.query or "",
                harness=args.harness,
                session_id=args.session or "",
                cwd=args.cwd,
                record=not args.dry_run,
            )
        if text:
            print(text)
        if args.verbose:
            sys.stderr.write(
                f"[cyrene] event={args.event} uris={uris} est_tokens={estimate_tokens(text)}\n"
            )
        return 0
    finally:
        index.close()


def cmd_upsert(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    vault.init(init_git=False)
    existing = vault.read(args.uri)

    body = args.body
    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    elif body is None:
        body = existing.body if existing else ""

    try:
        node = MemoryNode(
            uri=args.uri,
            title=args.title or (existing.title if existing else args.uri),
            summary=args.summary or (existing.summary if existing else ""),
            body=body,
            tier=args.tier or (existing.tier if existing else default_tier(args.uri)),
            scope=args.scope or (existing.scope if existing else "global"),
            pinned=args.pinned if args.pinned is not None else (existing.pinned if existing else False),
            git_remotes=_split_csv(args.git_remotes) if args.git_remotes is not None else (existing.git_remotes if existing else []),
            paths=_split_csv(args.paths) if args.paths is not None else (existing.paths if existing else []),
            keywords=_split_csv(args.keywords) if args.keywords is not None else (existing.keywords if existing else []),
            links=_split_csv(args.links) if args.links is not None else (existing.links if existing else []),
            tags=_split_csv(args.tags) if args.tags is not None else (existing.tags if existing else []),
            due_at=args.due_at if args.due_at is not None else (existing.due_at if existing else None),
            ttl_days=args.ttl_days if args.ttl_days is not None else (existing.ttl_days if existing else None),
            tested_version=args.tested_version if args.tested_version is not None else (existing.tested_version if existing else None),
            tested_model=args.tested_model if args.tested_model is not None else (existing.tested_model if existing else None),
            source_harness=args.source_harness or "cli",
            source_model=args.source_model,
            source_host=cfg.hostname,
            superseded_by=args.superseded_by if args.superseded_by is not None else (existing.superseded_by if existing else None),
            archive_reason=args.archive_reason if args.archive_reason is not None else (existing.archive_reason if existing else None),
        )
        path = vault.upsert(node)
    except (ValueError, LimitExceededError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2
    index = LocalIndex(cfg, vault)
    index.sync_from_vault()
    index.close()
    if not args.no_commit:
        actor = f"{cfg.hostname} · {node.source_harness}/{node.source_model}" if node.source_model else f"{cfg.hostname} · {node.source_harness}"
        vault.git_commit_all(f"cyrene({actor}): upsert {node.uri}")
        vault.spawn_background_sync()
    print(f"Saved {node.uri} -> {path}")
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    node = vault.read(args.uri)
    if node is None:
        sys.stderr.write(f"Not found: {args.uri}\n")
        return 1
    index = LocalIndex(cfg, vault)
    index.sync_from_vault()
    index.record_hits([args.uri])
    index.close()
    print(render_node(node), end="")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    srv = CyreneMCPServer(vault_override=args.vault)
    text, is_err = srv.call_tool(
        "cyrene_search",
        {
            "query": args.query,
            "include_stale": args.include_stale,
            "include_notes": not args.no_notes,
            "limit": args.limit,
        },
    )
    print(text)
    return 1 if is_err else 0


def cmd_list(args: argparse.Namespace) -> int:
    srv = CyreneMCPServer(vault_override=args.vault)
    text, is_err = srv.call_tool(
        "cyrene_list",
        {
            "namespace": args.namespace,
            "include_archive": args.include_archive,
            "source_harness": args.harness,
            "source_model": args.model,
        },
    )
    print(text)
    return 1 if is_err else 0


def cmd_archive(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    src_h = args.source_harness or "cli"
    try:
        res = vault.archive(
            args.uri,
            superseded_by=args.superseded_by,
            archive_reason=args.reason,
            source_harness=src_h,
            source_model=args.source_model,
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2
    if res is None:
        sys.stderr.write(f"Not found: {args.uri}\n")
        return 1
    index = LocalIndex(cfg, vault)
    index.sync_from_vault()
    index.close()
    actor = f"{cfg.hostname} · {src_h}/{args.source_model}" if args.source_model else f"{cfg.hostname} · {src_h}"
    vault.git_commit_all(f"cyrene({actor}): archive {args.uri}")
    vault.spawn_background_sync()
    print(f"Archived {args.uri} ({format_archive_badge(res)})")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from .adapters import inspect_harnesses

    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    if not cfg.vault_dir.exists():
        print(f"Vault does not exist yet: {cfg.vault_dir}. Run `cyrene onboard`.")
        return 1
    index = LocalIndex(cfg, vault)
    try:
        index.sync_from_vault()
        index.flush_host_stats()
        nodes = index.get_all_nodes()
        cross_hits = vault.load_cross_host_hits()
        conflicts = vault.iter_conflict_files()

        active_nodes = [n for n in nodes if n.tier in ("boot", "active")]
        stale_nodes = [n for n in active_nodes if index.is_stale(n, cross_hits)]
        oversized = [
            n for n in nodes
            if len(n.summary) > cfg.max_summary_chars or len(n.body) > cfg.max_body_chars
        ]
        version_drifted: list[str] = []
        installed_versions = refresh_harness_version_cache(index)
        for n in nodes:
            if n.namespace == "harness" and n.tested_version:
                slug = n.uri.split("://", 1)[1]
                inst = installed_versions.get(slug)
                if inst and inst != n.tested_version:
                    version_drifted.append(f"{n.uri} ({n.tested_version} -> {inst})")

        engine = RecallEngine(cfg, vault, index)
        boot_text, _, truncations = engine.build_boot_detailed(harness="doctor", record=False)
        boot_tokens = estimate_tokens(boot_text)
        genesis_node = vault.read("core://genesis")

        provenance_counts: dict[str, int] = {}
        for n in active_nodes:
            h = n.source_harness or "unknown"
            key = f"{h} / {n.source_model}" if n.source_model else h
            provenance_counts[key] = provenance_counts.get(key, 0) + 1

        last_sync = vault.last_sync_age_sec()
        notes_indexed = int(index.conn.execute("SELECT COUNT(*) FROM heartbeat_notes").fetchone()[0])
        memory_nodes_count = sum(1 for n in active_nodes if n.namespace == "memory")
        report = {
            "vault_dir": str(cfg.vault_dir),
            "cache_db": str(cfg.index_db_path),
            "hostname": cfg.hostname,
            "auto_sync": cfg.auto_sync,
            "has_remote": vault.has_git_remote(),
            "last_sync_age_sec": round(last_sync, 1) if last_sync is not None else None,
            "total_nodes": len(nodes),
            "active_nodes": f"{len(active_nodes)}/{cfg.max_active_nodes}",
            "memory_nodes": memory_nodes_count,
            "heartbeat_notes_indexed": notes_indexed,
            "boot_tokens_est": f"{boot_tokens}/{cfg.boot_hard_ceiling_tokens}",
            "boot_truncations": truncations,
            "genesis_pending": bool(genesis_node and genesis_node.tier == "boot"),
            "provenance": dict(sorted(provenance_counts.items())),
            "stale_nodes": [n.uri for n in stale_nodes],
            "oversized_nodes": [n.uri for n in oversized],
            "conflicts": [str(p.relative_to(cfg.vault_dir)) for p in conflicts],
            "version_drifted_harnesses": version_drifted,
            "harnesses": inspect_harnesses(index.get_hook_status()),
            "heartbeat": doctor_heartbeat_summary(cfg),
            "lens": doctor_lens_summary(cfg),
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    finally:
        index.close()


def cmd_prune(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    index = LocalIndex(cfg, vault)
    try:
        index.sync_from_vault()
        cross_hits = vault.load_cross_host_hits()
        pruned: list[str] = []
        for n in index.get_all_nodes():
            if n.tier == "active" and index.is_stale(n, cross_hits):
                if args.dry_run:
                    pruned.append(n.uri)
                else:
                    if args.delete:
                        vault.delete_file(n.uri)
                    else:
                        vault.archive(n.uri)
                    pruned.append(n.uri)
        if pruned and not args.dry_run:
            index.sync_from_vault()
            action = "delete" if args.delete else "archive"
            vault.git_commit_all(f"cyrene({cfg.hostname}): prune({action}) {len(pruned)} stale nodes")
        prefix = "[dry-run] Would prune" if args.dry_run else "Pruned"
        print(f"{prefix} {len(pruned)} stale nodes: {pruned}")
        return 0
    finally:
        index.close()


def cmd_sync(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    index = LocalIndex(cfg, vault)
    try:
        index.sync_from_vault()
        index.flush_host_stats()
        if not index.get_harness_versions(max_age_sec=21600):
            refresh_harness_version_cache(index)
        timeout = 15.0 if args.background else None
        res = vault.sync_git(timeout_sec=timeout, blocking_lock=True)
        index.sync_from_vault()
        if not args.background:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    finally:
        index.close()


def cmd_install(args: argparse.Namespace) -> int:
    results = []
    targets = ["antigravity", "claude", "codex"] if args.target == "all" else [args.target]
    for t in targets:
        if t == "antigravity":
            results.append(install_antigravity(cyrene_bin=args.bin))
        elif t == "claude":
            results.append(install_claude(cyrene_bin=args.bin))
        elif t == "codex":
            results.append(install_codex(cyrene_bin=args.bin))
    print(json.dumps(results, indent=2, ensure_ascii=False))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    server = CyreneMCPServer(vault_override=args.vault)
    server.serve_stdio()
    return 0


def cmd_heartbeat_enable(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    vault.init(init_git=False)
    hb_dir = ensure_heartbeat_workspace(cfg)
    cfg_path = set_heartbeat_enabled(cfg, True)
    timers = None
    if args.install_timers:
        runners = _split_csv(args.runners) or sorted(RUNNERS)
        cons_runner = None if args.consolidate_runner == "none" else args.consolidate_runner
        timers = install_systemd_timers(
            runners=runners,
            cyrene_bin=args.bin,
            consolidate_runner=cons_runner,
        )
    vault.git_commit_all(f"cyrene({cfg.hostname}): enable heartbeat")
    vault.spawn_background_sync()
    print(
        json.dumps(
            {
                "enabled": True,
                "config_path": str(cfg_path),
                "heartbeat_dir": str(hb_dir),
                "timers": timers,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_heartbeat_disable(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    cfg_path = set_heartbeat_enabled(cfg, False)
    removed = None
    if args.remove_timers:
        runners = _split_csv(args.runners) or sorted(RUNNERS)
        removed = remove_systemd_timers(runners=runners)
    vault.git_commit_all(f"cyrene({cfg.hostname}): disable heartbeat")
    vault.spawn_background_sync()
    print(
        json.dumps(
            {
                "enabled": False,
                "config_path": str(cfg_path),
                "removed_timers": removed,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_heartbeat_run(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    prompt_file = Path(args.prompt_file).expanduser() if args.prompt_file else None
    try:
        res = run_heartbeat(
            cfg,
            vault,
            args.runner,
            mode=args.mode,
            model=args.model,
            dry_run=args.dry_run,
            force=args.force,
            prompt_file=prompt_file,
            timeout_sec=args.timeout,
            cyrene_bin=args.bin,
        )
    except (ValueError, FileNotFoundError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def cmd_heartbeat_status(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    status = load_heartbeat_status(cfg)
    recent = list_recent_notes(cfg, max_notes=5)
    print(
        json.dumps(
            {
                "enabled": cfg.heartbeat_enabled,
                "heartbeat_dir": str(cfg.heartbeat_dir),
                "state_dir": str(cfg.heartbeat_state_dir),
                "boot_budget_tokens": cfg.boot_heartbeat_tokens,
                "boot_max_notes": cfg.heartbeat_boot_max_notes,
                "boot_max_age_days": cfg.heartbeat_boot_max_age_days,
                "recent_notes": recent,
                "runners": status.get("runners", {}),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_lens_enable(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    vault.init(init_git=False)
    cfg_path = set_lens_enabled(cfg, True)
    vault.git_commit_all(f"cyrene({cfg.hostname}): enable lens")
    vault.spawn_background_sync()
    print(
        json.dumps(
            {
                "enabled": True,
                "config_path": str(cfg_path),
                "available_runners": detect_available_lens_runners(),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_lens_disable(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    vault = Vault(cfg)
    cfg_path = set_lens_enabled(cfg, False)
    vault.git_commit_all(f"cyrene({cfg.hostname}): disable lens")
    vault.spawn_background_sync()
    print(
        json.dumps(
            {
                "enabled": False,
                "config_path": str(cfg_path),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_lens_run(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    prompt_text = args.prompt if args.prompt != "-" else sys.stdin.read()
    try:
        res = run_lens(
            cfg,
            prompt_text,
            runner=args.runner,
            mode=args.mode,
            cwd=args.cwd,
            files=args.file,
            model=args.model,
            effort=args.effort,
            browser=args.browser,
            caller_harness=args.caller,
            dry_run=args.dry_run,
            force=args.force,
            timeout_sec=args.timeout,
        )
    except (ValueError, FileNotFoundError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2
    if args.dry_run or args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif res.get("ok"):
        print(res.get("output", ""))
    else:
        sys.stderr.write(f"[cyrene-lens:{res.get('runner')}] exit {res.get('exit_code')}\n{res.get('error_tail') or res.get('output', '')}\n")
    return 0 if res.get("ok") else 1


def cmd_lens_status(args: argparse.Namespace) -> int:
    cfg = load_config(vault_override=args.vault)
    status = load_lens_status(cfg)
    print(
        json.dumps(
            {
                "enabled": cfg.lens_enabled,
                "state_dir": str(cfg.lens_state_dir),
                "available_runners": detect_available_lens_runners(),
                "runners": status["runners"],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def _ensure_slow_cli_imports() -> None:
    """Populate module globals lazily for interactive CLI subcommands (never loaded on `hook` fast path)."""
    if "argparse" in globals():
        return
    import argparse
    import re
    import subprocess
    from .adapters import install_antigravity, install_claude, install_codex
    from .config import load_config
    from .genesis import detect_harnesses
    from .heartbeat import (
        RUNNERS,
        doctor_heartbeat_summary,
        ensure_heartbeat_workspace,
        install_systemd_timers,
        list_recent_notes,
        load_heartbeat_status,
        remove_systemd_timers,
        run_heartbeat,
        set_heartbeat_enabled,
    )
    from .index import LocalIndex
    from .lens import (
        VALID_LENS_EFFORTS,
        VALID_LENS_MODES,
        VALID_LENS_RUNNERS,
        detect_available_lens_runners,
        doctor_lens_summary,
        load_lens_status,
        run_lens,
        set_lens_enabled,
    )
    from .mcp_server import CyreneMCPServer
    from .model import MemoryNode, default_tier, estimate_tokens, format_archive_badge, render_node
    from .recall import RecallEngine, detect_git_remote, refresh_harness_version_cache
    from .vault import LimitExceededError, Vault

    globals().update(locals())


def build_parser() -> argparse.ArgumentParser:
    _ensure_slow_cli_imports()
    p = argparse.ArgumentParser(prog="cyrene", description="Lightweight, local-first, cross-harness memory engine.")
    p.add_argument("--version", action="version", version=f"cyrene {__version__}")
    p.add_argument("--vault", help="Override vault directory (default: $CYRENE_VAULT or ~/.local/share/cyrene-vault)")

    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init", help="Initialize Cyrene vault, sovereign identity axiom, genesis seed, and host profile")
    sp.add_argument("--agent-name", default=None, help="Optional initial agent name (decided during first awakening if omitted)")
    sp.add_argument("--skip-genesis", action="store_true", help="Do not create one-shot core://genesis awakening prompt")
    sp.add_argument("--no-git", action="store_true")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("onboard", help="One-command setup for brand-new users (Machine #1) or new hosts (Machine #2+)")
    sp.add_argument("--vault-repo", help="Private Git URL of your existing cyrene-vault (for Machine #2+ import)")
    sp.add_argument("--target", choices=["auto", "all", "antigravity", "claude", "codex", "none"], default="auto")
    sp.add_argument("--agent-name", default=None, help="Optional initial agent name (decided during first awakening if omitted)")
    sp.add_argument("--skip-genesis", action="store_true")
    sp.add_argument("--no-git", action="store_true")
    sp.add_argument("--no-push", action="store_true", help="Do not push back to --vault-repo after onboarding")
    sp.add_argument("--bin", help="Override path to cyrene binary")
    sp.set_defaults(func=cmd_onboard)

    sp = sub.add_parser("init-project", help="Scaffold a project://<slug> memory node from a directory / git repo")
    sp.add_argument("path", nargs="?", default=None, help="Project directory (default: current directory)")
    sp.add_argument("--name", help="Override slug name")
    sp.add_argument("--uri", help="Override target URI")
    sp.add_argument("--title", help="Custom title")
    sp.add_argument("--summary", help="Custom summary")
    sp.add_argument("--force", action="store_true", help="Overwrite if node already exists")
    sp.set_defaults(func=cmd_init_project)

    sp = sub.add_parser("hook", help="Execute a fail-open harness hook (reads JSON on stdin)")
    sp.add_argument("harness", choices=["antigravity", "claude", "codex", "dsh"])
    sp.add_argument("event", choices=["session-start", "pre-invocation", "user-prompt-submit", "pre-step"])
    sp.set_defaults(func=cmd_hook)

    sp = sub.add_parser("inject", help="Debug or invoke boot/turn memory injection directly")
    sp.add_argument("--harness", default="cli")
    sp.add_argument("--event", choices=["boot", "turn"], default="boot")
    sp.add_argument("--session", default="")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--query", default="")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("-v", "--verbose", action="store_true")
    sp.set_defaults(func=cmd_inject)

    sp = sub.add_parser("mcp", help="Run stdio MCP JSON-RPC 2.0 server")
    sp.set_defaults(func=cmd_mcp)

    sp = sub.add_parser("upsert", help="Create or update a memory node in-place")
    sp.add_argument("uri")
    sp.add_argument("--title")
    sp.add_argument("--summary")
    sp.add_argument("--body")
    sp.add_argument("--body-file")
    sp.add_argument("--tier", choices=["boot", "active", "ephemeral", "archive"])
    sp.add_argument("--scope")
    sp.add_argument("--pinned", action=argparse.BooleanOptionalAction, default=None)
    sp.add_argument("--git-remotes", help="Comma-separated normalized git remote globs")
    sp.add_argument("--paths", help="Comma-separated path globs")
    sp.add_argument("--keywords", help="Comma-separated trigger keywords")
    sp.add_argument("--links", help="Comma-separated related URIs")
    sp.add_argument("--tags", help="Comma-separated tags")
    sp.add_argument("--due-at", help="UTC due date (YYYY-MM-DD), or an empty string to clear")
    sp.add_argument("--ttl-days", type=int)
    sp.add_argument("--tested-version")
    sp.add_argument("--tested-model")
    sp.add_argument("--source-harness")
    sp.add_argument("--source-model", help="Model authoring this update (for quality/provenance tracking)")
    sp.add_argument("--superseded-by", help="Optional replacement URI for archived nodes")
    sp.add_argument("--archive-reason", help="Optional reason why the node was archived")
    sp.add_argument("--no-commit", action="store_true")
    sp.set_defaults(func=cmd_upsert)

    sp = sub.add_parser("read", help="Read a memory node by URI")
    sp.add_argument("uri")
    sp.set_defaults(func=cmd_read)

    sp = sub.add_parser("search", help="Search memory nodes (and heartbeat notes)")
    sp.add_argument("query")
    sp.add_argument("--include-stale", action="store_true")
    sp.add_argument("--no-notes", action="store_true", help="Exclude heartbeat scratchpad notes from search results")
    sp.add_argument("--limit", type=int, default=8)
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("list", help="List memory nodes")
    sp.add_argument("--namespace", choices=["core", "memory", "project", "machine", "harness", "task"])
    sp.add_argument("--include-archive", action="store_true")
    sp.add_argument("--harness", help="Filter by source_harness substring")
    sp.add_argument("--model", help="Filter by source_model substring")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("archive", help="Soft-archive a memory node")
    sp.add_argument("uri")
    sp.add_argument("--superseded-by", help="Optional URI of the newer node replacing this one")
    sp.add_argument("--reason", help="Optional concise reason for archiving")
    sp.add_argument("--source-harness", help="Optional harness performing archive")
    sp.add_argument("--source-model", help="Optional model performing archive")
    sp.set_defaults(func=cmd_archive)

    sp = sub.add_parser("doctor", help="Inspect budgets, stale nodes, conflicts, and version drift")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("prune", help="Archive or delete decayed stale nodes")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--delete", action="store_true", help="Delete files instead of setting tier=archive (Git keeps history)")
    sp.set_defaults(func=cmd_prune)

    sp = sub.add_parser("sync", help="Flush host hit stats and run conflict-safe Git sync")
    sp.add_argument("--background", action="store_true", help="Quiet, timeout-bounded background sync mode")
    sp.set_defaults(func=cmd_sync)

    sp = sub.add_parser("install", help="Install thin Hook + MCP adapters for harnesses")
    sp.add_argument("--target", choices=["antigravity", "claude", "codex", "all"], required=True)
    sp.add_argument("--bin", help="Override path to cyrene binary")
    sp.set_defaults(func=cmd_install)

    hb = sub.add_parser("heartbeat", help="Optional autonomous Heartbeat Time module (pluggable runners)")
    hb_sub = hb.add_subparsers(dest="heartbeat_command", required=True)

    hb_en = hb_sub.add_parser("enable", help="Enable heartbeat in cyrene.json and seed vault/heartbeat/")
    hb_en.add_argument("--install-timers", action="store_true", help="Install and enable systemd user timers")
    hb_en.add_argument("--runners", help="Comma-separated runners for timers (default: antigravity,claude,codex,dsh)")
    hb_en.add_argument(
        "--consolidate-runner",
        choices=[*sorted(RUNNERS), "none"],
        default="claude",
        help="Runner for weekly Sunday sleep-consolidation timer when --install-timers is set (default: claude; 'none' to skip)",
    )
    hb_en.add_argument("--bin", help="Override path to cyrene binary")
    hb_en.set_defaults(func=cmd_heartbeat_enable)

    hb_dis = hb_sub.add_parser("disable", help="Disable heartbeat (preserves existing notes)")
    hb_dis.add_argument("--remove-timers", action="store_true", help="Disable and remove systemd user timers")
    hb_dis.add_argument("--runners", help="Comma-separated runners whose timers to remove")
    hb_dis.set_defaults(func=cmd_heartbeat_disable)

    hb_run = hb_sub.add_parser("run", help="Execute a single heartbeat run via a pluggable runner")
    hb_run.add_argument("--runner", choices=sorted(RUNNERS), required=True)
    hb_run.add_argument("--model", help="Override the model for Antigravity, Claude, or Codex")
    hb_run.add_argument(
        "--mode",
        choices=["wander", "consolidate"],
        default="wander",
        help="Heartbeat mode: outward wandering ('wander') or inward sleep consolidation ('consolidate')",
    )
    hb_run.add_argument("--dry-run", action="store_true", help="Resolve command and prompt without executing")
    hb_run.add_argument("--force", action="store_true", help="Run even if heartbeat_enabled is false")
    hb_run.add_argument("--prompt-file", help="Override heartbeat prompt file")
    hb_run.add_argument("--timeout", type=int, default=600)
    hb_run.add_argument("--bin", help="Override path to cyrene binary")
    hb_run.set_defaults(func=cmd_heartbeat_run)

    hb_st = hb_sub.add_parser("status", help="Inspect heartbeat config, recent notes, and runner health")
    hb_st.set_defaults(func=cmd_heartbeat_status)

    ln = sub.add_parser("lens", help="Stateless cross-engine engineering diagnosis and critical review")
    ln_sub = ln.add_subparsers(dest="lens_command", required=True)

    ln_en = ln_sub.add_parser("enable", help="Enable cross-engine cyrene_lens MCP tool in cyrene.json")
    ln_en.set_defaults(func=cmd_lens_enable)

    ln_dis = ln_sub.add_parser("disable", help="Disable cross-engine cyrene_lens MCP tool")
    ln_dis.set_defaults(func=cmd_lens_disable)

    ln_run = ln_sub.add_parser("run", help="Execute a stateless read-only cross-engine lens pass")
    ln_run.add_argument("prompt", help="Concise problem/plan summary, or '-' to read from stdin")
    ln_run.add_argument("--runner", choices=["auto", *VALID_LENS_RUNNERS], default="auto")
    ln_run.add_argument("--mode", choices=VALID_LENS_MODES, default="razor",
                        help="Use review for research reports, trading briefs, plans and strategy proposals")
    ln_run.add_argument("--model", help="Override the model for Antigravity, Claude, or Codex")
    ln_run.add_argument("--effort", choices=list(VALID_LENS_EFFORTS), help="Override reasoning effort for Antigravity, Claude, or Codex")
    ln_run.add_argument("--browser", action="store_true", help="Use Antigravity for read-only web/browser verification")
    ln_run.add_argument("--cwd", help="Workspace directory for read-only inspection (default: current directory)")
    ln_run.add_argument("-f", "--file", action="append", default=[], help="Key file path to inspect first (repeatable)")
    ln_run.add_argument("--caller", help="Simulate calling harness for --runner auto orthogonal selection")
    ln_run.add_argument("--dry-run", action="store_true", help="Resolve runner and argv without executing")
    ln_run.add_argument("--force", action="store_true", help="Run even if lens_enabled is false")
    ln_run.add_argument("--timeout", type=int, default=180)
    ln_run.add_argument("--json", action="store_true", help="Print structured JSON result")
    ln_run.set_defaults(func=cmd_lens_run)

    ln_st = ln_sub.add_parser("status", help="Inspect lens enablement, detected runners, and last-run health")
    ln_st.set_defaults(func=cmd_lens_status)

    return p


def main(argv: list[str] | None = None) -> int:
    effective_argv = sys.argv[1:] if argv is None else list(argv)
    fast_rc = _try_fast_path(effective_argv)
    if fast_rc is not None:
        return fast_rc
    parser = build_parser()
    args = parser.parse_args(effective_argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

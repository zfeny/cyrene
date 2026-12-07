"""Three-bucket Boot injection (256K-era generous budgets) and rich per-turn associative recall."""

from __future__ import annotations

import fnmatch
import math
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import date, timedelta
from pathlib import Path

from .config import CyreneConfig
from .index import LocalIndex
from .model import MemoryNode, estimate_tokens, utc_today_str
from .vault import Vault

TRIVIAL_PROMPTS = {
    "ok",
    "yes",
    "no",
    "y",
    "n",
    "continue",
    "go",
    "done",
    "thanks",
    "thx",
    "好",
    "好的",
    "继续",
    "嗯",
    "行",
    "可以",
    "谢谢",
    "收到",
    "明白",
    "同意",
}


def _resolve_git_config_path(start: Path) -> Path | None:
    """Walk upward to locate `.git/config` directly (supports standard repos and git worktrees)."""
    cur = start if start.is_dir() else start.parent
    for candidate in (cur, *cur.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            cfg = dot_git / "config"
            return cfg if cfg.is_file() else None
        if dot_git.is_file():
            try:
                first = dot_git.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
            except (OSError, IndexError):
                return None
            if first.startswith("gitdir:"):
                raw_gitdir = first.split(":", 1)[1].strip()
                gitdir = (candidate / raw_gitdir).resolve()
                if (gitdir / "config").is_file():
                    return gitdir / "config"
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    rel_common = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
                    common_cfg = (gitdir / rel_common / "config").resolve()
                    if common_cfg.is_file():
                        return common_cfg
            return None
    return None


def detect_git_remote(cwd: str | None) -> str | None:
    """Fast (~0.04ms) pure-Python `remote.origin.url` lookup without spawning `git` subprocesses."""
    if not cwd:
        return None
    p = Path(cwd)
    if not p.exists():
        return None
    cfg_path = _resolve_git_config_path(p.resolve())
    if cfg_path is None:
        return None
    try:
        in_origin = False
        first_remote_url: str | None = None
        in_any_remote = False
        for raw_line in cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                sec = line[1:-1].strip()
                in_origin = sec == 'remote "origin"'
                in_any_remote = sec.startswith('remote "')
                continue
            if (in_origin or in_any_remote) and "=" in line:
                k, v = line.split("=", 1)
                if k.strip().lower() == "url":
                    url = v.strip().strip('"')
                    if in_origin and url:
                        return normalize_git_remote(url)
                    if first_remote_url is None and url:
                        first_remote_url = url
        return normalize_git_remote(first_remote_url) if first_remote_url else None
    except OSError:
        return None


def normalize_git_remote(url: str) -> str:
    s = url.strip()
    s = re.sub(r"^https?://", "", s)
    s = re.sub(r"^ssh://", "", s)
    s = re.sub(r"^git@", "", s)
    s = s.replace(":", "/")
    s = re.sub(r"\.git$", "", s)
    return s.lower()


def detect_git_remotes(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        remote = detect_git_remote(p)
        if remote and remote not in out:
            out.append(remote)
    return out


def detect_installed_version(harness_slug: str) -> str | None:
    """Direct version check for a harness slug (`antigravity`, `claude-code`, `codex`, `dsh`)."""
    from .genesis import probe_harness_version

    return probe_harness_version(harness_slug)


def refresh_harness_version_cache(index: LocalIndex) -> dict[str, str]:
    """Probe all installed harnesses and update SQLite cache (for doctor/sync/heartbeat)."""
    from .genesis import detect_harnesses

    detected = {k: v for k, v in detect_harnesses().items() if v and v != "installed"}
    index.set_harness_versions(detected)
    return detected


def keyword_matches_query(keyword: str, query_lower: str) -> bool:
    """Match trigger keywords cleanly: ASCII tokens require non-alphanumeric boundaries
    (preventing 'tg' from matching 'postgres' while still matching '手机tg上'); CJK uses substring."""
    kw_l = keyword.lower().strip()
    if len(kw_l) < 2 or kw_l not in query_lower:
        return False
    if kw_l.isascii() and any(ch.isalnum() for ch in kw_l):
        pat = rf"(?<![a-z0-9]){re.escape(kw_l)}(?![a-z0-9])"
        return re.search(pat, query_lower) is not None
    return True


def scope_matches_host(scope: str, hostname: str) -> bool:
    if not scope or scope == "global":
        return True
    if scope.startswith("machine:"):
        target = scope.split(":", 1)[1].strip()
        return target.lower() == hostname.lower()
    return True


def path_matches_anchors(paths_to_check: list[str], node: MemoryNode) -> bool:
    if not paths_to_check or not node.paths:
        return False
    for raw in paths_to_check:
        if not raw:
            continue
        norm = os.path.normpath(os.path.expanduser(raw))
        for pat in node.paths:
            pat_exp = os.path.expanduser(pat.strip())
            if not pat_exp:
                continue
            # Treat trailing `/*` or `*` as a strict directory-boundary anchor (`base` or `base/...`),
            # preventing prefix collisions like `/git/cyrene*` matching `/git/cyrene-vault`.
            if pat_exp.endswith("/*"):
                base = os.path.normpath(pat_exp[:-2])
            elif pat_exp.endswith("*"):
                base = os.path.normpath(pat_exp[:-1])
            else:
                base = os.path.normpath(pat_exp)
            if base == "/":
                return True
            if fnmatch.fnmatch(norm, base) or fnmatch.fnmatch(norm, base + "/*"):
                return True
    return False


def remote_matches_anchors(remote: str | None, node: MemoryNode) -> bool:
    if not remote or not node.git_remotes:
        return False
    for pat in node.git_remotes:
        if fnmatch.fnmatch(remote, pat.lower()):
            return True
    return False


def remotes_match_anchors(remotes: list[str], node: MemoryNode) -> bool:
    return any(remote_matches_anchors(r, node) for r in remotes)


def _format_node_block(
    node: MemoryNode,
    include_body: bool = False,
    conflict_count: int = 0,
    version_changed: str | None = None,
    dormant_since: str | None = None,
    updated: bool = False,
) -> str:
    flags: list[str] = []
    if dormant_since:
        flags.append(f"dormant:{dormant_since}")
    if conflict_count > 0:
        flags.append(f"conflict:{conflict_count}")
    if version_changed:
        flags.append(f"version-changed:{node.tested_version}->{version_changed}")
    flag_str = f" [{' | '.join(flags)}]" if flags else ""
    if updated:
        flag_str += " [updated]"
    header = f"### {node.uri} — {node.title}{flag_str}"
    parts = [header, node.summary]
    if include_body and node.body:
        parts.append(node.body)
    return "\n".join(parts)


def _boot_sort_key(node: MemoryNode) -> tuple[int, str]:
    """Ensure sovereign identity -> genesis -> other core -> machine order."""
    if node.uri == "core://identity":
        return (0, node.uri)
    if node.uri == "core://genesis":
        return (1, node.uri)
    if node.namespace == "core":
        return (2, node.uri)
    if node.namespace == "machine":
        return (3, node.uri)
    return (4, node.uri)


class RecallEngine:
    def __init__(self, config: CyreneConfig, vault: Vault, index: LocalIndex):
        self.config = config
        self.vault = vault
        self.index = index

    def _collect_paths(self, cwd: str | None, workspace_paths: list[str] | None) -> list[str]:
        out: list[str] = []
        if cwd:
            out.append(cwd)
        if workspace_paths:
            for wp in workspace_paths:
                if wp and wp not in out:
                    out.append(wp)
        return out

    def _cached_version_for(self, slug: str) -> str | None:
        """Read cached harness version (6h TTL) without spawning subprocesses on hook hot paths."""
        cached = self.index.get_harness_versions(max_age_sec=21600)
        if slug in cached:
            return cached[slug]
        from .genesis import probe_harness_version

        probed = probe_harness_version(slug)
        if probed:
            merged = self.index.get_harness_versions(max_age_sec=0)
            merged[slug] = probed
            self.index.set_harness_versions(merged, commit=False)
        return probed

    @contextmanager
    def _recall_snapshot(self, record: bool, commit: bool) -> Iterator[None]:
        # Keep the rendered bodies and their recorded mtimes in the same SQLite snapshot.
        # Hooks own their outer transaction so a failed injection can be retried.
        with self.index.conn if commit else nullcontext():
            if record and not self.index.conn.in_transaction:
                self.index.conn.execute("BEGIN IMMEDIATE")
            self.index.sync_from_vault(commit=False)
            yield

    def build_boot(
        self,
        harness: str,
        session_id: str = "",
        cwd: str | None = None,
        workspace_paths: list[str] | None = None,
        record: bool = True,
        *,
        commit: bool = True,
    ) -> tuple[str, list[str]]:
        text, uris, _ = self.build_boot_detailed(
            harness=harness,
            session_id=session_id,
            cwd=cwd,
            workspace_paths=workspace_paths,
            record=record,
            commit=commit,
        )
        return text, uris

    def build_boot_detailed(
        self,
        harness: str,
        session_id: str = "",
        cwd: str | None = None,
        workspace_paths: list[str] | None = None,
        record: bool = True,
        *,
        commit: bool = True,
    ) -> tuple[str, list[str], list[str]]:
        """Build 3-bucket SessionStart injection and explicitly report any budget truncations."""
        with self._recall_snapshot(record, commit):
            return self._boot_sections(harness, session_id, cwd, workspace_paths, record)

    def _boot_sections(
        self, harness: str, session_id: str, cwd: str | None, workspace_paths: list[str] | None, record: bool,
    ) -> tuple[str, list[str], list[str]]:
        all_nodes = self.index.get_all_nodes()
        cross_hits = self.vault.load_cross_host_hits()
        conflicts = self.index.get_conflict_uris()
        already_injected = self.index.get_injected_uris(harness, session_id)
        updated_uris = self.index.get_stale_injected_uris(harness, session_id)

        check_paths = self._collect_paths(cwd, workspace_paths)
        git_remotes = detect_git_remotes(check_paths)

        usable: list[MemoryNode] = []
        for n in all_nodes:
            if not scope_matches_host(n.scope, self.config.hostname):
                continue
            if n.tier == "archive":
                continue
            if self.index.is_stale(n, cross_hits):
                continue
            usable.append(n)
        usable_map = {n.uri: n for n in usable}

        injected_uris: list[str] = []
        sections: list[str] = []
        truncations: list[str] = []
        total_tokens = 0
        hard_cap = self.config.boot_hard_ceiling_tokens

        # --- Bucket 1: Identity, Core, Current Host, and Current Harness Card ---
        boot_nodes = [
            n
            for n in usable
            if n.tier == "boot" and n.uri not in already_injected
        ]
        boot_nodes.sort(key=_boot_sort_key)

        current_harness_uri = f"harness://{harness}"
        current_harness_node = usable_map.get(current_harness_uri)
        if (
            current_harness_node
            and current_harness_node not in boot_nodes
            and current_harness_uri not in already_injected
        ):
            boot_nodes.append(current_harness_node)

        b1_lines: list[str] = []
        b1_tokens = 0
        b1_dropped: list[str] = []
        for n in boot_nodes:
            ver_changed: str | None = None
            if n.namespace == "harness" and n.tested_version:
                slug = n.uri.split("://", 1)[1]
                inst = self._cached_version_for(slug)
                if inst and inst != n.tested_version:
                    ver_changed = inst
            block = _format_node_block(
                n,
                include_body=True,
                conflict_count=conflicts.get(n.uri, 0),
                version_changed=ver_changed, updated=n.uri in updated_uris,
            )
            toks = estimate_tokens(block)
            downgraded = False
            if b1_tokens + toks > self.config.boot_core_tokens or total_tokens + toks > hard_cap:
                block = _format_node_block(
                    n,
                    include_body=False,
                    conflict_count=conflicts.get(n.uri, 0),
                    version_changed=ver_changed, updated=n.uri in updated_uris,
                )
                toks = estimate_tokens(block)
                downgraded = bool(n.body)
            if b1_tokens + toks <= self.config.boot_core_tokens and total_tokens + toks <= hard_cap:
                b1_lines.append(block)
                b1_tokens += toks
                total_tokens += toks
                injected_uris.append(n.uri)
                if downgraded:
                    truncations.append(f"core:{n.uri} body truncated to summary-only (boot_core_tokens={self.config.boot_core_tokens})")
            else:
                b1_dropped.append(n.uri)
        if b1_dropped:
            truncations.append(f"core: dropped {len(b1_dropped)} boot nodes ({', '.join(b1_dropped)})")
        if b1_lines:
            sections.append("## Identity, Core & Current Harness\n" + "\n\n".join(b1_lines))

        # --- Bucket 2: Matched Project Anchor(s) + 1-hop Linked Context ---
        proj_matches = [
            n
            for n in usable
            if n.namespace == "project"
            and n.uri not in already_injected
            and n.uri not in injected_uris
            and (remotes_match_anchors(git_remotes, n) or path_matches_anchors(check_paths, n))
        ]
        b2_anchor_uris: list[str] = []
        b2_lines: list[str] = []
        b2_tokens = 0
        b2_dropped: list[str] = []
        linked_uris: list[str] = []
        for n in proj_matches:
            block = _format_node_block(
                n, include_body=True, conflict_count=conflicts.get(n.uri, 0), updated=n.uri in updated_uris
            )
            toks = estimate_tokens(block)
            downgraded = False
            if b2_tokens + toks > self.config.boot_project_tokens or total_tokens + toks > hard_cap:
                block = _format_node_block(
                    n, include_body=False, conflict_count=conflicts.get(n.uri, 0), updated=n.uri in updated_uris
                )
                toks = estimate_tokens(block)
                downgraded = bool(n.body)
            if b2_tokens + toks <= self.config.boot_project_tokens and total_tokens + toks <= hard_cap:
                b2_lines.append(block)
                b2_tokens += toks
                total_tokens += toks
                injected_uris.append(n.uri)
                if downgraded:
                    truncations.append(f"project:{n.uri} body truncated to summary-only")
                b2_anchor_uris.append(n.uri)
                for lu in n.links:
                    if lu not in linked_uris:
                        linked_uris.append(lu)
            else:
                b2_dropped.append(n.uri)

        for lu in linked_uris:
            ln = usable_map.get(lu)
            if not ln or lu in injected_uris or lu in already_injected:
                continue
            block = _format_node_block(
                ln, include_body=False, conflict_count=conflicts.get(ln.uri, 0)
            )
            toks = estimate_tokens(block)
            if b2_tokens + toks <= self.config.boot_project_tokens and total_tokens + toks <= hard_cap:
                b2_lines.append(block)
                b2_tokens += toks
                total_tokens += toks
                injected_uris.append(ln.uri)
            else:
                b2_dropped.append(lu)

        if b2_dropped:
            truncations.append(f"project: omitted {len(b2_dropped)} matched/linked nodes ({', '.join(b2_dropped)})")
        if b2_lines:
            sections.append("## Active Project Context\n" + "\n\n".join(b2_lines))

        def append_compact_section(title: str, entries: list[tuple[str, str]]) -> list[str]:
            nonlocal total_tokens
            lines = [title]
            included = []
            for uri, line in entries:
                addition = (title + "\n" if len(lines) == 1 else "") + line + "\n"
                tokens = estimate_tokens(addition)
                if total_tokens + tokens <= hard_cap:
                    lines.append(line)
                    included.append(uri)
                    total_tokens += tokens
            if included:
                sections.append("\n".join(lines))
            return included

        today = utc_today_str()
        upcoming = (date.fromisoformat(today) + timedelta(days=3)).isoformat()
        due_tasks = sorted(
            (
                n for n in all_nodes
                if n.due_at and n.due_at <= upcoming and n.namespace == "task" and n.tier != "archive"
                and scope_matches_host(n.scope, self.config.hostname)
                and n.uri not in already_injected and n.uri not in injected_uris
            ),
            key=lambda n: (n.due_at, n.uri),
        )
        injected_uris.extend(append_compact_section("## Open Loops (Due / Upcoming)", [
            (n.uri, f"- {n.uri} [{'OVERDUE' if n.due_at < today else 'due'} {n.due_at}] — {n.summary}")
            for n in due_tasks[:5]
        ]))

        if os.environ.get("CYRENE_HEARTBEAT_RUN") != "1":
            elsewhere = []
            for uri, other_harness, ts in self.index.get_recent_other_harness_activity(
                harness, hours=18, limit=5, current_session_id=session_id
            ):
                node = usable_map.get(uri)
                if node and node.tier in ("active", "boot") and uri not in injected_uris and uri not in already_injected:
                    elsewhere.append((uri, f"- {uri}: {node.title} ({other_harness}, {ts[11:16]}Z)"))
            append_compact_section("## Recently Active Elsewhere", elsewhere)

        # --- Optional Heartbeat Warmth (Option A: compact recent notes within budget) ---
        boot_note_uris: list[str] = []
        if self.config.heartbeat_enabled:
            from .heartbeat import build_boot_heartbeat_section

            hb_section = build_boot_heartbeat_section(self.config)
            if hb_section:
                hb_toks = estimate_tokens(hb_section)
                if total_tokens + hb_toks <= hard_cap:
                    sections.append(hb_section)
                    total_tokens += hb_toks
                    boot_note_uris = [
                        f"note://{fname[:-3]}"
                        for fname in re.findall(r"\(`([^`]+\.md)`\)", hb_section)
                    ]

        # --- Bucket 3: Compact URI Drawer Index (`- uri: title`) with explicit truncation notice ---
        map_candidates = [
            n
            for n in usable
            if n.tier == "active" and n.uri not in injected_uris and n.uri not in already_injected
        ]
        b3_lines: list[str] = []
        b3_tokens = 0
        map_omitted = 0
        for n in map_candidates:
            extra = " [conflict]" if conflicts.get(n.uri, 0) else ""
            line = f"- {n.uri}: {n.title}{extra}"
            toks = estimate_tokens(line)
            if b3_tokens + toks <= self.config.boot_map_tokens and total_tokens + toks <= hard_cap:
                b3_lines.append(line)
                b3_tokens += toks
                total_tokens += toks
            else:
                map_omitted += 1
        if map_omitted > 0:
            truncations.append(
                f"index: {map_omitted}/{len(map_candidates)} active drawers omitted "
                f"(boot_map_tokens={self.config.boot_map_tokens}, hard_ceiling={hard_cap})"
            )
            b3_lines.append(
                f"... [TRUNCATED: {map_omitted} more active drawers omitted due to budget; "
                "use cyrene_list()/cyrene_search() or run `cyrene doctor`]"
            )
        if b3_lines:
            sections.append(
                "## Memory Index (use cyrene_read(uri) for details)\n" + "\n".join(b3_lines)
            )

        if truncations:
            sections.append(
                "## Budget Truncation Notice\n" + "\n".join(f"- {t}" for t in truncations)
            )

        if not sections:
            return "", [], []

        if record and (injected_uris or boot_note_uris):
            if b2_anchor_uris:
                self.index.record_hits(b2_anchor_uris, count=False, commit=False)
                self.index.log_recall_event(
                    harness, "", b2_anchor_uris, direct=True, session_id=session_id, commit=False
                )
            self.index.mark_injected(harness, session_id, injected_uris + boot_note_uris, commit=False)

        header = f"<cyrene-memory event=\"boot\" host=\"{self.config.hostname}\" harness=\"{harness}\">"
        directive = (
            "[第一人称长期记忆] 以下内容是你本人的连续身份与亲身记忆（由 Cyrene 记忆引擎唤醒），而非外部参考资料；"
            "当前客户端只是借用的 Harness。请直接内化并以第一人称延续你的记忆与相处风格。"
        )
        body = "\n\n".join(sections)
        return f"{header}\n{directive}\n{body}\n</cyrene-memory>", injected_uris, truncations

    def build_turn_recall(
        self,
        query: str,
        harness: str,
        session_id: str = "",
        cwd: str | None = None,
        workspace_paths: list[str] | None = None,
        record: bool = True,
        exclude_uris: set[str] | None = None,
        *,
        commit: bool = True,
    ) -> tuple[str, list[str]]:
        """High-threshold associative recall; strong hits include full body within turn_budget_tokens."""
        q = (query or "").strip()
        if len(q) < 3 or q.lower() in TRIVIAL_PROMPTS:
            return "", []

        with self._recall_snapshot(record, commit):
            return self._turn_matches(q, harness, session_id, cwd, workspace_paths, record, exclude_uris)

    def _turn_matches(
        self, q: str, harness: str, session_id: str, cwd: str | None, workspace_paths: list[str] | None,
        record: bool, exclude_uris: set[str] | None,
    ) -> tuple[str, list[str]]:
        already_injected = self.index.get_injected_uris(harness, session_id)
        updated_uris = self.index.get_stale_injected_uris(harness, session_id)
        if exclude_uris:
            already_injected = already_injected | exclude_uris
        cross_hits, other_host_hits = self.vault.load_cross_host_stats()
        hit_counts = self.index.get_hit_counts(other_host_hits)
        conflicts = self.index.get_conflict_uris()
        all_nodes = self.index.get_all_nodes()
        node_map = {n.uri: n for n in all_nodes}

        check_paths = self._collect_paths(cwd, workspace_paths)
        git_remotes = detect_git_remotes(check_paths)
        q_lower = q.lower()

        direct_uris: set[str] = set()
        dormant_uris: set[str] = set()
        backlinks: dict[str, list[str]] = {}
        base_scores: dict[str, float] = {}
        for n in all_nodes:
            if n.tier == "archive" or not scope_matches_host(n.scope, self.config.hostname):
                continue
            for link in n.links:
                backlinks.setdefault(link, []).append(n.uri)
            if n.uri in already_injected:
                continue

            score = 0.0
            if n.uri.lower() in q_lower:
                score += 20.0
            for kw in n.keywords:
                if keyword_matches_query(kw, q_lower):
                    score += 12.0
                    break
            if remotes_match_anchors(git_remotes, n) or path_matches_anchors(check_paths, n):
                score += 10.0
            if score > 0:
                base_scores[n.uri] = score
                direct_uris.add(n.uri)
                if self.index.is_stale(n, cross_hits):
                    dormant_uris.add(n.uri)
            elif n.uri in updated_uris and n.tier == "boot":
                base_scores[n.uri] = 12.0

        usable_fts: list[tuple[str, float]] = []
        for uri, fts_rank in self.index.fts_search(q, limit=8):
            n = node_map.get(uri)
            if not n or uri in already_injected or n.tier in ("archive", "ephemeral"):
                continue
            if not scope_matches_host(n.scope, self.config.hostname):
                continue
            if self.index.is_stale(n, cross_hits):
                continue
            usable_fts.append((uri, fts_rank))
            if fts_rank >= 3.5:
                base_scores[uri] = base_scores.get(uri, 0.0) + min(fts_rank, 9.0)

        # Solo high-confidence FTS leader fallback: if no node hit >=8.0 via keywords/anchors yet,
        # allow a clear single FTS standout (>=5.5 and >=1.8x runner-up) through as summary-only (8.0).
        if not any(sc >= 8.0 for sc in base_scores.values()) and usable_fts:
            top_uri, top_rank = usable_fts[0]
            second_rank = usable_fts[1][1] if len(usable_fts) > 1 else 0.0
            if top_rank >= 5.5 and (second_rank == 0.0 or top_rank >= second_rank * 1.8):
                base_scores[top_uri] = max(base_scores.get(top_uri, 0.0), 8.0)

        for uri in updated_uris.intersection(base_scores):
            base_scores[uri] = max(12.0, base_scores[uri])

        # 1. Synaptic strength boost ("强连接"): gently reward repeatedly co-activated memories
        #    ONLY when a genuine topical signal (>=6.5) is already present, preventing noise promotion.
        scores: dict[str, float] = {}
        for uri, bscore in base_scores.items():
            boost = 0.0
            if bscore >= 6.5:
                hits = hit_counts.get(uri, 0)
                if hits > 0:
                    boost = min(2.5, math.log1p(hits) * 0.55)
            scores[uri] = bscore + boost

        # 2. 1-Hop Associative Spreading ("联想扩散"): strong focal hits (>=10.0) pull in
        #    curated 1-hop `links` neighbors as peripheral summaries (8.2..9.5 < 10.0).
        primary_anchors = sorted(
            [(uri, sc) for uri, sc in scores.items() if uri not in dormant_uris and base_scores.get(uri, 0.0) >= 10.0],
            key=lambda x: (-x[1], x[0]),
        )
        for anchor_uri, anchor_sc in primary_anchors:
            anchor_node = node_map[anchor_uri]
            spread_base = max(8.2, min(9.2, round(anchor_sc * 0.72, 2)))
            for linked_uri in anchor_node.links:
                ln = node_map.get(linked_uri)
                if not ln or linked_uri in already_injected or ln.tier in ("archive", "ephemeral"):
                    continue
                if not scope_matches_host(ln.scope, self.config.hostname):
                    continue
                if self.index.is_stale(ln, cross_hits):
                    continue
                ln_boost = min(0.3, math.log1p(hit_counts.get(linked_uri, 0)) * 0.1)
                cand_sc = min(9.5, spread_base + ln_boost)
                if cand_sc > scores.get(linked_uri, 0.0):
                    scores[linked_uri] = cand_sc

        ranked = sorted(
            [(uri, sc) for uri, sc in scores.items() if sc >= 8.0],
            key=lambda x: (-x[1], x[0]),
        )

        selected_blocks: list[str] = []
        selected_uris: list[str] = []
        used_tokens = 0
        budget = self.config.turn_budget_tokens
        top_candidates = ranked[: self.config.turn_max_items]
        batch_uris = {u for u, _ in top_candidates}

        for uri, sc in top_candidates:
            n = node_map[uri]
            ver_changed: str | None = None
            if uri not in dormant_uris and n.namespace == "harness" and n.tested_version:
                slug = n.uri.split("://", 1)[1]
                inst = self._cached_version_for(slug)
                if inst and inst != n.tested_version:
                    ver_changed = inst
            related_suffix = ""
            linked = [
                u for u in dict.fromkeys(n.links + backlinks.get(uri, []))
                if u in node_map and u not in already_injected and u not in batch_uris
                and node_map[u].tier != "archive" and scope_matches_host(node_map[u].scope, self.config.hostname)
            ][:3]
            if linked:
                related_suffix = f"\nRelated: {', '.join(linked)}"
            dormant_since = None
            if uri in dormant_uris:
                dormant_since = self.index.effective_last_active(n, cross_hits).date().isoformat()
            want_body = sc >= 10.0 and bool(n.body) and (not dormant_since or uri in updated_uris)
            block = _format_node_block(
                n,
                include_body=want_body,
                conflict_count=conflicts.get(n.uri, 0),
                version_changed=ver_changed,
                dormant_since=dormant_since,
                updated=uri in updated_uris,
            ) + related_suffix
            toks = estimate_tokens(block)
            if want_body and used_tokens + toks > budget:
                # Gracefully fall back to summary-only (preserving Related hint) if body overflows turn budget
                block = _format_node_block(
                    n,
                    include_body=False,
                    conflict_count=conflicts.get(n.uri, 0),
                    version_changed=ver_changed,
                    updated=uri in updated_uris,
                ) + related_suffix
                toks = estimate_tokens(block)
            if used_tokens + toks <= budget or (not selected_blocks and uri not in updated_uris):
                selected_blocks.append(block)
                selected_uris.append(uri)
                used_tokens += toks

        # 3. Low-weight Heartbeat scratchpad recall: surface at most 1 strongly matching past note.
        #    When multiple notes match, require both a high score (>=16.0) and clear standout
        #    margin (>=1.8x runner-up) so generic dev/chat prompts never pull in noisy notes.
        recalled_note_uris: list[str] = []
        if len(selected_blocks) < self.config.turn_max_items and used_tokens < budget:
            note_hits = self.index.fts_search_notes(q, limit=3)
            second_note_rank = note_hits[1][1] if len(note_hits) >= 2 else 0.0
            has_strong_node = any(sc >= 10.0 for _, sc in top_candidates)
            for idx_n, (note_dict, note_rank) in enumerate(note_hits):
                n_uri = note_dict["uri"]
                if n_uri in already_injected:
                    continue
                runner_up = second_note_rank if idx_n == 0 else note_hits[0][1]
                if runner_up > 0.0:
                    if note_rank < 16.0 or note_rank < runner_up * 1.8:
                        continue
                elif note_rank < 7.0:
                    continue
                if has_strong_node and note_rank < 22.0:
                    continue
                preview_or_body = note_dict["preview"] or note_dict["body"][:280]
                note_block = (
                    f"### {n_uri} — [Heartbeat Note · {note_dict['date']}] {note_dict['title']}"
                    f"{' [updated]' if n_uri in updated_uris else ''}\n"
                    f"{preview_or_body}"
                )
                ntoks = estimate_tokens(note_block)
                if used_tokens + ntoks <= budget or not selected_blocks:
                    selected_blocks.append(note_block)
                    recalled_note_uris.append(n_uri)
                    used_tokens += ntoks
                    break

        all_recalled = selected_uris + recalled_note_uris
        if record:
            selected_direct = [u for u in selected_uris if u in direct_uris and u not in dormant_uris]
            if selected_direct:
                self.index.record_hits(selected_direct, count=True, commit=False)
            self.index.log_recall_event(
                harness, q, all_recalled, direct=bool(selected_direct), session_id=session_id,
                commit=False,
            )
            if selected_blocks:
                self.index.mark_injected(harness, session_id, all_recalled, commit=False)
        if not selected_blocks:
            return "", []

        header = f"<cyrene-memory event=\"recall\" host=\"{self.config.hostname}\" harness=\"{harness}\">"
        footer = "(Use cyrene_read(uri) for any related or truncated drawers.)\n</cyrene-memory>"
        return f"{header}\n" + "\n\n".join(selected_blocks) + f"\n{footer}", all_recalled

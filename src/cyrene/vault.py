"""Markdown vault storage, hard anti-bloat limit enforcement, and conflict-safe Git sync."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import CyreneConfig
from .model import (
    VALID_NAMESPACES,
    VALID_TIERS,
    MemoryNode,
    parse_node,
    parse_note_uri,
    render_node,
    uri_to_relpath,
    utc_now_iso,
    validate_uri,
)


GITIGNORE_ENTRIES = (".DS_Store", "*.tmp", "heartbeat/outbox.md")
_NOTE_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def extract_note_metadata(stem: str, text: str, mtime: float) -> tuple[str, str, str]:
    """Return `(date_str, title, first_paragraph_preview)` from a plain Markdown note."""
    m = _NOTE_DATE_RE.match(stem)
    date_str = m.group(1) if m else datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%d")
    stripped = text.strip()
    if not stripped:
        return date_str, stem, ""
    title = stem
    paragraphs: list[str] = []
    buf: list[str] = []
    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if line.startswith("# ") and title == stem:
            title = line[2:].strip() or stem
            continue
        if not line or line.startswith("#"):
            if buf:
                paragraphs.append(" ".join(buf))
                buf = []
            continue
        buf.append(line)
    if buf:
        paragraphs.append(" ".join(buf))
    return date_str, title, (paragraphs[0] if paragraphs else "")


class LimitExceededError(ValueError):
    """Raised when a write violates Cyrene's hard anti-bloat physical budgets."""


class Vault:
    def __init__(self, config: CyreneConfig):
        self.config = config
        self.root = config.vault_dir

    def ensure_gitignore(self) -> None:
        gitignore = self.root / ".gitignore"
        existing_lines: list[str] = []
        if gitignore.is_file():
            existing_lines = gitignore.read_text(encoding="utf-8").splitlines()
        existing_set = {line.strip() for line in existing_lines if line.strip()}
        missing = [entry for entry in GITIGNORE_ENTRIES if entry not in existing_set]
        if not gitignore.exists() or missing:
            merged = existing_lines + missing
            gitignore.write_text("\n".join(merged).rstrip() + "\n", encoding="utf-8")

    def init(self, init_git: bool = True) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for ns in ("core", "memory", "project", "machine", "harness", "stats"):
            (self.root / ns).mkdir(parents=True, exist_ok=True)
        self.ensure_gitignore()
        cfg_file = self.root / "cyrene.json"
        if not cfg_file.exists():
            cfg_file.write_text(
                json.dumps(
                    {
                        "max_summary_chars": self.config.max_summary_chars,
                        "max_body_chars": self.config.max_body_chars,
                        "max_active_nodes": self.config.max_active_nodes,
                        "boot_core_tokens": self.config.boot_core_tokens,
                        "boot_project_tokens": self.config.boot_project_tokens,
                        "boot_map_tokens": self.config.boot_map_tokens,
                        "boot_hard_ceiling_tokens": self.config.boot_hard_ceiling_tokens,
                        "turn_budget_tokens": self.config.turn_budget_tokens,
                        "turn_max_items": self.config.turn_max_items,
                        "default_decay_days": self.config.default_decay_days,
                        "memory_decay_days": self.config.memory_decay_days,
                        "harness_stale_days": self.config.harness_stale_days,
                        "auto_sync": self.config.auto_sync,
                        "auto_sync_timeout_ms": self.config.auto_sync_timeout_ms,
                        "auto_sync_cooldown_sec": self.config.auto_sync_cooldown_sec,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        if init_git and not (self.root / ".git").exists():
            import subprocess

            subprocess.run(["git", "init", "-q"], cwd=self.root, check=False)

    def node_path(self, uri: str) -> Path:
        return self.root / uri_to_relpath(uri)

    def iter_node_entries(self) -> list[tuple[str, os.stat_result]]:
        """Fast single-pass os.scandir traversal returning `(relpath, stat_result)` without double stat()."""
        entries: list[tuple[str, os.stat_result]] = []
        if not self.root.is_dir():
            return entries

        def _walk(dir_path: str, rel_prefix: str) -> None:
            try:
                with os.scandir(dir_path) as it:
                    items = sorted(it, key=lambda e: e.name)
            except OSError:
                return
            for entry in items:
                rel = f"{rel_prefix}/{entry.name}"
                try:
                    if entry.is_dir(follow_symlinks=False):
                        _walk(entry.path, rel)
                    elif entry.name.endswith(".md") and entry.is_file(follow_symlinks=False):
                        entries.append((rel, entry.stat(follow_symlinks=False)))
                except OSError:
                    continue

        root_str = str(self.root)
        for ns in VALID_NAMESPACES:
            ns_path = os.path.join(root_str, ns)
            if os.path.isdir(ns_path):
                _walk(ns_path, ns)
        return entries

    def iter_node_files(self) -> list[Path]:
        return [self.root / rel for rel, _ in self.iter_node_entries()]

    def iter_conflict_files(self) -> list[Path]:
        cdir = self.root / "conflicts"
        if not cdir.is_dir():
            return []
        return sorted(p for p in cdir.glob("*.md") if p.is_file())

    def iter_heartbeat_note_entries(self) -> list[tuple[str, str, os.stat_result]]:
        """Fast single-pass scan of `heartbeat/notes/*.md` returning `(note_id, relpath, stat_result)`."""
        notes_dir = self.config.heartbeat_notes_dir
        if not notes_dir.is_dir():
            return []
        entries: list[tuple[str, str, os.stat_result]] = []
        try:
            with os.scandir(notes_dir) as it:
                items = sorted(it, key=lambda e: e.name)
        except OSError:
            return []
        for entry in items:
            if not entry.name.endswith(".md"):
                continue
            stem = entry.name[:-3]
            if parse_note_uri(f"note://{stem}") is None:
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    entries.append((stem, f"heartbeat/notes/{entry.name}", entry.stat(follow_symlinks=False)))
            except OSError:
                continue
        return entries

    def read_heartbeat_note(self, note_id: str) -> dict[str, str] | None:
        """Read a single heartbeat scratchpad note by stem (e.g. `2026-11-28-codex-3`)."""
        clean_id = parse_note_uri(f"note://{note_id}")
        if clean_id is None:
            return None
        path = self.config.heartbeat_notes_dir / f"{clean_id}.md"
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
        date_str, title, preview = extract_note_metadata(clean_id, text, path.stat().st_mtime)
        return {
            "uri": f"note://{clean_id}",
            "note_id": clean_id,
            "date": date_str,
            "title": title,
            "preview": preview,
            "body": text.strip(),
            "relpath": f"heartbeat/notes/{clean_id}.md",
        }

    def read(self, uri: str) -> MemoryNode | None:
        path = self.node_path(uri)
        if not path.is_file():
            return None
        return parse_node(path.read_text(encoding="utf-8"), fallback_uri=uri)

    def list_all(self) -> list[MemoryNode]:
        nodes: list[MemoryNode] = []
        for path in self.iter_node_files():
            try:
                nodes.append(parse_node(path.read_text(encoding="utf-8")))
            except Exception:
                continue
        return nodes

    def upsert(self, node: MemoryNode) -> Path:
        validate_uri(node.uri)
        if node.superseded_by:
            validate_uri(node.superseded_by)
        if node.tier not in VALID_TIERS:
            raise ValueError(f"Invalid tier {node.tier!r}; expected one of {VALID_TIERS}.")
        if not node.title.strip():
            raise ValueError("Node title must not be empty.")
        if not node.summary.strip():
            raise ValueError("Node summary must not be empty.")
        if len(node.summary) > self.config.max_summary_chars:
            raise LimitExceededError(
                f"summary length {len(node.summary)} exceeds hard limit {self.config.max_summary_chars} chars. "
                "Edit and compress the summary instead of appending."
            )
        if len(node.body) > self.config.max_body_chars:
            raise LimitExceededError(
                f"body length {len(node.body)} exceeds hard limit {self.config.max_body_chars} chars. "
                "Edit, merge, or prune stale details before saving."
            )

        path = self.node_path(node.uri)
        is_new = not path.exists()
        if is_new and node.tier in ("boot", "active"):
            active_count = sum(1 for n in self.list_all() if n.tier in ("boot", "active"))
            if active_count >= self.config.max_active_nodes:
                raise LimitExceededError(
                    f"Active node count ({active_count}) reached hard cap ({self.config.max_active_nodes}). "
                    "Run `cyrene prune` or archive an existing node first."
                )

        node.updated_at = utc_now_iso()
        if not node.source_host:
            node.source_host = self.config.hostname

        path.parent.mkdir(parents=True, exist_ok=True)
        content = render_node(node)
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
        return path

    def archive(
        self,
        uri: str,
        *,
        superseded_by: str | None = None,
        archive_reason: str | None = None,
        source_harness: str | None = None,
        source_model: str | None = None,
    ) -> MemoryNode | None:
        node = self.read(uri)
        if node is None:
            return None
        if superseded_by is not None and superseded_by.strip():
            target = superseded_by.strip()
            validate_uri(target)
            node.superseded_by = target
        if archive_reason is not None and archive_reason.strip():
            node.archive_reason = archive_reason.strip()
        if source_harness is not None and source_harness.strip():
            node.source_harness = source_harness.strip()
        if source_model is not None:
            node.source_model = source_model.strip() or None
        node.tier = "archive"
        node.pinned = False
        self.upsert(node)
        return node

    def delete_file(self, uri: str) -> bool:
        path = self.node_path(uri)
        if path.is_file():
            path.unlink()
            return True
        return False

    def load_cross_host_stats(self) -> tuple[dict[str, str], dict[str, int]]:
        """Return `(max_last_hit_date, other_hosts_hit_counts)` across `stats/<host>.json` files.

        Supports both legacy string entries (`"YYYY-MM-DD"`) and synaptic dict entries
        (`{"last_hit": "YYYY-MM-DD", "hits": N}`).
        """
        merged_dates: dict[str, str] = {}
        other_hits: dict[str, int] = {}
        sdir = self.root / "stats"
        if not sdir.is_dir():
            return merged_dates, other_hits
        self_host = self.config.hostname.lower()
        for p in sdir.glob("*.json"):
            is_other_host = p.stem.lower() != self_host
            try:
                data: Any = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                for uri, val in data.items():
                    day: str | None = None
                    hits = 0
                    if isinstance(val, str):
                        day = val
                        hits = 1
                    elif isinstance(val, dict):
                        raw_day = val.get("last_hit")
                        if isinstance(raw_day, str):
                            day = raw_day
                        raw_hits = val.get("hits")
                        if isinstance(raw_hits, int) and not isinstance(raw_hits, bool) and raw_hits > 0:
                            hits = raw_hits
                    if day and (uri not in merged_dates or day > merged_dates[uri]):
                        merged_dates[uri] = day
                    if is_other_host and hits > 0:
                        other_hits[uri] = other_hits.get(uri, 0) + hits
            except Exception:
                continue
        return merged_dates, other_hits

    def load_cross_host_hits(self) -> dict[str, str]:
        """Return max last_hit_date (YYYY-MM-DD) across all stats/<host>.json files."""
        return self.load_cross_host_stats()[0]

    def _git_commit_all_unlocked(self, message: str) -> bool:
        import subprocess

        if not (self.root / ".git").exists():
            return False
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        if not status.stdout.strip():
            return False
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=False)
        res = subprocess.run(
            ["git", "commit", "-q", "-m", message],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0

    def git_commit_all(self, message: str) -> bool:
        """Flock-serialized commit so concurrent MCP writes never race background sync."""
        if not (self.root / ".git").exists():
            return False
        with self._sync_lock(blocking=True, wait_timeout=10.0) as locked:
            if not locked:
                return False
            return self._git_commit_all_unlocked(message)

    def has_git_remote(self) -> bool:
        """Fast (<0.1ms) check whether the vault Git repo has any remote configured."""
        git_cfg = self.root / ".git" / "config"
        if not git_cfg.is_file():
            return False
        try:
            return '[remote "' in git_cfg.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False

    def last_sync_age_sec(self) -> float | None:
        stamp = self.config.sync_stamp_path
        if not stamp.is_file():
            return None
        try:
            ts = float(stamp.read_text(encoding="utf-8").strip())
            return max(0.0, time.time() - ts)
        except Exception:
            return None

    def _record_sync_stamp(self) -> None:
        try:
            stamp = self.config.sync_stamp_path
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(f"{time.time():.3f}\n", encoding="utf-8")
        except OSError:
            pass

    @contextlib.contextmanager
    def _sync_lock(self, blocking: bool = True, wait_timeout: float = 5.0) -> Iterator[bool]:
        """Acquire an OS-level flock on sync.lock so concurrent hooks/pushes never hit .git/index.lock."""
        lock_path = self.config.sync_lock_path
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        acquired = False
        try:
            if not blocking:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    acquired = False
            else:
                deadline = time.monotonic() + wait_timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            acquired = False
                            break
                        time.sleep(0.05)
            yield acquired
        finally:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)

    def _git_env(self, connect_timeout: int = 5) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        if "GIT_SSH_COMMAND" not in env:
            env["GIT_SSH_COMMAND"] = f"ssh -o BatchMode=yes -o ConnectTimeout={connect_timeout}"
        return env

    def sync_git(
        self,
        timeout_sec: float | None = None,
        blocking_lock: bool = True,
        pull_only: bool = False,
    ) -> dict[str, object]:
        """Loss-free, flock-protected, timeout-bounded Git sync. Never uses `git reset --hard`."""
        import subprocess

        if not (self.root / ".git").exists():
            return {"ok": False, "reason": "vault is not a git repository"}

        if not self.has_git_remote():
            committed = self.git_commit_all(f"cyrene({self.config.hostname}): sync snapshot")
            return {"ok": True, "committed": committed, "pushed": False, "conflicts": [], "note": "no remote configured"}

        with self._sync_lock(blocking=blocking_lock, wait_timeout=min(timeout_sec or 10.0, 10.0)) as locked:
            if not locked:
                return {"ok": True, "skipped": True, "reason": "sync lock busy"}

            deadline = (time.monotonic() + timeout_sec) if timeout_sec else None
            ssh_timeout = 2 if (timeout_sec is not None and timeout_sec <= 3.0) else 5
            env = self._git_env(connect_timeout=ssh_timeout)

            def rem_timeout() -> float | None:
                if deadline is None:
                    return None
                rem = deadline - time.monotonic()
                if rem <= 0.05:
                    raise subprocess.TimeoutExpired(cmd="git", timeout=timeout_sec or 0)
                return rem

            try:
                committed = self._git_commit_all_unlocked(f"cyrene({self.config.hostname}): sync snapshot")

                # 1. Network fetch only — never mutates HEAD or working tree on failure.
                fetch = subprocess.run(
                    ["git", "fetch", "-q", "origin"],
                    cwd=self.root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=rem_timeout(),
                    check=False,
                )
                if fetch.returncode != 0:
                    return {
                        "ok": False,
                        "committed": committed,
                        "pushed": False,
                        "conflicts": [],
                        "fetch_error": fetch.stderr.strip(),
                    }

                upstream = subprocess.run(
                    ["git", "rev-parse", "--abbrev-ref", "@{u}"],
                    cwd=self.root,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.strip()

                conflicts_saved: list[str] = []
                if upstream:
                    counts = subprocess.run(
                        ["git", "rev-list", "--left-right", "--count", f"HEAD...{upstream}"],
                        cwd=self.root,
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    ).stdout.strip().split()
                    ahead = int(counts[0]) if len(counts) == 2 else 0
                    behind = int(counts[1]) if len(counts) == 2 else 0

                    if behind > 0 and ahead == 0:
                        subprocess.run(
                            ["git", "merge", "--ff-only", "-q", upstream],
                            cwd=self.root,
                            env=env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                    elif behind > 0 and ahead > 0:
                        # True multi-host divergence: merge cleanly without ever dropping local commits.
                        merge = subprocess.run(
                            ["git", "merge", "--no-edit", "-q", upstream],
                            cwd=self.root,
                            env=env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if merge.returncode != 0:
                            unmerged = subprocess.run(
                                ["git", "diff", "--name-only", "--diff-filter=U"],
                                cwd=self.root,
                                env=env,
                                capture_output=True,
                                text=True,
                                check=False,
                            ).stdout.splitlines()
                            if unmerged:
                                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                                cdir = self.root / "conflicts"
                                cdir.mkdir(parents=True, exist_ok=True)
                                for rel in unmerged:
                                    # Stage :2: is our local version (HEAD), :3: is incoming upstream.
                                    show = subprocess.run(
                                        ["git", "show", f":2:{rel}"],
                                        cwd=self.root,
                                        env=env,
                                        capture_output=True,
                                        text=True,
                                        check=False,
                                    )
                                    if show.returncode == 0 and show.stdout.strip():
                                        slug = rel.replace("/", "--").removesuffix(".md")
                                        out = cdir / f"{slug}--{self.config.hostname}--{ts}.md"
                                        out.write_text(show.stdout, encoding="utf-8")
                                        conflicts_saved.append(str(out.relative_to(self.root)))
                                    subprocess.run(
                                        ["git", "checkout", "--theirs", "--", rel],
                                        cwd=self.root,
                                        env=env,
                                        check=False,
                                    )
                                    subprocess.run(["git", "add", "--", rel], cwd=self.root, env=env, check=False)
                                subprocess.run(["git", "add", "-A"], cwd=self.root, env=env, check=False)
                                subprocess.run(
                                    [
                                        "git",
                                        "commit",
                                        "-q",
                                        "--no-edit",
                                        "-m",
                                        f"cyrene({self.config.hostname}): merge {upstream} (preserved {len(conflicts_saved)} conflict copy)",
                                    ],
                                    cwd=self.root,
                                    env=env,
                                    capture_output=True,
                                    text=True,
                                    check=False,
                                )
                            else:
                                # Non-conflict merge failure: abort cleanly without losing any local commits.
                                subprocess.run(["git", "merge", "--abort"], cwd=self.root, env=env, check=False)
                                return {
                                    "ok": False,
                                    "committed": committed,
                                    "pushed": False,
                                    "conflicts": [],
                                    "merge_error": merge.stderr.strip(),
                                }

                pushed = False
                push_error = ""
                if not pull_only:
                    push = subprocess.run(
                        ["git", "push", "-q"],
                        cwd=self.root,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=rem_timeout(),
                        check=False,
                    )
                    pushed = push.returncode == 0
                    push_error = push.stderr.strip() if push.returncode != 0 else ""

                self._record_sync_stamp()
                return {
                    "ok": True if pull_only else pushed,
                    "committed": committed,
                    "pushed": pushed,
                    "conflicts": conflicts_saved,
                    "push_error": push_error,
                }
            except subprocess.TimeoutExpired:
                # Abort any half-finished merge cleanly without ever discarding local commits.
                subprocess.run(
                    ["git", "merge", "--abort"],
                    cwd=self.root,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                return {"ok": False, "timed_out": True, "conflicts": []}

    def maybe_sync_before_boot(self) -> dict[str, object]:
        """Bounded fast pull before SessionStart Boot; fail-open and cooldown-throttled."""
        if not self.config.auto_sync or not self.has_git_remote():
            return {"skipped": True, "reason": "disabled_or_no_remote"}
        age = self.last_sync_age_sec()
        if age is not None and age < self.config.auto_sync_cooldown_sec:
            return {"skipped": True, "reason": "cooldown", "age_sec": round(age, 1)}
        return self.sync_git(
            timeout_sec=self.config.auto_sync_timeout_ms / 1000.0,
            blocking_lock=False,
            pull_only=True,
        )

    def spawn_background_sync(self) -> bool:
        """Spawn a detached background `cyrene sync --background` after writes (0ms caller latency)."""
        if not self.config.auto_sync or os.environ.get("CYRENE_HEARTBEAT_RUN") == "1" or not self.has_git_remote():
            return False
        try:
            import subprocess
            import threading

            env = os.environ.copy()
            env["CYRENE_CACHE_DIR"] = str(self.config.cache_dir)
            env["CYRENE_HOST"] = self.config.hostname
            proc = subprocess.Popen(
                [sys.executable, "-m", "cyrene.cli", "--vault", str(self.root), "sync", "--background"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
            # Reap child exit status asynchronously so long-lived `cyrene mcp` servers never accumulate zombies.
            threading.Thread(target=proc.wait, daemon=True).start()
            return True
        except Exception:
            return False

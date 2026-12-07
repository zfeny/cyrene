"""Configuration, paths, 256K-era budgets, and hard anti-bloat limits for Cyrene."""

from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass, field
from pathlib import Path


def default_state_dir() -> Path:
    env = os.environ.get("CYRENE_STATE_DIR")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "cyrene"


@dataclass(frozen=True)
class CyreneConfig:
    vault_dir: Path
    cache_dir: Path
    hostname: str
    state_dir: Path = field(default_factory=default_state_dir)

    # Hard physical anti-bloat limits (generous for 256K+ models, still bounded against entropy)
    max_summary_chars: int = 600
    max_body_chars: int = 6000
    max_active_nodes: int = 200

    # Three-bucket SessionStart Boot budgets (tokens; cached across turns)
    boot_core_tokens: int = 2500
    boot_project_tokens: int = 2000
    boot_map_tokens: int = 1500
    boot_hard_ceiling_tokens: int = 6000

    # Optional Heartbeat module defaults (disabled until explicitly enabled)
    heartbeat_enabled: bool = False
    boot_heartbeat_tokens: int = 350
    heartbeat_boot_max_notes: int = 2
    heartbeat_boot_max_age_days: int = 7
    consolidate_replay_hours: int = 0
    consolidate_replay_max_chars: int = 24000
    consolidate_replay_exclude_patterns: tuple[str, ...] = ()

    # Optional cross-engine Lens module defaults (disabled until explicitly enabled)
    lens_enabled: bool = False

    # High-threshold per-turn associative recall budget
    turn_budget_tokens: int = 1800
    turn_max_items: int = 4

    # Use-it-or-lose-it decay defaults
    default_decay_days: int = 60
    memory_decay_days: int = 180
    harness_stale_days: int = 30

    # Auto-sync defaults (SessionStart bounded pull + post-write detached async push)
    auto_sync: bool = True
    auto_sync_timeout_ms: int = 1500
    auto_sync_cooldown_sec: int = 60

    @property
    def index_db_path(self) -> Path:
        return self.cache_dir / "index.sqlite"

    @property
    def stats_file_path(self) -> Path:
        return self.vault_dir / "stats" / f"{self.hostname}.json"

    @property
    def sync_lock_path(self) -> Path:
        return self.cache_dir / "sync.lock"

    @property
    def sync_stamp_path(self) -> Path:
        return self.cache_dir / "last_sync.ts"

    @property
    def heartbeat_dir(self) -> Path:
        return self.vault_dir / "heartbeat"

    @property
    def heartbeat_notes_dir(self) -> Path:
        return self.heartbeat_dir / "notes"

    @property
    def heartbeat_state_dir(self) -> Path:
        return self.state_dir / "heartbeat"

    @property
    def lens_state_dir(self) -> Path:
        return self.state_dir / "lens"


def default_vault_dir() -> Path:
    env = os.environ.get("CYRENE_VAULT")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "cyrene-vault"


def default_cache_dir() -> Path:
    env = os.environ.get("CYRENE_CACHE_DIR")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "cyrene"


def load_config(
    vault_override: str | Path | None = None,
    cache_override: str | Path | None = None,
    state_override: str | Path | None = None,
) -> CyreneConfig:
    vault_dir = Path(vault_override).expanduser() if vault_override else default_vault_dir()
    cache_dir = Path(cache_override).expanduser() if cache_override else default_cache_dir()
    state_dir = Path(state_override).expanduser() if state_override else default_state_dir()
    hostname = os.environ.get("CYRENE_HOST") or socket.gethostname()

    overrides: dict[str, int | bool | tuple[str, ...]] = {}
    cfg_file = vault_dir / "cyrene.json"
    if cfg_file.is_file():
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in (
                    "max_summary_chars",
                    "max_body_chars",
                    "max_active_nodes",
                    "boot_core_tokens",
                    "boot_project_tokens",
                    "boot_map_tokens",
                    "boot_hard_ceiling_tokens",
                    "boot_heartbeat_tokens",
                    "heartbeat_boot_max_notes",
                    "heartbeat_boot_max_age_days",
                    "consolidate_replay_hours",
                    "consolidate_replay_max_chars",
                    "turn_budget_tokens",
                    "turn_max_items",
                    "default_decay_days",
                    "memory_decay_days",
                    "harness_stale_days",
                    "auto_sync_timeout_ms",
                    "auto_sync_cooldown_sec",
                ):
                    if isinstance(raw.get(key), int) and not isinstance(raw.get(key), bool) and raw[key] > 0:
                        overrides[key] = raw[key]
                for bool_key in ("auto_sync", "heartbeat_enabled", "lens_enabled"):
                    if isinstance(raw.get(bool_key), bool):
                        overrides[bool_key] = raw[bool_key]
                excl = raw.get("consolidate_replay_exclude_patterns")
                if isinstance(excl, list):
                    pats = tuple(p for p in excl if isinstance(p, str) and p.strip())
                    if pats:
                        overrides["consolidate_replay_exclude_patterns"] = pats
        except Exception:
            pass

    if os.environ.get("CYRENE_NO_AUTO_SYNC") == "1":
        overrides["auto_sync"] = False

    return CyreneConfig(
        vault_dir=vault_dir,
        cache_dir=cache_dir,
        state_dir=state_dir,
        hostname=hostname,
        **overrides,  # type: ignore[arg-type]
    )

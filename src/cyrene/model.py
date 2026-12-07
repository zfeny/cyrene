"""Data model, URI routing, strict frontmatter codec, and CJK-aware token estimation."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

VALID_NAMESPACES = ("core", "memory", "project", "machine", "harness", "task")
VALID_TIERS = ("boot", "active", "ephemeral", "archive")

URI_RE = re.compile(r"^(core|memory|project|machine|harness|task)://([a-zA-Z0-9][a-zA-Z0-9._/-]*)$")
NOTE_URI_RE = re.compile(r"^note://([a-zA-Z0-9][a-zA-Z0-9._-]*)$")
CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


_REPLAY_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{16,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)|"
    r"BEGIN [A-Z ]*PRIVATE KEY|(?:API_KEY|(?:ACCESS_|BOT_|AUTH_)?TOKEN|ACCESS_KEY|SECRET_KEY|PASSWORD)\s*[:=]\s*\S+)",
    re.I,
)


def sanitize_prompt_text(text: str, limit: int) -> str:
    cleaned = re.sub(r"```.*?(?:```|\Z)", "[code]", text, flags=re.S)
    cleaned = _REPLAY_SECRET_RE.sub("[REDACTED]", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def validate_uri(uri: str) -> tuple[str, str]:
    uri = uri.strip()
    m = URI_RE.match(uri)
    if not m:
        raise ValueError(
            f"Invalid URI {uri!r}. Expected <namespace>://<slug> with namespace in {VALID_NAMESPACES}."
        )
    ns, slug = m.group(1), m.group(2)
    parts = slug.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Unsafe URI slug in {uri!r}.")
    return ns, slug


def uri_to_relpath(uri: str) -> Path:
    ns, slug = validate_uri(uri)
    return Path(ns) / f"{slug}.md"


def parse_note_uri(uri: str) -> str | None:
    """Return the validated heartbeat note stem if `uri` is `note://<stem>`, else None."""
    m = NOTE_URI_RE.match(uri.strip())
    if not m:
        return None
    stem = m.group(1)
    if stem in (".", "..") or ".." in stem:
        return None
    return stem


def estimate_tokens(text: str) -> int:
    """Estimate tokens realistically for mixed CJK + ASCII technical text."""
    if not text:
        return 0
    cjk_count = len(CJK_RE.findall(text))
    other_count = len(text) - cjk_count
    # CJK ~ 0.7 tokens/char (approx 1.4 chars/token); ASCII ~ 0.27 tokens/char
    return max(1, int(cjk_count * 0.72 + other_count * 0.27 + 0.99))


def cjk_search_terms(text: str) -> str:
    """Expand contiguous CJK runs into overlapping bigrams so SQLite FTS5 matches Chinese cleanly."""
    if not text:
        return ""
    tokens: list[str] = []
    # Keep alphanumeric words/identifiers/paths
    for m in re.finditer(r"[a-zA-Z0-9_./:-]+|[\u4e00-\u9fff]+", text.lower()):
        seg = m.group(0)
        if CJK_RE.match(seg[0]):
            if len(seg) == 1:
                tokens.append(seg)
            else:
                for i in range(len(seg) - 1):
                    tokens.append(seg[i : i + 2])
                if len(seg) <= 4:
                    tokens.append(seg)
        else:
            tokens.append(seg)
            # Also split hyphenated/slashed identifiers for partial recall (e.g. my-app -> my, app)
            subparts = [p for p in re.split(r"[-_/:.]+", seg) if len(p) >= 2]
            if len(subparts) > 1:
                tokens.extend(subparts)
    return " ".join(tokens)


def default_tier(uri: str) -> str:
    return "ephemeral" if uri.startswith("task://") else "active"


class InvalidDueDate(ValueError):
    """A malformed deadline must not silently hide a prospective task."""


def _validate_due_at(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise InvalidDueDate(f"due_at must be a YYYY-MM-DD date, got {value!r}")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise InvalidDueDate(f"Invalid calendar date for due_at: {value!r}") from exc


@dataclass
class MemoryNode:
    uri: str
    title: str
    summary: str
    body: str = ""
    tier: str = "active"
    scope: str = "global"
    pinned: bool = False
    git_remotes: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    updated_at: str = field(default_factory=utc_now_iso)
    ttl_days: int | None = None
    tested_version: str | None = None
    tested_model: str | None = None
    source_harness: str | None = None
    source_model: str | None = None
    source_host: str | None = None
    superseded_by: str | None = None
    archive_reason: str | None = None
    due_at: str | None = None

    def __post_init__(self) -> None:
        if self.due_at == "":
            self.due_at = None
        elif self.due_at is not None:
            _validate_due_at(self.due_at)

    @property
    def namespace(self) -> str:
        return validate_uri(self.uri)[0]

    @property
    def relpath(self) -> Path:
        return uri_to_relpath(self.uri)


def format_archive_badge(node: MemoryNode) -> str:
    """Return a concise tombstone label for archived nodes (empty if none)."""
    if node.tier != "archive" and not node.superseded_by and not node.archive_reason:
        return ""
    if node.superseded_by and node.archive_reason:
        return f"archived -> {node.superseded_by}: {node.archive_reason}"
    if node.superseded_by:
        return f"archived -> {node.superseded_by}"
    if node.archive_reason:
        return f"archived: {node.archive_reason}"
    return "archived"


def format_provenance_badge(node: MemoryNode) -> str:
    """Return a concise writer provenance badge (`by <harness>/<model>`) for query/inspection views."""
    h = (node.source_harness or "").strip()
    m = (node.source_model or "").strip()
    if h and m:
        return f"by {h}/{m}"
    if h:
        return f"by {h}"
    if m:
        return f"by {m}"
    return ""


def _format_scalar(val: str | int | bool) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    # JSON string quoting is valid YAML 1.2 and guarantees lossless round-trip for colons/quotes/CJK/globs.
    if val == "" or any(c in val for c in ':#[]{},&*!|>\'"%@`\n\r') or val.strip() != val:
        return json.dumps(val, ensure_ascii=False)
    return val


def _format_list(items: list[str]) -> str:
    return json.dumps(items, ensure_ascii=False)


def render_node(node: MemoryNode) -> str:
    validate_uri(node.uri)
    lines = ["---"]
    lines.append(f"uri: {_format_scalar(node.uri)}")
    lines.append(f"title: {_format_scalar(node.title)}")
    lines.append(f"tier: {_format_scalar(node.tier)}")
    lines.append(f"scope: {_format_scalar(node.scope)}")
    lines.append(f"pinned: {_format_scalar(node.pinned)}")
    lines.append(f"summary: {_format_scalar(node.summary)}")
    if node.git_remotes:
        lines.append(f"git_remotes: {_format_list(node.git_remotes)}")
    if node.paths:
        lines.append(f"paths: {_format_list(node.paths)}")
    if node.keywords:
        lines.append(f"keywords: {_format_list(node.keywords)}")
    if node.links:
        lines.append(f"links: {_format_list(node.links)}")
    if node.tags:
        lines.append(f"tags: {_format_list(node.tags)}")
    lines.append(f"updated_at: {_format_scalar(node.updated_at)}")
    if node.ttl_days is not None:
        lines.append(f"ttl_days: {node.ttl_days}")
    if node.due_at is not None:
        _validate_due_at(node.due_at)
        lines.append(f"due_at: {node.due_at}")
    if node.tested_version:
        lines.append(f"tested_version: {_format_scalar(node.tested_version)}")
    if node.tested_model:
        lines.append(f"tested_model: {_format_scalar(node.tested_model)}")
    if node.source_harness:
        lines.append(f"source_harness: {_format_scalar(node.source_harness)}")
    if node.source_model:
        lines.append(f"source_model: {_format_scalar(node.source_model)}")
    if node.source_host:
        lines.append(f"source_host: {_format_scalar(node.source_host)}")
    if node.superseded_by:
        validate_uri(node.superseded_by)
        lines.append(f"superseded_by: {_format_scalar(node.superseded_by)}")
    if node.archive_reason:
        lines.append(f"archive_reason: {_format_scalar(node.archive_reason)}")
    lines.append("---")
    body = node.body.rstrip()
    if body:
        lines.append("")
        lines.append(body)
    return "\n".join(lines) + "\n"


def _parse_yaml_value(raw: str):
    s = raw.strip()
    if s == "" or s in ("null", "~"):
        return None
    if s == "true":
        return True
    if s == "false":
        return False
    if s.startswith("[") or s.startswith('"'):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            pass
    if s.startswith("'") and s.endswith("'") and len(s) >= 2:
        return s[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    return s


def parse_node(text: str, fallback_uri: str | None = None) -> MemoryNode:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("Memory file missing YAML frontmatter starting with '---'.")
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        raise ValueError("Unterminated YAML frontmatter.")

    meta: dict[str, object] = {}
    current_list_key: str | None = None
    for line in lines[1:end_idx]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if current_list_key and re.match(r"^\s*-\s+", line):
            val = _parse_yaml_value(re.sub(r"^\s*-\s+", "", line))
            if isinstance(meta.get(current_list_key), list) and val is not None:
                meta[current_list_key].append(str(val))
            continue
        current_list_key = None
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        key = key.strip()
        rest_s = rest.strip()
        if rest_s == "" and key != "due_at":
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = _parse_yaml_value(rest_s)

    body = "\n".join(lines[end_idx + 1 :]).strip()
    uri = str(meta.get("uri") or fallback_uri or "").strip()
    validate_uri(uri)

    def as_str_list(k: str) -> list[str]:
        v = meta.get(k)
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        if isinstance(v, str) and v.strip():
            return [v.strip()]
        return []

    tier = str(meta.get("tier") or default_tier(uri))
    if tier not in VALID_TIERS:
        tier = "active"

    ttl_raw = meta.get("ttl_days")
    ttl_days = int(ttl_raw) if isinstance(ttl_raw, int) else None

    return MemoryNode(
        uri=uri,
        title=str(meta.get("title") or uri),
        summary=str(meta.get("summary") or "").strip(),
        body=body,
        tier=tier,
        scope=str(meta.get("scope") or "global"),
        pinned=bool(meta.get("pinned", False)),
        git_remotes=as_str_list("git_remotes"),
        paths=as_str_list("paths"),
        keywords=as_str_list("keywords"),
        links=as_str_list("links"),
        tags=as_str_list("tags"),
        updated_at=str(meta.get("updated_at") or utc_now_iso()),
        ttl_days=ttl_days,
        due_at=meta.get("due_at"),
        tested_version=str(meta["tested_version"]) if meta.get("tested_version") else None,
        tested_model=str(meta["tested_model"]) if meta.get("tested_model") else None,
        source_harness=str(meta["source_harness"]).strip() if meta.get("source_harness") else None,
        source_model=str(meta["source_model"]).strip() if meta.get("source_model") else None,
        source_host=str(meta["source_host"]).strip() if meta.get("source_host") else None,
        superseded_by=str(meta["superseded_by"]).strip() if meta.get("superseded_by") else None,
        archive_reason=str(meta["archive_reason"]).strip() if meta.get("archive_reason") else None,
    )

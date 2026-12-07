"""Disposable local SQLite + FTS5 index, session deduplication, hit tracking, and decay."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import CyreneConfig
from .model import InvalidDueDate, MemoryNode, cjk_search_terms, parse_node, sanitize_prompt_text, utc_now_iso, utc_today_str
from .vault import Vault

SCHEMA_VERSION = 6

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS file_state (
    relpath TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    uri TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nodes (
    uri TEXT PRIMARY KEY,
    relpath TEXT NOT NULL,
    namespace TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    body TEXT NOT NULL,
    tier TEXT NOT NULL,
    scope TEXT NOT NULL,
    pinned INTEGER NOT NULL,
    git_remotes TEXT NOT NULL,
    paths TEXT NOT NULL,
    keywords TEXT NOT NULL,
    links TEXT NOT NULL,
    tags TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    ttl_days INTEGER,
    tested_version TEXT,
    tested_model TEXT,
    source_harness TEXT,
    source_model TEXT,
    source_host TEXT,
    superseded_by TEXT,
    archive_reason TEXT,
    due_at TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
    uri UNINDEXED,
    title_terms,
    summary_terms,
    body_terms,
    keyword_terms
);

CREATE TABLE IF NOT EXISTS heartbeat_notes (
    note_id TEXT PRIMARY KEY,
    relpath TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    note_date TEXT NOT NULL,
    title TEXT NOT NULL,
    preview TEXT NOT NULL,
    body TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS heartbeat_notes_fts USING fts5(
    note_id UNINDEXED,
    title_terms,
    body_terms
);

CREATE TABLE IF NOT EXISTS conflicts (
    conflict_path TEXT PRIMARY KEY,
    uri TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_dedup (
    harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    uri TEXT NOT NULL,
    injected_at TEXT NOT NULL,
    content_mtime_ns INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (harness, session_id, uri)
);

CREATE TABLE IF NOT EXISTS local_hits (
    uri TEXT PRIMARY KEY,
    hit_count INTEGER NOT NULL DEFAULT 0,
    last_hit_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recall_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    harness TEXT NOT NULL,
    query TEXT NOT NULL,
    uris_json TEXT NOT NULL,
    direct INTEGER NOT NULL,
    session_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS hook_status (
    harness TEXT NOT NULL,
    event TEXT NOT NULL,
    last_ok_at TEXT,
    last_err_at TEXT,
    last_err TEXT,
    PRIMARY KEY (harness, event)
);
CREATE INDEX IF NOT EXISTS idx_recall_events_ts ON recall_events(ts);
"""


CJK_STOPWORD_BIGRAMS: frozenset[str] = frozenset(
    "时候 一个 什么 怎么 可以 我们 自己 觉得 应该 然后 因为 所以 已经 还是 但是 那个 这个 一下 "
    "一点 没有 记得 提到 就是 这样 那么 如果 比较 或者".split()
)
_FILLER_RUN_RE = re.compile(
    r"(?<![\u4e00-\u9fff])(?:" + "|".join(sorted(CJK_STOPWORD_BIGRAMS)) + r")+(?![\u4e00-\u9fff])"
)


def _query_terms(query: str) -> list[str]:
    # Skip whole filler runs to avoid bridging bigrams in "我们觉得"; in mixed
    # runs retain overlapping content terms such as "小时" in "小时候".
    expanded = cjk_search_terms(_FILLER_RUN_RE.sub(" ", query))
    terms = dict.fromkeys(t for t in expanded.split() if len(t) >= 2 and t not in CJK_STOPWORD_BIGRAMS)
    return sorted(terms, key=lambda t: not t.isascii())[:64]


def _sanitize_recall_query(query: str) -> str:
    return sanitize_prompt_text(query, 160)


def _decode_list(encoded: str) -> list[str]:
    # Most anchor lists are empty on the hook's full-index scan.
    return [] if encoded == "[]" else json.loads(encoded)


def _parse_iso_date(value: str | None) -> datetime | None:
    if not value:
        return None
    s = value.strip()
    try:
        if len(s) == 10:
            return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def write_hook_error(conn: sqlite3.Connection, harness: str, event: str, err_msg: str) -> None:
    conn.execute(
        """INSERT INTO hook_status(harness, event, last_err_at, last_err) VALUES (?, ?, ?, ?)
           ON CONFLICT(harness, event) DO UPDATE SET
               last_err_at = excluded.last_err_at, last_err = excluded.last_err""",
        (harness, event, utc_now_iso(), err_msg[:200]),
    )


class LocalIndex:
    """Self-healing disposable SQLite cache for sub-10ms hook injection."""

    def __init__(self, config: CyreneConfig, vault: Vault):
        self.config = config
        self.vault = vault
        self.db_path = config.index_db_path
        self.conn = self._open_or_rebuild()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=1.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA synchronous=NORMAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != SCHEMA_VERSION:
                # Existing v4 databases already have their journal mode configured.
                if version == 0:
                    conn.execute("PRAGMA journal_mode=WAL")
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                        # executescript implicitly commits an open transaction.
                        for statement in SCHEMA_SQL.split(";"):
                            if statement.strip():
                                conn.execute(statement)
                        cols = {row[1] for row in conn.execute("PRAGMA table_info(nodes)")}
                        migration_columns = ("superseded_by", "archive_reason", "source_model", "due_at")
                        missing = [col for col in migration_columns if col not in cols]
                        for col in missing:
                            conn.execute(f"ALTER TABLE nodes ADD COLUMN {col} TEXT")
                        if missing:
                            conn.execute("DELETE FROM file_state")
                        for table, column, definition in (
                            ("session_dedup", "content_mtime_ns", "INTEGER NOT NULL DEFAULT 0"),
                            ("recall_events", "session_id", "TEXT NOT NULL DEFAULT ''"),
                        ):
                            if column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("SELECT 1 FROM nodes LIMIT 1")
        except sqlite3.DatabaseError:
            conn.close()
            raise
        return conn

    def _open_or_rebuild(self) -> sqlite3.Connection:
        try:
            return self._connect()
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, sqlite3.OperationalError) and not any(
                marker in str(exc).lower() for marker in ("not a database", "malformed", "corrupt")
            ):
                raise
            for suffix in ("", "-wal", "-shm"):
                Path(str(self.db_path) + suffix).unlink(missing_ok=True)
            return self._connect()

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def sync_from_vault(self, *, commit: bool = True) -> None:
        """Incrementally sync changed/deleted Markdown files into local SQLite + FTS5."""
        cur = self.conn.cursor()
        existing = {
            row["relpath"]: (row["mtime_ns"], row["size"], row["uri"])
            for row in cur.execute("SELECT relpath, mtime_ns, size, uri FROM file_state")
        }

        seen: set[str] = set()
        dirty = False
        for rel, st in self.vault.iter_node_entries():
            seen.add(rel)
            prev = existing.get(rel)
            if prev and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                continue
            try:
                node = parse_node((self.vault.root / rel).read_text(encoding="utf-8"))
            except InvalidDueDate:
                raise
            except (OSError, ValueError):
                continue
            self._upsert_row(cur, rel, st.st_mtime_ns, st.st_size, node)
            dirty = True

        # Remove deleted files
        for rel, (_, _, uri) in existing.items():
            if rel not in seen:
                cur.execute("DELETE FROM file_state WHERE relpath = ?", (rel,))
                cur.execute("DELETE FROM nodes WHERE uri = ?", (uri,))
                cur.execute("DELETE FROM nodes_fts WHERE uri = ?", (uri,))
                dirty = True

        # Refresh conflicts table only when conflicts/ exists or previously had rows
        cfiles = self.vault.iter_conflict_files()
        if cfiles:
            cur.execute("DELETE FROM conflicts")
            for cpath in cfiles:
                try:
                    cnode = parse_node(cpath.read_text(encoding="utf-8"))
                    cur.execute(
                        "INSERT OR REPLACE INTO conflicts(conflict_path, uri) VALUES(?, ?)",
                        (str(cpath.relative_to(self.vault.root)), cnode.uri),
                    )
                except Exception:
                    continue
            dirty = True
        else:
            had_conflicts = cur.execute("SELECT 1 FROM conflicts LIMIT 1").fetchone()
            if had_conflicts:
                cur.execute("DELETE FROM conflicts")
                dirty = True

        # Incrementally sync read-only heartbeat scratchpad notes (`heartbeat/notes/*.md`)
        existing_notes = {
            row["note_id"]: (row["mtime_ns"], row["size"])
            for row in cur.execute("SELECT note_id, mtime_ns, size FROM heartbeat_notes")
        }
        seen_notes: set[str] = set()
        for note_id, relpath, st in self.vault.iter_heartbeat_note_entries():
            seen_notes.add(note_id)
            prev_n = existing_notes.get(note_id)
            if prev_n and prev_n[0] == st.st_mtime_ns and prev_n[1] == st.st_size:
                continue
            note_meta = self.vault.read_heartbeat_note(note_id)
            if not note_meta:
                continue
            cur.execute(
                """
                INSERT OR REPLACE INTO heartbeat_notes(
                    note_id, relpath, mtime_ns, size, note_date, title, preview, body
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    note_id,
                    relpath,
                    st.st_mtime_ns,
                    st.st_size,
                    note_meta["date"],
                    note_meta["title"],
                    note_meta["preview"],
                    note_meta["body"],
                ),
            )
            cur.execute("DELETE FROM heartbeat_notes_fts WHERE note_id = ?", (note_id,))
            cur.execute(
                """
                INSERT INTO heartbeat_notes_fts(note_id, title_terms, body_terms)
                VALUES (?, ?, ?)
                """,
                (
                    note_id,
                    cjk_search_terms(note_meta["title"]),
                    cjk_search_terms(note_meta["body"]),
                ),
            )
            dirty = True

        for note_id in existing_notes:
            if note_id not in seen_notes:
                cur.execute("DELETE FROM heartbeat_notes WHERE note_id = ?", (note_id,))
                cur.execute("DELETE FROM heartbeat_notes_fts WHERE note_id = ?", (note_id,))
                dirty = True

        if dirty and commit:
            self.conn.commit()

    def _upsert_row(
        self, cur: sqlite3.Cursor, relpath: str, mtime_ns: int, size: int, node: MemoryNode
    ) -> None:
        cur.execute(
            """
            INSERT OR REPLACE INTO file_state(relpath, mtime_ns, size, uri)
            VALUES (?, ?, ?, ?)
            """,
            (relpath, mtime_ns, size, node.uri),
        )
        cur.execute(
            """
            INSERT OR REPLACE INTO nodes(
                uri, relpath, namespace, title, summary, body, tier, scope, pinned,
                git_remotes, paths, keywords, links, tags, updated_at, ttl_days,
                tested_version, tested_model, source_harness, source_model, source_host,
                superseded_by, archive_reason, due_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                node.uri,
                relpath,
                node.namespace,
                node.title,
                node.summary,
                node.body,
                node.tier,
                node.scope,
                1 if node.pinned else 0,
                json.dumps(node.git_remotes, ensure_ascii=False),
                json.dumps(node.paths, ensure_ascii=False),
                json.dumps(node.keywords, ensure_ascii=False),
                json.dumps(node.links, ensure_ascii=False),
                json.dumps(node.tags, ensure_ascii=False),
                node.updated_at,
                node.ttl_days,
                node.tested_version,
                node.tested_model,
                node.source_harness,
                node.source_model,
                node.source_host,
                node.superseded_by,
                node.archive_reason,
                node.due_at,
            ),
        )
        cur.execute("DELETE FROM nodes_fts WHERE uri = ?", (node.uri,))
        cur.execute(
            """
            INSERT INTO nodes_fts(uri, title_terms, summary_terms, body_terms, keyword_terms)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                node.uri,
                cjk_search_terms(node.title),
                cjk_search_terms(node.summary),
                cjk_search_terms(node.body),
                cjk_search_terms(" ".join(node.keywords + node.tags + node.paths + node.git_remotes)),
            ),
        )

    @staticmethod
    def _row_to_node(row: sqlite3.Row) -> MemoryNode:
        return MemoryNode(
            uri=row["uri"],
            title=row["title"],
            summary=row["summary"],
            body=row["body"],
            tier=row["tier"],
            scope=row["scope"],
            pinned=bool(row["pinned"]),
            git_remotes=_decode_list(row["git_remotes"]),
            paths=_decode_list(row["paths"]),
            keywords=_decode_list(row["keywords"]),
            links=_decode_list(row["links"]),
            tags=_decode_list(row["tags"]),
            updated_at=row["updated_at"],
            ttl_days=row["ttl_days"],
            tested_version=row["tested_version"],
            tested_model=row["tested_model"],
            source_harness=row["source_harness"],
            source_model=row["source_model"],
            source_host=row["source_host"],
            superseded_by=row["superseded_by"],
            archive_reason=row["archive_reason"],
            due_at=row["due_at"],
        )

    def get_all_nodes(self) -> list[MemoryNode]:
        rows = self.conn.execute("SELECT * FROM nodes ORDER BY uri").fetchall()
        return [self._row_to_node(r) for r in rows]

    def get_node(self, uri: str) -> MemoryNode | None:
        row = self.conn.execute("SELECT * FROM nodes WHERE uri = ?", (uri,)).fetchone()
        return self._row_to_node(row) if row else None

    def get_conflict_uris(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self.conn.execute("SELECT uri, COUNT(*) AS cnt FROM conflicts GROUP BY uri"):
            out[row["uri"]] = int(row["cnt"])
        return out

    def _content_mtimes(self, uris: list[str]) -> dict[str, int]:
        """Look up the versions of indexed Markdown files and heartbeat notes in one batch."""
        rows = self.conn.execute(
            """
            WITH requested(uri) AS (SELECT value FROM json_each(?))
            SELECT uri, mtime_ns FROM file_state WHERE uri IN (SELECT uri FROM requested)
            UNION ALL
            SELECT r.uri, h.mtime_ns FROM requested r
            JOIN heartbeat_notes h ON h.note_id = substr(r.uri, 8) WHERE r.uri LIKE 'note://%'
            """,
            (json.dumps(uris),),
        )
        return dict(rows)

    def _injected_versions(self, harness: str, session_id: str, *, stale: bool) -> set[str]:
        if not session_id:
            return set()
        stored = dict(self.conn.execute(
            "SELECT uri, content_mtime_ns FROM session_dedup WHERE harness = ? AND session_id = ?",
            (harness, session_id),
        ))
        if not stored:
            return set()
        current = self._content_mtimes(list(stored))
        if stale:
            return {uri for uri, ts in stored.items() if ts > 0 and ts != current.get(uri)}
        return {uri for uri, ts in stored.items() if ts == 0 or ts == current.get(uri)}

    def get_injected_uris(self, harness: str, session_id: str) -> set[str]:
        return self._injected_versions(harness, session_id, stale=False)

    def get_stale_injected_uris(self, harness: str, session_id: str) -> set[str]:
        return self._injected_versions(harness, session_id, stale=True)

    def mark_injected(self, harness: str, session_id: str, uris: list[str], *, commit: bool = True) -> None:
        if not session_id or not uris:
            return
        now = utc_now_iso()
        cur = self.conn.cursor()
        cur.executemany(
            """
            INSERT OR REPLACE INTO session_dedup(harness, session_id, uri, injected_at, content_mtime_ns)
            VALUES (?, ?, ?, ?, ?)
            """,
            ((harness, session_id, uri, now, ts) for uri, ts in self._content_mtimes(uris).items()),
        )
        # Keep dedup table tiny: prune entries older than 7 days
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur.execute("DELETE FROM session_dedup WHERE injected_at < ?", (cutoff,))
        if commit:
            self.conn.commit()

    def get_last_recall_query(self, harness: str, session_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (f"last_recall_query:{harness}:{session_id}",)
        ).fetchone()
        return row["value"] if row else None

    def set_last_recall_query(self, harness: str, session_id: str, query_hash: str, *, commit: bool = True) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (f"last_recall_query:{harness}:{session_id}", query_hash),
        )
        if commit:
            self.conn.commit()

    def clear_session_dedup(self, harness: str, session_id: str, *, commit: bool = True) -> None:
        if not session_id:
            return
        self.conn.execute(
            "DELETE FROM session_dedup WHERE harness = ? AND session_id = ?",
            (harness, session_id),
        )
        self.conn.execute("DELETE FROM meta WHERE key = ?", (f"last_recall_query:{harness}:{session_id}",))
        if commit:
            self.conn.commit()

    def set_pending_reboot(self, harness: str, session_id: str, *, commit: bool = True) -> None:
        if not session_id:
            return
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (f"pending_reboot:{harness}:{session_id}", now),
        )
        if commit:
            self.conn.commit()

    def has_pending_reboot(self, harness: str, session_id: str) -> bool:
        if not session_id:
            return False
        key = f"pending_reboot:{harness}:{session_id}"
        row = self.conn.execute("SELECT 1 FROM meta WHERE key = ?", (key,)).fetchone()
        return row is not None

    def pop_pending_reboot(self, harness: str, session_id: str, *, commit: bool = True) -> bool:
        if not session_id:
            return False
        deleted = self.conn.execute(
            "DELETE FROM meta WHERE key = ?", (f"pending_reboot:{harness}:{session_id}",)
        ).rowcount
        if commit:
            self.conn.commit()
        return bool(deleted)

    def get_last_checkpoint_step(self, harness: str, session_id: str) -> int:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (f"last_checkpoint_step:{harness}:{session_id}",)
        ).fetchone()
        return int(row["value"]) if row else -1

    def set_last_checkpoint_step(self, harness: str, session_id: str, step: int, *, commit: bool = True) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (f"last_checkpoint_step:{harness}:{session_id}", str(step)),
        )
        if commit:
            self.conn.commit()

    def record_hook_ok(self, harness: str, event: str, *, commit: bool = False) -> None:
        self.conn.execute(
            """INSERT INTO hook_status(harness, event, last_ok_at) VALUES (?, ?, ?)
               ON CONFLICT(harness, event) DO UPDATE SET last_ok_at = excluded.last_ok_at""",
            (harness, event, utc_now_iso()),
        )
        if commit:
            self.conn.commit()

    def record_hook_error(self, harness: str, event: str, err_msg: str, *, commit: bool = True) -> None:
        write_hook_error(self.conn, harness, event, err_msg)
        if commit:
            self.conn.commit()

    def get_hook_status(self) -> dict[str, dict[str, dict[str, str | None]]]:
        status: dict[str, dict[str, dict[str, str | None]]] = {}
        for row in self.conn.execute("SELECT * FROM hook_status ORDER BY harness, event"):
            status.setdefault(row["harness"], {})[row["event"]] = {
                key: row[key] for key in ("last_ok_at", "last_err_at", "last_err")
            }
        return status

    def get_harness_versions(self, max_age_sec: int = 0) -> dict[str, str]:
        """Read cached `{slug: version}` map from SQLite `meta` (0ms on hook hot paths)."""
        row = self.conn.execute("SELECT value FROM meta WHERE key = 'harness_versions'").fetchone()
        if not row:
            return {}
        try:
            payload = json.loads(row["value"])
            if not isinstance(payload, dict):
                return {}
            if max_age_sec > 0:
                ts = float(payload.get("ts") or 0.0)
                if (datetime.now(timezone.utc).timestamp() - ts) > max_age_sec:
                    return {}
            vers = payload.get("versions")
            return {str(k): str(v) for k, v in vers.items() if v} if isinstance(vers, dict) else {}
        except Exception:
            return {}

    def set_harness_versions(self, versions: dict[str, str], *, commit: bool = True) -> None:
        payload = {
            "ts": round(datetime.now(timezone.utc).timestamp(), 1),
            "versions": {k: v for k, v in versions.items() if v and v != "installed"},
        }
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('harness_versions', ?)",
            (json.dumps(payload, ensure_ascii=False),),
        )
        if commit:
            self.conn.commit()

    def set_active_model(self, harness: str, model: str, *, commit: bool = True) -> None:
        """Record the active LLM model observed in a harness hook for automatic MCP write attribution."""
        h = (harness or "").strip()
        m = (model or "").strip()
        if not h or not m or m.lower() in ("auto", "default", "inherit", "unknown"):
            return
        payload = {"ts": round(datetime.now(timezone.utc).timestamp(), 1), "model": m}
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (f"active_model:{h}", json.dumps(payload, ensure_ascii=False)),
        )
        if commit:
            self.conn.commit()

    def get_active_model(self, harness: str | None, max_age_sec: int = 14400) -> str | None:
        if not harness:
            return None
        key = f"active_model:{harness.removeprefix('heartbeat/')}"
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row["value"])
            if max_age_sec > 0 and (datetime.now(timezone.utc).timestamp() - float(payload.get("ts") or 0)) > max_age_sec:
                return None
            m = str(payload.get("model") or "").strip()
            return m or None
        except Exception:
            return None

    def log_recall_event(
        self, harness: str, query: str, uris: list[str], direct: bool, *, session_id: str = "", commit: bool = True
    ) -> None:
        if os.environ.get("CYRENE_HEARTBEAT_RUN") == "1":
            return
        self.conn.execute(
            "INSERT INTO recall_events(ts, harness, query, uris_json, direct, session_id) VALUES (?, ?, ?, ?, ?, ?)",
            (utc_now_iso(), harness, _sanitize_recall_query(query), json.dumps(uris), direct, session_id),
        )
        self.conn.execute("DELETE FROM recall_events WHERE ts < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-7 days')")
        if commit:
            self.conn.commit()

    def get_recent_other_harness_activity(
        self, current_harness: str, hours: int = 18, limit: int = 5, *, current_session_id: str = ""
    ) -> list[tuple[str, str, str]]:
        if limit <= 0:
            return []
        rows = self.conn.execute(
            """
            SELECT harness, ts, uris_json FROM recall_events
            WHERE (harness != ? OR (? != '' AND session_id != ?)) AND direct = 1 AND ts >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)
            ORDER BY ts DESC, id DESC
            """,
            (current_harness, current_session_id, current_session_id, f"-{hours} hours"),
        )
        activity = []
        seen = set()
        for row in rows:
            for uri in json.loads(row["uris_json"]):
                pair = (uri, row["harness"])
                if pair not in seen:
                    seen.add(pair)
                    activity.append((uri, row["harness"], row["ts"]))
                    if len(activity) == limit:
                        return activity
        return activity

    def get_zero_recall_queries(self, days: int = 7, limit: int = 10) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT query FROM recall_events WHERE uris_json = '[]' AND query != ''
              AND ts >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)
            GROUP BY query ORDER BY count(*) DESC, max(ts) DESC, max(id) DESC LIMIT ?
            """,
            (f"-{days} days", limit),
        )
        return [row["query"] for row in rows]

    def record_hits(
        self, uris: list[str], flush_stats: bool = False, count: bool = True, *, commit: bool = True
    ) -> None:
        if os.environ.get("CYRENE_HEARTBEAT_RUN") == "1" or not uris:
            return
        today = utc_today_str()
        self.conn.executemany(
            """
            INSERT INTO local_hits(uri, hit_count, last_hit_date) VALUES(?, ?, ?)
            ON CONFLICT(uri) DO UPDATE SET
                hit_count = hit_count + excluded.hit_count,
                last_hit_date = excluded.last_hit_date
            """,
            ((uri, int(count), today) for uri in uris),
        )
        if flush_stats or self._should_flush_stats(today):
            self.flush_host_stats(commit=False)
        if commit:
            self.conn.commit()

    def _should_flush_stats(self, today: str) -> bool:
        row = self.conn.execute("SELECT value FROM meta WHERE key = 'last_stats_flush'").fetchone()
        return row is None or row["value"] < today

    def flush_host_stats(self, *, commit: bool = True) -> Path:
        """Write one compact per-host stats file (`uri -> {last_hit, hits}`) for cross-machine decay and synaptic weight."""
        today = utc_today_str()
        data: dict[str, dict[str, str | int]] = {}
        for row in self.conn.execute("SELECT uri, hit_count, last_hit_date FROM local_hits ORDER BY uri"):
            data[row["uri"]] = {
                "last_hit": row["last_hit_date"],
                "hits": int(row["hit_count"]),
            }
        stats_path = self.config.stats_file_path
        stats_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = stats_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, stats_path)
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('last_stats_flush', ?)", (today,)
        )
        if commit:
            self.conn.commit()
        return stats_path

    def get_hit_counts(self, other_host_hits: dict[str, int] | None = None) -> dict[str, int]:
        """Return total activation count (`local_hits` + other hosts' flushed counts) per URI."""
        counts: dict[str, int] = dict(other_host_hits) if other_host_hits else {}
        for row in self.conn.execute("SELECT uri, hit_count FROM local_hits"):
            uri = row["uri"]
            counts[uri] = counts.get(uri, 0) + int(row["hit_count"])
        return counts

    def effective_last_active(self, node: MemoryNode, cross_host_hits: dict[str, str] | None = None) -> datetime:
        """Return latest timestamp among node.updated_at, local_hits, and vault/stats/*.json."""
        candidates: list[datetime] = []
        upd = _parse_iso_date(node.updated_at)
        if upd:
            candidates.append(upd)
        row = self.conn.execute(
            "SELECT last_hit_date FROM local_hits WHERE uri = ?", (node.uri,)
        ).fetchone()
        if row:
            dt = _parse_iso_date(row["last_hit_date"])
            if dt:
                candidates.append(dt)
        if cross_host_hits and node.uri in cross_host_hits:
            dt = _parse_iso_date(cross_host_hits[node.uri])
            if dt:
                candidates.append(dt)
        return max(candidates) if candidates else datetime.now(timezone.utc)

    def is_stale(
        self,
        node: MemoryNode,
        cross_host_hits: dict[str, str] | None = None,
        now: datetime | None = None,
    ) -> bool:
        if node.pinned or node.tier == "boot":
            return False
        if node.tier == "archive":
            return True
        now_dt = now or datetime.now(timezone.utc)
        if node.ttl_days is not None:
            ttl = node.ttl_days
        elif node.namespace == "memory":
            ttl = self.config.memory_decay_days
        else:
            ttl = self.config.default_decay_days
        last_dt = self.effective_last_active(node, cross_host_hits)
        return (now_dt - last_dt).days > ttl

    def fts_search(self, query: str, limit: int = 10) -> list[tuple[str, float]]:
        """Search FTS5 with CJK bigram expansion; returns [(uri, score)] where higher score = better."""
        uniq = _query_terms(query)
        if not uniq:
            return []
        fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in uniq)
        try:
            total_docs = int(self.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
            if total_docs <= 3:
                rows = self.conn.execute(
                    """
                    SELECT uri, title_terms, summary_terms, body_terms, keyword_terms
                    FROM nodes_fts
                    WHERE nodes_fts MATCH ?
                    LIMIT ?
                    """,
                    (fts_query, limit),
                ).fetchall()
                scored: list[tuple[str, float]] = []
                for r in rows:
                    t_set = set((r["title_terms"] or "").split())
                    s_set = set((r["summary_terms"] or "").split())
                    b_set = set((r["body_terms"] or "").split())
                    k_set = set((r["keyword_terms"] or "").split())
                    sc = (
                        sum(3.2 for t in uniq if t in k_set)
                        + sum(2.6 for t in uniq if t in t_set)
                        + sum(2.0 for t in uniq if t in s_set)
                        + sum(0.8 for t in uniq if t in b_set)
                    )
                    scored.append((r["uri"], sc))
                scored.sort(key=lambda x: (-x[1], x[0]))
                return scored

            rows = self.conn.execute(
                """
                SELECT uri, bm25(nodes_fts, 0.0, 4.0, 3.0, 1.0, 5.0) AS rank
                FROM nodes_fts
                WHERE nodes_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?
                """,
                (fts_query, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        # Normalize SQLite's ln((N-df+0.5)/(df+0.5)) IDF scale to the N=14 reference (2.20)
        # so recall thresholds stay invariant from 4 nodes all the way up to 200 nodes.
        scale = 2.20 / math.log((total_docs - 0.5) / 1.5)
        return [(r["uri"], abs(float(r["rank"])) * scale) for r in rows]

    def fts_search_notes(self, query: str, limit: int = 5) -> list[tuple[dict[str, str], float]]:
        """Search read-only `heartbeat/notes/*.md` with CJK bigram expansion."""
        uniq = _query_terms(query)
        if not uniq:
            return []
        fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in uniq)
        try:
            total_notes = int(self.conn.execute("SELECT COUNT(*) FROM heartbeat_notes").fetchone()[0])
            if total_notes == 0:
                return []
            if total_notes <= 3:
                rows = self.conn.execute(
                    """
                    SELECT f.note_id, f.title_terms, f.body_terms,
                           n.relpath, n.note_date, n.title, n.preview, n.body
                    FROM heartbeat_notes_fts f
                    JOIN heartbeat_notes n ON n.note_id = f.note_id
                    WHERE heartbeat_notes_fts MATCH ?
                    LIMIT ?
                    """,
                    (fts_query, limit),
                ).fetchall()
                scored: list[tuple[dict[str, str], float]] = []
                for r in rows:
                    t_set = set((r["title_terms"] or "").split())
                    b_set = set((r["body_terms"] or "").split())
                    sc = sum(2.6 for t in uniq if t in t_set) + sum(1.0 for t in uniq if t in b_set)
                    scored.append((self._row_to_note_dict(r), sc))
                scored.sort(key=lambda x: (-x[1], x[0]["note_id"]))
                return scored

            rows = self.conn.execute(
                """
                SELECT n.note_id, n.relpath, n.note_date, n.title, n.preview, n.body,
                       bm25(heartbeat_notes_fts, 0.0, 4.0, 1.2) AS rank
                FROM heartbeat_notes_fts
                JOIN heartbeat_notes n ON n.note_id = heartbeat_notes_fts.note_id
                WHERE heartbeat_notes_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?
                """,
                (fts_query, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        scale = 2.20 / math.log((total_notes - 0.5) / 1.5)
        return [(self._row_to_note_dict(r), abs(float(r["rank"])) * scale) for r in rows]

    @staticmethod
    def _row_to_note_dict(row: sqlite3.Row) -> dict[str, str]:
        nid = row["note_id"]
        return {
            "uri": f"note://{nid}",
            "note_id": nid,
            "date": row["note_date"],
            "title": row["title"],
            "preview": row["preview"],
            "body": row["body"],
            "relpath": row["relpath"],
        }

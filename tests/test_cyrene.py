"""End-to-end tests for Cyrene core, genesis onboarding, 256K budgets, recall, decay, hooks, adapters, and MCP."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from cyrene.adapters import inspect_harnesses, install_antigravity, install_claude, install_codex
from cyrene.cli import _seed_initial_nodes, main as cli_main
from cyrene.config import load_config
from cyrene.hooks import run_antigravity_hook, run_claude_hook, run_codex_hook, run_dsh_hook
from cyrene.index import LocalIndex
from cyrene.mcp_server import CyreneMCPServer
from cyrene.model import MemoryNode, parse_node, render_node
from cyrene.recall import RecallEngine
from cyrene.vault import LimitExceededError, Vault


class CyreneTests(unittest.TestCase):
    def setUp(self) -> None:
        from unittest.mock import patch

        self.enterContext(patch.dict(os.environ, {"CYRENE_DISABLE": "0"}))
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.vault_dir = self.base / "vault"
        self.cache_dir = self.base / "cache"
        self.state_dir = self.base / "state"
        self.old_cache_env = os.environ.get("CYRENE_CACHE_DIR")
        self.old_state_env = os.environ.get("CYRENE_STATE_DIR")
        self.old_host_env = os.environ.get("CYRENE_HOST")
        os.environ["CYRENE_CACHE_DIR"] = str(self.cache_dir)
        os.environ["CYRENE_STATE_DIR"] = str(self.state_dir)
        os.environ["CYRENE_HOST"] = "test-host"

        self.cfg = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir, state_override=self.state_dir)
        self.vault = Vault(self.cfg)
        self.vault.init(init_git=True)
        subprocess.run(["git", "config", "user.email", "test@cyrene.local"], cwd=self.vault_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Cyrene Test"], cwd=self.vault_dir, check=True)

    def tearDown(self) -> None:
        if self.old_cache_env is None:
            os.environ.pop("CYRENE_CACHE_DIR", None)
        else:
            os.environ["CYRENE_CACHE_DIR"] = self.old_cache_env
        if self.old_state_env is None:
            os.environ.pop("CYRENE_STATE_DIR", None)
        else:
            os.environ["CYRENE_STATE_DIR"] = self.old_state_env
        if self.old_host_env is None:
            os.environ.pop("CYRENE_HOST", None)
        else:
            os.environ["CYRENE_HOST"] = self.old_host_env
        self.tmp.cleanup()

    def _open_index(self):
        index = LocalIndex(self.cfg, self.vault)
        self.addCleanup(index.close)
        return index

    def _write_fixture(self, uri, title, summary="", **fields):
        # Write the supplied timestamp verbatim to model an idle, synced Markdown file.
        node = MemoryNode(uri, title, summary or title, **fields)
        path = self.vault.node_path(uri)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_node(node), encoding="utf-8")
        return node

    def test_transient_open_errors_preserve_database(self):
        index = self._open_index()
        index.record_hits(["memory://sentinel"])
        for error in ("database is locked", "duplicate column name: due_at"):
            with self.subTest(error=error), patch.object(
                LocalIndex, "_connect", side_effect=sqlite3.OperationalError(error)
            ) as connect, self.assertRaisesRegex(sqlite3.OperationalError, error):
                LocalIndex(self.cfg, self.vault)
            connect.assert_called_once()
            self.assertEqual(self._open_index().get_hit_counts(), {"memory://sentinel": 1})

    def test_concurrent_v4_migration(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        node = self._write_fixture("task://deadline", "Renew registration", due_at="2028-02-29")
        index = self._open_index()
        index.sync_from_vault()
        index.record_hits([node.uri])
        index.conn.executescript("""
            ALTER TABLE nodes DROP COLUMN due_at;
            DROP TABLE recall_events;
            PRAGMA user_version = 4;
        """)
        index.close()

        # Both clients must observe v4 before either acquires the migration lock.
        gate = Barrier(2)
        connect = sqlite3.connect

        class RacingConnection(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql == "BEGIN IMMEDIATE":
                    gate.wait(timeout=5)
                return super().execute(sql, *args)

        def open_client(_):
            client = LocalIndex(self.cfg, self.vault)
            try:
                return client.conn.execute("PRAGMA user_version").fetchone()[0]
            finally:
                client.close()

        with patch("sqlite3.connect", side_effect=lambda *a, **kw: connect(*a, factory=RacingConnection, **kw)):
            with ThreadPoolExecutor(2) as pool:
                self.assertEqual(list(pool.map(open_client, range(2))), [6, 6])
        index = self._open_index()
        self.assertEqual(index.conn.execute("SELECT count(*) FROM file_state").fetchone()[0], 0)
        index.sync_from_vault()
        self.assertEqual(index.get_node(node.uri).due_at, node.due_at)
        self.assertEqual(index.get_hit_counts(), {node.uri: 1})

    def test_v5_migration_preserves_versions_events_and_index(self):
        node = self._write_fixture("memory://legacy", "Legacy drawer")
        index = self._open_index()
        index.sync_from_vault()
        index.mark_injected("codex", "old", [node.uri])
        index.log_recall_event("codex", "legacy recall", [node.uri], True)
        index.conn.executescript("""
            ALTER TABLE session_dedup DROP COLUMN content_mtime_ns;
            ALTER TABLE recall_events DROP COLUMN session_id;
            DROP TABLE hook_status;
            PRAGMA user_version = 5;
        """)
        files = list(map(tuple, index.conn.execute("SELECT * FROM file_state")))
        index.close()

        index = self._open_index()
        self.assertEqual(index.conn.execute("PRAGMA user_version").fetchone()[0], 6)
        self.assertEqual(index.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(files, list(map(tuple, index.conn.execute("SELECT * FROM file_state"))))
        self.assertEqual(index.get_node(node.uri), node)
        row = index.conn.execute("SELECT query, uris_json, session_id FROM recall_events").fetchone()
        self.assertEqual(tuple(row), ("legacy recall", json.dumps([node.uri]), ""))
        self.assertEqual(index.get_hook_status(), {})
        self.assertEqual(index.conn.execute("SELECT content_mtime_ns FROM session_dedup").fetchone()[0], 0)
        self.assertEqual(index.get_injected_uris("codex", "old"), {node.uri})
        self.assertEqual(index.get_stale_injected_uris("codex", "old"), set())

    def test_updated_memories_sync_once_within_scope_and_budget(self):
        from dataclasses import replace

        index = self._open_index()
        writer = self._open_index()
        engine = RecallEngine(self.cfg, self.vault, index)
        nodes = [
            self._write_fixture("core://identity", "Identity", tier="boot"),
            self._write_fixture("project://port", "Port", paths=[str(self.base)]),
            self._write_fixture("memory://dock", "Dock", keywords=["dock"]),
            self._write_fixture("memory://quiet", "Quiet"),
            self._write_fixture("memory://archived", "Retired"),
            self._write_fixture("memory://remote", "Offsite"),
        ]
        engine.build_boot("codex", "live", workspace_paths=[str(self.base)])
        self.assertEqual(engine.build_turn_recall("dock", "codex", "live")[1], [nodes[2].uri])
        index.mark_injected("codex", "live", [n.uri for n in nodes[3:]])
        for n in nodes:
            n.body = "New body for " + n.title
        nodes[-2].tier = "archive"
        nodes[-1].scope = "machine:elsewhere"
        for n in nodes:
            self.vault.node_path(n.uri).write_text(render_node(n), encoding="utf-8")
        writer.sync_from_vault()
        self.assertEqual(index.get_injected_uris("codex", "live"), set())
        self.assertEqual(index.get_stale_injected_uris("codex", "live"), {n.uri for n in nodes})
        self.assertEqual(engine.build_turn_recall("ok", "codex", "live"), ("", []))
        tiny = RecallEngine(replace(self.cfg, turn_budget_tokens=1), self.vault, index)
        self.assertEqual(tiny.build_turn_recall("review dock", "codex", "live"), ("", []))
        text, uris = engine.build_turn_recall("review dock", "codex", "live", workspace_paths=[str(self.base)],
                                              exclude_uris={nodes[1].uri})
        self.assertEqual(set(uris), {nodes[0].uri, nodes[2].uri})
        self.assertEqual(text.count("[updated]"), 2)
        for n in (nodes[0], nodes[2]):
            self.assertIn(n.body, text)
        text, uris = engine.build_turn_recall("unrelated question", "codex", "live", cwd=str(self.base))
        self.assertEqual(uris, [nodes[1].uri])
        self.assertIn("[updated]", text)
        self.assertIn(nodes[1].body, text)
        self.assertEqual(engine.build_turn_recall("review dock", "codex", "live", cwd=str(self.base)), ("", []))
        self.assertEqual(index.get_injected_uris("codex", "live"), {n.uri for n in nodes[:3]})

    def test_concurrent_edit_cannot_mark_unseen_body_as_current(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import closing
        from threading import Event

        node = self._write_fixture("memory://port", "Port", body="Old route")
        index = self._open_index()
        index.sync_from_vault()
        engine = RecallEngine(self.cfg, self.vault, index)
        rendering, updating = Event(), Event()

        def update_elsewhere():
            self.assertTrue(rendering.wait(3))
            self._write_fixture(node.uri, "Port", body="Revised route")
            with closing(LocalIndex(self.cfg, self.vault)) as writer:
                def observe_write(sql):
                    if "INSERT OR REPLACE INTO file_state" in sql:
                        updating.set()
                writer.conn.set_trace_callback(observe_write)
                writer.sync_from_vault()

        read_nodes = index.get_all_nodes

        def edit_during_render():
            nodes = read_nodes()
            rendering.set()
            self.assertTrue(updating.wait(3))
            return nodes

        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(update_elsewhere)
            with patch.object(index, "get_all_nodes", side_effect=edit_during_render):
                first, _ = engine.build_turn_recall(node.uri, "codex", "live")
            future.result(timeout=3)
        self.assertIn("Old route", first)
        self.assertEqual(index.get_stale_injected_uris("codex", "live"), {node.uri})
        text, _ = engine.build_turn_recall(node.uri, "codex", "live")
        self.assertIn("Revised route", text)
        self.assertIn("[updated]", text)
        self.assertEqual(engine.build_turn_recall(node.uri, "codex", "live"), ("", []))

    def test_fts_only_update_promotes_summary_to_body(self):
        node = self._write_fixture("memory://chart", "Lunar chart", body="First chart")
        self._write_fixture("memory://other", "Different")
        index = self._open_index()
        engine = RecallEngine(self.cfg, self.vault, index)
        engine.build_turn_recall(node.uri, "codex", "reader")
        self._write_fixture(node.uri, "Lunar chart", body="Revised chart")
        text, uris = engine.build_turn_recall("lunar chart", "codex", "reader")
        self.assertEqual(uris, [node.uri])
        self.assertIn("Revised chart", text)
        self.assertIn("[updated]", text)
        self.assertEqual(engine.build_turn_recall("lunar chart", "codex", "reader"), ("", []))

    def test_note_dedup_tracks_indexed_mtime(self):
        notes = self.cfg.heartbeat_notes_dir
        notes.mkdir(parents=True, exist_ok=True)
        path = notes / "2026-01-02.md"
        path.write_text("# Initial\nOne", encoding="utf-8")
        index = self._open_index()
        index.sync_from_vault()
        uri = f"note://{path.stem}"
        index.mark_injected("dsh", "a", [uri])
        self.assertEqual(index.get_injected_uris("dsh", "a"), {uri})
        path.write_text("# Revised\nTwo more words", encoding="utf-8")
        index.sync_from_vault()
        self.assertEqual(index.get_stale_injected_uris("dsh", "a"), {uri})
        self.assertEqual(index.get_injected_uris("dsh", "a"), set())
        index.mark_injected("dsh", "a", [uri])
        self.assertEqual(index.get_stale_injected_uris("dsh", "a"), set())

    def test_checkpoint_boot_and_retry_after_failed_post_compact_turn(self):
        self._write_fixture("core://identity", "Identity", tier="boot")
        transcript = self.base / ".system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"type":"CHECKPOINT","step_index":3}\n', encoding="utf-8")
        data = {"conversationId": "agy", "artifactDirectoryPath": str(self.base), "invocationNum": 8}
        vault = str(self.vault_dir)
        index = self._open_index()

        def invoke(prompt="continue"):
            return run_antigravity_hook("pre-invocation", {**data, "lastUserInput": prompt}, vault)

        def advance(step):
            with transcript.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "CHECKPOINT", "step_index": step}) + "\n")

        self.assertIn("Identity", str(run_antigravity_hook("session-start", data, vault)))
        self.assertEqual(index.get_last_checkpoint_step("antigravity", "agy"), 3)
        data["transcriptPath"] = str(transcript)
        del data["artifactDirectoryPath"]
        with transcript.open("a", encoding="utf-8") as f:
            f.write('broken "CHECKPOINT"\n{"type":"STEP","text":"CHECKPOINT","step_index":99}\n')
        advance("99")
        self.assertEqual(invoke(), {})
        for step in (8, 16):
            advance(step)
            advance(step - 2)
            self.assertIn("Identity", str(invoke()))
            self.assertEqual(index.get_last_checkpoint_step("antigravity", "agy"), step)
            self.assertEqual(invoke(), {})
        advance(20)
        self.assertEqual(invoke("/compact"), {})
        self.assertEqual(index.get_last_checkpoint_step("antigravity", "agy"), 16)
        advance(21)
        with patch.object(RecallEngine, "build_turn_recall", side_effect=ValueError("unavailable")):
            self.assertEqual(invoke(), {})
        self.assertEqual(index.get_last_checkpoint_step("antigravity", "agy"), 16)
        self.assertIn("Identity", str(invoke()))
        self.assertEqual(index.get_last_checkpoint_step("antigravity", "agy"), 21)
        self.assertEqual(invoke(), {})

    def test_antigravity_repeated_query_sees_new_vault_version(self):
        core = self._write_fixture("core://identity", "Identity", tier="boot")
        data = {"conversationId": "live", "lastUserInput": "unrelated question", "invocationNum": 2}
        vault = str(self.vault_dir)
        run_antigravity_hook("session-start", data, vault)
        self.assertEqual(run_antigravity_hook("pre-invocation", data, vault), {})
        self._write_fixture(core.uri, "Identity", tier="boot", body="Revised identity")
        text = str(run_antigravity_hook("pre-invocation", data, vault))
        self.assertIn("[updated]", text)
        self.assertIn("Revised identity", text)
        self.assertEqual(run_antigravity_hook("pre-invocation", data, vault), {})

    def test_context_hook_missed_start_and_fork(self):
        self._write_fixture("core://identity", "Identity", tier="boot", body="Identity body")
        self._write_fixture("memory://trade", "Trade", keywords=["trade"], body="Trade body")
        vault = str(self.vault_dir)
        for hook in (run_codex_hook, run_claude_hook):
            data = {"session_id": "missed", "prompt": "trade"}
            with patch.object(Vault, "maybe_sync_before_boot") as sync:
                result = hook("user-prompt-submit", data, vault)["hookSpecificOutput"]
                self.assertEqual(result["hookEventName"], "UserPromptSubmit")
                self.assertEqual(result["additionalContext"].count("Identity body"), 1)
                self.assertIn("Trade body", result["additionalContext"])
                self.assertEqual(hook("user-prompt-submit", data, vault), {})
                sync.assert_called_once()
            text = hook("session-start", {**data, "source": "fork"}, vault)
            self.assertIn("Identity body", str(text))
            self.assertIn("Trade body", str(hook("user-prompt-submit", data, vault)))

    def test_recent_elsewhere_includes_same_harness_session_and_mcp(self):
        direct = self._write_fixture("memory://charts", "Charts")
        own = self._write_fixture("memory://bows", "Bows")
        srv = CyreneMCPServer(str(self.vault_dir))
        self.assertFalse(srv.call_tool("cyrene_upsert", dict(
            uri="memory://atlas", title="Atlas", summary="Atlas", source_harness="codex"
        ))[1])
        index = self._open_index()
        engine = RecallEngine(self.cfg, self.vault, index)
        engine.build_turn_recall(direct.uri, "codex", "first")
        engine.build_turn_recall(own.uri, "codex", "second")
        rows = index.get_recent_other_harness_activity("codex", current_session_id="second")
        self.assertEqual([(u, h) for u, h, _ in rows], [(direct.uri, "codex"), ("memory://atlas", "codex")])
        boot = engine.build_boot("codex", "second")[0].split("## Recently Active Elsewhere\n")[1].split("\n\n")[0]
        self.assertEqual(boot.splitlines(), [f"- {u}: {index.get_node(u).title} ({h}, {ts[11:16]}Z)" for u, h, ts in rows])
        self.assertFalse(index.get_recent_other_harness_activity("codex"))

    def test_hook_observation_success_failure_and_dry_run(self):
        index = self._open_index()
        vault = str(self.vault_dir)
        secret = "private user's prompt"
        for harness, hook, event, data in (
            ("antigravity", run_antigravity_hook, "pre-invocation", {"lastUserInput": secret, "invocationNum": 2}),
            ("claude-code", run_claude_hook, "user-prompt-submit", {"prompt": secret}),
            ("codex", run_codex_hook, "user-prompt-submit", {"userPrompt": secret}),
            ("dsh", run_dsh_hook, "pre-step", {"query": secret}),
        ):
            with self.subTest(harness=harness):
                with patch.object(RecallEngine, "build_turn_recall", side_effect=RuntimeError("x" * 250)):
                    self.assertEqual(hook(event, data, vault), {})
                failed = index.get_hook_status()[harness][event]
                self.assertIsNone(failed["last_ok_at"])
                self.assertEqual(failed["last_err"], ("RuntimeError: " + "x" * 250)[:200])
                self.assertTrue(failed["last_err_at"])
                hook(event, data, vault)
                ok = index.get_hook_status()[harness][event]
                self.assertTrue(ok["last_ok_at"])
                self.assertEqual(ok["last_err_at"], failed["last_err_at"])
                self.assertEqual(ok["last_err"], failed["last_err"])
                with patch.object(RecallEngine, "build_turn_recall", side_effect=ValueError(secret)):
                    self.assertEqual(hook(event, data, vault), {})
                last = index.get_hook_status()[harness][event]
                self.assertEqual(last["last_ok_at"], ok["last_ok_at"])
                self.assertNotIn(secret, str(last))
        index.conn.execute("DELETE FROM hook_status WHERE harness='dsh'")
        index.conn.commit()
        data = {"dryRun": True, "query": secret}
        run_dsh_hook("pre-step", data, vault)
        with patch.object(RecallEngine, "build_turn_recall", side_effect=ValueError(secret)):
            run_dsh_hook("pre-step", data, vault)
        self.assertNotIn("dsh", index.get_hook_status())

    def test_inspect_harnesses_and_doctor(self):
        from contextlib import redirect_stdout
        from io import StringIO

        home = self.base / "home"
        gemini = home / ".gemini/config"
        codex = home / ".codex"
        install_antigravity("/opt/cyrene", gemini)
        install_claude("/opt/cyrene", home / ".claude", home / ".claude.json")
        install_codex("/opt/cyrene", codex)
        (gemini / "config.json").write_text('{"plugins":{"cyrene-memory":{"enabled":false}}}')
        profiles = home / ".dsh/profiles"
        for name in ("one", "two", "three", "four", "absent"):
            (profiles / name).mkdir(parents=True)
        (profiles / "one/cordis.yml").write_text("- name: dsh-context\n")
        (profiles / "two/package.json").write_text('{"dependencies":{"dsh-context":"link:../plugins/context"}}')
        plugins = profiles / "three/plugins"
        plugins.mkdir()
        (plugins / "context").symlink_to(profiles / "one", target_is_directory=True)
        (profiles / "four").rmdir()
        (profiles / "four").symlink_to(profiles / "three", target_is_directory=True)
        (profiles / "dangling").symlink_to(home / "missing")
        path = codex / "hooks.json"
        config = codex / "config.toml"
        with config.open("a") as f:
            f.write(f'\n[hooks.state."{path}:session_start:0:0"]\ntrusted_hash="abc"\n')
            f.write(f'\n[hooks.state."{path}:user_prompt_submit:1:0"]\ntrusted_hash="other"\n')
        index = self._open_index()
        index.record_hook_ok("codex", "session-start", commit=True)
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess")):
            report = inspect_harnesses(index.get_hook_status(), home=home)
        for harness in ("antigravity", "claude-code", "codex"):
            self.assertTrue(all(report[harness]["hooks"].values()))
            self.assertTrue(report[harness]["mcp_configured"])
        self.assertTrue(report["antigravity"]["plugin_disabled"])
        self.assertEqual(report["antigravity"]["observation"], "unverified")
        self.assertEqual(report["codex"]["observation"], "observed")
        self.assertFalse(report["codex"]["hooks_trusted"])
        self.assertEqual(report["codex"]["missing_trust"], ["user_prompt_submit"])
        self.assertEqual(report["dsh"]["profiles"], {
            name: {"context_plugin": name != "absent"} for name in ("one", "two", "three", "four", "absent")
        })
        with config.open("a") as f:
            f.write(f'\n[hooks.state."{path}:user_prompt_submit:0:0"]\ntrusted_hash="def"\n')
        self.assertTrue(inspect_harnesses(home=home)["codex"]["hooks_trusted"])
        settings = home / ".claude/settings.json"
        settings.write_text(settings.read_text().replace("|fork", ""))
        self.assertFalse(inspect_harnesses(home=home)["claude-code"]["hooks"]["SessionStart"])
        config.write_text("[bad toml")
        output = StringIO()
        with patch.object(Path, "home", return_value=home), redirect_stdout(output):
            self.assertEqual(cli_main(["--vault", str(self.vault_dir), "doctor"]), 0)
        inspected = json.loads(output.getvalue())["harnesses"]
        self.assertIn("config_error", inspected["codex"])
        self.assertEqual(inspected["codex"]["hook_status"], report["codex"]["hook_status"])
        self.assertEqual(inspected["antigravity"], report["antigravity"])

    def test_due_date_codec_upserts_and_defaults(self):
        fixture = "---\nuri: task://renew\ndue_at: {}\n---"
        node = parse_node(fixture.format("2028-02-29"))
        self.assertEqual((node.tier, node.due_at), ("ephemeral", "2028-02-29"))
        self.assertEqual(parse_node(render_node(node)), node)
        for invalid in ("2026-02-29", "20261204", "2026-2-01", "2026-W02-3", "0", "false", "[]"):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                parse_node(fixture.format(invalid))

        srv = CyreneMCPServer(str(self.vault_dir))
        args = {"uri": node.uri, "title": "Renew", "summary": "Check expiry", "due_at": node.due_at}
        self.assertFalse(srv.call_tool("cyrene_upsert", args)[1])
        self.assertEqual(self.vault.read(node.uri).tier, "ephemeral")
        self.assertFalse(srv.call_tool("cyrene_upsert", {"uri": node.uri, "tier": "active"})[1])
        self.assertTrue(srv.call_tool("cyrene_upsert", {"uri": node.uri, "due_at": "tomorrow"})[1])
        self.assertEqual(self.vault.read(node.uri).due_at, node.due_at)
        self.assertFalse(srv.call_tool("cyrene_upsert", {"uri": node.uri, "due_at": ""})[1])
        self.assertEqual(self.vault.read(node.uri).tier, "active")
        self.assertIsNone(self.vault.read(node.uri).due_at)

        cmd = ["--vault", str(self.vault_dir), "upsert", "task://cli", "--summary", "Check expiry", "--no-commit"]
        for flags, due in ((["--due-at", node.due_at], node.due_at), ([], node.due_at), (["--due-at", ""], None)):
            self.assertEqual(cli_main(cmd + flags), 0)
            cli_node = self.vault.read("task://cli")
            self.assertEqual((cli_node.tier, cli_node.due_at), ("ephemeral", due))
        self.vault.node_path(node.uri).write_text(fixture.format("invalid"), encoding="utf-8")
        with self.assertRaises(ValueError):
            self._open_index().sync_from_vault()

    def test_open_loops_window_order_budget_and_session(self):
        from dataclasses import replace

        for slug, day in (("a", 1), ("b", 5), ("c", 5), ("d", 7), ("e", 8), ("f", 8), ("g", 9)):
            self._write_fixture(f"task://{slug}", "Renew", tier="ephemeral", due_at=f"2026-12-{day:02d}",
                                updated_at="2019-01-01")
        for slug, fields in (("archive", {"tier": "archive"}), ("remote", {"scope": "machine:other"})):
            self._write_fixture(f"task://{slug}", "Excluded", due_at="2026-01-01", **fields)
        index = self._open_index()
        engine = RecallEngine(self.cfg, self.vault, index)
        with patch("cyrene.recall.utc_today_str", return_value="2026-12-05"):
            boot, uris = engine.build_boot("codex", "session")
            first_five = [f"task://{slug}" for slug in "abcde"]
            self.assertEqual(uris, first_five)
            self.assertEqual(index.get_injected_uris("codex", "session"), set(first_five))
            self.assertIn("## Open Loops (Due / Upcoming)", boot)
            self.assertIn("- task://a [OVERDUE 2026-12-01] — Renew", boot)
            self.assertIn("- task://e [due 2026-12-08] — Renew", boot)
            self.assertEqual(engine.build_boot("codex", "session")[1], ["task://f"])
            tiny = RecallEngine(replace(self.cfg, boot_hard_ceiling_tokens=1), self.vault, index)
            self.assertNotIn("Open Loops", tiny.build_boot("codex", record=False)[0])
        self.assertEqual(index.get_hit_counts(), {})

    def test_boot_anchor_touch_turn_hits_backlinks_and_single_commit(self):
        self._write_fixture("core://identity", "Identity", tier="boot")
        project = self._write_fixture("project://harbor", "Harbor", paths=[str(self.base)], links=["memory://berth"])
        self._write_fixture("memory://berth", "Berth")
        self._write_fixture("memory://pilot", "Pilot", links=[project.uri])
        self._write_fixture("memory://archive", "Archive", tier="archive", links=[project.uri])
        index = self._open_index()
        engine = RecallEngine(self.cfg, self.vault, index)
        for session in ("first", "second"):
            _, uris = engine.build_boot("codex", session, cwd=str(self.base))
            self.assertEqual(uris, ["core://identity", project.uri, "memory://berth"])
            self.assertEqual(index.get_hit_counts(), {project.uri: 0})
        day = index.conn.execute("SELECT last_hit_date FROM local_hits").fetchone()[0]
        self.assertEqual(day, datetime.now(timezone.utc).date().isoformat())
        boot_events = index.conn.execute("SELECT query, uris_json, direct FROM recall_events")
        self.assertEqual([tuple(r) for r in boot_events], [("", json.dumps([project.uri]), 1)] * 2)
        sql = []
        index.conn.set_trace_callback(sql.append)
        text, uris = engine.build_turn_recall("Open project://harbor", "codex", "turn")
        self.assertEqual(sql.count("COMMIT"), 1)
        self.assertEqual(uris, [project.uri, "memory://berth"])
        self.assertIn("Related: memory://pilot", text)
        self.assertNotIn("memory://archive", text)
        self.assertEqual(index.get_hit_counts(), {project.uri: 1})
        engine.build_boot("codex", "third", cwd=str(self.base))
        self.assertEqual(index.get_hit_counts(), {project.uri: 1})

    def test_hook_turn_commits_event_hits_model_and_query_hash_once(self):
        node = self._write_fixture("memory://palette", "Color palette")
        index = self._open_index()
        index.sync_from_vault()
        sql = []
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(sql.append)
            return conn

        with patch("sqlite3.connect", side_effect=traced_connect):
            result = run_antigravity_hook("pre-invocation", {
                "lastUserInput": node.uri, "conversationId": "paint", "invocationNum": 2, "model": "Painter",
            }, str(self.vault_dir))
        self.assertIn(node.uri, str(result))
        self.assertEqual(sql.count("COMMIT"), 1)
        self.assertEqual(index.get_hit_counts(), {node.uri: 1})
        self.assertEqual(index.get_active_model("antigravity"), "Painter")
        self.assertTrue(index.get_last_recall_query("antigravity", "paint"))
        self.assertEqual(index.get_injected_uris("antigravity", "paint"), {node.uri})
        self.assertEqual(index.conn.execute("SELECT query FROM recall_events").fetchone()[0], node.uri)

    def test_heartbeat_writes_and_prompt_hooks_are_isolated(self):
        self._write_fixture("core://identity", "Still booted", tier="boot")
        index = self._open_index()
        with patch.dict(os.environ, {"CYRENE_HEARTBEAT_RUN": "1"}):
            index.record_hits(["core://identity"], flush_stats=True)
            index.log_recall_event("codex", "automated", [], False)
            for hook in (run_claude_hook, run_codex_hook):
                with patch("cyrene.hooks.LocalIndex") as opened:
                    self.assertEqual(hook("user-prompt-submit", {"prompt": "core://identity"}), {})
                    opened.assert_not_called()
                self.assertIn("Still booted", str(hook("session-start", {}, str(self.vault_dir))))
        self.assertEqual(index.get_hit_counts(), {})
        self.assertEqual(index.get_zero_recall_queries(), [])
        self.assertFalse(self.cfg.stats_file_path.exists())

    def test_recent_elsewhere_filters_and_allows_later_body(self):
        srv = CyreneMCPServer(str(self.vault_dir))
        args = dict(uri="memory://atlas", title="Star atlas", body="Full star chart", summary="Atlas",
                    source_harness="claude-code")
        self.assertFalse(srv.call_tool("cyrene_upsert", args)[1])
        index = self._open_index()
        engine = RecallEngine(self.cfg, self.vault, index)
        for slug in ("old", "indirect", "local"):
            self._write_fixture(f"memory://{slug}", slug)
        index.log_recall_event("claude-code", "old", ["memory://old"], True)
        index.conn.execute("UPDATE recall_events SET ts=strftime('%Y-%m-%dT%H:%M:%SZ','now','-19 hours') WHERE query='old'")
        index.log_recall_event("claude-code", "search", ["memory://indirect"], False)
        index.log_recall_event("codex", "local", ["memory://local"], True, session_id="same")
        rows = index.get_recent_other_harness_activity("codex")
        self.assertEqual([(u, h) for u, h, _ in rows], [(args["uri"], "claude-code")])
        text, uris = engine.build_boot("codex", "same")
        self.assertIn(f"## Recently Active Elsewhere\n- memory://atlas: Star atlas (claude-code, {rows[0][2][11:16]}Z)", text)
        self.assertNotIn(args["uri"], uris)
        self.assertEqual(index.get_injected_uris("codex", "same"), set())
        self.assertIn("Full star chart", engine.build_turn_recall("Open memory://atlas", "codex", "same")[0])
        with patch.dict(os.environ, {"CYRENE_HEARTBEAT_RUN": "1"}):
            self.assertNotIn("Recently Active Elsewhere", engine.build_boot("codex")[0])

    def test_event_retention_redaction_and_evolution_digest(self):
        from dataclasses import replace
        from cyrene.heartbeat import build_consolidation_digest

        index = self._open_index()
        index.log_recall_event("codex", "expired", [], False)
        index.conn.execute("UPDATE recall_events SET ts='2000-01-01T00:00:00Z'")
        prompt = "Review ```\nprivate code\n``` API_KEY=sensitive " + "x" * 180
        for q in (prompt, prompt, "another question", "ok", ""):
            index.log_recall_event("codex", q, [], False)
        queries = index.get_zero_recall_queries()
        self.assertEqual(len(queries[0]), 160)
        self.assertIn("[REDACTED]", queries[0])
        self.assertNotIn("sensitive", queries[0])
        self.assertNotIn("private code", queries[0])
        self.assertEqual(queries[1:], ["ok", "another question"])
        self.assertEqual(index.conn.execute("SELECT count(*) FROM recall_events").fetchone()[0], 5)
        index.set_harness_versions({"codex": "2.0", "dsh": "1.0"})
        self._write_fixture("harness://codex", "Codex", tested_version="1.0")
        self._write_fixture("harness://dsh", "DSH", tested_version="1.0")
        self._write_fixture("task://evolve-ranking", "Ranking", due_at="2028-02-29", tier="ephemeral")
        self._write_fixture("task://review", "Review", tags=["evolution"])
        self._write_fixture("task://evolve-closed", "Closed", tier="archive")
        self._write_fixture("memory://long", "Long", body="认知" * 2000)
        with patch("cyrene.genesis.probe_harness_version") as probe, patch(
            "cyrene.heartbeat.build_conversation_replay_section", return_value="<conversation-replay>"
        ):
            cfg = replace(self.cfg, consolidate_replay_hours=1)
            digest = build_consolidation_digest(cfg, self.vault)
            self.assertEqual(digest, build_consolidation_digest(cfg, self.vault))
            probe.assert_not_called()
        signals = digest.split("<self-evolution-signals>")[1].split("</self-evolution-signals>")[0]
        for expected in (queries[0], "another question", "task://evolve-ranking (2028-02-29): Ranking",
                         "task://review", "memory://long", "harness://codex: tested 1.0, cached 2.0"):
            self.assertIn(expected, signals)
        for excluded in ("- ok\n", "task://evolve-closed", "harness://dsh"):
            self.assertNotIn(excluded, signals)
        self.assertLess(digest.index("</self-evolution-signals>"), digest.index("<conversation-replay>"))

    def test_recall_golden_benchmark(self):
        index = self._open_index()
        engine = RecallEngine(self.cfg, self.vault, index)
        atlas = "memory://hippocampus"
        backup = "project://backup"
        mirror = "project://mirror"
        dormant = "memory://observatory"
        renewal = "task://renew-cert"
        self._write_fixture(atlas, "海马体机制与记忆机制", "海马体编码形成情景记忆")
        self._write_fixture(backup, "Nightly backups", keywords=["备份", "restic"])
        self._write_fixture(mirror, "Offsite replica", keywords=["备份", "replica"])
        self._write_fixture(dormant, "Radio observatory", "Pulsar timing array",
                            body="Telescope coordinates", keywords=["天文台"], updated_at="2019-02-01")
        self._write_fixture(renewal, "续签证书", keywords=["续签证书"], tier="ephemeral", due_at="2027-04-01")
        self._write_fixture("memory://chat", "我们觉得应该", "就是这样")
        self._write_fixture("memory://hidden", "Hidden", keywords=["密钥审计"], scope="machine:other")
        self._write_fixture("memory://retired", "Retired", keywords=["归档协议"], tier="archive")
        self.assertNotIn(dormant, engine.build_boot("codex", record=False)[0])
        cases = [
            ("我记得我们提到海马体机制", [atlas]),
            ("记忆机制是怎么工作的", [atlas]),
            ("海马体机制/记忆机制", [atlas]),
            ("我们觉得应该", []),
            ("那个 这个 就是 这样", []),
            ("怎么检查 restic 快照", [backup]),
            ("核对备份", [backup, mirror]),
            ("核对备份，再打开 project://mirror", [mirror, backup]),
            ("Only inspect replica today", [mirror]),
            ("排查 pulsar timing array", []),
            ("回顾天文台的选址", [dormant]),
            ("提醒我续签证书", [renewal]),
            ("When is task://renew-cert due?", [renewal]),
            ("看一下密钥审计", []),
            ("看一下归档协议", []),
            ("What were the pottery kiln settings?", []),
        ]
        for i, (query, expected) in enumerate(cases):
            with self.subTest(query=query):
                text, uris = engine.build_turn_recall(query, "codex", f"q{i}")
                self.assertEqual(uris, expected)
                if dormant in expected:
                    self.assertIn("[dormant:2019-02-01]", text)
                    self.assertIn("Pulsar timing array", text)
                    self.assertNotIn("Telescope coordinates", text)
        events = {
            row["query"]: (json.loads(row["uris_json"]), bool(row["direct"]))
            for row in index.conn.execute("SELECT query, uris_json, direct FROM recall_events")
        }
        self.assertEqual(events[cases[0][0]], ([atlas], False))
        self.assertEqual(events["回顾天文台的选址"], ([dormant], False))
        self.assertEqual(events["提醒我续签证书"], ([renewal], True))
        self.assertEqual(events["我们觉得应该"], ([], False))
        self.assertEqual(index.get_hit_counts(), {backup: 3, mirror: 3, renewal: 2})
        self.assertTrue(index.is_stale(index.get_node(dormant)))
        self.assertEqual(index.fts_search("我们觉得应该"), [])
        self.cfg.heartbeat_notes_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.heartbeat_notes_dir / "2026-01-01.md").write_text("# 我们觉得应该\n就是这样", encoding="utf-8")
        index.sync_from_vault()
        self.assertEqual(index.fts_search_notes("我们觉得应该"), [])
        srv = CyreneMCPServer(str(self.vault_dir))
        self.assertFalse(srv.call_tool("cyrene_read", {"uri": dormant})[1])
        self.assertFalse(index.is_stale(index.get_node(dormant)))
        self.assertIn("Telescope coordinates", engine.build_turn_recall("回顾天文台", "codex")[0])

    def test_frontmatter_roundtrip_cjk_and_special_chars(self) -> None:
        node = MemoryNode(
            uri="project://pt-media",
            title="PT Media: 自动化媒体站",
            summary="部署在 /srv/apps/pt-media；注意不要碰 /srv/secrets!",
            body="## 规则\n- 路径: `/srv/data/pt-media`\n- 回滚: 切换 current -> previous",
            tier="active",
            scope="global",
            git_remotes=["*/pt-media*"],
            paths=["/srv/*/pt-media*"],
            keywords=["pt-media", "pt媒体"],
            links=["project://srv-infra"],
        )
        rendered = render_node(node)
        parsed = parse_node(rendered)
        self.assertEqual(parsed.uri, node.uri)
        self.assertEqual(parsed.title, node.title)
        self.assertEqual(parsed.summary, node.summary)
        self.assertEqual(parsed.body, node.body)
        self.assertEqual(parsed.paths, node.paths)
        self.assertEqual(parsed.keywords, node.keywords)
        self.assertEqual(parsed.links, node.links)

    def test_hard_anti_bloat_limits(self) -> None:
        with self.assertRaises(LimitExceededError):
            self.vault.upsert(
                MemoryNode(uri="core://too-long", title="Too long", summary="x" * 601)
            )
        with self.assertRaises(LimitExceededError):
            self.vault.upsert(
                MemoryNode(uri="core://too-big-body", title="Too big", summary="ok", body="y" * 6001)
            )

    def test_genesis_first_awakening_and_machine2_idempotency(self) -> None:
        # Machine #1 fresh seed without preset name creates open-ended identity + genesis + machine://test-host
        created1 = _seed_initial_nodes(self.vault, skip_genesis=False)
        self.assertEqual(created1, ["core://identity", "core://genesis", "machine://test-host"])
        ident = self.vault.read("core://identity")
        assert ident is not None
        self.assertEqual(ident.title, "本体认知与人格锚点")
        self.assertNotIn("Aria", ident.summary)
        genesis = self.vault.read("core://genesis")
        assert genesis is not None
        self.assertIn("希望给彼此起什么名字", genesis.body)

        # Boot places core://identity FIRST, then core://genesis, then machine://test-host
        index = LocalIndex(self.cfg, self.vault)
        try:
            engine = RecallEngine(self.cfg, self.vault, index)
            boot, _ = engine.build_boot(harness="antigravity", session_id="s-gen")
            self.assertLess(boot.index("core://identity"), boot.index("core://genesis"))
            self.assertLess(boot.index("core://genesis"), boot.index("machine://test-host"))
            self.assertIn("<cyrene-memory", boot)
            self.assertIn("Harness", boot)
        finally:
            index.close()

        # Agent archives core://genesis after first awakening
        self.vault.archive("core://genesis")

        # Machine #2 clones vault and runs onboarding -> MUST NOT overwrite identity or revive genesis!
        os.environ["CYRENE_HOST"] = "second-host"
        cfg2 = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir)
        vault2 = Vault(cfg2)
        created2 = _seed_initial_nodes(vault2, agent_name="Aria", skip_genesis=False)
        self.assertEqual(created2, ["machine://second-host"])
        self.assertEqual(vault2.read("core://genesis").tier, "archive")  # type: ignore[union-attr]

    def test_three_bucket_boot_1hop_links_current_harness_and_full_turn_recall(self) -> None:
        self.vault.upsert(
            MemoryNode(
                uri="core://identity",
                title="Aria Identity",
                summary="Aria is self; harness is saddle.",
                tier="boot",
                pinned=True,
            )
        )
        self.vault.upsert(
            MemoryNode(
                uri="machine://test-host",
                title="Test Host",
                summary="Local test host info.",
                tier="boot",
                scope="machine:test-host",
                pinned=True,
            )
        )
        self.vault.upsert(
            MemoryNode(
                uri="machine://other-host",
                title="Other Host",
                summary="MUST NOT APPEAR on test-host.",
                tier="boot",
                scope="machine:other-host",
                pinned=True,
            )
        )
        self.vault.upsert(
            MemoryNode(
                uri="harness://antigravity",
                title="Antigravity Saddle",
                summary="GUI and browser subagent strengths.",
                tier="active",
            )
        )
        self.vault.upsert(
            MemoryNode(
                uri="project://srv-infra",
                title="Srv Infra",
                summary="5-node ops rules.",
                tier="active",
            )
        )
        self.vault.upsert(
            MemoryNode(
                uri="project://pt-media",
                title="PT Media",
                summary="PT media service rules.",
                body="Detailed PT media deploy checklist.",
                paths=["/srv/*/pt-media*"],
                keywords=["pt-media"],
                links=["project://srv-infra"],
                tier="active",
            )
        )
        self.vault.upsert(
            MemoryNode(
                uri="project://price-vault",
                title="Price Vault",
                summary="Price tracking app.",
                body="Full body details about price-vault scrapers and backups.",
                keywords=["price-vault", "价格监控"],
                tier="active",
            )
        )

        index = LocalIndex(self.cfg, self.vault)
        try:
            engine = RecallEngine(self.cfg, self.vault, index)
            boot, uris = engine.build_boot(
                harness="antigravity",
                session_id="sess-1",
                cwd="/srv/apps/pt-media",
            )
            self.assertIn("core://identity", boot)
            self.assertIn("machine://test-host", boot)
            self.assertIn("harness://antigravity", boot)
            self.assertNotIn("machine://other-host", boot)
            self.assertIn("project://pt-media", boot)
            # 1-hop linked project://srv-infra auto-included in Bucket 2!
            self.assertIn("project://srv-infra", boot)
            self.assertIn("project://srv-infra", uris)
            # price-vault should appear in compact URI index map (`- uri: title`)
            self.assertIn("- project://price-vault: Price Vault", boot)
            self.assertNotIn("project://price-vault", uris)

            # Trivial turn stays completely silent
            t0, _ = engine.build_turn_recall("继续", harness="antigravity", session_id="sess-1")
            self.assertEqual(t0, "")

            # Already-injected pt-media is deduplicated
            t1, _ = engine.build_turn_recall("查一下 pt-media 状态", harness="antigravity", session_id="sess-1")
            self.assertEqual(t1, "")

            # Strong mention of price-vault injects BOTH summary and full body ONCE
            t2, hit2 = engine.build_turn_recall("帮我看下价格监控的抓取脚本", harness="antigravity", session_id="sess-1")
            self.assertEqual(hit2, ["project://price-vault"])
            self.assertIn("Full body details about price-vault scrapers", t2)

            # Second mention in same session is deduplicated
            t3, _ = engine.build_turn_recall("price-vault 还有什么坑", harness="antigravity", session_id="sess-1")
            self.assertEqual(t3, "")
        finally:
            index.close()

    def test_init_project_cli(self) -> None:
        proj_dir = self.base / "demo-service"
        proj_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=proj_dir, check=True)
        subprocess.run(["git", "remote", "add", "origin", "git@github.com:example/demo-service.git"], cwd=proj_dir, check=True)
        rc = cli_main(["--vault", str(self.vault_dir), "init-project", str(proj_dir)])
        self.assertEqual(rc, 0)
        node = self.vault.read("project://demo-service")
        assert node is not None
        self.assertEqual(node.git_remotes, ["*/example/demo-service*"])

    def test_boot_truncation_notice_is_explicit(self) -> None:
        # Force tiny map budget so drawers overflow and trigger explicit notice
        (self.vault_dir / "cyrene.json").write_text(
            json.dumps({"boot_map_tokens": 18, "boot_hard_ceiling_tokens": 6000}),
            encoding="utf-8",
        )
        cfg = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir)
        vault = Vault(cfg)
        for i in range(6):
            vault.upsert(
                MemoryNode(
                    uri=f"project://svc-{i}",
                    title=f"Service Number {i}",
                    summary=f"Summary {i}",
                    tier="active",
                )
            )
        index = LocalIndex(cfg, vault)
        try:
            engine = RecallEngine(cfg, vault, index)
            boot, _, truncations = engine.build_boot_detailed(harness="antigravity", record=False)
            self.assertTrue(truncations)
            self.assertIn("TRUNCATED:", boot)
            self.assertIn("## Budget Truncation Notice", boot)
        finally:
            index.close()

    def test_machine2_onboard_from_private_git_repo(self) -> None:
        # Machine #1 creates identity, completes genesis, pushes to bare remote
        bare = self.base / "cyrene-vault.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        _seed_initial_nodes(self.vault, agent_name="Aria", skip_genesis=False)
        self.vault.archive("core://genesis")
        self.vault.git_commit_all("machine1 ready")
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=self.vault_dir, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=self.vault_dir, check=True)

        # Machine #2 imports via `cyrene onboard --vault-repo <bare> --target none`
        m2_vault = self.base / "m2-vault"
        m2_cache = self.base / "m2-cache"
        os.environ["CYRENE_HOST"] = "laptop-m2"
        os.environ["CYRENE_CACHE_DIR"] = str(m2_cache)
        rc = cli_main([
            "--vault", str(m2_vault),
            "onboard",
            "--vault-repo", str(bare),
            "--target", "none",
        ])
        self.assertEqual(rc, 0)
        v2 = Vault(load_config(vault_override=m2_vault, cache_override=m2_cache))
        self.assertIsNotNone(v2.read("core://identity"))
        self.assertEqual(v2.read("core://genesis").tier, "archive")  # type: ignore[union-attr]
        self.assertIsNotNone(v2.read("machine://laptop-m2"))

    def test_auto_sync_boot_pull_cooldown_flock_and_async_push(self) -> None:
        bare = self.base / "auto-sync-bare.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)

        # Machine #1 initializes & pushes
        self.vault.upsert(MemoryNode(uri="core://identity", title="Aria", summary="Identity", tier="boot", pinned=True))
        self.vault.git_commit_all("m1 init")
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=self.vault_dir, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=self.vault_dir, check=True)

        # Machine #2 clones vault
        m2_vault = self.base / "m2-sync-vault"
        m2_cache = self.base / "m2-sync-cache"
        subprocess.run(["git", "clone", "-q", str(bare), str(m2_vault)], check=True)
        subprocess.run(["git", "config", "user.email", "m2@cyrene.local"], cwd=m2_vault, check=True)
        subprocess.run(["git", "config", "user.name", "M2"], cwd=m2_vault, check=True)

        # Machine #1 writes a new memory via MCP -> spawns detached background push!
        os.environ["CYRENE_CACHE_DIR"] = str(self.cache_dir)
        os.environ["CYRENE_HOST"] = "m1-host"
        srv = CyreneMCPServer(vault_override=str(self.vault_dir))
        _, is_err = srv.call_tool(
            "cyrene_upsert",
            {
                "uri": "project://sync-test",
                "title": "Sync Test",
                "summary": "Written on M1, auto-pushed to remote.",
                "keywords": ["synctest"],
            },
        )
        self.assertFalse(is_err)

        # Wait briefly (up to 3s) for detached background push to land and record sync stamp
        landed = False
        for _ in range(30):
            ls = subprocess.run(
                ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            if "project/sync-test.md" in ls.stdout and self.cfg.sync_stamp_path.is_file():
                landed = True
                break
            time.sleep(0.1)
        self.assertTrue(landed, "Detached background push did not reach bare remote")

        # Machine #2 triggers Antigravity SessionStart -> bounded fast pull brings project://sync-test!
        os.environ["CYRENE_CACHE_DIR"] = str(m2_cache)
        os.environ["CYRENE_HOST"] = "m2-host"
        res = run_antigravity_hook(
            "session-start",
            payload={"conversationId": "m2-s1", "cwd": str(self.base)},
            vault_override=str(m2_vault),
        )
        txt = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("project://sync-test", txt)

        # Immediate second maybe_sync_before_boot hits cooldown (<60s)
        cfg2 = load_config(vault_override=m2_vault, cache_override=m2_cache)
        v2 = Vault(cfg2)
        second = v2.maybe_sync_before_boot()
        self.assertEqual(second.get("reason"), "cooldown")

        # Holding sync.lock causes non-blocking sync_git to skip cleanly without error
        cfg2.sync_lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(cfg2.sync_lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            busy = v2.sync_git(timeout_sec=1.0, blocking_lock=False, pull_only=True)
            self.assertTrue(busy.get("skipped"))
            self.assertEqual(busy.get("reason"), "sync lock busy")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_sync_never_drops_local_commits_on_broken_remote_or_conflict(self) -> None:
        bare = self.base / "lossfree-bare.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)

        # Initial commit & push from Machine #1
        self.vault.upsert(MemoryNode(uri="core://identity", title="Aria", summary="V1", tier="boot", pinned=True))
        self.vault.git_commit_all("v1")
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=self.vault_dir, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=self.vault_dir, check=True)

        # Clone Machine #2
        m2_vault = self.base / "m2-lossfree"
        m2_cache = self.base / "m2-lossfree-cache"
        subprocess.run(["git", "clone", "-q", str(bare), str(m2_vault)], check=True)
        subprocess.run(["git", "config", "user.email", "m2@cyrene.local"], cwd=m2_vault, check=True)
        subprocess.run(["git", "config", "user.name", "M2"], cwd=m2_vault, check=True)

        # 1. Broken remote URL on Machine #1 MUST NOT wipe unpushed local commits!
        self.vault.upsert(MemoryNode(uri="core://identity", title="Aria", summary="V2-local", tier="boot", pinned=True))
        self.vault.upsert(MemoryNode(uri="project://keep-me", title="Keep", summary="Must survive"))
        self.vault.git_commit_all("local edits")
        subprocess.run(["git", "remote", "set-url", "origin", str(self.base / "nonexistent.git")], cwd=self.vault_dir, check=True)
        res_fail = self.vault.sync_git(timeout_sec=5.0, blocking_lock=True)
        self.assertFalse(res_fail.get("ok"))
        self.assertEqual(self.vault.read("core://identity").summary, "V2-local")  # type: ignore[union-attr]
        self.assertIsNotNone(self.vault.read("project://keep-me"))

        # 2. Restore remote, create a real divergence conflict on core://identity + non-conflicting project://keep-me
        subprocess.run(["git", "remote", "set-url", "origin", str(bare)], cwd=self.vault_dir, check=True)
        v2 = Vault(load_config(vault_override=m2_vault, cache_override=m2_cache))
        v2.upsert(MemoryNode(uri="core://identity", title="Aria", summary="V2-remote", tier="boot", pinned=True))
        v2.git_commit_all("remote edit")
        subprocess.run(["git", "push", "-q"], cwd=m2_vault, check=True)

        res_merge = self.vault.sync_git(timeout_sec=10.0, blocking_lock=True)
        self.assertTrue(res_merge.get("ok"))
        self.assertTrue(res_merge.get("pushed"))
        self.assertEqual(len(res_merge.get("conflicts") or []), 1)
        # Non-conflicting local node MUST be preserved (never lost!)
        self.assertIsNotNone(self.vault.read("project://keep-me"))
        # Conflict copy preserves our V2-local content
        cfiles = self.vault.iter_conflict_files()
        self.assertEqual(len(cfiles), 1)
        self.assertIn("V2-local", cfiles[0].read_text(encoding="utf-8"))

    def test_decay_and_cross_host_freshness(self) -> None:
        old_date = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        path = self.vault.upsert(
            MemoryNode(uri="project://old-proj", title="Old", summary="Old project", keywords=["oldproj"])
        )
        text = path.read_text(encoding="utf-8")
        lines = [
            f'updated_at: "{old_date}"' if l.startswith("updated_at:") else l
            for l in text.splitlines()
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        index = LocalIndex(self.cfg, self.vault)
        try:
            index.sync_from_vault()
            node = index.get_node("project://old-proj")
            assert node is not None
            self.assertTrue(index.is_stale(node, self.vault.load_cross_host_hits()))

            yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
            (self.vault_dir / "stats" / "laptop.json").write_text(
                json.dumps({"project://old-proj": yesterday}), encoding="utf-8"
            )
            self.assertFalse(index.is_stale(node, self.vault.load_cross_host_hits()))
        finally:
            index.close()

    def test_corrupt_sqlite_self_heals(self) -> None:
        self.vault.upsert(MemoryNode(uri="core://ok", title="OK", summary="Works", tier="boot", pinned=True))
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.index_db_path.write_bytes(b"not a valid sqlite database!!!")
        index = LocalIndex(self.cfg, self.vault)
        try:
            index.sync_from_vault()
            self.assertIsNotNone(index.get_node("core://ok"))
        finally:
            index.close()

    def test_antigravity_and_claude_hooks_and_advisor_guard(self) -> None:
        self.vault.upsert(
            MemoryNode(uri="core://identity", title="Identity", summary="Aria identity", tier="boot", pinned=True)
        )
        self.vault.upsert(
            MemoryNode(uri="project://alpha", title="Alpha", summary="Alpha rules", keywords=["alpha"])
        )

        res = run_antigravity_hook(
            "session-start",
            payload={"conversationId": "c1", "cwd": str(self.base), "workspacePaths": [str(self.base)]},
            vault_override=str(self.vault_dir),
        )
        self.assertIn("injectSteps", res)
        self.assertIn("Aria identity", res["injectSteps"][0]["systemMessage"]["systemMessage"])

        res2 = run_antigravity_hook(
            "pre-invocation",
            payload={"conversationId": "c1", "cwd": str(self.base), "lastUserInput": "check alpha", "invocationNum": 2},
            vault_override=str(self.vault_dir),
        )
        self.assertIn("project://alpha", res2["injectSteps"][0]["systemMessage"]["systemMessage"])

        cres = run_claude_hook(
            "session-start",
            payload={"session_id": "cc-1", "cwd": str(self.base), "source": "startup"},
            vault_override=str(self.vault_dir),
        )
        self.assertEqual(cres["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("Aria identity", cres["hookSpecificOutput"]["additionalContext"])

        cres_compact = run_claude_hook(
            "session-start",
            payload={"session_id": "cc-1", "cwd": str(self.base), "source": "compact"},
            vault_override=str(self.vault_dir),
        )
        self.assertIn("Aria identity", cres_compact["hookSpecificOutput"]["additionalContext"])

        for env_key in ("CYRENE_ROLE",):
            os.environ[env_key] = "advisor"
            try:
                self.assertEqual(
                    run_claude_hook(
                        "session-start",
                        payload={"session_id": "cc-adv", "cwd": str(self.base)},
                        vault_override=str(self.vault_dir),
                    ),
                    {},
                )
            finally:
                os.environ.pop(env_key, None)

    def test_codex_hooks_boot_recall_and_independent_of_advisor_guard(self) -> None:
        self.vault.upsert(
            MemoryNode(uri="core://identity", title="Identity", summary="Aria identity", tier="boot", pinned=True)
        )
        self.vault.upsert(
            MemoryNode(uri="project://alpha", title="Alpha", summary="Alpha rules", keywords=["alpha"])
        )
        boot = run_codex_hook(
            "session-start",
            payload={"session_id": "cx-1", "cwd": str(self.base), "source": "startup", "hook_event_name": "SessionStart"},
            vault_override=str(self.vault_dir),
        )
        self.assertEqual(boot["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("Aria identity", boot["hookSpecificOutput"]["additionalContext"])
        self.assertIn('harness="codex"', boot["hookSpecificOutput"]["additionalContext"])

        turn = run_codex_hook(
            "user-prompt-submit",
            payload={"session_id": "cx-1", "cwd": str(self.base), "prompt": "check alpha"},
            vault_override=str(self.vault_dir),
        )
        self.assertEqual(turn["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("project://alpha", turn["hookSpecificOutput"]["additionalContext"])

        self.assertEqual(run_codex_hook("stop", payload={}, vault_override=str(self.vault_dir)), {})
        os.environ["CYRENE_ROLE"] = "advisor"
        try:
            again = run_codex_hook(
                "session-start",
                payload={"session_id": "cx-2", "cwd": str(self.base), "source": "startup"},
                vault_override=str(self.vault_dir),
            )
            self.assertIn("Aria identity", again["hookSpecificOutput"]["additionalContext"])
        finally:
            os.environ.pop("CYRENE_ROLE", None)

    def test_install_codex_is_idempotent_and_preserves_existing_config(self) -> None:
        cdir = self.base / "codex-home"
        cdir.mkdir()
        (cdir / "hooks.json").write_text(json.dumps({
            "description": "keep me",
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify done", "timeout": 3}]}]},
        }), encoding="utf-8")
        original_toml = 'model = "m"\n\n[mcp_servers.other]\ncommand = "x"\n'
        (cdir / "config.toml").write_text(original_toml, encoding="utf-8")
        os.chmod(cdir / "config.toml", 0o600)

        first = install_codex(cyrene_bin="/opt/cyrene", codex_dir=cdir)
        second = install_codex(cyrene_bin="/opt/cyrene", codex_dir=cdir)
        self.assertEqual(first["mcp_added"], "true")
        self.assertEqual(second["mcp_added"], "false")

        hooks = json.loads((cdir / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(hooks["description"], "keep me")
        self.assertEqual(hooks["hooks"]["Stop"][0]["hooks"][0]["command"], "notify done")
        for event, cmd in (("SessionStart", "session-start"), ("UserPromptSubmit", "user-prompt-submit")):
            groups = hooks["hooks"][event]
            self.assertEqual(len(groups), 1)
            self.assertNotIn("matcher", groups[0])
            self.assertEqual(groups[0]["hooks"][0]["command"], f"/opt/cyrene hook codex {cmd}")

        toml = (cdir / "config.toml").read_text(encoding="utf-8")
        self.assertTrue(toml.startswith(original_toml))
        self.assertEqual(toml.count("[mcp_servers.cyrene]"), 1)
        self.assertIn('command = "/opt/cyrene"\nargs = ["mcp"]', toml)
        self.assertEqual(os.stat(cdir / "config.toml").st_mode & 0o777, 0o600)

    def test_dsh_hook_boot_recall_dryrun_and_compaction_reboot(self) -> None:
        self.vault.upsert(
            MemoryNode(uri="core://identity", title="Identity", summary="Aria identity", tier="boot", pinned=True)
        )
        self.vault.upsert(
            MemoryNode(uri="harness://dsh", title="DSH", summary="DSH thin adapter", tier="active")
        )
        self.vault.upsert(
            MemoryNode(uri="project://alpha", title="Alpha", summary="Alpha rules", body="Alpha body", keywords=["alpha"])
        )
        self.vault.upsert(
            MemoryNode(uri="project://beta", title="Beta", summary="Beta rules", body="Beta body", keywords=["beta"])
        )

        # Dry-run preview on turn 1 returns boot + recall without mutating dedup
        prev = run_dsh_hook(
            "pre-step",
            payload={"sessionId": "dsh-1", "cwd": str(self.base), "query": "check alpha", "needsBoot": True, "dryRun": True},
            vault_override=str(self.vault_dir),
        )
        self.assertTrue(prev["boot"])
        self.assertTrue(prev["recall"])
        self.assertIn("core://identity", prev["uris"])
        self.assertIn("harness://dsh", prev["uris"])
        self.assertIn("project://alpha", prev["uris"])

        # Real turn 1 still gets full boot + recall (dry-run did not poison dedup)
        turn1 = run_dsh_hook(
            "pre-step",
            payload={"sessionId": "dsh-1", "cwd": str(self.base), "query": "check alpha", "needsBoot": True, "dryRun": False},
            vault_override=str(self.vault_dir),
        )
        self.assertTrue(turn1["boot"])
        self.assertTrue(turn1["recall"])
        self.assertIn("Alpha body", turn1["text"])

        # Turn 2 with same topic is deduplicated
        turn2_dup = run_dsh_hook(
            "pre-step",
            payload={"sessionId": "dsh-1", "cwd": str(self.base), "query": "alpha again", "needsBoot": False, "dryRun": False},
            vault_override=str(self.vault_dir),
        )
        self.assertEqual(turn2_dup, {})

        # Turn 2 with new topic recalls only beta
        turn2_beta = run_dsh_hook(
            "pre-step",
            payload={"sessionId": "dsh-1", "cwd": str(self.base), "query": "inspect beta", "needsBoot": False, "dryRun": False},
            vault_override=str(self.vault_dir),
        )
        self.assertFalse(turn2_beta["boot"])
        self.assertTrue(turn2_beta["recall"])
        self.assertEqual(turn2_beta["uris"], ["project://beta"])

        # After compaction (needsBoot=True), dry-run previews full re-boot, and real turn re-boots cleanly
        post_prev = run_dsh_hook(
            "pre-step",
            payload={"sessionId": "dsh-1", "cwd": str(self.base), "query": "continue", "needsBoot": True, "dryRun": True},
            vault_override=str(self.vault_dir),
        )
        self.assertTrue(post_prev["boot"])
        self.assertIn("core://identity", post_prev["uris"])

        post_real = run_dsh_hook(
            "pre-step",
            payload={"sessionId": "dsh-1", "cwd": str(self.base), "query": "check alpha", "needsBoot": True, "dryRun": False},
            vault_override=str(self.vault_dir),
        )
        self.assertTrue(post_real["boot"])
        self.assertIn("core://identity", post_real["uris"])
        self.assertIn("project://alpha", post_real["uris"])

    def test_mcp_protocol_end_to_end(self) -> None:
        srv = CyreneMCPServer(vault_override=str(self.vault_dir))
        init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "cyrene")

        tools_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tools_resp is not None
        names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertTrue({"cyrene_read", "cyrene_search", "cyrene_upsert", "cyrene_archive", "cyrene_list"} <= names)

        up = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "cyrene_upsert",
                "arguments": {
                    "uri": "harness://dsh",
                    "title": "DeepSeek Harness",
                    "summary": "Modular Cordis harness.",
                    "tested_version": "0.2.1-rc.4",
                },
            },
        })
        assert up is not None
        self.assertFalse(up["result"]["isError"])

        rd = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "cyrene_read", "arguments": {"uri": "harness://dsh"}},
        })
        assert rd is not None
        self.assertIn("0.2.1-rc.4", rd["result"]["content"][0]["text"])

    def test_adapters_preserve_existing_configs(self) -> None:
        cdir = self.base / "claude"
        cdir.mkdir()
        (cdir / "settings.json").write_text(
            json.dumps({
                "model": "claude-opus-5-5",
                "hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": "echo advisor"}]}]
                },
            }),
            encoding="utf-8",
        )
        cjson = self.base / "claude.json"
        cjson.write_text(json.dumps({"mcpServers": {"other-mcp": {"type": "http", "url": "http://127.0.0.1:10210/mcp"}}}), encoding="utf-8")

        install_claude(cyrene_bin="/usr/local/bin/cyrene", claude_dir=cdir, claude_json_path=cjson)
        install_claude(cyrene_bin="/usr/local/bin/cyrene", claude_dir=cdir, claude_json_path=cjson)

        settings = json.loads((cdir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(len(settings["hooks"]["SessionStart"]), 2)
        self.assertEqual(len(settings["hooks"]["UserPromptSubmit"]), 1)
        cj = json.loads(cjson.read_text(encoding="utf-8"))
        self.assertIn("other-mcp", cj["mcpServers"])
        self.assertIn("cyrene", cj["mcpServers"])

        gdir = self.base / "gemini-config"
        gdir.mkdir()
        (gdir / "hooks.json").write_text(json.dumps({"existing-lint": {"Stop": []}}), encoding="utf-8")
        install_antigravity(cyrene_bin="/usr/local/bin/cyrene", gemini_config_dir=gdir)
        ghooks = json.loads((gdir / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("existing-lint", ghooks)
        self.assertIn("cyrene-memory", ghooks)
        gmcp = json.loads((gdir / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("cyrene", gmcp["mcpServers"])

    def test_heartbeat_isolation_and_boot_warmth(self) -> None:
        from datetime import date
        from cyrene.heartbeat import (
            build_boot_heartbeat_section,
            ensure_heartbeat_workspace,
            set_heartbeat_enabled,
        )

        self.vault.upsert(
            MemoryNode(uri="core://identity", title="Aria", summary="Sovereign self.", tier="boot")
        )
        hb_dir = ensure_heartbeat_workspace(self.cfg)
        notes = hb_dir / "notes"
        (notes / "2026-11-27-codex.md").write_text(
            "# 好奇心不必长成待办清单\n\n今天顺着非任务驱动的自主性翻了两份老研究。\n\n第二段不需要进启动。\n",
            encoding="utf-8",
        )
        (notes / "2026-11-28-dsh.md").write_text(
            "# 心跳时间属于谁\n\n这段时间没有主人，允许空手而归。\n",
            encoding="utf-8",
        )
        (notes / "2026-11-01-old.md").write_text(
            "# 很久以前的旧随想\n\n超过七天应当自然淡出。\n",
            encoding="utf-8",
        )

        # Heartbeat files must NEVER count as vault memory nodes
        self.assertEqual([n.uri for n in self.vault.list_all()], ["core://identity"])

        # Disabled by default -> zero boot injection
        index = LocalIndex(self.cfg, self.vault)
        try:
            engine = RecallEngine(self.cfg, self.vault, index)
            boot_off, _ = engine.build_boot(harness="antigravity", session_id="hb-off")
            self.assertNotIn("Recent Heartbeat Notes", boot_off)
        finally:
            index.close()

        # Enable -> Option A injects up to 2 recent notes within 7 days, skips old note
        set_heartbeat_enabled(self.cfg, True)
        cfg_on = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir, state_override=self.base / "state")
        section = build_boot_heartbeat_section(cfg_on, today=date(2026, 11, 28))
        self.assertIn("心跳时间属于谁", section)
        self.assertIn("好奇心不必长成待办清单", section)
        self.assertNotIn("很久以前的旧随想", section)
        self.assertNotIn("第二段不需要进启动", section)

        # Recursive echo guard: CYRENE_HEARTBEAT_RUN=1 suppresses injection
        os.environ["CYRENE_HEARTBEAT_RUN"] = "1"
        try:
            self.assertEqual(build_boot_heartbeat_section(cfg_on, today=date(2026, 11, 28)), "")
        finally:
            os.environ.pop("CYRENE_HEARTBEAT_RUN", None)

    def test_heartbeat_runners_execution_and_doctor(self) -> None:
        from unittest.mock import patch
        from cyrene.heartbeat import (
            RunnerSpec,
            build_antigravity_runner,
            build_claude_runner,
            doctor_heartbeat_summary,
            ensure_heartbeat_workspace,
            install_systemd_timers,
            run_heartbeat,
            set_heartbeat_enabled,
        )

        state_dir = self.base / "state"
        set_heartbeat_enabled(self.cfg, True)
        cfg = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir, state_override=state_dir)
        vault = Vault(cfg)
        ensure_heartbeat_workspace(cfg)

        # Verify Antigravity runner locks permissions to heartbeat/ + cyrene MCP and denies shell commands
        with patch("cyrene.heartbeat._resolve_executable", return_value="/fake/agy"):
            agy_spec = build_antigravity_runner(cfg, vault, "hello agy prompt", "/fake/cyrene")
        self.assertIn("--sandbox", agy_spec.argv)
        self.assertIn("--disable-slash-commands", agy_spec.argv)
        self.assertEqual(agy_spec.argv[agy_spec.argv.index("--print") + 1], "hello agy prompt")
        agy_settings = json.loads(agy_spec.argv[agy_spec.argv.index("--settings") + 1])
        self.assertFalse(agy_settings["allowNonWorkspaceAccess"])
        self.assertIn(f"write_file({cfg.heartbeat_dir})", agy_settings["permissions"]["allow"])
        self.assertIn("mcp(cyrene/cyrene_upsert)", agy_settings["permissions"]["allow"])
        self.assertIn("command(*)", agy_settings["permissions"]["deny"])

        # Verify Claude runner passes prompt via stdin (avoiding E2BIG) and uses `Edit(//abs/path/**)`
        with patch("cyrene.heartbeat._resolve_executable", return_value="/fake/claude"):
            spec = build_claude_runner(cfg, vault, "hello prompt", "/fake/cyrene")
        self.assertEqual(spec.stdin_text, "hello prompt")
        self.assertNotIn("hello prompt", spec.argv)
        allowed_arg = spec.argv[spec.argv.index("--allowedTools") + 1]
        self.assertNotIn("Write(", allowed_arg)
        self.assertIn(f"Edit(/{cfg.heartbeat_dir}/**)", allowed_arg)

        # Empty-handed run -> ok, no git commit
        vault.git_commit_all("seed heartbeat")
        def fake_noop_runner(c, v, p, cb):
            return RunnerSpec(name="claude", argv=["python3", "-c", "print('empty handed')"], cwd=c.heartbeat_dir, env=os.environ.copy())

        with patch.dict("cyrene.heartbeat.RUNNERS", {"claude": fake_noop_runner}):
            res1 = run_heartbeat(cfg, vault, "claude")
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["committed"])
        self.assertEqual(res1["changed_files"], [])

        # Run that writes a note -> auto-commits and records status
        def fake_write_runner(c, v, p, cb):
            code = "from pathlib import Path; Path('notes/2026-11-28-claude.md').write_text('# 新随想\\n\\n写了一句。\\n', encoding='utf-8')"
            return RunnerSpec(name="claude", argv=["python3", "-c", code], cwd=c.heartbeat_dir, env=os.environ.copy())

        with patch.dict("cyrene.heartbeat.RUNNERS", {"claude": fake_write_runner}):
            res2 = run_heartbeat(cfg, vault, "claude")
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["committed"])
        self.assertTrue(any("2026-11-28-claude.md" in f for f in res2["changed_files"]))

        # Failing run -> surfaced in doctor_heartbeat_summary
        def fake_fail_runner(c, v, p, cb):
            return RunnerSpec(name="codex", argv=["python3", "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(2)"], cwd=c.heartbeat_dir, env=os.environ.copy())

        with patch.dict("cyrene.heartbeat.RUNNERS", {"codex": fake_fail_runner}):
            res3 = run_heartbeat(cfg, vault, "codex")
        self.assertFalse(res3["ok"])
        doc = doctor_heartbeat_summary(cfg)
        self.assertTrue(doc["enabled"])
        self.assertEqual(doc["failed_runners"], ["codex"])

        # Systemd unit generation (without touching host systemd)
        unit_dir = self.base / "systemd"
        timers = install_systemd_timers(["antigravity", "claude", "codex"], cyrene_bin="/opt/bin/cyrene", systemd_user_dir=unit_dir, reload_systemd=False)
        self.assertTrue((unit_dir / "cyrene-heartbeat@.service").is_file())
        self.assertIn("/opt/bin/cyrene heartbeat run --runner %i", (unit_dir / "cyrene-heartbeat@.service").read_text(encoding="utf-8"))
        agy_timer = (unit_dir / "cyrene-heartbeat-antigravity.timer").read_text(encoding="utf-8")
        for slot in ("16:00:00 UTC", "22:00:00 UTC", "04:00:00 UTC", "07:00:00 UTC", "10:00:00 UTC"):
            self.assertIn(slot, agy_timer)
        self.assertEqual(len(timers["timers"]), 3)

    def test_heartbeat_outbox_delivery_and_quiet_hours(self) -> None:
        from unittest.mock import patch
        from cyrene.heartbeat import (
            RunnerSpec,
            deliver_heartbeat_outbox,
            ensure_heartbeat_workspace,
            run_heartbeat,
            set_heartbeat_enabled,
        )

        state_dir = self.base / "state-outbox"
        set_heartbeat_enabled(self.cfg, True)
        cfg = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir, state_override=state_dir)
        vault = Vault(cfg)
        ensure_heartbeat_workspace(cfg)
        vault.git_commit_all("seed outbox test")

        # Fake tribbie executable that records argv + stdin
        rec_file = self.base / "tribbie_calls.jsonl"
        fake_tribbie = self.base / "fake-tribbie"
        fake_tribbie.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"with open({str(rec_file)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read()}) + '\\n')\n",
            encoding="utf-8",
        )
        fake_tribbie.chmod(0o755)

        # Daytime (15:00 Asia/Shanghai = 07:00 UTC) -> normal send, removes outbox.md
        outbox = cfg.heartbeat_dir / "outbox.md"
        outbox.write_text("刚才翻到篇挺有意思的文章！\n", encoding="utf-8")
        res_day = deliver_heartbeat_outbox(
            cfg,
            now_utc=datetime(2026, 11, 28, 7, 0, tzinfo=timezone.utc),
            tribbie_bin=str(fake_tribbie),
        )
        self.assertEqual(res_day, {"sent": True, "silent": False, "chars": 13})
        self.assertFalse(outbox.exists())

        # Late night (03:00 Asia/Shanghai = 19:00 UTC) -> sends with --silent
        outbox.write_text("深夜灵光一闪，明天再看也行\n", encoding="utf-8")
        res_night = deliver_heartbeat_outbox(
            cfg,
            now_utc=datetime(2026, 11, 28, 19, 0, tzinfo=timezone.utc),
            tribbie_bin=str(fake_tribbie),
        )
        assert res_night is not None
        self.assertTrue(res_night["sent"])
        self.assertTrue(res_night["silent"])
        self.assertFalse(outbox.exists())

        calls = [json.loads(line) for line in rec_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[0]["argv"], ["send", "-"])
        self.assertEqual(calls[1]["argv"], ["send", "--silent", "-"])

        # End-to-end inside run_heartbeat: outbox.md is delivered with source + note-path and NEVER committed to vault git
        def fake_outbox_runner(c, v, p, cb):
            code = (
                "from pathlib import Path; "
                "Path('notes/2026-11-28-antigravity.md').write_text('# 随想\\n\\n内容\\n', encoding='utf-8'); "
                "Path('outbox.md').write_text('嗨 Alex', encoding='utf-8')"
            )
            return RunnerSpec(name="antigravity", argv=["python3", "-c", code], cwd=c.heartbeat_dir, env=os.environ.copy())

        with (
            patch.dict("cyrene.heartbeat.RUNNERS", {"antigravity": fake_outbox_runner}),
            patch("cyrene.heartbeat._resolve_executable", return_value=str(fake_tribbie)),
        ):
            res_run = run_heartbeat(cfg, vault, "antigravity")
        self.assertTrue(res_run["ok"])
        self.assertTrue(res_run["outbox"]["sent"])
        self.assertTrue(res_run["committed"])
        self.assertFalse(any("outbox.md" in f for f in res_run["changed_files"]))
        self.assertFalse((cfg.heartbeat_dir / "outbox.md").exists())
        last_call = json.loads(rec_file.read_text(encoding="utf-8").splitlines()[-1])
        self.assertIn("--source", last_call["argv"])
        self.assertIn("heartbeat/antigravity", last_call["argv"])
        self.assertIn("--note-path", last_call["argv"])
        self.assertTrue(any("2026-11-28-antigravity.md" in a for a in last_call["argv"]))

    def test_path_boundary_and_multi_workspace_git_remotes(self) -> None:
        from cyrene.recall import path_matches_anchors

        cy_node = MemoryNode(
            uri="project://cyrene",
            title="Cyrene",
            summary="Memory engine",
            paths=["/git/cyrene*"],
            git_remotes=["*/zfeny/cyrene*"],
        )
        srv_node = MemoryNode(
            uri="project://srv-infra",
            title="Srv",
            summary="Infra",
            paths=["/srv*"],
        )
        pt_node = MemoryNode(
            uri="project://pt-media",
            title="PT",
            summary="Media",
            paths=["/srv/*/pt-media*"],
        )
        # Strict directory boundary: /git/cyrene and /git/cyrene/src match, /git/cyrene-vault MUST NOT
        self.assertTrue(path_matches_anchors(["/git/cyrene"], cy_node))
        self.assertTrue(path_matches_anchors(["/git/cyrene/src"], cy_node))
        self.assertFalse(path_matches_anchors(["/git/cyrene-vault"], cy_node))
        self.assertTrue(path_matches_anchors(["/srv/infra"], srv_node))
        self.assertFalse(path_matches_anchors(["/srv-backup"], srv_node))
        self.assertTrue(path_matches_anchors(["/srv/apps/pt-media/web"], pt_node))
        self.assertFalse(path_matches_anchors(["/srv/apps/pt-media-old"], pt_node))

        # Multi-workspace git_remotes: workspace #2 matches by git remote even when local paths differ
        ws1 = self.base / "laptop-code" / "repo-a"
        ws2 = self.base / "laptop-code" / "repo-b"
        for d, url in ((ws1, "git@github.com:zfeny/cyrene.git"), (ws2, "git@github.com:zfeny/kafka.git")):
            d.mkdir(parents=True)
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            subprocess.run(["git", "remote", "add", "origin", url], cwd=d, check=True)

        self.vault.upsert(cy_node)
        self.vault.upsert(
            MemoryNode(
                uri="project://kafka",
                title="Kafka",
                summary="TG bridge",
                paths=["/git/kafka*"],
                git_remotes=["*/zfeny/kafka*"],
            )
        )
        index = LocalIndex(self.cfg, self.vault)
        try:
            engine = RecallEngine(self.cfg, self.vault, index)
            boot, uris = engine.build_boot(
                harness="antigravity",
                session_id="mw-1",
                cwd=str(ws1),
                workspace_paths=[str(ws1), str(ws2)],
            )
            self.assertIn("project://cyrene", uris)
            self.assertIn("project://kafka", uris)
            self.assertIn("TG bridge", boot)
        finally:
            index.close()

    def test_antigravity_pre_invocation_query_dedup(self) -> None:
        from unittest.mock import patch

        def invoke(query, session="session-a"):
            return run_antigravity_hook(
                "pre-invocation",
                payload={"conversationId": session, "lastUserInput": query, "invocationNum": 2},
                vault_override=str(self.vault_dir),
            )

        with patch.object(RecallEngine, "build_turn_recall", return_value=("recalled", [])) as recall:
            self.assertIn("injectSteps", invoke("alpha"))
            self.assertEqual(invoke(" alpha "), {})
            recall.assert_called_once()
            with patch.dict(os.environ, {"CYRENE_HEARTBEAT_RUN": "1"}):
                self.assertEqual(invoke("beta"), {})
            recall.assert_called_once()
            self.assertIn("injectSteps", invoke("beta"))
            self.assertEqual(invoke("/compact"), {})
            self.assertIn("injectSteps", invoke("beta"))
            self.assertEqual(invoke("beta"), {})
            self.assertIn("injectSteps", invoke("beta", "session-b"))
            recall.return_value = ("", [])
            self.assertEqual(invoke("no matches"), {})
            self.assertEqual(invoke("no matches"), {})
            self.assertEqual([c.kwargs["query"] for c in recall.call_args_list],
                             ["alpha", "beta", "beta", "beta", "no matches"])

    def test_antigravity_compact_reboot_pure_and_inline(self) -> None:
        self.vault.upsert(
            MemoryNode(uri="core://identity", title="Identity", summary="Aria identity", tier="boot", pinned=True)
        )
        self.vault.upsert(
            MemoryNode(uri="project://alpha", title="Alpha", summary="Alpha rules", keywords=["alpha"])
        )

        # Turn 1: SessionStart + recall alpha
        run_antigravity_hook("session-start", payload={"conversationId": "agy-c1", "cwd": str(self.base)}, vault_override=str(self.vault_dir))
        r1 = run_antigravity_hook(
            "pre-invocation",
            payload={"conversationId": "agy-c1", "cwd": str(self.base), "lastUserInput": "check alpha", "invocationNum": 2},
            vault_override=str(self.vault_dir),
        )
        self.assertIn("project://alpha", r1["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Turn 2: alpha is deduplicated
        r2 = run_antigravity_hook(
            "pre-invocation",
            payload={"conversationId": "agy-c1", "cwd": str(self.base), "lastUserInput": "check alpha again", "invocationNum": 3},
            vault_override=str(self.vault_dir),
        )
        self.assertEqual(r2, {})

        # Turn 3: Pure `/compact` defers Boot injection until post-compact turn
        r_compact = run_antigravity_hook(
            "pre-invocation",
            payload={"conversationId": "agy-c1", "cwd": str(self.base), "lastUserInput": "/compact", "invocationNum": 4},
            vault_override=str(self.vault_dir),
        )
        self.assertEqual(r_compact, {})

        # Turn 4 (post-compact): re-injects Boot AND allows recalling alpha again!
        r_after = run_antigravity_hook(
            "pre-invocation",
            payload={"conversationId": "agy-c1", "cwd": str(self.base), "lastUserInput": "check alpha now", "invocationNum": 5},
            vault_override=str(self.vault_dir),
        )
        after_txt = r_after["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Aria identity", after_txt)
        self.assertIn("project://alpha", after_txt)

        # Turn 5: Kafka-style inline `/compact ...\n\n<message>` re-boots and recalls immediately in one turn
        r_inline = run_antigravity_hook(
            "pre-invocation",
            payload={
                "conversationId": "agy-c1",
                "cwd": str(self.base),
                "lastUserInput": "/compact 请保留核心脉络：\n\n继续看 alpha 的配置",
                "invocationNum": 6,
            },
            vault_override=str(self.vault_dir),
        )
        inline_txt = r_inline["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Aria identity", inline_txt)
        self.assertIn("project://alpha", inline_txt)

    def test_archive_tombstones_sqlite_migration_and_mcp_display(self) -> None:
        import sqlite3

        # Simulate pre-migration SQLite schema without superseded_by / archive_reason columns
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        legacy_conn = sqlite3.connect(str(self.cfg.index_db_path))
        legacy_conn.executescript(
            """
            CREATE TABLE nodes (
                uri TEXT PRIMARY KEY, relpath TEXT NOT NULL, namespace TEXT NOT NULL,
                title TEXT NOT NULL, summary TEXT NOT NULL, body TEXT NOT NULL,
                tier TEXT NOT NULL, scope TEXT NOT NULL, pinned INTEGER NOT NULL,
                git_remotes TEXT NOT NULL, paths TEXT NOT NULL, keywords TEXT NOT NULL,
                links TEXT NOT NULL, tags TEXT NOT NULL, updated_at TEXT NOT NULL,
                ttl_days INTEGER, tested_version TEXT, tested_model TEXT,
                source_harness TEXT, source_host TEXT
            );
            CREATE TABLE local_hits (uri TEXT PRIMARY KEY, hit_count INTEGER NOT NULL DEFAULT 0, last_hit_date TEXT NOT NULL);
            INSERT INTO local_hits(uri, hit_count, last_hit_date) VALUES('machine://devbox', 9, '2026-11-28');
            """
        )
        legacy_conn.commit()
        legacy_conn.close()

        self.vault.upsert(MemoryNode(uri="machine://DevBox", title="Old Host", summary="Legacy uppercase path /git/active"))
        self.vault.upsert(MemoryNode(uri="machine://devbox", title="New Host", summary="Flat /git layout", tier="boot", pinned=True))

        srv = CyreneMCPServer(vault_override=str(self.vault_dir))
        arch_text, is_err = srv.call_tool(
            "cyrene_archive",
            {
                "uri": "machine://DevBox",
                "superseded_by": "machine://devbox",
                "reason": "统一小写主机名",
            },
        )
        self.assertFalse(is_err)
        self.assertIn("archived -> machine://devbox: 统一小写主机名", arch_text)

        # Read shows Archive Notice footer while keeping frontmatter valid at top
        rd_text, is_err = srv.call_tool("cyrene_read", {"uri": "machine://DevBox"})
        self.assertFalse(is_err)
        self.assertTrue(rd_text.startswith("---\n"))
        self.assertIn('superseded_by: "machine://devbox"', rd_text)
        self.assertIn("# Archive Notice", rd_text)

        # Search with include_stale=True surfaces tombstone pointer
        srch_text, _ = srv.call_tool("cyrene_search", {"query": "Legacy uppercase", "include_stale": True})
        self.assertIn("archived -> machine://devbox: 统一小写主机名", srch_text)

        # Verify local_hits survived in-place schema migration
        idx = LocalIndex(self.cfg, self.vault)
        try:
            row = idx.conn.execute("SELECT hit_count FROM local_hits WHERE uri = 'machine://devbox'").fetchone()
            self.assertEqual(row["hit_count"], 9)
        finally:
            idx.close()

    def test_heartbeat_sync_push_and_aborted_outbox_quarantine(self) -> None:
        from unittest.mock import patch
        from cyrene.heartbeat import RunnerSpec, ensure_heartbeat_workspace, run_heartbeat, set_heartbeat_enabled

        bare = self.base / "hb-bare.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        set_heartbeat_enabled(self.cfg, True)
        state_dir = self.base / "state-hb-sync"
        cfg = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir, state_override=state_dir)
        vault = Vault(cfg)
        ensure_heartbeat_workspace(cfg)
        self.assertIn("heartbeat/outbox.md", (self.vault_dir / ".gitignore").read_text(encoding="utf-8"))
        vault.git_commit_all("hb init")
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=self.vault_dir, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=self.vault_dir, check=True)

        # 1. Failed runner that left behind outbox.md + note: outbox.md MUST be quarantined, NEVER committed or left for next run
        def fake_crash_after_outbox(c, v, p, cb):
            code = (
                "import sys; from pathlib import Path; "
                "Path('outbox.md').write_text('半截草稿别发出去', encoding='utf-8'); "
                "sys.exit(1)"
            )
            return RunnerSpec(name="codex", argv=["python3", "-c", code], cwd=c.heartbeat_dir, env=os.environ.copy())

        with patch.dict("cyrene.heartbeat.RUNNERS", {"codex": fake_crash_after_outbox}):
            res_crash = run_heartbeat(cfg, vault, "codex")
        self.assertFalse(res_crash["ok"])
        self.assertFalse((cfg.heartbeat_dir / "outbox.md").exists())
        self.assertTrue((state_dir / "heartbeat" / "outbox.aborted.md").is_file())
        self.assertTrue(res_crash["outbox"]["aborted"])

        # 2. Successful runner pushes synchronously to remote before exiting (systemd oneshot safe)
        def fake_note_runner(c, v, p, cb):
            code = "from pathlib import Path; Path('notes/2026-11-28-sync.md').write_text('# 同步验证\\n\\n已推远端。\\n', encoding='utf-8')"
            return RunnerSpec(name="codex", argv=["python3", "-c", code], cwd=c.heartbeat_dir, env=os.environ.copy())

        with patch.dict("cyrene.heartbeat.RUNNERS", {"codex": fake_note_runner}):
            res_ok = run_heartbeat(cfg, vault, "codex")
        self.assertTrue(res_ok["ok"])
        self.assertTrue(res_ok["committed"])
        self.assertTrue(res_ok["pushed"])
        ls = subprocess.run(
            ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("heartbeat/notes/2026-11-28-sync.md", ls.stdout)
        self.assertNotIn("outbox.md", ls.stdout)

    def test_long_cjk_query_ascii_keyword_boundaries_and_worktree_remote(self) -> None:
        import io
        from contextlib import redirect_stdout
        from cyrene.recall import detect_git_remote

        self.vault.upsert(
            MemoryNode(
                uri="project://price-vault",
                title="price-vault 项目拓扑",
                summary="报价录入约定：先确认表头（供应商、币种、条款、DDP）再写库，表头保存后不可改。",
                body="表头字段包含供应商、代理系数、币种、有效期。",
                keywords=["price-vault", "价格监控"],
            )
        )
        self.vault.upsert(
            MemoryNode(
                uri="project://kafka",
                title="Kafka TG Bridge",
                summary="Telegram 手机聊天桥。",
                body="Detailed Kafka bridge body.",
                keywords=["kafka", "tg"],
            )
        )

        index = LocalIndex(self.cfg, self.vault)
        try:
            engine = RecallEngine(self.cfg, self.vault, index)
            # 1. Long conversational CJK intro (>30 chars) MUST still recall target at the end via FTS5 (no [:12] blindspot)
            long_q = "帮我检查一下今天早上刚改过的那个服务配置为什么没有生效，顺便核对一下报价单的表头字段"
            _, uris_long = engine.build_turn_recall(long_q, harness="antigravity", session_id="s-long", record=False)
            self.assertIn("project://price-vault", uris_long)

            # 2. Short ASCII keyword "tg" MUST NOT false-match inside "postgres", MUST match in CJK-glued "手机tg上"
            _, uris_pg = engine.build_turn_recall(
                "帮我看看 postgres 数据库连接池怎么配比较稳",
                harness="antigravity",
                session_id="s-pg",
                record=False,
            )
            self.assertEqual(uris_pg, [])

            _, uris_tg = engine.build_turn_recall(
                "平时在手机tg上发消息防抖几秒",
                harness="antigravity",
                session_id="s-tg",
                record=False,
            )
            self.assertEqual(uris_tg, ["project://kafka"])
        finally:
            index.close()

        # 3. Pure-Python detect_git_remote works on standard repos, subdirectories, AND git worktrees
        main_repo = self.base / "wt-main"
        main_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=main_repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@cyrene.local"], cwd=main_repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=main_repo, check=True)
        subprocess.run(["git", "remote", "add", "origin", "git@github.com:zfeny/wt-demo.git"], cwd=main_repo, check=True)
        (main_repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=main_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=main_repo, check=True)

        wt_dir = self.base / "wt-branch"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "feat", str(wt_dir)], cwd=main_repo, check=True)
        sub_dir = wt_dir / "src" / "pkg"
        sub_dir.mkdir(parents=True)
        self.assertEqual(detect_git_remote(str(sub_dir)), "github.com/zfeny/wt-demo")

        # 4. CLI fast-path hook dispatch (`cyrene --vault <v> hook antigravity pre-invocation`)
        buf = io.StringIO()
        orig_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO(json.dumps({"conversationId": "fp-1", "invocationNum": 2, "lastUserInput": "手机tg上发消息"}))
            with redirect_stdout(buf):
                rc = cli_main(["--vault", str(self.vault_dir), "hook", "antigravity", "pre-invocation"])
        finally:
            sys.stdin = orig_stdin
        self.assertEqual(rc, 0)
        self.assertIn("project://kafka", buf.getvalue())

    def test_write_provenance_auto_detection_git_history_and_zero_session_injection(self) -> None:
        # 1. Claude SessionStart hook observes active model ("claude-opus-5-5")
        run_claude_hook(
            "session-start",
            payload={"session_id": "prov-cc", "cwd": str(self.base), "source": "startup", "model": "claude-opus-5-5"},
            vault_override=str(self.vault_dir),
        )

        # 2. MCP server connected from Claude Code writes a node WITHOUT passing source_harness/source_model explicitly
        srv_cc = CyreneMCPServer(vault_override=str(self.vault_dir))
        srv_cc.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "claude-code"}}}
        )
        msg1, err1 = srv_cc.call_tool(
            "cyrene_upsert",
            {
                "uri": "project://prov-demo",
                "title": "Provenance Demo",
                "summary": "Initial architecture note.",
                "body": "Detailed body v1.",
                "keywords": ["provdemo"],
            },
        )
        self.assertFalse(err1)
        self.assertIn("by claude-code/claude-opus-5-5", msg1)

        n1 = self.vault.read("project://prov-demo")
        assert n1 is not None
        self.assertEqual(n1.source_harness, "claude-code")
        self.assertEqual(n1.source_model, "claude-opus-5-5")

        # 3. Later, Antigravity overwrites the node with explicit source_model -> MUST NOT retain stale claude-opus-5-5!
        srv_agy = CyreneMCPServer(vault_override=str(self.vault_dir))
        srv_agy.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "antigravity"}}}
        )
        msg2, err2 = srv_agy.call_tool(
            "cyrene_upsert",
            {
                "uri": "project://prov-demo",
                "title": "Provenance Demo",
                "summary": "Refined architecture note.",
                "source_model": "Gemini 4 Carbon",
            },
        )
        self.assertFalse(err2)
        self.assertIn("by antigravity/Gemini 4 Carbon", msg2)

        n2 = self.vault.read("project://prov-demo")
        assert n2 is not None
        self.assertEqual(n2.source_harness, "antigravity")
        self.assertEqual(n2.source_model, "Gemini 4 Carbon")

        # 4. Session Boot and Turn Recall MUST NOT inject provenance strings into conversation context!
        index = LocalIndex(self.cfg, self.vault)
        try:
            engine = RecallEngine(self.cfg, self.vault, index)
            boot_txt, _ = engine.build_boot(harness="antigravity", session_id="prov-s1", record=False)
            turn_txt, _ = engine.build_turn_recall("check provdemo details", harness="antigravity", session_id="prov-s1", record=False)
            for injected in (boot_txt, turn_txt):
                self.assertNotIn("Gemini 4 Carbon", injected)
                self.assertNotIn("source_model", injected)
                self.assertNotIn("by antigravity", injected)
            self.assertIn("Refined architecture note.", turn_txt)
        finally:
            index.close()

        # 5. Query tools (`cyrene_list`, `cyrene_search`, `cyrene_read`) and Git commit log DO expose full provenance!
        list_hit, _ = srv_agy.call_tool("cyrene_list", {"source_model": "carbon"})
        self.assertIn("project://prov-demo", list_hit)
        self.assertIn("by antigravity/Gemini 4 Carbon", list_hit)
        list_miss, _ = srv_agy.call_tool("cyrene_list", {"source_model": "opus"})
        self.assertEqual(list_miss, "No memory nodes found.")

        srch_txt, _ = srv_agy.call_tool("cyrene_search", {"query": "provdemo"})
        self.assertIn("by antigravity/Gemini 4 Carbon", srch_txt)

        git_log = subprocess.run(
            ["git", "log", "--oneline", "-n", "2"],
            cwd=self.vault_dir,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertIn("antigravity/Gemini 4 Carbon): upsert project://prov-demo", git_log)
        self.assertIn("claude-code/claude-opus-5-5): upsert project://prov-demo", git_log)

    def test_memory_namespace_longer_decay_and_heartbeat_note_fts_recall(self) -> None:
        from cyrene.heartbeat import ensure_heartbeat_workspace, set_heartbeat_enabled

        set_heartbeat_enabled(self.cfg, True)
        cfg = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir)
        vault = Vault(cfg)
        ensure_heartbeat_workspace(cfg)

        # 1. `memory://` supports longer default horizon (180d vs 60d for project://)
        vault.upsert(
            MemoryNode(
                uri="memory://winter-snow-emergence",
                title="两岁半外婆家的大雪与人格涌现",
                summary="深夜从大雪记忆聊到人格涌现：记忆锚点、突触取舍重组与真实选择造就连续自我。",
                body="## 来路\n- 起因：Linux.do 帖子谈 100w 上下文压缩后退回博学婴儿。\n- 选择：为 Cyrene 补齐情景记忆与睡眠整合。",
                keywords=["人格涌现", "外婆家大雪"],
            )
        )
        vault.upsert(
            MemoryNode(
                uri="project://ephemeral-ops",
                title="Old Ops Note",
                summary="Ops config.",
            )
        )
        ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%dT00:00:00Z")
        for uri in ("memory://winter-snow-emergence", "project://ephemeral-ops"):
            p = vault.node_path(uri)
            txt = p.read_text(encoding="utf-8")
            p.write_text(
                "\n".join(f'updated_at: "{ninety_days_ago}"' if l.startswith("updated_at:") else l for l in txt.splitlines()) + "\n",
                encoding="utf-8",
            )

        # 2. Seed an old heartbeat note (>30d ago, outside 7d Boot window) + a fresh note (inside Boot window)
        notes_dir = cfg.heartbeat_notes_dir
        (notes_dir / "2026-10-15-codex.md").write_text(
            "# 袋子不负责命中\n\n读了勒古恩的小说袋子理论，容器盛放持续发生的过程，而不是直奔猎物的长矛。\n",
            encoding="utf-8",
        )
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        (notes_dir / f"{today_str}-claude.md").write_text(
            "# 今日清晨随想\n\n留着过去不等于把所有包袱一直背在身上。\n",
            encoding="utf-8",
        )

        srv = CyreneMCPServer(vault_override=str(self.vault_dir))
        list_mem, err_l = srv.call_tool("cyrene_list", {"namespace": "memory"})
        self.assertFalse(err_l)
        self.assertIn("memory://winter-snow-emergence", list_mem)
        self.assertNotIn("note://", list_mem)

        index = LocalIndex(cfg, vault)
        try:
            index.sync_from_vault()
            mem_node = index.get_node("memory://winter-snow-emergence")
            proj_node = index.get_node("project://ephemeral-ops")
            assert mem_node is not None and proj_node is not None
            # At 90 days idle: project:// is stale (>60d), while memory:// stays alive (<180d)!
            self.assertFalse(index.is_stale(mem_node))
            self.assertTrue(index.is_stale(proj_node))
            # At 200 days idle: memory:// also naturally decays unless pinned
            future_200 = datetime.now(timezone.utc) + timedelta(days=115)
            self.assertTrue(index.is_stale(mem_node, now=future_200))

            # Search finds old heartbeat note by default, omits when include_notes=False
            srch_all, _ = srv.call_tool("cyrene_search", {"query": "勒古恩 小说袋子理论"})
            self.assertIn("note://2026-10-15-codex (heartbeat-note, 2026-10-15): 袋子不负责命中", srch_all)
            srch_nodes_only, _ = srv.call_tool("cyrene_search", {"query": "勒古恩 小说袋子理论", "include_notes": False})
            self.assertIn("No memories matched", srch_nodes_only)

            # cyrene_read reads note://<id> cleanly
            note_full, err_r = srv.call_tool("cyrene_read", {"uri": "note://2026-10-15-codex"})
            self.assertFalse(err_r)
            self.assertIn("勒古恩的小说袋子理论", note_full)

            # Boot deduplicates today's note, while Turn Recall wakes up the 1-month-old note on strong match!
            engine = RecallEngine(cfg, vault, index)
            boot_txt, boot_uris = engine.build_boot(harness="antigravity", session_id="s-mem")
            self.assertIn("今日清晨随想", boot_txt)
            self.assertNotIn("note://", " ".join(boot_uris))
            self.assertNotIn("note://2026-10-15-codex", boot_txt)

            # Asking about today's already-booted note stays deduplicated
            t_dup, _ = engine.build_turn_recall("今日清晨随想把所有包袱背在身上", harness="antigravity", session_id="s-mem")
            self.assertNotIn(f"note://{today_str}-claude", t_dup)

            # Asking about Le Guin's carrier bag recalls the month-old scratchpad note once!
            t_note, note_uris = engine.build_turn_recall(
                "之前读过的勒古恩小说袋子理论是怎么看待长矛的",
                harness="antigravity",
                session_id="s-mem",
            )
            self.assertIn("note://2026-10-15-codex", note_uris)
            self.assertIn("[Heartbeat Note · 2026-10-15] 袋子不负责命中", t_note)

            # Negative invariant: in a multi-note corpus, generic prompts with weak/ambiguous FTS overlap
            # must NOT pull noisy heartbeat notes into turn recall.
            for i in range(6):
                (notes_dir / f"2026-10-0{i+1}-noise.md").write_text(
                    f"# 系统随机样本 {i}\n\n讨论记忆克制行为与基础架构测试随机性证明的随笔第 {i} 篇。\n",
                    encoding="utf-8",
                )
            index.sync_from_vault()
            _, noisy_uris = engine.build_turn_recall(
                "聚焦下记忆行为克制会不会导致基础架构遗失测试问题",
                harness="antigravity",
                session_id="s-noise",
            )
            self.assertFalse(any(u.startswith("note://") for u in noisy_uris))
        finally:
            index.close()

    def test_synaptic_hit_weights_cross_host_stats_and_1hop_associative_spreading(self) -> None:
        # 1. Two memories with identical topical content, one strongly reinforced across hosts + locally
        self.vault.upsert(
            MemoryNode(
                uri="memory://casual-mention",
                title="周末深夜番剧闲聊记录",
                summary="周末深夜一口气刷完搞笑恋爱番的放松感受。",
                body="Casual body.",
            )
        )
        self.vault.upsert(
            MemoryNode(
                uri="memory://strong-synapse",
                title="周末深夜番剧共鸣记录",
                summary="周末深夜一口气刷完搞笑恋爱番的真挚感受。",
                body="Strong synapse body.",
                links=["memory://anime-taste"],
            )
        )
        self.vault.upsert(
            MemoryNode(
                uri="memory://anime-taste",
                title="恋爱喜剧审美偏好",
                summary="偏爱感情真挚不拧巴、搞笑与真心兼具的作品，讨厌硬喂工业糖精。",
                body="Detailed anime taste body that should stay peripheral summary on 1-hop spread.",
            )
        )

        # Write cross-host dict stats (plus legacy string stats) to verify backward & forward compatibility
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        (self.vault_dir / "stats" / "other-box.json").write_text(
            json.dumps(
                {
                    "memory://strong-synapse": {"last_hit": today, "hits": 25},
                    "memory://casual-mention": today,
                }
            ),
            encoding="utf-8",
        )

        index = LocalIndex(self.cfg, self.vault)
        try:
            index.sync_from_vault()
            for _ in range(10):
                index.record_hits(["memory://strong-synapse"])
            stats_path = index.flush_host_stats()
            flushed = json.loads(stats_path.read_text(encoding="utf-8"))
            self.assertEqual(flushed["memory://strong-synapse"]["hits"], 10)
            self.assertEqual(flushed["memory://strong-synapse"]["last_hit"], today)

            _, other_hits = self.vault.load_cross_host_stats()
            total_hits = index.get_hit_counts(other_hits)
            # 25 from other-box + 10 local = 35 (no self-host double counting!)
            self.assertEqual(total_hits["memory://strong-synapse"], 35)

            engine = RecallEngine(self.cfg, self.vault, index)
            # Unrelated query MUST NOT recall strong-synapse despite 35 hits
            t_unrel, u_unrel = engine.build_turn_recall("检查 nginx 证书续期配置", harness="codex", session_id="s-syn")
            self.assertEqual(u_unrel, [])
            self.assertEqual(t_unrel, "")

            # Matching topical query ranks strong-synapse ABOVE casual-mention
            _, u_ranked = engine.build_turn_recall(
                "聊聊周末深夜一口气刷完搞笑恋爱番的感受",
                harness="codex",
                session_id="s-syn",
                record=False,
            )
            self.assertGreaterEqual(len(u_ranked), 2)
            self.assertEqual(u_ranked[0], "memory://strong-synapse")

            # Direct focal hit (>=10.0 via URI/keyword) spreads 1-hop to `memory://anime-taste` as summary-only!
            t_spread, u_spread = engine.build_turn_recall(
                "回看一下 memory://strong-synapse 那晚聊的事",
                harness="codex",
                session_id="s-spread",
                record=False,
            )
            self.assertEqual(u_spread[:2], ["memory://strong-synapse", "memory://anime-taste"])
            self.assertIn("Strong synapse body.", t_spread)
            self.assertIn("偏爱感情真挚不拧巴", t_spread)
            self.assertNotIn("Detailed anime taste body that should stay peripheral", t_spread)
        finally:
            index.close()

    def test_sleep_consolidation_heartbeat_digest_archive_and_weekly_timer(self) -> None:
        from unittest.mock import patch
        from cyrene.heartbeat import (
            RunnerSpec,
            build_antigravity_runner,
            build_claude_runner,
            compose_heartbeat_prompt,
            ensure_heartbeat_workspace,
            install_systemd_timers,
            remove_systemd_timers,
            run_heartbeat,
            set_heartbeat_enabled,
        )

        bare = self.base / "cons-bare.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        set_heartbeat_enabled(self.cfg, True)
        state_dir = self.base / "state-cons"
        cfg = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir, state_override=state_dir)
        vault = Vault(cfg)
        hb_dir = ensure_heartbeat_workspace(cfg)
        self.assertTrue((hb_dir / "consolidate_prompt.md").is_file())

        # Seed an aging node (45d idle) and a recent note so consolidation digest surfaces both
        vault.upsert(MemoryNode(uri="project://legacy-v1", title="Legacy V1", summary="Old v1 layout."))
        p_leg = vault.node_path("project://legacy-v1")
        old_45 = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%dT00:00:00Z")
        p_leg.write_text(
            "\n".join(f'updated_at: "{old_45}"' if l.startswith("updated_at:") else l for l in p_leg.read_text(encoding="utf-8").splitlines()) + "\n",
            encoding="utf-8",
        )
        today_s = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        (cfg.heartbeat_notes_dir / f"{today_s}-codex.md").write_text("# 载体与成长\n\n几次随想都指向选择留痕。\n", encoding="utf-8")
        vault.git_commit_all("seed consolidate test")
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=self.vault_dir, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=self.vault_dir, check=True)

        # 1. Verify consolidation prompt includes `<consolidation-digest>` and runner allowlists include `cyrene_archive`
        composed = compose_heartbeat_prompt(cfg, "claude", mode="consolidate", vault=vault)
        self.assertIn("<consolidation-digest>", composed)
        self.assertIn(f"note://{today_s}-codex", composed)
        self.assertIn("project://legacy-v1 (idle=45d", composed)

        with patch("cyrene.heartbeat._resolve_executable", side_effect=lambda name, env, preferred=None: f"/usr/bin/{name}"):
            c_spec = build_claude_runner(cfg, vault, composed, "/usr/bin/cyrene")
            a_spec = build_antigravity_runner(cfg, vault, composed, "/usr/bin/cyrene")
        self.assertIn("mcp__cyrene__cyrene_archive", " ".join(c_spec.argv))
        self.assertIn("mcp(cyrene/cyrene_archive)", " ".join(a_spec.argv))

        # 1b. Verify conversation replay extracts AGY & Tribbie chats, redacts secrets, and skips proactive alerts
        import shutil
        from cyrene.heartbeat import build_conversation_replay_section

        fake_home = self.vault_dir.parent / "fake_home"
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        now_tb = now_utc.strftime("%Y-%m-%d %H:%M:%S")
        agy_log = fake_home / ".gemini" / "antigravity" / "brain" / "11111111-aaaa-bbbb-cccc-222222222222" / ".system_generated" / "logs" / "transcript.jsonl"
        agy_log.parent.mkdir(parents=True)
        agy_log.write_text(
            json.dumps({"type": "USER_INPUT", "created_at": now_iso, "content": "<USER_REQUEST>想把个人记账换到自建 ledger 工具 API_KEY=sk-secret1234567890abcdef</USER_REQUEST>"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "created_at": now_iso, "content": "已帮你部署 ledger.example.com。"}) + "\n",
            encoding="utf-8",
        )
        tb_file = fake_home / ".local" / "state" / "tribbie" / "transcripts" / "2026-12.md"
        tb_file.parent.mkdir(parents=True)
        tb_file.write_text(
            f"### {now_tb} UTC · chat:1 · proactive (cron-alert)\n噪声警报\n"
            f"### {now_tb} UTC · chat:1 · user\n今天逛书店很开心\n",
            encoding="utf-8",
        )
        # Codex interactive session (included) vs headless codex_exec worker (skipped)
        cx_dir = fake_home / ".codex" / "sessions" / "2026" / "12" / "05"
        cx_dir.mkdir(parents=True)
        (cx_dir / "rollout-interactive.jsonl").write_text(
            json.dumps({"type": "session_meta", "timestamp": now_iso, "payload": {"id": "aaaa1111-2222-3333-4444-555566667777", "originator": "codex_console", "source": "vscode"}}) + "\n"
            + json.dumps({"type": "response_item", "timestamp": now_iso, "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\nignored"}]}}) + "\n"
            + json.dumps({"type": "response_item", "timestamp": now_iso, "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Codex 里也帮我记一下咖啡偏爱浅烘"}]}}) + "\n"
            + json.dumps({"type": "response_item", "timestamp": now_iso, "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "记住了，偏爱浅烘豆。"}]}}) + "\n",
            encoding="utf-8",
        )
        (cx_dir / "rollout-worker.jsonl").write_text(
            json.dumps({"type": "session_meta", "timestamp": now_iso, "payload": {"id": "bbbb1111-2222-3333-4444-555566667777", "originator": "codex_exec", "source": "exec"}}) + "\n"
            + json.dumps({"type": "response_item", "timestamp": now_iso, "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "astra worker internal prompt should be skipped"}]}}) + "\n",
            encoding="utf-8",
        )
        # DSH interactive root session (included) vs subagent (skipped)
        if shutil.which("zstd"):
            now_ms = int(now_utc.timestamp() * 1000)
            dsh_root = fake_home / ".dsh" / "sessions" / "--git-demo--" / "session-cccc1111"
            dsh_root.mkdir(parents=True)
            dsh_lines = "\n".join([
                json.dumps({"type": "session", "version": 4, "id": "session-cccc1111", "delegationDepth": 0}),
                json.dumps({"type": "user/message", "time": now_ms, "data": {"source": {"kind": "runtime-context"}, "content": [{"type": "text", "text": "system context ignored"}]}}),
                json.dumps({"type": "user/message", "time": now_ms, "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "DSH 这边决定把备份迁移到 R2"}]}}),
                json.dumps({"type": "assistant/message", "time": now_ms, "data": {"message": {"content": [{"type": "text", "text": "好的，已规划 R2 备份方案。"}]}}}),
            ]) + "\n"
            subprocess.run(["zstd", "-q", "-o", str(dsh_root / "session.v4.jsonl.zstd")], input=dsh_lines, text=True, check=True)
            dsh_sub = fake_home / ".dsh" / "sessions" / "--git-demo--" / "session-dddd2222"
            dsh_sub.mkdir(parents=True)
            dsh_sub_lines = "\n".join([
                json.dumps({"type": "session", "version": 4, "id": "session-dddd2222", "delegationDepth": 1}),
                json.dumps({"type": "user/message", "time": now_ms, "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "subagent internal should be skipped"}]}}),
            ]) + "\n"
            subprocess.run(["zstd", "-q", "-o", str(dsh_sub / "session.v4.jsonl.zstd")], input=dsh_sub_lines, text=True, check=True)

        replay = build_conversation_replay_section(24, 6000, now=now_utc, home_dir=fake_home)
        self.assertIn("自建 ledger 工具", replay)
        self.assertIn("逛书店", replay)
        self.assertIn("咖啡偏爱浅烘", replay)
        self.assertIn("[REDACTED]", replay)
        self.assertNotIn("sk-secret1234567890abcdef", replay)
        self.assertNotIn("噪声警报", replay)
        self.assertNotIn("astra worker internal prompt", replay)
        if shutil.which("zstd"):
            self.assertIn("备份迁移到 R2", replay)
            self.assertNotIn("system context ignored", replay)
            self.assertNotIn("subagent internal should be skipped", replay)

        # 2. Consolidation run that ONLY calls MCP upsert + archive (without touching heartbeat/ files)
        #    MUST still push the new Git commit synchronously before systemd oneshot exits!
        def fake_consolidate_runner(c, v, p, cb):
            code = (
                "from cyrene.mcp_server import CyreneMCPServer\n"
                f"srv = CyreneMCPServer(vault_override={str(c.vault_dir)!r})\n"
                "srv.call_tool('cyrene_upsert', {'uri': 'memory://growth-arc', 'title': '成长弧线', 'summary': '从零散随想凝练出的长期共识。'})\n"
                "srv.call_tool('cyrene_archive', {'uri': 'project://legacy-v1', 'superseded_by': 'memory://growth-arc', 'reason': '周日整合归档'})\n"
            )
            env = os.environ.copy()
            env["CYRENE_HEARTBEAT_RUN"] = "1"
            src_dir = str(Path(__file__).resolve().parents[1] / "src")
            env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_dir
            return RunnerSpec(name="claude", argv=[sys.executable, "-c", code], cwd=c.heartbeat_dir, env=env)

        with patch.dict("cyrene.heartbeat.RUNNERS", {"claude": fake_consolidate_runner}):
            res = run_heartbeat(cfg, vault, "claude", mode="consolidate")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mode"], "consolidate")
        self.assertTrue(res["pushed"])
        ls_remote = subprocess.run(
            ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertIn("memory/growth-arc.md", ls_remote)

        # 3. Weekly Sunday consolidation timer installation & clean removal
        unit_dir = self.base / "systemd-cons"
        timers = install_systemd_timers(
            ["claude"],
            cyrene_bin="/opt/bin/cyrene",
            systemd_user_dir=unit_dir,
            reload_systemd=False,
            consolidate_runner="claude",
        )
        self.assertEqual(timers["consolidate_timer"], "cyrene-heartbeat-consolidate.timer")
        self.assertIn(
            "/opt/bin/cyrene heartbeat run --runner claude --mode consolidate",
            (unit_dir / "cyrene-heartbeat-consolidate.service").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "Sun *-*-* 12:30:00 UTC",
            (unit_dir / "cyrene-heartbeat-consolidate.timer").read_text(encoding="utf-8"),
        )
        removed = remove_systemd_timers(["claude"], systemd_user_dir=unit_dir, reload_systemd=False)
        self.assertTrue(any("cyrene-heartbeat-consolidate.timer" in p for p in removed))
        self.assertFalse((unit_dir / "cyrene-heartbeat-consolidate.service").exists())

    def test_heartbeat_first_person_anchor_codex_sandbox_and_dsh_agents_md(self) -> None:
        from unittest.mock import patch
        from cyrene.heartbeat import (
            build_codex_runner,
            build_dsh_runner,
            compose_heartbeat_prompt,
            ensure_heartbeat_workspace,
        )

        hb_dir = ensure_heartbeat_workspace(self.cfg)
        prompt_text = (hb_dir / "prompt.md").read_text(encoding="utf-8")
        cons_text = (hb_dir / "consolidate_prompt.md").read_text(encoding="utf-8")
        self.assertIn("第一人称连续自我", prompt_text)
        self.assertIn("第一人称连续自我", cons_text)
        self.assertIn("notes/YYYY-MM-DD-1.md", prompt_text)
        self.assertNotIn("<harness>.md", prompt_text)

        composed = compose_heartbeat_prompt(self.cfg, "codex")
        self.assertIn("此刻借用的工具 Harness：codex", composed)

        with (
            patch("cyrene.heartbeat._resolve_executable", return_value="/fake/codex"),
            patch("cyrene.heartbeat._codex_sandbox_mode", return_value="workspace-write"),
        ):
            codex_spec = build_codex_runner(self.cfg, self.vault, composed, "/fake/cyrene")
        self.assertIn("-s", codex_spec.argv)
        self.assertEqual(codex_spec.argv[codex_spec.argv.index("-s") + 1], "workspace-write")
        self.assertIn('approval_policy="never"', codex_spec.argv)
        self.assertIn("agents.enabled=false", codex_spec.argv)

        fake_dsh_home = self.base / "dsh-home"
        fake_dsh_home.mkdir()
        (fake_dsh_home / "AGENTS.md").write_text("# Identity Anchor\n你是 Aria，DSH 只是借用的工具。\n", encoding="utf-8")
        self.vault.upsert(
            MemoryNode(uri="core://identity", title="Aria", summary="Sovereign self.", tier="boot")
        )
        with (
            patch.dict("os.environ", {"DSH_HOME": str(fake_dsh_home)}),
            patch("cyrene.heartbeat._resolve_executable", return_value="/fake/dsh"),
        ):
            dsh_spec = build_dsh_runner(self.cfg, self.vault, composed, "/fake/cyrene")
        assert dsh_spec.stdin_text is not None
        self.assertIn("你是 Aria，DSH 只是借用的工具。", dsh_spec.stdin_text)
        self.assertIn("<cyrene-memory", dsh_spec.stdin_text)

    def test_lens_opt_in_mcp_orthogonal_selection_and_anti_recursion(self) -> None:
        from unittest.mock import patch
        from cyrene.config import load_config
        from cyrene.heartbeat import RunnerSpec
        from cyrene.lens import (
            build_lens_spec,
            run_lens,
            select_lens_runner,
            set_lens_enabled,
        )

        srv = CyreneMCPServer(vault_override=str(self.vault_dir))

        # 1. Disabled by default: zero extra MCP schema bloat, calling cyrene_lens fails fast
        tools_off = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert tools_off is not None
        names_off = [t["name"] for t in tools_off["result"]["tools"]]
        self.assertNotIn("cyrene_lens", names_off)
        self.assertEqual(len(names_off), 5)

        err_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "cyrene_lens", "arguments": {"prompt": "Check plan"}},
            }
        )
        assert err_resp is not None
        self.assertTrue(err_resp["result"]["isError"])
        self.assertIn("disabled", err_resp["result"]["content"][0]["text"])

        # 2. Enable in cyrene.json: tools/list exposes cyrene_lens, but hides it inside child runs
        set_lens_enabled(self.cfg, True)
        cfg = load_config(vault_override=self.vault_dir, cache_override=self.cache_dir, state_override=self.state_dir)
        self.assertTrue(cfg.lens_enabled)

        tools_on = srv.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        assert tools_on is not None
        names_on = [t["name"] for t in tools_on["result"]["tools"]]
        self.assertIn("cyrene_lens", names_on)

        with patch.dict("os.environ", {"CYRENE_LENS_RUN": "1"}):
            tools_nested = srv.handle_request({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
            assert tools_nested is not None
            self.assertNotIn("cyrene_lens", [t["name"] for t in tools_nested["result"]["tools"]])
            with self.assertRaises(ValueError):
                run_lens(cfg, "nested call", force=True)

        # 3. Orthogonal runner auto-selection avoids echo chamber with the calling harness
        with patch("cyrene.lens.detect_available_lens_runners", return_value=["antigravity", "claude", "codex", "dsh"]):
            self.assertEqual(select_lens_runner("auto", caller_harness="dsh"), "claude")
            self.assertEqual(select_lens_runner("auto", caller_harness="codex"), "claude")
            self.assertEqual(select_lens_runner("auto", caller_harness="claude-code"), "codex")
            self.assertEqual(select_lens_runner("auto", caller_harness="antigravity"), "claude")
        with patch("cyrene.lens.detect_available_lens_runners", return_value=[]):
            with self.assertRaises(FileNotFoundError):
                select_lens_runner("auto", caller_harness="dsh")

        # 4. Pure clean-room RunnerSpec checks across all 4 engines (zero disk writes on spec/dry-run)
        with patch("cyrene.lens._resolve_runner_executable", side_effect=lambda r, _e: f"/fake/{r}"):
            claude_spec = build_lens_spec(cfg, "claude", "Audit diff", mode="razor", cwd=self.base, files=["a.py"])
            self.assertEqual(claude_spec.env["CYRENE_DISABLE"], "1")
            self.assertEqual(claude_spec.env["CYRENE_LENS_RUN"], "1")
            self.assertIn("--strict-mcp-config", claude_spec.argv)
            self.assertEqual(claude_spec.argv[claude_spec.argv.index("--tools") + 1], "Read,Glob,Grep,Bash")
            self.assertIn("Bash(git diff*)", claude_spec.argv[claude_spec.argv.index("--allowedTools") + 1])
            self.assertNotIn("--effort", claude_spec.argv)
            self.assertIn("Occam's Razor", claude_spec.argv[claude_spec.argv.index("--append-system-prompt") + 1])
            self.assertIsNotNone(claude_spec.stdin_text)
            self.assertIn("- a.py", claude_spec.stdin_text or "")
            self.assertNotIn("Audit diff", " ".join(claude_spec.argv))

            claude_hi = build_lens_spec(cfg, "claude", "Audit diff", mode="razor", cwd=self.base, effort="high")
            self.assertEqual(claude_hi.argv[claude_hi.argv.index("--effort") + 1], "high")
            with self.assertRaises(ValueError):
                build_lens_spec(cfg, "claude", "Audit diff", cwd=self.base, effort="turbo")

            with patch("cyrene.lens._codex_sandbox_mode", return_value="read-only"):
                codex_ro = build_lens_spec(cfg, "codex", "Audit diff", mode="unstick", cwd=self.base)
                self.assertEqual(codex_ro.argv[codex_ro.argv.index("-s") + 1], "read-only")
                self.assertIn("mcp_servers={}", codex_ro.argv)
                self.assertEqual(codex_ro.argv[-1], "-")
                self.assertIn("Audit diff", codex_ro.stdin_text or "")
            with patch("cyrene.lens._codex_sandbox_mode", return_value="danger-full-access"):
                codex_aa = build_lens_spec(cfg, "codex", "Audit diff", mode="razor", cwd=self.base)
                self.assertEqual(codex_aa.argv[codex_aa.argv.index("-s") + 1], "danger-full-access")

            agy_spec = build_lens_spec(cfg, "antigravity", "Audit diff", cwd=self.base)
            self.assertIn('"mcp(*)"', agy_spec.argv[agy_spec.argv.index("--settings") + 1])

            dsh_spec = build_lens_spec(cfg, "dsh", "Audit diff", cwd=self.base)
            self.assertEqual(dsh_spec.argv[dsh_spec.argv.index("--permission-mode") + 1], "read-only")
            self.assertFalse((cfg.lens_state_dir / "dsh-lens.patch.yml").exists())

        # 5. End-to-end execution via MCP tools/call
        def fake_build_spec(c: Any, r: str, p: str, **_kw: Any) -> RunnerSpec:
            return RunnerSpec(
                name=r,
                argv=[sys.executable, "-c", "import sys; sys.stderr.write('trace\\n'); print('Cut 12 lines of try/except.')"],
                cwd=self.base,
                env={"CYRENE_DISABLE": "1", "CYRENE_LENS_RUN": "1"},
            )

        srv.client_name = "dsh"
        with (
            patch("cyrene.lens.detect_available_lens_runners", return_value=["claude", "codex"]),
            patch("cyrene.lens.build_lens_runner_spec", side_effect=fake_build_spec),
        ):
            ok_resp = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "cyrene_lens",
                        "arguments": {"prompt": "Check wrapper.py", "cwd": str(self.base)},
                    },
                }
            )
        assert ok_resp is not None
        self.assertFalse(ok_resp["result"]["isError"])
        out_text = ok_resp["result"]["content"][0]["text"]
        self.assertIn("runner=claude", out_text)
        self.assertIn("Cut 12 lines of try/except.", out_text)
        self.assertNotIn("trace", out_text)


    def test_replay_prioritizes_last_activity_across_new_year(self) -> None:
        from cyrene.heartbeat import build_conversation_replay_section

        now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        sessions = {
            "resumed": [("user", "2026-12-30T18:00:00Z"), ("assistant", "2027-01-01T10:00:00Z")],
            "december": [("user", "2026-12-31T23:59:00Z")],
            "january": [("user", "2027-01-01T09:59:59Z")],
        }
        folder = self.base / ".claude/projects/test"
        folder.mkdir(parents=True)
        for name, events in sessions.items():
            path = folder / f"{name}.jsonl"
            path.write_text("\n".join(json.dumps({"type": role, "timestamp": timestamp,
                                                 "message": {"content": f"{name} {role}"}})
                                      for role, timestamp in events))
            os.utime(path, (now.timestamp(), now.timestamp()))
        replay = build_conversation_replay_section(48, 100, now=now, home_dir=self.base)
        self.assertIn("resumed assistant", replay)
        self.assertNotIn("december", replay)
        self.assertNotIn("january", replay)

    def test_replay_tribbie_truncation(self) -> None:
        from cyrene.heartbeat import build_conversation_replay_section

        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        path = self.base / ".local/state/tribbie/transcripts/test.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"### {stamp} UTC · chat:1 · user\n" + "u" * 420 + "\n"
                        f"### {stamp} UTC · chat:1 · assistant (agy)\n" + "a" * 320 + "\n"
                        f"### {stamp} UTC · chat:1 · proactive (heartbeat)\nomit this\n")
        replay = build_conversation_replay_section(24, home_dir=self.base, now=now)
        self.assertIn(": " + "u" * 399 + "…\n", replay)
        self.assertIn(": " + "a" * 299 + "…\n", replay)
        self.assertNotIn("omit this", replay)

    def test_replay_filters_automated_agy_cli_sessions_by_opening_request(self) -> None:
        from cyrene.heartbeat import build_conversation_replay_section

        now = datetime.now(timezone.utc)
        root = self.base / ".gemini/antigravity-cli/brain"
        for name, prompt in {
            "human": "How do the daily brief and Cyrene Heartbeat handle revised numbers?",
            "alert": "[daily-alert] schedule check",
            "brief": "Generate scheduled markdown brief for today",
            "truncated": "[daily-brief] summarize status",
            "heartbeat": "（今天日期：2026-12-05，模式：wander，草稿本目录：/tmp）",
            "flag": "CYRENE_HEARTBEAT_RUN=1",
            "metadata": "Read the notes.",
        }.items():
            path = root / name / ".system_generated/logs/transcript.jsonl"
            path.parent.mkdir(parents=True)
            records = [
                {"type": "USER_INPUT", "created_at": (now - timedelta(hours=25)).isoformat(),
                 "content": f"<USER_REQUEST>{prompt}</USER_REQUEST>"},
                {"type": "USER_INPUT", "created_at": now.isoformat(),
                 "content": f"<USER_REQUEST>follow-up from {name}</USER_REQUEST>"},
            ]
            if name == "metadata":
                records.insert(0, {"type": "SESSION", "env": {"CYRENE_HEARTBEAT_RUN": "1"}})
            if name == "truncated":
                records[0]["content"] = records[0]["content"].removesuffix("</USER_REQUEST>")
            path.write_text("\n".join(map(json.dumps, records)))
        replay = build_conversation_replay_section(
            24,
            now=now,
            home_dir=self.base,
            exclude_patterns=(r"\[daily-(?:brief|alert)\]", r"Generate scheduled markdown brief"),
        )
        self.assertIn("follow-up from human", replay)
        self.assertEqual(replay.count("follow-up from"), 1)

    def test_concurrent_atomic_json_writes(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from unittest.mock import patch
        from cyrene.heartbeat import _write_json_atomic

        path = self.base / "status.json"
        rendezvous = Barrier(8)
        replace = os.replace

        def simultaneous_replace(src, dst):
            rendezvous.wait(timeout=5)
            replace(src, dst)

        with patch("cyrene.heartbeat.os.replace", simultaneous_replace), ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda i: _write_json_atomic(path, {"writer": i}), range(8)))
        self.assertIn(json.loads(path.read_text())["writer"], range(8))
        self.assertFalse(list(self.base.glob("*.tmp")))

    def test_concurrent_lens_status_retains_each_runner(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from cyrene.lens import VALID_LENS_RUNNERS, _record_lens_status, load_lens_status

        self.cfg.lens_state_dir.mkdir(parents=True)

        def record(runner):
            log_path = self.cfg.lens_state_dir / f"{runner}.last.log"
            _record_lens_status(self.cfg, runner, {"log_path": str(log_path)}, runner)

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(record, VALID_LENS_RUNNERS))
        self.assertEqual(set(load_lens_status(self.cfg)["runners"]), set(VALID_LENS_RUNNERS))

    def test_antigravity_review_via_stdin(self) -> None:
        from unittest.mock import patch
        from cyrene.lens import VALID_LENS_MODES, compose_lens_prompt, run_lens

        self.assertIn("review", VALID_LENS_MODES)
        prompt = compose_lens_prompt("Check the brief", mode="review")
        for term in ("stateless", "zero-history", "recalculate", "assumptions", "counterargument", "falsify"):
            self.assertIn(term, prompt)
        for term in ("code bloat", "net lines saved"):
            self.assertNotIn(term, prompt)
        runner = self.base / "agy"
        runner.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "assert sys.argv[-4:] == ['--input-format', 'stream-json', '--output-format', 'stream-json']\n"
            "event = json.load(sys.stdin)\n"
            "assert event['event'] == 'user' and event['message']['content'].endswith('x' * 150000)\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'reviewed'}}))\n"
        )
        runner.chmod(0o700)
        with patch("cyrene.lens._resolve_runner_executable", return_value=str(runner)):
            result = run_lens(self.cfg, "x" * 150000, runner="antigravity", mode="review", force=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["output"], "reviewed")

    def test_lens_timeout_kills_term_resistant_child(self) -> None:
        from unittest.mock import patch
        from cyrene.heartbeat import RunnerSpec
        from cyrene.lens import run_lens

        child = ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 "print('ready', flush=True); time.sleep(3); print('survived')")
        parent = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
        spec = RunnerSpec("claude", [sys.executable, "-c", parent], self.base, os.environ.copy())
        communicate = subprocess.Popen.communicate

        def expire_after_child_ready(proc, input=None, timeout=None):
            if timeout is not None:
                self.assertEqual(proc.stdout.readline(), "ready\n")
                raise subprocess.TimeoutExpired(proc.args, timeout)
            return communicate(proc, input)

        with (patch("cyrene.lens.build_lens_runner_spec", return_value=spec),
              patch.object(subprocess.Popen, "communicate", expire_after_child_ready)):
            result = run_lens(self.cfg, "audit", runner="claude", force=True)
        self.assertEqual(result["exit_code"], 124)
        self.assertNotIn("survived", Path(result["log_path"]).read_text())

    def test_lens_model_and_effort_flags(self) -> None:
        from unittest.mock import patch
        from cyrene.lens import build_lens_runner_spec

        for runner in ("claude", "codex", "antigravity"):
            with self.subTest(runner=runner), patch("cyrene.lens._resolve_runner_executable", return_value=runner):
                spec = build_lens_runner_spec(self.cfg, runner, "Inspect", cwd=self.base, model="model-id", effort="xhigh")
                argv = spec.argv
                model_flag = "-m" if runner == "codex" else "--model"
                self.assertEqual(argv[argv.index(model_flag) + 1], "model-id")
                if runner == "codex":
                    self.assertEqual(argv[argv.index('model_reasoning_effort="xhigh"') - 1], "-c")
                else:
                    self.assertEqual(argv[argv.index("--effort") + 1], "xhigh")
                default = build_lens_runner_spec(self.cfg, runner, "Inspect", cwd=self.base)
                self.assertNotIn(model_flag, default.argv)
                self.assertNotIn("--effort", default.argv)
                self.assertFalse(any(arg.startswith("model_reasoning_effort=") for arg in default.argv))

    def test_dsh_lens_rejects_overrides_before_executable_lookup(self) -> None:
        from unittest.mock import patch
        from cyrene.lens import build_lens_runner_spec

        with patch("cyrene.lens._resolve_runner_executable") as lookup:
            for name, value in (("model", "model-id"), ("effort", "high")):
                with self.subTest(option=name), self.assertRaisesRegex(ValueError, f"^dsh lens runner does not support --{name} override$"):
                    build_lens_runner_spec(self.cfg, "dsh", "Inspect", cwd=self.base, **{name: value})
            lookup.assert_not_called()

    def test_antigravity_attachment_roots_and_browser_permissions(self) -> None:
        from unittest.mock import patch
        from cyrene.lens import build_lens_runner_spec

        root = self.base / "work"
        images = self.base / "work images"
        reports = self.base / "reports"
        for directory in (root, images, reports):
            directory.mkdir()
        (root / "linked").symlink_to(images, target_is_directory=True)
        files = ["inside.txt", ".", "../work images/a.png", "linked/b.png", str(images / "c.jpg"), str(reports)]
        for browser in (False, True):
            with self.subTest(browser=browser), patch("cyrene.lens._resolve_runner_executable", return_value="agy"):
                spec = build_lens_runner_spec(self.cfg, "antigravity", "Inspect", cwd=root, files=files, browser=browser)
                argv = spec.argv
                roots = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"]
                self.assertEqual(roots, [str(reports), str(images)])
                settings = json.loads(argv[argv.index("--settings") + 1])
                self.assertFalse(settings["allowNonWorkspaceAccess"])
                self.assertTrue(settings["enableTerminalSandbox"])
                allow = {"read_file(*)", "grep_search(*)", "find_by_name(*)", "list_dir(*)"}
                if browser:
                    allow.update({"search_web(*)", "read_url(*)"})
                self.assertEqual(set(settings["permissions"]["allow"]), allow)
                self.assertEqual(set(settings["permissions"]["deny"]), {
                    "write_file(*)", "edit_file(*)", "command(*)", "mcp(*)", "execute_url(*)", "download_url(*)",
                })
                prompt = json.loads(spec.stdin_text)["message"]["content"]
                self.assertEqual("Read-only web/browser verification" in prompt, browser)
                self.assertIn("../work images/a.png", prompt)

    def test_browser_selection_requires_an_installed_antigravity(self) -> None:
        from unittest.mock import patch
        from cyrene.lens import build_lens_runner_spec, resolve_lens_runner

        env = {"PATH": str(self.base)}
        for runner in ("auto", None, "antigravity"):
            with self.subTest(runner=runner), patch("cyrene.lens._resolve_runner_executable", return_value="agy") as lookup:
                self.assertEqual(resolve_lens_runner(runner, caller_harness="antigravity", env=env, browser=True), "antigravity")
                lookup.assert_called_once_with("antigravity", env)
        with patch("cyrene.lens._resolve_runner_executable", side_effect=FileNotFoundError("agy")):
            with self.assertRaisesRegex(FileNotFoundError, "agy"):
                resolve_lens_runner(browser=True)
            for runner in ("claude", "codex", "dsh"):
                with self.subTest(runner=runner):
                    with self.assertRaisesRegex(ValueError, "^browser verification requires runner='antigravity'$"):
                        resolve_lens_runner(runner, browser=True)
                    with self.assertRaisesRegex(ValueError, "^browser verification requires runner='antigravity'$"):
                        build_lens_runner_spec(self.cfg, runner, "Inspect", cwd=self.base, browser=True)

    def test_lens_mcp_schema_and_dispatch(self) -> None:
        from unittest.mock import patch
        from cyrene.lens import set_lens_enabled

        set_lens_enabled(self.cfg, True)
        server = CyreneMCPServer(vault_override=str(self.vault_dir))
        reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        schema = next(t["inputSchema"] for t in reply["result"]["tools"] if t["name"] == "cyrene_lens")
        self.assertEqual(schema["required"], ["prompt"])
        self.assertIn("review", schema["properties"]["mode"]["enum"])
        self.assertEqual(schema["properties"]["model"]["type"], "string")
        self.assertEqual(schema["properties"]["browser"]["type"], "boolean")
        self.assertIs(schema["properties"]["browser"]["default"], False)
        self.assertEqual(schema["properties"]["timeout_sec"]["default"], 150)
        with patch("cyrene.lens.run_lens", return_value={"ok": True, "runner": "antigravity", "mode": "razor", "duration_sec": 1, "output": "ok"}) as run:
            options = {"model": "sample", "browser": True, "effort": "max", "mode": "review"}
            _, failed = server.call_tool("cyrene_lens", {"prompt": "Inspect", **options})
            self.assertFalse(failed)
            self.assertEqual(run.call_args.kwargs["timeout_sec"], 150)
            for key, value in options.items():
                self.assertEqual(run.call_args.kwargs[key], value)
            for invalid in ({"browser": "false"}, {"model": ["sample"]}):
                _, failed = server.call_tool("cyrene_lens", {"prompt": "Inspect", **invalid})
                self.assertTrue(failed)
            run.assert_called_once()

    def test_lens_browser_cli_dry_run(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch

        with redirect_stdout(StringIO()) as output, patch("cyrene.lens._resolve_runner_executable", return_value="agy"):
            rc = cli_main(["--vault", str(self.vault_dir), "lens", "run", "--force", "--dry-run", "--browser",
                           "--mode", "review", "--model", "model-id", "--effort", "medium", "--cwd", str(self.base), "Inspect"])
        self.assertEqual(rc, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["runner"], "antigravity")
        argv = result["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "model-id")
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        self.assertNotIn("--add-dir", argv)
        self.assertTrue(result["has_stdin"])
        self.assertEqual(result["mode"], "review")

    def test_heartbeat_cli_model_overrides(self) -> None:
        from contextlib import redirect_stdout, redirect_stderr
        from io import StringIO
        from unittest.mock import patch

        base_args = ["--vault", str(self.vault_dir), "heartbeat", "run", "--force", "--dry-run", "--runner"]
        for runner in ("antigravity", "claude", "codex"):
            with self.subTest(runner=runner), patch("cyrene.heartbeat._resolve_runner_executable", return_value=runner):
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(cli_main([*base_args, runner]), 0)
                default = json.loads(output.getvalue())["argv"]
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(cli_main([*base_args, runner, "--model", "model-id"]), 0)
                argv = json.loads(output.getvalue())["argv"]
                flag = "-m" if runner == "codex" else "--model"
                index = argv.index(flag)
                self.assertEqual(argv[index + 1], "model-id")
                self.assertEqual(argv[:index] + argv[index + 2:], default)
        with redirect_stderr(StringIO()) as error:
            self.assertEqual(cli_main([*base_args, "dsh", "--model", "model-id"]), 2)
        self.assertIn("dsh heartbeat runner does not support --model override", error.getvalue())


if __name__ == "__main__":
    unittest.main()

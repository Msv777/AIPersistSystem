"""Regression checks for the archive deletion and compressed-source incident."""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "01_collector"))
from common.archive_shards import iter_lines, write_lines, write_text
from common.codex_archive import extract_turn_metadata, load_zstandard, stage_sources

spec = importlib.util.spec_from_file_location("export_codex_safety", ROOT / "01_collector/scripts/export_codex.py")
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)


def row(number, text, session="A"):
    return {"timestamp": f"2026-10-01T00:00:{number:02}Z", "type": "user",
            "uuid": f"generated-{number}", "sessionId": session,
            "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def body(rows):
    return "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in rows)


class ArchiveSafety(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="codex-test-", dir=ROOT / "temp")
        self.addCleanup(self.temporary.cleanup)
        self.work = Path(self.temporary.name)

    def test_compressed_multiple_frames_are_complete_and_source_is_unchanged(self):
        zstd = load_zstandard()
        native = self.work / "native/sessions"; native.mkdir(parents=True)
        source = native / "rollout-one.jsonl.zst"
        payload = b'{"part":1}\n' + b'{"part":2}\n'
        encoded = zstd.ZstdCompressor(write_checksum=True).compress(b'{"part":1}\n')
        encoded += zstd.ZstdCompressor(write_checksum=True).compress(b'{"part":2}\n')
        source.write_bytes(encoded)
        stats = stage_sources(native, self.work / "snapshot")
        self.assertEqual(stats, {"plain": 0, "compressed": 1})
        self.assertEqual((self.work / "snapshot/active/rollout-one.jsonl").read_bytes(), payload)
        self.assertEqual(source.read_bytes(), encoded)

    def test_truncated_compressed_frame_is_rejected(self):
        zstd = load_zstandard()
        native = self.work / "native/sessions"; native.mkdir(parents=True)
        (native / "rollout-one.jsonl.zst").write_bytes(
            zstd.ZstdCompressor(write_checksum=True).compress(b'{"complete_json":true}\n')[:-1])
        with self.assertRaisesRegex(ValueError, "Incomplete Zstandard"):
            stage_sources(native, self.work / "snapshot")

    def test_corrupt_compressed_frame_is_rejected(self):
        native = self.work / "native/sessions"; native.mkdir(parents=True)
        (native / "rollout-one.jsonl.zst").write_bytes(b"not a Zstandard frame")
        with self.assertRaisesRegex(ValueError, "Invalid Zstandard"):
            stage_sources(native, self.work / "snapshot")

    def test_plain_prefix_and_archived_sources_are_included(self):
        zstd = load_zstandard()
        native = self.work / "native/sessions"; native.mkdir(parents=True)
        archived = native.parent / "archived_sessions"; archived.mkdir()
        (native / "rollout-one.jsonl").write_bytes(b'{"part":1}\n{"part":2}\n')
        (native / "rollout-one.jsonl.zst").write_bytes(zstd.ZstdCompressor().compress(b'{"part":1}\n'))
        (archived / "rollout-old.jsonl").write_bytes(b'{"archived":true}\n')
        stats = stage_sources(native, self.work / "snapshot")
        self.assertEqual(stats, {"plain": 2, "compressed": 1})
        self.assertEqual((self.work / "snapshot/active/rollout-one.jsonl").read_bytes(), b'{"part":1}\n{"part":2}\n')
        self.assertTrue((self.work / "snapshot/archived/rollout-old.jsonl").is_file())

    def test_conflicting_plain_and_compressed_sources_block(self):
        zstd = load_zstandard()
        native = self.work / "native/sessions"; native.mkdir(parents=True)
        (native / "rollout-one.jsonl").write_bytes(b'{"part":2}\n')
        (native / "rollout-one.jsonl.zst").write_bytes(zstd.ZstdCompressor().compress(b'{"part":1}\n'))
        with self.assertRaisesRegex(ValueError, "disagree"):
            stage_sources(native, self.work / "snapshot")

    def test_invalid_plain_source_blocks(self):
        native = self.work / "native/sessions"; native.mkdir(parents=True)
        (native / "rollout-one.jsonl").write_bytes(b'{"partial":')
        with self.assertRaisesRegex(ValueError, "Invalid source JSONL"):
            stage_sources(native, self.work / "snapshot")

    def test_recent_scan_detects_append_with_pinned_mtime(self):
        native = self.work / "native/sessions"
        native.mkdir(parents=True)
        source = native / "rollout-active.jsonl"
        first = b'{"text":"cached"}\n'
        source.write_bytes(first)
        saved = source.stat()
        marker = [f"{source.name}:{saved.st_mtime_ns}:{saved.st_size}"]
        recent_since = saved.st_mtime_ns // 1_000_000 + 5_000
        self.assertEqual(stage_sources(native, self.work / "unchanged", recent_since, [(marker, True)]),
                         {"plain": 0, "compressed": 0})
        current = first + b'{"text":"latest"}\n'
        source.write_bytes(current)
        os.utime(source, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        self.assertEqual(stage_sources(native, self.work / "snapshot", recent_since, [(marker, True)]),
                         {"plain": 1, "compressed": 0})
        self.assertEqual((self.work / "snapshot/active" / source.name).read_bytes(), current)

    def test_recent_scan_defers_only_the_partial_tail(self):
        native = self.work / "native/sessions"
        native.mkdir(parents=True)
        source = native / "rollout-active.jsonl"
        prefix = b'{"text":"complete"}\n'
        live = prefix + b'{"text":"par'
        source.write_bytes(live)
        stage_sources(native, self.work / "snapshot", recent_since=0)
        self.assertEqual((self.work / "snapshot/active" / source.name).read_bytes(), prefix)
        self.assertEqual(source.read_bytes(), live)
        source.write_bytes(prefix + b'{broken}\n' + prefix)
        with self.assertRaisesRegex(ValueError, "Invalid source JSONL"):
            stage_sources(native, self.work / "broken", recent_since=0)

    def prepare_export(self):
        project = self.work / "project"; project.mkdir()
        (project / "parser.py").touch()
        native = self.work / "native/sessions"; native.mkdir(parents=True)
        source = native / "rollout-one.jsonl"; source.write_bytes(b'{"valid":true}\n')
        out = project / "02_storage/sessions/codex/TEST"; out.mkdir(parents=True)
        write_text(out / "stable-old-name_A.jsonl", body([row(0, "a", "A")]))
        write_text(out / "unseen_C.jsonl", body([row(0, "keep unseen", "C")]))
        state = project / "02_storage/sync/codex-export-state.json"; state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"C": {"marker": "old", "dest": "unseen_C.jsonl"}}), encoding="utf-8")
        record = SimpleNamespace(path=source, cwd="E:/project")
        return project, out, state, record, SimpleNamespace(SESSIONS_DIR=native)

    def run_export(self, project, upstream, groups, sessions, arguments=()):
        with patch.object(exporter, "ROOT", project), patch.object(exporter, "UPSTREAM", project / "parser.py"), \
             patch.object(exporter, "_load_upstream", return_value=upstream), \
             patch.object(exporter, "_user_groups", return_value=groups), \
             patch.object(exporter, "_session", side_effect=sessions), \
             patch.dict(os.environ, {"COMPUTERNAME": "TEST"}), contextlib.redirect_stdout(io.StringIO()):
            return exporter.main(list(arguments))

    @staticmethod
    def snapshot(project):
        return {str(p.relative_to(project)): p.read_bytes() for p in (project / "02_storage").rglob("*") if p.is_file()}

    @staticmethod
    def session(rows):
        return {"body": body(rows), "cwd": "E:/project", "project": "renamed-project",
                "title": "new title", "stamp": "2026-10-20_00-00"}

    def test_async_upstream_completion_replaces_old_snapshot_without_glue_repair(self):
        project, out, state, record, upstream = self.prepare_export()
        pending = row(1, "unused")
        pending["type"] = pending["message"]["role"] = "assistant"
        pending["uuid"] = "call_pending"
        command = "<command-name>exec_command</command-name>\n<command-args>run</command-args>"
        pending["message"]["content"] = [{"type": "command", "content": command + (
            "\n<local-command-stdout>Script running with cell ID 34</local-command-stdout>")}]
        first, poll = row(0, "request"), row(2, "poll while command runs")
        write_text(out / "stable-old-name_A.jsonl", body([first, pending, poll]))
        completed = json.loads(json.dumps(pending))
        completed["uuid"] = "exec_completed"
        completed["timestamp"] = "2026-10-01T00:00:06Z"
        completed["message"]["content"][0]["content"] = command + (
            "\n<local-command-stdout>full output\nsecond line</local-command-stdout>")
        current = [first, poll, completed]
        result = self.run_export(project, upstream, {"A": [record]}, [self.session(current)])
        self.assertEqual(result, 0)
        published = [json.loads(line) for line in iter_lines(out / "stable-old-name_A.jsonl")]
        self.assertEqual(published, current)
        self.assertTrue((out / "unseen_C.jsonl").is_file())

    def test_upstream_shorter_reordered_and_rewritten_output_is_authoritative(self):
        project, out, state, record, upstream = self.prepare_export()
        write_text(out / "stable-old-name_A.jsonl", body([
            row(0, "long old content"), row(1, "second"), row(2, "third")]))
        current = [row(2, "new"), row(0, "short")]
        self.assertEqual(self.run_export(project, upstream, {"A": [record]}, [
            self.session(current)]), 0)
        self.assertEqual([json.loads(line) for line in iter_lines(out / "stable-old-name_A.jsonl")], current)

    def test_upstream_without_messages_skips_and_preserves_existing_archive(self):
        project, out, state, record, upstream = self.prepare_export()
        before = (out / "stable-old-name_A.jsonl").read_bytes()
        self.assertEqual(self.run_export(project, upstream, {"A": [record]}, [None]), 0)
        self.assertEqual((out / "stable-old-name_A.jsonl").read_bytes(), before)

    def test_empty_scan_preserves_all_archives_and_state(self):
        project, out, state, record, upstream = self.prepare_export()
        before = self.snapshot(project)
        self.assertEqual(self.run_export(project, upstream, {}, []), 1)
        self.assertEqual(self.snapshot(project), before)

    def test_batch_failure_does_not_publish_first_successful_session(self):
        project, out, state, record, upstream = self.prepare_export()
        write_text(out / "B.jsonl", body([row(0, "b", "B"), row(1, "keep", "B")]))
        before = self.snapshot(project)
        result = self.run_export(project, upstream, {"A": [record], "B": [record]}, [
            self.session([row(0, "a", "A"), row(1, "append", "A")]),
            ValueError("upstream parse failed")])
        self.assertEqual(result, 1)
        self.assertEqual(self.snapshot(project), before)

    def test_success_keeps_unseen_session_state_and_original_archive_name(self):
        project, out, state, record, upstream = self.prepare_export()
        result = self.run_export(project, upstream, {"A": [record]}, [
            self.session([row(0, "a", "A"), row(1, "append", "A")])])
        self.assertEqual(result, 0)
        self.assertEqual(len(list(out.rglob("*.jsonl"))), 2)
        self.assertEqual(len(list(iter_lines(out / "stable-old-name_A.jsonl"))), 2)
        self.assertEqual(json.loads(state.read_text())["C"]["dest"], "unseen_C.jsonl")

    def test_source_cache_does_not_hide_a_changed_archive(self):
        project, out, state, record, upstream = self.prepare_export()
        rows = [row(0, "a", "A"), row(1, "append", "A")]
        self.assertEqual(self.run_export(project, upstream, {"A": [record]}, [self.session(rows)]), 0)
        write_text(out / "stable-old-name_A.jsonl", body(rows[:1]))
        fresh_upstream = SimpleNamespace(SESSIONS_DIR=record.path.parent)
        self.assertEqual(self.run_export(project, fresh_upstream, {"A": [record]}, [self.session(rows)]), 0)
        self.assertEqual(len(list(iter_lines(out / "stable-old-name_A.jsonl"))), 2)

    def test_missing_active_source_does_not_silently_scan_only_archived(self):
        archived = self.work / "native/archived_sessions"; archived.mkdir(parents=True)
        (archived / "rollout-old.jsonl").write_bytes(b'{"archived":true}\n')
        with self.assertRaisesRegex(ValueError, "unavailable"):
            stage_sources(archived.parent / "sessions", self.work / "snapshot")

    def test_colliding_new_archive_paths_block_the_whole_batch(self):
        project, out, state, record, upstream = self.prepare_export()
        before = self.snapshot(project)
        left = "aaaaaaaa-1111-1111-1111-111111111111"
        right = "aaaaaaaa-2222-2222-2222-222222222222"
        result = self.run_export(project, upstream, {left: [record], right: [record]}, [
            self.session([row(0, "left", left)]), self.session([row(0, "right", right)])])
        self.assertEqual(result, 1)
        self.assertEqual(self.snapshot(project), before)

    def test_dry_run_does_not_write_layer_two(self):
        project, out, state, record, upstream = self.prepare_export()
        before = self.snapshot(project)
        result = self.run_export(project, upstream, {"A": [record]}, [
            self.session([row(0, "a", "A"), row(1, "append", "A")])], ["--dry-run"])
        self.assertEqual(result, 0)
        self.assertEqual(self.snapshot(project), before)

    def test_extract_turn_metadata_and_session_enrichment(self):
        rollout = self.work / "rollout-turns.jsonl"
        events = [
            {
                "timestamp": "2026-11-20T00:00:00.000Z",
                "type": "turn_context",
                "payload": {
                    "turn_id": "t1",
                    "model": "gpt-6.2-sol",
                    "effort": "high",
                    "summary": "auto",
                    "approval_policy": "never",
                    "sandbox_policy": {"type": "workspace-write"},
                    "collaboration_mode": {
                        "mode": "default",
                        "settings": {"model": "gpt-6.2-sol", "developer_instructions": "HUGE_SECRET_PROMPT"},
                    },
                },
            },
            {
                "timestamp": "2026-11-20T00:00:05.000Z",
                "type": "token_usage_record",
                "payload": {
                    "turn_id": "t1",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                    "turn_token_usage": {"input_tokens": 500, "output_tokens": 80},
                    "thread_token_usage": {"input_tokens": 500, "output_tokens": 80},
                },
            },
            {
                "timestamp": "2026-11-20T00:00:06.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "model_context_window": 258400,
                        "last_token_usage": {"input_tokens": 999},
                        "total_token_usage": {"input_tokens": 999},
                    },
                },
            },
            {
                "timestamp": "2026-11-20T00:01:00.000Z",
                "type": "turn_context",
                "payload": {
                    "turn_id": "t2",
                    "collaboration_mode": {
                        "mode": "plan",
                        "settings": {"model": "gpt-6-luna", "reasoning_effort": "xhigh"},
                    },
                },
            },
            {
                "timestamp": "2026-11-20T00:01:05.000Z",
                "type": "token_usage_record",
                "payload": {
                    "turn_id": "t2",
                    "usage": {"input_tokens": 200, "output_tokens": 30},
                    "turn_token_usage": {"input_tokens": 200, "output_tokens": 30},
                    "thread_token_usage": {"input_tokens": 700, "output_tokens": 110},
                },
            },
        ]
        rollout.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

        meta = extract_turn_metadata([rollout])
        self.assertEqual(meta["models"], ["gpt-6-luna", "gpt-6.2-sol"])
        self.assertEqual(meta["modelContextWindow"], 258400)
        self.assertEqual(meta["threadTokenUsage"], {"input_tokens": 700, "output_tokens": 110})
        self.assertEqual(len(meta["turns"]), 2)
        self.assertEqual(meta["turns"][0]["collaborationMode"], "default")
        self.assertEqual(meta["turns"][0]["sandboxPolicy"], "workspace-write")
        self.assertEqual(meta["turns"][1]["model"], "gpt-6-luna")
        self.assertEqual(meta["turns"][1]["effort"], "xhigh")
        self.assertNotIn("HUGE_SECRET_PROMPT", json.dumps(meta))

        class FakeParser:
            title = "Codex Turn Meta Test"
            start_time = "2026-11-20T00:00:00.000Z"
            data = [
                {"type": "user_message", "timestamp": "2026-11-20T00:00:01.000Z", "content": "ask 1"},
                {"type": "reasoning", "timestamp": "2026-11-20T00:00:02.000Z", "content": "think 1"},
                {"type": "terminal_cmd", "timestamp": "2026-11-20T00:00:03.000Z", "call_id": "c1", "name": "exec", "arguments": "echo ok"},
                {"type": "agent_message", "timestamp": "2026-11-20T00:01:02.000Z", "content": "reply 2"},
            ]

        fake_upstream = SimpleNamespace(SessionParser=lambda _path: FakeParser())
        rec = SimpleNamespace(path=rollout, cwd="E:/work/MyProj")
        session = exporter._session(fake_upstream, "sid-turns", [rec])
        self.assertIsNotNone(session)
        self.assertNotIn("HUGE_SECRET_PROMPT", session["body"])
        rows = [json.loads(line) for line in session["body"].splitlines()]
        self.assertEqual(rows[0]["subtype"], "codex_archive_metadata")
        self.assertEqual(rows[0]["sessionId"], "sid-turns")
        self.assertEqual(rows[0]["codexArchive"]["models"], ["gpt-6-luna", "gpt-6.2-sol"])
        self.assertEqual(rows[1]["codexTurn"], {"turnId": "t1", "model": "gpt-6.2-sol", "effort": "high"})
        self.assertEqual(rows[2]["message"]["model"], "gpt-6.2-sol")
        self.assertEqual(rows[3]["message"]["model"], "gpt-6.2-sol")
        self.assertEqual(rows[4]["message"]["model"], "gpt-6-luna")
        self.assertEqual(rows[4]["codexTurn"], {"turnId": "t2", "model": "gpt-6-luna", "effort": "xhigh"})

    def test_legacy_token_count_fallback_and_empty_metadata(self):
        legacy = self.work / "rollout-legacy.jsonl"
        legacy.write_text(
            "".join(
                json.dumps(item) + "\n"
                for item in (
                    {"timestamp": "2026-10-10T00:00:00Z", "type": "turn_context", "payload": {"turn_id": "t0", "model": "gpt-5.6-sol", "effort": "low"}},
                    {"timestamp": "2026-10-10T00:00:02Z", "type": "event_msg", "payload": {
                        "type": "token_count",
                        "info": {
                            "model_context_window": 128000,
                            "last_token_usage": {"input_tokens": 42, "output_tokens": 8},
                            "total_token_usage": {"input_tokens": 42, "output_tokens": 8},
                        },
                    }},
                )
            ),
            encoding="utf-8",
        )
        meta = extract_turn_metadata([legacy])
        self.assertEqual(meta["threadTokenUsage"], {"input_tokens": 42, "output_tokens": 8})
        self.assertEqual(meta["turns"][0]["lastUsage"], {"input_tokens": 42, "output_tokens": 8})
        self.assertEqual(meta["modelContextWindow"], 128000)

        empty_rollout = self.work / "rollout-empty.jsonl"
        empty_rollout.write_text(json.dumps({"timestamp": "2026-10-10T00:00:00Z", "type": "session_meta", "payload": {}}) + "\n", encoding="utf-8")
        self.assertEqual(extract_turn_metadata([empty_rollout]), {})

        class MinimalParser:
            title = "Plain"
            start_time = "2026-10-10T00:00:00Z"
            data = [{"type": "user_message", "timestamp": "2026-10-10T00:00:01Z", "content": "hi"}]

        session = exporter._session(SimpleNamespace(SessionParser=lambda _p: MinimalParser()), "sid-empty", [SimpleNamespace(path=empty_rollout, cwd="E:/p")])
        rows = [json.loads(line) for line in session["body"].splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["type"], "user")

    def test_inline_data_uri_images_extracted_and_deduplicated(self):
        project = self.work / "project"
        project.mkdir()
        (project / "parser.py").touch()
        native = self.work / "native/sessions"
        native.mkdir(parents=True)
        rollout = native / "rollout-media.jsonl"
        rollout.write_text(json.dumps({"timestamp": "2026-11-20T00:00:00Z", "type": "session_meta", "payload": {}}) + "\n", encoding="utf-8")

        png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x11\x22\x33\x44" * 900)
        png_b64 = base64.b64encode(png_bytes).decode("ascii")
        png_sha = hashlib.sha256(png_bytes).hexdigest()
        img_payload = json.dumps({"type": "input_image", "image_url": f"data:image/png;base64,{png_b64}", "detail": "high"})

        class MediaParser:
            title = "Codex Media"
            start_time = "2026-11-20T00:00:00Z"
            data = [
                {"type": "user_message", "timestamp": "2026-11-20T00:00:01Z", "content": "check image"},
                {"type": "custom_tool_call", "timestamp": "2026-11-20T00:00:02Z", "call_id": "c1", "name": "view_image", "arguments": "{}"},
                {"type": "custom_tool_output", "timestamp": "2026-11-20T00:00:03Z", "call_id": "c1", "content": f"Output:\n{img_payload}"},
                {"type": "terminal_cmd", "timestamp": "2026-11-20T00:00:04Z", "call_id": "c2", "name": "exec", "arguments": "shot"},
                {"type": "terminal_output", "timestamp": "2026-11-20T00:00:05Z", "call_id": "c2", "output": img_payload},
            ]

        fake_upstream = SimpleNamespace(SESSIONS_DIR=native, SessionParser=lambda _p: MediaParser())
        rec = SimpleNamespace(path=rollout, cwd="E:/work/Proj")
        sid = "bbbbbbbb-1111-2222-3333-444444444444"

        def run_real(*extra_args):
            fake_upstream.SESSIONS_DIR = native
            with patch.object(exporter, "ROOT", project), patch.object(exporter, "UPSTREAM", project / "parser.py"), \
                 patch.object(exporter, "_load_upstream", return_value=fake_upstream), \
                 patch.object(exporter, "_user_groups", return_value={sid: [rec]}), \
                 patch.dict(os.environ, {"COMPUTERNAME": "TEST"}), contextlib.redirect_stdout(io.StringIO()) as buf:
                rc = exporter.main(list(extra_args))
                return rc, buf.getvalue()

        rc, _ = run_real("--dry-run")
        self.assertEqual(rc, 0)
        self.assertFalse((project / "02_storage").exists())

        rc, out1 = run_real()
        self.assertEqual(rc, 0)
        self.assertIn("exported=1 skipped=0", out1)
        expected_media = project / f"02_storage/assets/codex/TEST/media/{png_sha[:2]}/{png_sha}.png"
        self.assertTrue(expected_media.is_file())
        self.assertEqual(expected_media.read_bytes(), png_bytes)

        archive, = list((project / "02_storage/sessions").rglob("*.jsonl"))
        text = archive.read_text(encoding="utf-8")
        self.assertNotIn("data:image/png;base64,", text)
        self.assertIn(f"archive-media://assets/codex/TEST/media/{png_sha[:2]}/{png_sha}.png", text)

        rc2, out2 = run_real()
        self.assertEqual(rc2, 0)
        self.assertIn("exported=0 skipped=1", out2)

    def test_resolve_sessions_dir_ignores_t3code_injected_codex_home(self):
        default_home = self.work / "user-home" / ".codex"
        t3_base = self.work / "T3Code"
        t3_home = t3_base / "Home"
        t3_codex_home = t3_base / "CodexHome"
        standalone_codex = self.work / "standalone-codex"

        upstream_t3 = SimpleNamespace(
            DEFAULT_CODEX_HOME=str(default_home),
            ENV_CODEX_HOME=str(t3_codex_home),
            SESSIONS_DIR=t3_codex_home / "sessions",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            resolved = exporter._resolve_sessions_dir(
                upstream_t3,
                None,
                environ={"T3CODE_HOME": str(t3_home)},
            )
            self.assertEqual(resolved, default_home / "sessions")

        upstream_custom = SimpleNamespace(
            DEFAULT_CODEX_HOME=str(default_home),
            ENV_CODEX_HOME=str(standalone_codex),
            SESSIONS_DIR=standalone_codex / "sessions",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                exporter._resolve_sessions_dir(upstream_custom, None, environ={"T3CODE_THREAD_ID": "thread-1"}),
                default_home / "sessions",
            )
            self.assertEqual(
                exporter._resolve_sessions_dir(upstream_custom, None, environ={}),
                standalone_codex / "sessions",
            )
            explicit_home = self.work / "explicit-codex"
            self.assertEqual(
                exporter._resolve_sessions_dir(upstream_t3, explicit_home, environ={"T3CODE_THREAD_ID": "thread-1"}),
                explicit_home / "sessions",
            )
            plain_native = self.work / "native/sessions"
            self.assertEqual(
                exporter._resolve_sessions_dir(SimpleNamespace(SESSIONS_DIR=plain_native), None, environ={}),
                plain_native,
            )

    def test_is_t3code_session_meta_matches_originator_and_worktrees(self):
        self.assertTrue(exporter._is_t3code_session_meta({"originator": "T3 Code", "cwd": r"E:\Repo\App"}))
        self.assertTrue(exporter._is_t3code_session_meta({"originator": "t3code"}))
        self.assertTrue(exporter._is_t3code_session_meta({"originator": "t3-code"}))
        self.assertTrue(exporter._is_t3code_session_meta({}, cwd=r"C:\Users\u\.t3\worktrees\proj\branch"))
        self.assertTrue(
            exporter._is_t3code_session_meta(
                {"originator": "codex_cli_rs"},
                cwd=r"C:\Workspaces\T3Code\Home\worktrees\DemoRepo\t3-00000000-0000000000000000",
            )
        )
        self.assertFalse(exporter._is_t3code_session_meta({"originator": "codex_work_desktop", "cwd": r"E:\Repo\App"}))
        self.assertFalse(exporter._is_t3code_session_meta({"originator": "codex_cli_rs", "cwd": r"E:\Repo\worktrees\feat"}))

    def _write_codex_rollout(self, path: Path, sid: str, originator: str, cwd: str, user_text: str, extra_rows=()):
        rows = [
            {
                "timestamp": "2026-11-29T10:00:00Z",
                "type": "session_meta",
                "payload": {"id": sid, "originator": originator, "source": "vscode", "cwd": cwd, "cli_version": "0.172.0"},
            },
            {
                "timestamp": "2026-11-29T10:00:01Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": user_text},
            },
            {
                "timestamp": "2026-11-29T10:00:02Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "Done."},
            },
            *extra_rows,
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    def test_export_skips_t3code_sessions_without_publishing_media_and_keeps_normal_codex(self):
        project = self.work / "project"
        project.mkdir()
        codex_home = self.work / "codex_home"
        sessions_dir = codex_home / "sessions" / "2026" / "11" / "29"

        png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x44\x55\x66\x77" * 900)
        png_b64 = base64.b64encode(png_bytes).decode("ascii")
        img_output = json.dumps({"type": "input_image", "image_url": f"data:image/png;base64,{png_b64}", "detail": "high"})

        sid_normal = "11111111-1111-1111-1111-111111111111"
        sid_t3_orig = "22222222-2222-2222-2222-222222222222"
        sid_t3_wt = "33333333-3333-3333-3333-333333333333"

        self._write_codex_rollout(
            sessions_dir / f"rollout-2026-11-29T10-00-00-{sid_normal}.jsonl",
            sid_normal,
            "codex_work_desktop",
            r"E:\Work\RealProj",
            "Discussing <t3_code_instructions> tag in plain codex chat",
        )
        self._write_codex_rollout(
            sessions_dir / f"rollout-2026-11-29T10-01-00-{sid_t3_orig}.jsonl",
            sid_t3_orig,
            "T3 Code",
            r"E:\Work\RealProj",
            "Prompt inside T3 Code without tag",
            extra_rows=[
                {
                    "timestamp": "2026-11-29T10:01:03Z",
                    "type": "response_item",
                    "payload": {"type": "function_call", "call_id": "call_1", "name": "view_image", "arguments": "{}"},
                },
                {
                    "timestamp": "2026-11-29T10:01:04Z",
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": "call_1", "output": img_output},
                },
            ],
        )
        self._write_codex_rollout(
            sessions_dir / f"rollout-2026-11-29T10-02-00-{sid_t3_wt}.jsonl",
            sid_t3_wt,
            "codex_cli_rs",
            r"C:\Workspaces\T3Code\Home\worktrees\DemoRepo\t3-00000000-0000000000000000",
            "Worktree task",
        )

        with patch.object(exporter, "ROOT", project), \
             patch.dict(os.environ, {"COMPUTERNAME": "TEST"}), contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = exporter.main(["--codex-home", str(codex_home)])
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        self.assertIn("exported=1 skipped=0 errors=0", out)
        archives = list((project / "02_storage/sessions/codex/TEST").rglob("*.jsonl"))
        self.assertEqual(len(archives), 1)
        self.assertIn(sid_normal[:8], archives[0].name)
        self.assertFalse((project / "02_storage/assets/codex/TEST/media").exists())

    def test_export_returns_zero_when_all_sessions_are_t3code(self):
        project = self.work / "project_all_t3"
        project.mkdir()
        codex_home = self.work / "codex_home_all_t3"
        sessions_dir = codex_home / "sessions" / "2026" / "11" / "29"
        sid_t3 = "44444444-4444-4444-4444-444444444444"
        self._write_codex_rollout(
            sessions_dir / f"rollout-2026-11-29T10-03-00-{sid_t3}.jsonl",
            sid_t3,
            "T3 Code",
            r"E:\Work\RealProj",
            "Only T3 Code here",
        )

        with patch.object(exporter, "ROOT", project), \
             patch.dict(os.environ, {"COMPUTERNAME": "TEST"}), contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = exporter.main(["--codex-home", str(codex_home)])
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        self.assertIn("exported=0 skipped=1 errors=0", out)
        self.assertFalse((project / "02_storage").exists())


if __name__ == "__main__":
    unittest.main()

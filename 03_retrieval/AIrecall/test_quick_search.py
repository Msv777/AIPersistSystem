from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import airecall
import quick_search
from user_input import generated_user_row, original_user_text


class UserInputTest(unittest.TestCase):
    def test_removes_codex_workspace_injection_and_retains_typed_text(self):
        rules = ("# AGENTS.md instructions for C:\\work\\Example\n\n"
                 "<INSTRUCTIONS>Fixture rules</INSTRUCTIONS>\n"
                 "<environment_context><root>FinalSettle</root></environment_context>")
        self.assertEqual(original_user_text("codex", rules), "")
        self.assertEqual(original_user_text("codex", rules + "\n我的真实输入"), "我的真实输入")
        self.assertEqual(original_user_text("codex", "<heartbeat>FinalSettle</heartbeat>"), "")
        wrapped = "<in-app-browser-context url=\"about:blank\">FinalSettle</in-app-browser-context>\n请检查地图"
        self.assertEqual(original_user_text("codex", wrapped), "请检查地图")
        self.assertEqual(original_user_text("codex", "请检查 FinalSettle 和 AGENTS.md"), "请检查 FinalSettle 和 AGENTS.md")

    def test_cursor_wrapper_and_claude_metadata(self):
        wrapped = ("<timestamp>2026</timestamp>\n<system_notification>FinalSettle</system_notification>\n"
                   "<user_query>请检查材质</user_query>")
        self.assertEqual(original_user_text("cursor", wrapped), "请检查材质")
        self.assertEqual(original_user_text("claude", "<local-command-stdout>FinalSettle</local-command-stdout>"), "")
        self.assertEqual(original_user_text("claude", "查找灯光\n\n<system-reminder>FinalSettle</system-reminder>"), "查找灯光")
        pasted = "解释这个标签\n```xml\n<system-reminder>FinalSettle</system-reminder>\n```"
        self.assertEqual(original_user_text("claude", pasted), pasted)
        self.assertTrue(generated_user_row("claude", {"isMeta": True}))
        self.assertTrue(generated_user_row("claude", {"toolUseResult": {}}))
        self.assertFalse(generated_user_row("claude", {"isMeta": False}))
        self.assertTrue(generated_user_row("t3code", {"t3CreatedBy": "agent"}))
        self.assertFalse(generated_user_row("t3code", {"t3CreatedBy": "user"}))

    def test_old_cache_drops_noise_before_archive_refresh(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary) / "cache.sqlite"
            quick_search.init_cache(cache)
            injected = "# AGENTS.md instructions\n<INSTRUCTIONS>FinalSettle</INSTRUCTIONS>"
            with closing(quick_search.open_cache(cache)) as db, db:
                db.execute("PRAGMA user_version=0")
                db.execute("INSERT INTO archive VALUES ('sample', 123, 5)")
                db.executemany("INSERT INTO message VALUES ('sample', ?, 'user', 500, ?, ?, 'codex', '', '', '')", [
                    (1, injected, injected.casefold()),
                    (2, "FinalSettle 正文", "finalsettle 正文"),
                ])
            quick_search.init_cache(cache)
            with closing(quick_search.open_cache(cache)) as db:
                page = quick_search.search(db, "user", "FinalSettle", 0, 40, 0)
                self.assertEqual([item["preview"] for item in page["hits"]], ["FinalSettle 正文"])
                self.assertEqual(db.execute("SELECT size FROM archive").fetchone()[0], -1)


class QuickSearchTest(unittest.TestCase):
    def test_full_catalog_pages_respect_age_role_and_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            index = root / "archive.sqlite"
            cache = root / "cache.sqlite"
            quick_search.init_cache(cache)
            day = quick_search.DAY * 1000
            now = 20000 * day
            cutoff = now - 30 * day
            file = "codex/machine/project/session.jsonl"
            archive = root / file
            archive.parent.mkdir(parents=True)
            body = "Needle " + ("original message " * 40).rstrip()
            tail = "full original tail"
            stamp = datetime.fromtimestamp((now - 45 * day) / 1000, timezone.utc).isoformat()
            archive.write_text(json.dumps(dict(type="user", sessionId="sample", timestamp=stamp, message=dict(
                role="user", content=[dict(type="text", text=body), dict(type="text", text=tail)]))) + "\n",
                encoding="utf-8")
            with closing(airecall.open_index(index)) as db, db:
                db.execute("INSERT INTO conv VALUES ('sample', ?, 'codex', '', '', 'Title', ?, ?, 4)",
                           (file, now - 80 * day, now - 45 * day))
                db.executemany("INSERT INTO doc VALUES ('sample', ?, ?, ?, ?, ?, 0, ?)", [
                    (file, 2, "user", "text", now - 80 * day, "Needle older"),
                    (file, 3, "assistant", "text", now - 50 * day, "Needle reply"),
                    (file, 4, "user", "text", now - 50 * day, "# AGENTS.md instructions\n<INSTRUCTIONS>Needle</INSTRUCTIONS>"),
                    (file, 1, "user", "text", now - 45 * day, body),
                    (file, 1, "user", "text", now - 45 * day, tail),
                ])
            with closing(quick_search.open_cache(cache)) as db, patch.multiple(
                    quick_search, INDEX_PATH=index, SESSIONS=root), patch.object(airecall, "SESSIONS", root):
                request = dict(role="user", query="Needle", days=0, limit=1, before=2**63 - 1)
                stop = threading.Event()
                first = quick_search.archive_page(request, cutoff, now, stop)
                match, = first["hits"]
                self.assertTrue(first["more"])
                self.assertEqual(match["seq"], 1)
                self.assertEqual(quick_search.copy_archived(db, match)["body"], body + "\n" + tail)
                second = quick_search.archive_page(dict(request, before=match["archiveRowid"]), cutoff, now, stop)
                self.assertEqual([row["seq"] for row in second["hits"]], [2])
                self.assertFalse(second["more"])
                self.assertFalse(quick_search.archive_page(dict(request, days=60), cutoff, now, stop)["more"])
                self.assertEqual(quick_search.archive_page(dict(request, days=30), cutoff, now, stop)["hits"], [])
                self.assertEqual([row["seq"] for row in quick_search.archive_page(
                    dict(request, role="assistant"), cutoff, now, stop)["hits"]], [3])
                older_than_60 = quick_search.archive_page(dict(request, days=0, until_days=60), cutoff, now, stop)
                self.assertEqual([row["seq"] for row in older_than_60["hits"]], [2])
                self.assertFalse(older_than_60["indexStale"])
                self.assertIsNotNone(older_than_60["indexUpdatedAt"])
                stop.set()
                self.assertEqual(quick_search.archive_page(request, cutoff, now, stop)["hits"], [])

    def test_archive_page_reports_stale_or_missing_main_index_and_search_until(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            index = root / "archive.sqlite"
            cache = root / "cache.sqlite"
            quick_search.init_cache(cache)
            day = quick_search.DAY * 1000
            now = 20000 * day
            cutoff = now - 30 * day
            with closing(quick_search.open_cache(cache)) as db, db:
                db.executemany("INSERT INTO message VALUES (?, ?, 'user', ?, ?, ?, 'codex', '', '', '')", [
                    ("r1.jsonl", 1, now - 2 * day, "Alpha recent", "alpha recent"),
                    ("r2.jsonl", 1, now - 15 * day, "Alpha mid", "alpha mid"),
                ])
                seven_days_ago = quick_search.query_cutoff(7, now)
                mid_hits = quick_search.search(db, "user", "Alpha", 0, 40, cutoff, until=seven_days_ago)["hits"]
                self.assertEqual([h["file"] for h in mid_hits], ["r2.jsonl"])

            stop = threading.Event()
            request = dict(role="user", query="Alpha", days=0, until_days=30, limit=10, before=2**63 - 1)
            with patch.object(quick_search, "INDEX_PATH", index):
                missing = quick_search.archive_page(request, cutoff, now, stop)
                self.assertEqual(missing["hits"], [])
                self.assertTrue(missing["indexStale"])
                self.assertIsNone(missing["indexUpdatedAt"])

                with closing(airecall.open_index(index)) as db, db:
                    db.execute("INSERT INTO conv VALUES ('s1', 'f.jsonl', 'codex', '', '', 'T', 1, 1, 1)")
                stale_sec = (cutoff / 1000) - 3600
                import os
                os.utime(index, (stale_sec, stale_sec))
                stale = quick_search.archive_page(request, cutoff, now, stop)
                self.assertEqual(stale["hits"], [])
                self.assertTrue(stale["indexStale"])
                self.assertLess(stale["indexUpdatedAt"], cutoff)

    def test_scoped_scan_archives_updates_only_target_source_and_handles_shards(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sessions = root / "sessions"
            codex_file = sessions / "codex" / "pc" / "proj" / "c1.jsonl"
            cursor_file = sessions / "cursor" / "pc" / "proj" / "u1.jsonl"
            codex_file.parent.mkdir(parents=True)
            cursor_file.parent.mkdir(parents=True)
            stamp = datetime.now(timezone.utc).isoformat()
            cutoff = airecall.stamp_ms(stamp) - 10000

            def write_msg(path, sid, text):
                row = dict(type="user", sessionId=sid, timestamp=stamp,
                           message=dict(role="user", content=[dict(type="text", text=text)]))
                path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")

            # Make codex_file a multi-part .parts.json shard.
            from common.archive_shards import write_lines
            part_row = json.dumps(dict(
                type="user", sessionId="c1", timestamp=stamp,
                message=dict(role="user", content=[dict(type="text", text="CodexShardOne")]),
            ), ensure_ascii=False) + "\n"
            part_row2 = json.dumps(dict(
                type="user", sessionId="c1", timestamp=stamp,
                message=dict(role="user", content=[dict(type="text", text="CodexShardTwo")]),
            ), ensure_ascii=False) + "\n"
            write_lines(codex_file, [part_row, part_row2], max_bytes=max(len(part_row.encode()), len(part_row2.encode())) + 1)
            write_msg(cursor_file, "u1", "CursorInitial")

            cache = root / "cache.sqlite"
            quick_search.init_cache(cache)
            with patch.object(airecall, "SESSIONS", sessions), patch.object(quick_search, "SESSIONS", sessions):
                self.assertEqual(quick_search.scan_archives(cache, cutoff, {}, lambda **_: None), 2)
                write_msg(cursor_file, "u1", "CursorUpdatedNotYetScanned")
                # Scoped codex scan must leave cursor untouched and preserve its cache row.
                stats = {}
                self.assertEqual(quick_search.scan_archives(
                    cache, cutoff, {}, lambda **_: None, stats=stats, sources=("codex",)), 0)
                self.assertEqual(stats["total_files"], 1)
                with closing(quick_search.open_cache(cache)) as db:
                    self.assertEqual(len(quick_search.search(db, "user", "CodexShardTwo", 0, 10, cutoff)["hits"]), 1)
                    self.assertEqual(len(quick_search.search(db, "user", "CursorInitial", 0, 10, cutoff)["hits"]), 1)
                    self.assertEqual(quick_search.search(db, "user", "CursorUpdatedNotYetScanned", 0, 10, cutoff)["hits"], [])
                # Scoped cursor scan picks up the cursor change.
                self.assertEqual(quick_search.scan_archives(
                    cache, cutoff, {}, lambda **_: None, sources=("cursor",)), 1)
                with closing(quick_search.open_cache(cache)) as db:
                    self.assertEqual(len(quick_search.search(db, "user", "CursorUpdatedNotYetScanned", 0, 10, cutoff)["hits"]), 1)

    def test_ai_evidence_combines_full_history_and_recent_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary) / "cache.sqlite"
            index = Path(temporary) / "archive.sqlite"
            quick_search.init_cache(cache)
            with closing(airecall.open_index(index)) as db, db:
                db.execute("INSERT INTO conv VALUES ('session', 'fixture.jsonl', 'codex', '', 'Example', 'Title', 1, 90, 4)")
                db.executemany("INSERT INTO doc VALUES ('session', 'fixture.jsonl', ?, ?, ?, ?, 0, ?)", [
                    (1, "user", "text", 10, "SearchToken real earlier message"),
                    (2, "user", "text", 20, "# AGENTS.md instructions\n<INSTRUCTIONS>SearchToken</INSTRUCTIONS>"),
                    (3, "assistant", "text", 30, "SearchToken assistant reply"),
                    (4, "user", "command", 40, "SearchToken tool output"),
                ])
            body = "x" * 900 + " SearchToken recent message"
            with closing(quick_search.open_cache(cache)) as db, db, patch.object(quick_search, "INDEX_PATH", index):
                db.execute("INSERT INTO message VALUES ('recent.jsonl', 3, 'user', 90, ?, ?, 'codex', '', '', '')",
                           (body, body.casefold()))
                request = dict(role="user", since=1, until=100, queries=["SearchToken", "bad OR"])
                result = quick_search.search_evidence(db, request, cutoff=80)["batches"]
                self.assertIn("SearchToken recent", result[0][0]["preview"])
                self.assertEqual([(row["seq"], row["role"]) for row in result[0]],
                                 [(3, "user"), (1, "user"), (3, "assistant")])
                self.assertEqual(result[1], [])
                request["until"] = 80
                older = quick_search.search_evidence(db, request, cutoff=80)["batches"][0]
                self.assertEqual([row["preview"] for row in older],
                                 ["SearchToken real earlier message", "SearchToken assistant reply"])
                request.update(since=80, until=100, role="assistant")
                recent = quick_search.search_evidence(db, request, cutoff=80)["batches"][0]
                self.assertEqual([(row["file"], row["role"]) for row in recent], [("recent.jsonl", "user")])
                context = quick_search.evidence_context(db, dict(file="recent.jsonl", seq=3, ts=90, complete_anchor=True))
                self.assertEqual(context["rows"][0], dict(seq=3, role="user", body=body, truncated=False))
                context = quick_search.evidence_context(db, dict(file="recent.jsonl", seq=3, ts=90, full=True))
                self.assertEqual(context["rows"][0]["body"], body)

    def test_relevance_preserves_exact_filtering_and_stable_pagination(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary) / "cache.sqlite"
            quick_search.init_cache(cache)
            messages = [
                ("notes/session.jsonl", 0, "user", 70, "unit update for test", "", ""),
                ("notes/session.jsonl", 1, "user", 60, "run unit test", "", ""),
                ("notes/Unit Test.jsonl", 0, "user", 50, "add a unit test", "", ""),
                ("notes/other.jsonl", 0, "user", 50, "add a unit test", "", "Unit Test fixture"),
                ("notes/project.jsonl", 0, "user", 40, "fix unit test", "Unit Test", ""),
                ("other/project.jsonl", 0, "user", 30, "unit helper", "Unit Test", ""),
                ("notes/partial.jsonl", 0, "user", 20, "check lint", "Unit Test", "Unit Test"),
                ("notes/assistant.jsonl", 0, "assistant", 70, "run unit test", "Unit Test", ""),
                ("notes/zh.jsonl", 0, "user", 60, "启动后检查速度", "", ""),
                ("notes/zh.jsonl", 1, "user", 50, "检查启动速度", "", ""),
            ]
            with closing(quick_search.open_cache(cache)) as db, db:
                db.executemany("INSERT INTO message VALUES (?, ?, ?, ?, ?, ?, 'codex', '', ?, ?)", [
                    (file, seq, role, timestamp, body, body.casefold(), project, title)
                    for file, seq, role, timestamp, body, project, title in messages
                ])

                def page(query, offset=0, limit=40):
                    result = quick_search.search(db, "user", query, offset, limit, 0)
                    return [(hit["file"], hit["seq"]) for hit in result["hits"]], result["more"]

                expected = [
                    ("notes/project.jsonl", 0), ("notes/Unit Test.jsonl", 0), ("notes/other.jsonl", 0),
                    ("notes/session.jsonl", 1), ("notes/session.jsonl", 0),
                ]
                self.assertEqual(page("UNIT AND test", limit=2), (expected[:2], True))
                self.assertEqual(page("UNIT AND test", offset=2), (expected[2:], False))
                self.assertEqual(page('"unit test"'), (expected[:-1], False))
                self.assertEqual(page("unit test OR lint")[0], expected[:-1] + [
                    ("notes/partial.jsonl", 0), expected[-1],
                ])
                self.assertEqual(page("q|" * 200 + "lint"), ([("notes/partial.jsonl", 0)], False))
                self.assertEqual(page("启动 与 速度")[0], [("notes/zh.jsonl", 1), ("notes/zh.jsonl", 0)])
                self.assertEqual(page("", limit=1), ([("notes/session.jsonl", 0)], True))

    def test_incremental_text_index_role_filters_and_literal_operators(self):
        with tempfile.TemporaryDirectory() as base:
            base = Path(base)
            sessions = base / "sessions"
            archive = sessions / "codex" / "test-pc" / "sample" / "conversation.jsonl"
            archive.parent.mkdir(parents=True)
            cache = base / "cache.sqlite"
            quick_search.init_cache(cache)
            timestamp = datetime.now(timezone.utc).isoformat()
            cutoff = airecall.stamp_ms(timestamp) - 1000

            def row(role, blocks):
                return dict(type=role, sessionId="sample", timestamp=timestamp,
                            message=dict(role=role, content=blocks))

            def write(rows):
                archive.write_text("".join(json.dumps(item) + "\n" for item in rows), encoding="utf-8")

            first = row("user", [
                {"type": "text", "text": "查找灯光缓存"},
                {"type": "tool_use", "name": "probe", "input": "hidden"},
                {"type": "text", "text": "保留第二个块"},
            ])
            second = row("assistant", [{"type": "text", "text": "Fixture.Windows"}])
            write([first, second])

            with patch.object(airecall, "SESSIONS", sessions), patch.object(quick_search, "SESSIONS", sessions):
                scan = lambda: quick_search.scan_archives(cache, cutoff, {}, lambda **event: None)
                with closing(quick_search.open_cache(cache)) as db:
                    search = lambda role, text: quick_search.search(db, role, text, 0, 40, cutoff)["hits"]
                    self.assertEqual(scan(), 1)
                    self.assertEqual(scan(), 0)
                    self.assertEqual(len(search("user", "")), 1)
                    self.assertEqual(len(search("user", "灯光 与 缓存")), 1)
                    self.assertEqual(len(search("user", "没有 或 缓存")), 1)
                    self.assertEqual(search("user", "没有 与 缓存"), [])
                    self.assertEqual(search("user", "hidden"), [])
                    self.assertEqual(search("user", "windows"), [])
                    self.assertEqual(len(search("assistant", "windows")), 1)
                    self.assertEqual(db.execute("SELECT body FROM message WHERE role='user'").fetchone()[0],
                                     "查找灯光缓存\n保留第二个块")
                    write([row("user", [{"type": "text", "text": "刚追加的消息"}])])
                    self.assertEqual(scan(), 1)
                    self.assertEqual(search("user", "灯光"), [])
                    self.assertEqual(len(search("user", "追加")), 1)
                    archive.unlink()
                    self.assertEqual(scan(), 1)
                    self.assertEqual(search("user", ""), [])

    def test_t3code_archive_metadata_parsed_by_airecall(self):
        for schema_ver in (1, 2):
            with self.subTest(schema=schema_ver), tempfile.TemporaryDirectory() as temporary:
                sessions = Path(temporary) / "sessions"
                archive = sessions / "t3code" / "test-pc" / "_no_project" / "2026-11" / "abc.jsonl"
                archive.parent.mkdir(parents=True)
                rows = [
                    {
                        "type": "system",
                        "subtype": "t3code_archive_metadata",
                        "sessionId": "t3code:test-pc:thread:1",
                        "timestamp": "2026-11-26T00:00:00Z",
                        "message": {"role": "system", "content": [{"type": "text", "text": "标题: T3 标题"}]},
                        "t3codeArchive": {
                            "schema": schema_ver,
                            "title": "T3 元数据标题",
                            "project": "无项目",
                            "updatedAt": "2026-11-26T01:00:00Z",
                        },
                    },
                    {
                        "type": "user",
                        "sessionId": "t3code:test-pc:thread:1",
                        "timestamp": "2026-11-26T00:01:00Z",
                        "t3CreatedBy": "user",
                        "message": {"role": "user", "content": [{"type": "text", "text": "T3 问题正文"}]},
                    },
                ]
                archive.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
                with patch.object(airecall, "SESSIONS", sessions):
                    conv, docs = airecall.parse_file(archive, text_since=0)
                self.assertEqual(conv["conv_id"], "t3code:test-pc:thread:1")
                self.assertEqual(conv["project"], "无项目")
                self.assertEqual(conv["title"], "T3 元数据标题")
                self.assertEqual(len(docs), 1)
                self.assertEqual(docs[0]["text"], "T3 问题正文")

    def test_claude_archive_schema_1_and_2_parsed_by_airecall(self):
        for schema_ver in (1, 2):
            with self.subTest(schema=schema_ver), tempfile.TemporaryDirectory() as temporary:
                sessions = Path(temporary) / "sessions"
                archive = sessions / "claude" / "test-pc" / "Proj" / "2026-11" / "sess.jsonl"
                archive.parent.mkdir(parents=True)
                rows = [
                    {
                        "type": "system",
                        "subtype": "claude_archive_metadata",
                        "sessionId": "claude:test-pc:scope:native-1",
                        "timestamp": "2026-11-26T00:00:00Z",
                        "message": {"role": "system", "content": [{"type": "text", "text": "标题: Claude 会话"}]},
                        "claudeArchive": {"schema": schema_ver, "identity": "claude:test-pc:scope:native-1"},
                    },
                    {
                        "type": "user",
                        "sessionId": "native-1",
                        "timestamp": "2026-11-26T00:01:00Z",
                        "message": {"role": "user", "content": [{"type": "text", "text": "Claude 问题正文"}]},
                    },
                ]
                archive.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
                with patch.object(airecall, "SESSIONS", sessions):
                    conv, docs = airecall.parse_file(archive, text_since=0)
                self.assertEqual(conv["conv_id"], "claude:test-pc:scope:native-1")
                self.assertEqual(conv["project"], "Proj")
                self.assertEqual(len(docs), 1)
                self.assertEqual(docs[0]["text"], "Claude 问题正文")

    def test_refresh_writes_detailed_log_next_to_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sessions = root / "sessions"
            archive = sessions / "codex" / "test-pc" / "sample" / "conversation.jsonl"
            archive.parent.mkdir(parents=True)
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            cutoff = now_ms - 30 * quick_search.DAY * 1000
            stamp = datetime.now(timezone.utc).isoformat()
            archive.write_text(
                json.dumps(dict(
                    type="user", sessionId="sample", timestamp=stamp,
                    message=dict(role="user", content=[dict(type="text", text="测试日志刷新")]),
                )) + "\n",
                encoding="utf-8",
            )
            cache = root / "cache.sqlite"
            index = root / "missing-index.sqlite"
            quick_search.init_cache(cache)

            def fake_run(cmd, **kwargs):
                script_name = Path(cmd[3]).name
                if "codex" in script_name:
                    return SimpleNamespace(returncode=1, stderr="line1\nmock boom\n")
                return SimpleNamespace(returncode=0, stderr="")

            real_log = quick_search.REFRESH_LOG
            real_existed = real_log.exists()
            with patch.multiple(quick_search, SESSIONS=sessions, INDEX_PATH=index), \
                 patch.object(airecall, "SESSIONS", sessions), \
                 patch.object(quick_search.subprocess, "run", side_effect=fake_run):
                events = []
                quick_search.refresh(
                    cache, cutoff, ("cursor", "codex"),
                    lambda **event: events.append(event),
                    launch_ms=now_ms - 250,
                )

            log_file = cache.with_name("adias-refresh.log")
            self.assertTrue(log_file.is_file())
            log_text = log_file.read_text(encoding="utf-8")
            self.assertIn("refresh start sources=cursor,codex", log_text)
            self.assertIn("indexed_activity seconds=", log_text)
            self.assertIn("index stage=initial", log_text)
            self.assertIn("collect source=cursor", log_text)
            self.assertIn("collect source=codex", log_text)
            self.assertIn("stderr=mock boom", log_text)
            self.assertIn("index stage=after=", log_text)
            self.assertIn("refresh finished seconds=", log_text)
            self.assertIn("launch_to_done_s=", log_text)
            self.assertEqual(events[-1]["errors"], ["codex"])
            self.assertEqual(real_log.exists(), real_existed)

    def test_earliest_history_ts_uses_main_index_and_cache_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            index = root / "archive.sqlite"
            cache = root / "cache.sqlite"
            quick_search.init_cache(cache)
            missing_index = root / "missing.sqlite"
            day = quick_search.DAY * 1000
            now = 20000 * day
            cutoff = now - 30 * day
            with closing(airecall.open_index(index)) as db, db:
                db.execute("INSERT INTO conv VALUES ('s1', 'f1.jsonl', 'codex', '', '', 'T1', ?, ?, 1)", (now - 400 * day, now - 10 * day))
                db.execute("INSERT INTO conv VALUES ('s2', 'f2.jsonl', 'cursor', '', '', 'T2', 0, ?, 1)", (now - 500 * day,))
            with closing(quick_search.open_cache(cache)) as cdb, cdb:
                with patch.object(quick_search, "INDEX_PATH", index):
                    self.assertEqual(quick_search.earliest_history_ts(cdb), now - 500 * day)
                    page = quick_search.archive_page(
                        dict(role="user", query="Anything", days=0, limit=5, before=2**63 - 1),
                        cutoff, now, threading.Event(),
                    )
                    self.assertEqual(page["earliestTs"], now - 500 * day)
                with patch.object(quick_search, "INDEX_PATH", missing_index):
                    self.assertIsNone(quick_search.earliest_history_ts(cdb))
                    cdb.execute("INSERT INTO message VALUES ('f.jsonl', 1, 'user', ?, 'hi', 'hi', 'codex', '', '', '')", (now - 20 * day,))
                    self.assertEqual(quick_search.earliest_history_ts(cdb), now - 20 * day)

    def test_search_highlights_and_deep_snippets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache.sqlite"
            index = root / "archive.sqlite"
            quick_search.init_cache(cache)

            short_body = "Here is an alpha match right at the start."
            deep_body = (
                "这是开头的任务说明，保持前几句完整显示。"
                + ("中间背景补充句子。 " * 35)
                + "关键位置里提到了 AlphaMarker 的具体修复。"
                + ("后续无关说明内容。 " * 35)
                + "补充说明在这里。请自行验证。"
            )
            dup_body = (
                "这是DemoTask起始句，需要先看规范。"
                "接着读E:\\My\\Doc\\SKILL.md不要拆断。\n"
                + ("中间铺垫句子，展示其他处理流程。 " * 25)
                + "\nC:\\work\\DemoProject_240920\\assets\\sample_bg.png"
                + "\nC:\\work\\DemoProject_240920\\assets\\sample_bg.png\n"
                + ("更多中间说明，间隔一段距离。 " * 25)
                + "\n另一处提到 DemoConfig 的不同段落配置。"
                + ("补充背景长段。 " * 25)
                + "\n命名也改.然后把WeaponLight接好。"
                + ("尾前补充。 " * 20)
                + "请核对最终结果。自行验证."
            )
            multi_body = (
                ("prefix text sentence. " * 25)
                + "First AlphaBeta spot in paragraph one."
                + (" middle filler sentence. " * 28)
                + "Second AlphaBeta location with CenterMarker nearby."
                + (" spacer filler sentence. " * 28)
                + "Third AlphaBeta far away here."
                + (" extra filler sentence. " * 20)
                + "Final AlphaBeta closing summary sentence."
            )
            diverse_body = (
                "Head mentions AlphaTerm right away.\n"
                + ("Spacer sentence without match here. " * 25)
                + "Middle repeats AlphaTerm alone here.\n"
                + ("Spacer sentence without match here. " * 25)
                + "Important BetaTerm explains the fix here.\n"
                + ("Spacer sentence without match here. " * 20)
                + "Closing sentence wraps up."
            )
            tiny_gap_body = (
                "Opening sentence leads right in. "
                "Middle AlphaGap appears very soon after. "
                "Closing sentence finishes cleanly."
            )
            unicode_body = (
                "🚀🔥 Opening context sentence. "
                + ("Filler sentence text. " * 25)
                + " Straße und CaféMarker出现在这里。 "
                + ("Filler sentence text. " * 25)
                + "Ending note."
            )

            with closing(airecall.open_index(index)) as idb, idb:
                idb.execute("INSERT INTO conv VALUES ('s-old', 'old.jsonl', 'codex', '', 'Proj', 'OldTitle', 1, 100, 1)")
                idb.execute("INSERT INTO doc VALUES ('s-old', 'old.jsonl', 1, 'user', 'text', 100, 0, ?)", (multi_body,))

            with closing(quick_search.open_cache(cache)) as db, db:
                rows = [
                    ("short.jsonl", 0, "user", 500, short_body),
                    ("deep.jsonl", 0, "user", 490, deep_body),
                    ("dup.jsonl", 0, "user", 485, dup_body),
                    ("multi.jsonl", 0, "user", 480, multi_body),
                    ("diverse.jsonl", 0, "user", 470, diverse_body),
                    ("tiny.jsonl", 0, "user", 465, tiny_gap_body),
                    ("unicode.jsonl", 0, "user", 460, unicode_body),
                ]
                db.executemany(
                    "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?, 'codex', '', 'Proj', 'Title')",
                    [(f, seq, role, ts, body, body.casefold()) for f, seq, role, ts, body in rows],
                )

                # Empty query keeps fast path without displayParts and preserves raw 450-char preview.
                empty_hits = quick_search.search(db, "user", "", 0, 10, 0)["hits"]
                for hit in empty_hits:
                    self.assertNotIn("displayParts", hit)
                    self.assertNotIn("headParts", hit)
                    self.assertNotIn("snippets", hit)
                deep_empty = next(h for h in empty_hits if h["file"] == "deep.jsonl")
                self.assertEqual(deep_empty["preview"], deep_body[:450])

                # Short message is shown whole without mosaic/badge tokens, highlighting the match.
                short_hits = quick_search.search(db, "user", "alpha", 0, 10, 0)["hits"]
                short_entry = next(h for h in short_hits if h["file"] == "short.jsonl")
                self.assertIn(["alpha", 1], short_entry["displayParts"])
                self.assertNotIn("headParts", short_entry)
                self.assertNotIn("snippets", short_entry)
                self.assertEqual("".join(t for t, _ in short_entry["displayParts"]), short_body)
                self.assertFalse(any(st in (3, 4, 5) for _, st in short_entry["displayParts"]))

                # Long message: Head stops cleanly on Sentence 0 with mosaic dissolution into next sentence,
                # resumes via mosaic fade-in, preserves expanded Tail, and avoids spurious +N badge when 0 hidden.
                deep_hits = quick_search.search(db, "user", "alphamarker", 0, 10, 0)["hits"]
                self.assertEqual(len(deep_hits), 1)
                dp = deep_hits[0]["displayParts"]
                joined_deep = "".join(t for t, _ in dp)
                self.assertEqual(deep_hits[0]["preview"], deep_body[:450])
                self.assertIn("这是开头的任务说明", joined_deep)
                self.assertIn(["AlphaMarker", 1], dp)
                self.assertIn("补充说明在这里", joined_deep)
                self.assertIn("请自行验证。", joined_deep)
                fade_outs = [t for t, st in dp if st == 3]
                fade_ins = [t for t, st in dp if st == 4]
                self.assertTrue(fade_outs and len(fade_outs[0].strip()) >= 5)
                self.assertIn("中间背景", fade_outs[0])
                self.assertTrue(fade_ins)
                self.assertFalse(any(st == 5 for _, st in dp))
                row = db.execute(
                    "SELECT body FROM message WHERE file=? AND seq=? AND ts=? AND substr(body, 1, 450)=?",
                    (deep_hits[0]["file"], deep_hits[0]["seq"], deep_hits[0]["ts"], deep_hits[0]["preview"]),
                ).fetchone()
                self.assertIsNotNone(row)

                # Deduplication keeps unique sample_bg.png path once; omitted occurrence triggers yellow '+1 Demo' badge;
                # file path '.' and Chinese ASCII-period split behave cleanly.
                dup_hits = quick_search.search(db, "user", "demo", 0, 10, 0)["hits"]
                self.assertEqual(len(dup_hits), 1)
                dup_dp = dup_hits[0]["displayParts"]
                dup_crisp_text = "".join(t for t, st in dup_dp if st in (0, 1))
                self.assertEqual(dup_crisp_text.count("sample_bg.png"), 1)
                self.assertIn("SKILL.md", dup_crisp_text)
                self.assertIn("DemoConfig", dup_crisp_text)
                self.assertIn("请核对最终结果。自行验证.", dup_crisp_text)
                self.assertNotIn("然后把WeaponLight接好", dup_crisp_text)
                self.assertIn(["+1 Demo", 5], dup_dp)

                # Multi-match long message: cap middle passages, highlight all visible terms, and show '+1 AlphaBeta' badge.
                multi_hits = quick_search.search(db, "user", "alphabeta centermarker", 0, 10, 0)["hits"]
                self.assertEqual(len(multi_hits), 1)
                multi_dp = multi_hits[0]["displayParts"]
                multi_joined = "".join(t for t, st in multi_dp if st != 5)
                self.assertIn("Final AlphaBeta closing summary sentence.", multi_joined)
                self.assertEqual({t for t, st in multi_dp if st == 1}, {"AlphaBeta", "CenterMarker"})
                self.assertLessEqual(len([ln for ln in multi_joined.splitlines() if ln.strip()]), 4)
                self.assertIn(["+1 AlphaBeta", 5], multi_dp)

                # Multi-keyword diversity: AlphaTerm in head -> middle prioritizes BetaTerm (all shown -> no +N badge).
                div_hits = quick_search.search(db, "user", "alphaterm betaterm", 0, 10, 0)["hits"]
                self.assertEqual(len(div_hits), 1)
                self.assertEqual({t for t, st in div_hits[0]["displayParts"] if st == 1}, {"AlphaTerm", "BetaTerm"})
                self.assertIn("Important BetaTerm explains the fix here.", "".join(t for t, _ in div_hits[0]["displayParts"]))
                self.assertFalse(any(st == 5 for _, st in div_hits[0]["displayParts"]))

                # Tiny-gap messages stay unified without mosaic fades or badges.
                tiny_hits = quick_search.search(db, "user", "alphagap", 0, 10, 0)["hits"]
                self.assertEqual(len(tiny_hits), 1)
                self.assertEqual("".join(t for t, _ in tiny_hits[0]["displayParts"]), tiny_gap_body)
                self.assertFalse(any(st in (3, 4, 5) for _, st in tiny_hits[0]["displayParts"]))

                # Emoji surrogates & casefold expansion ('ß' -> 'ss') map back to exact original words without fading highlights.
                uni_hits = quick_search.search(db, "user", "strasse cafémarker", 0, 10, 0)["hits"]
                self.assertEqual(len(uni_hits), 1)
                self.assertEqual(
                    [t for t, st in uni_hits[0]["displayParts"] if st == 1],
                    ["Straße", "CaféMarker"],
                )

                # archive_page() emits displayParts while copy_archived() succeeds on untouched preview.
                with patch.object(quick_search, "INDEX_PATH", index):
                    arch_page = quick_search.archive_page(
                        dict(role="user", query="AlphaBeta", days=0, limit=5, before=2**63 - 1),
                        cutoff=200, now=1000, stop=threading.Event(),
                    )
                    self.assertEqual(len(arch_page["hits"]), 1)
                    arch_hit = arch_page["hits"][0]
                    self.assertEqual(arch_hit["preview"], multi_body[:450])
                    self.assertIn(["AlphaBeta", 1], arch_hit["displayParts"])
                    copied = quick_search.copy_archived(db, arch_hit)
                    self.assertEqual(copied["body"], multi_body)

    def test_query_syntax_operators_metadata_and_date_filters(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache.sqlite"
            index = root / "archive.sqlite"
            quick_search.init_cache(cache)

            now_dt = datetime(2026, 11, 28, 15, 0, 0).astimezone()
            now_ms = int(now_dt.timestamp() * 1000)
            ts_today = int(datetime(2026, 11, 28, 10, 0, 0, tzinfo=now_dt.tzinfo).timestamp() * 1000)
            ts_yest = int(datetime(2026, 11, 27, 18, 0, 0, tzinfo=now_dt.tzinfo).timestamp() * 1000)
            ts_nov05 = int(datetime(2026, 11, 5, 12, 0, 0, tzinfo=now_dt.tzinfo).timestamp() * 1000)
            ts_oct10 = int(datetime(2026, 10, 10, 9, 0, 0, tzinfo=now_dt.tzinfo).timestamp() * 1000)
            ts_jun15 = int(datetime(2026, 6, 15, 9, 0, 0, tzinfo=now_dt.tzinfo).timestamp() * 1000)
            cutoff = now_ms - 30 * quick_search.DAY * 1000

            with closing(airecall.open_index(index)) as idb, idb:
                idb.executemany(
                    "INSERT INTO conv VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    [
                        ("c-oct", "oct.jsonl", "claude", "WORKSTATION-A", "DemoArtEditor", "灯光状态对比", ts_oct10, ts_oct10),
                        ("c-jun", "jun.jsonl", "codex", "LAPTOP-DEV", "DemoArt", "Summer Asset Check", ts_jun15, ts_jun15),
                    ],
                )
                idb.executemany(
                    "INSERT INTO doc VALUES (?, ?, 1, 'user', 'text', ?, 0, ?)",
                    [
                        ("c-oct", "oct.jsonl", ts_oct10, "StoreAvatarPreview check * literal and DemoAvatarPreview"),
                        ("c-jun", "jun.jsonl", ts_jun15, "Legacy June Demo*Wildcard? Nope DemoAssetPreview only."),
                    ],
                )

            with closing(quick_search.open_cache(cache)) as db, db:
                msgs = [
                    ("m1.jsonl", 0, "user", ts_today, "DemoAvatarPreview needs WeaponLight without legacy", "claude", "WORKSTATION-A", "DemoArt", "Avatar 灯光"),
                    ("m2.jsonl", 0, "user", ts_today, "C:\\work\\DemoProject_240920\\3D_Files\\0_SubProject\\DemoStoreAvatarPreview\\test.png hello! a!=b", "codex", "WORKSTATION-A", "DemoArt", "灯光报错"),
                    ("m3.jsonl", 0, "user", ts_yest, "LogPython:Error in VirtualLight UI path Demo\nPreview across line", "cursor", "LAPTOP-DEV", "ToolSuite", "Virtual UI"),
                    ("m4.jsonl", 0, "user", ts_nov05, "C:\\Logs\\Trace Demo*Preview literal star phrase here!", "t3code", "WORKSTATION", "EngineCore", "Star Check"),
                ]
                db.executemany(
                    "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(f, s, r, ts, b, b.casefold(), src, mac, proj, title) for f, s, r, ts, b, src, mac, proj, title in msgs],
                )

                def hit_files(query, since=0, until=None):
                    parsed = quick_search.parse_query(query, now=now_ms)
                    res = quick_search.search(db, "user", query, 0, 40, since, until=until, now=now_ms, parsed=parsed, cache_cutoff=cutoff)
                    return [h["file"] for h in res["hits"]], res

                # 1. Space (AND) and OR / |
                files, _ = hit_files("WeaponLight | VirtualLight")
                self.assertEqual(set(files), {"m1.jsonl", "m3.jsonl"})
                files, _ = hit_files("DemoAvatarPreview WeaponLight OR C:\\Logs\\Trace")
                self.assertEqual(set(files), {"m1.jsonl", "m4.jsonl"})

                # 2. ! Negation (attached, spaced, quoted, pure !, mid/end literal '!', negated wildcard)
                files, _ = hit_files("Demo !UI !\"literal star\"")
                self.assertEqual(set(files), {"m1.jsonl", "m2.jsonl"})
                files, _ = hit_files("hello! a!=b")
                self.assertEqual(files, ["m2.jsonl"])
                files, _ = hit_files("!Demo")
                self.assertEqual(files, [])
                files, res_pure_neg = hit_files("!HOST_NOT_IN_BODY_UI")
                self.assertEqual(set(files), {"m1.jsonl", "m2.jsonl", "m3.jsonl", "m4.jsonl"})
                self.assertNotIn("displayParts", res_pure_neg["hits"][0])
                files, _ = hit_files("Demo !Demo*Preview")
                self.assertEqual(files, ["m3.jsonl"])

                # 3. * Wildcard (same-line match vs cross-newline reject, compact highlight vs anchor highlight, literal quoted)
                files, res_wc = hit_files("Demo*Preview")
                self.assertEqual(set(files), {"m1.jsonl", "m2.jsonl", "m4.jsonl"})
                m1_hl = [t for t, st in next(h for h in res_wc["hits"] if h["file"] == "m1.jsonl")["displayParts"] if st == 1]
                self.assertEqual(m1_hl, ["DemoAvatarPreview"])
                m2_hl = [t for t, st in next(h for h in res_wc["hits"] if h["file"] == "m2.jsonl")["displayParts"] if st == 1]
                # Long wildcard match (>40 chars across path) highlights both anchor tokens cleanly.
                self.assertEqual(m2_hl, ["Demo", "Preview"])

                files, _ = hit_files("Demo * Preview")
                self.assertEqual(set(files), {"m1.jsonl", "m2.jsonl", "m4.jsonl"})
                files, _ = hit_files("*AvatarPreview")
                self.assertEqual(set(files), {"m1.jsonl", "m2.jsonl"})
                files, _ = hit_files('"Demo*Preview"')
                self.assertEqual(files, ["m4.jsonl"])

                # 4. Syntax error validation
                for bad in ("*", "!*", "!", "Demo *", "! OR foo", '"unclosed', '""', "date:notadate", "date:2026-02-30", "date:2026-11..2026-10", "project:"):
                    with self.assertRaises(ValueError, msg=bad):
                        quick_search.parse_query(bad, now=now_ms)

                # 5. Metadata filters (machine/title/project) + non-field path protection + queryMeta chips
                files, res_meta = hit_files('machine:WORKSTATION-* 工程:DemoArt !标题:"报错"')
                self.assertEqual(files, ["m1.jsonl"])
                self.assertEqual(
                    [c["label"] for c in res_meta["queryMeta"]["filters"]],
                    ["机器: WORKSTATION-*", "项目: DemoArt", "排除标题: 报错"],
                )
                files, _ = hit_files("LogPython:Error")
                self.assertEqual(files, ["m3.jsonl"])

                # 6. Date filters: today, yesterday, YYYY-MM-DD, YYYY-MM, range, relative, negated, needsArchive
                parsed_today = quick_search.parse_query("Demo date:today", now=now_ms)
                files, res_today = hit_files("Demo date:today", since=max(cutoff, parsed_today.date_since_ms), until=parsed_today.date_until_ms)
                self.assertEqual(set(files), {"m1.jsonl", "m2.jsonl"})
                self.assertEqual(res_today["queryMeta"]["date"]["label"], "今天")
                self.assertFalse(res_today["queryMeta"]["date"]["needsArchive"])

                parsed_7d = quick_search.parse_query("Demo date:7d", now=now_ms)
                self.assertEqual(parsed_7d.date_label, "近7天")

                parsed_jun = quick_search.parse_query("project:DemoArt date:2026-06", now=now_ms)
                self.assertEqual(parsed_jun.date_label, "26/06")
                meta_jun = quick_search._query_meta_payload(parsed_jun, cutoff)
                self.assertTrue(meta_jun["date"]["needsArchive"])

                # Negated date excludes today's records
                files, res_neg_d = hit_files("!date:今天 Demo")
                self.assertEqual(set(files), {"m3.jsonl", "m4.jsonl"})
                self.assertEqual(res_neg_d["queryMeta"]["date"]["label"], "!今天")

                # 7. Archive page supports date:, metadata-only queries, !negation, pure *suffix, and copy_archived
                with patch.object(quick_search, "INDEX_PATH", index):
                    jun_arch = quick_search.archive_page(
                        dict(role="user", query="project:DemoArt date:2026-06", days=0, limit=10, before=2**63 - 1),
                        cutoff=cutoff, now=now_ms, stop=threading.Event(),
                    )
                    self.assertEqual([h["file"] for h in jun_arch["hits"]], ["jun.jsonl"])

                    oct_arch = quick_search.archive_page(
                        dict(role="user", query="Demo*Preview machine:WORKSTATION-* !ToolSuite", days=0, limit=10, before=2**63 - 1),
                        cutoff=cutoff, now=now_ms, stop=threading.Event(),
                    )
                    self.assertEqual([h["file"] for h in oct_arch["hits"]], ["oct.jsonl"])
                    self.assertIn(["DemoAvatarPreview", 1], oct_arch["hits"][0]["displayParts"])
                    copied = quick_search.copy_archived(db, oct_arch["hits"][0])
                    self.assertIn("StoreAvatarPreview check", copied["body"])

                    suffix_arch = quick_search.archive_page(
                        dict(role="user", query="*AssetPreview date:2026", days=0, limit=10, before=2**63 - 1),
                        cutoff=cutoff, now=now_ms, stop=threading.Event(),
                    )
                    self.assertEqual([h["file"] for h in suffix_arch["hits"]], ["jun.jsonl"])

                # 8. Compact 6-digit YYMMDD and 8-digit YYYYMMDD date formats + invalid checks
                p_6 = quick_search.parse_query("Demo date:261128", now=now_ms)
                self.assertEqual(p_6.date_label, "26/11/28")
                files, _ = hit_files("Demo date:261128", since=p_6.date_since_ms, until=p_6.date_until_ms)
                self.assertEqual(set(files), {"m1.jsonl", "m2.jsonl"})
                p_6range = quick_search.parse_query("Demo date:261001..261128", now=now_ms)
                self.assertEqual(p_6range.date_label, "26/10/01->26/11/28")
                p_8 = quick_search.parse_query("Demo date:20261127", now=now_ms)
                self.assertEqual(p_8.date_label, "26/11/27")
                with self.assertRaises(ValueError):
                    quick_search.parse_query("date:260230", now=now_ms)

                # 9. collect_facets merges archive + cache deduplicated by file and ranks by conversation count
                with closing(airecall.open_index(index)) as idb, idb:
                    idb.executemany(
                        "INSERT INTO conv VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                        [
                            ("c-extra1", "m1.jsonl", "claude", "WORKSTATION-A", "DemoArt", "Dup", ts_today, ts_today),
                            ("c-extra2", "old-extra.jsonl", "codex", "workstation-a", "DemoWorkspaceRepo", "Arch", ts_jun15, ts_jun15),
                            ("c-extra3", "old-none.jsonl", "codex", "LAPTOP-DEV", "无项目", "None", ts_jun15, ts_jun15),
                        ],
                    )
                with patch.object(quick_search, "INDEX_PATH", index):
                    facets = quick_search.collect_facets(db)
                    self.assertEqual(
                        facets["machines"],
                        [
                            {"value": "WORKSTATION-A", "count": 4},
                            {"value": "LAPTOP-DEV", "count": 3},
                            {"value": "WORKSTATION", "count": 1},
                        ],
                    )
                    proj_names = [item["value"] for item in facets["projects"]]
                    self.assertEqual(facets["projects"][0], {"value": "DemoArt", "count": 3})
                    # Placeholder '无项目' is sorted after real workspace root names
                    self.assertGreater(proj_names.index("无项目"), proj_names.index("DemoWorkspaceRepo"))

    def test_archive_page_metadata_fast_path_cursor_and_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sessions = root / "sessions"
            cache = root / "cache.sqlite"
            index = root / "archive.sqlite"
            quick_search.init_cache(cache)

            now_dt = datetime(2026, 11, 28, 15, 0, 0).astimezone()
            now_ms = int(now_dt.timestamp() * 1000)
            cutoff = now_ms - 30 * quick_search.DAY * 1000

            def write_session(rel: str, conv_id: str, entries: list[tuple[str, str]]) -> tuple[int, int]:
                fp = sessions / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                lines = []
                stamps = []
                for ts_iso, text in entries:
                    lines.append(
                        json.dumps(
                            {
                                "type": "user",
                                "sessionId": conv_id,
                                "timestamp": ts_iso,
                                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
                            },
                            ensure_ascii=False,
                        )
                    )
                    stamps.append(airecall.stamp_ms(ts_iso))
                fp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return min(stamps), max(stamps)

            r1 = "codex/WORKSTATION-A/DemoTag/2026-07/s1.jsonl"
            r2 = "codex/WORKSTATION-A/DemoTag/2026-08/s2.jsonl"
            long_msg = (
                "First message in DemoTag older archive with *StarTokenMiddle* marker.\n"
                + ("Background context line for length check. " * 20)
                + "\nClosing confirmation line."
            )
            c1, l1 = write_session(
                r1,
                "c-ltx-1",
                [
                    ("2026-07-22T10:00:00+08:00", long_msg),
                    ("2026-07-22T11:00:00+08:00", "Second DemoTag user prompt in July"),
                ],
            )
            c2, l2 = write_session(
                r2,
                "c-ltx-2",
                [
                    ("2026-08-05T09:00:00+08:00", "Third DemoTag message in August"),
                ],
            )

            with closing(airecall.open_index(index)) as idb, idb:
                # Deliberately leave doc empty to prove non-FTS path uses conv + JSONL files on disk.
                idb.executemany(
                    "INSERT INTO conv VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    [
                        ("c-ltx-1", r1.replace("/", "\\"), "codex", "WORKSTATION-A", "DemoTag", "July Work", c1, l1),
                        ("c-ltx-2", r2.replace("/", "\\"), "codex", "WORKSTATION-A", "DemoTag", "Aug Work", c2, l2),
                    ],
                )

            with closing(quick_search.open_cache(cache)) as db, patch.multiple(
                airecall, SESSIONS=sessions, INDEX_PATH=index
            ), patch.multiple(quick_search, SESSIONS=sessions, INDEX_PATH=index):
                # 1. Non-matching machine/date returns 0 hits immediately without scanning doc
                empty_arch = quick_search.archive_page(
                    dict(
                        role="user",
                        query="machine:WORKSTATION-B date:25-04-03..26-02-01 project:DemoTag",
                        days=0,
                        limit=40,
                        before=2**63 - 1,
                    ),
                    cutoff=cutoff,
                    now=now_ms,
                    stop=threading.Event(),
                )
                self.assertEqual(empty_arch["hits"], [])
                self.assertFalse(empty_arch["more"])

                # 2. Matching metadata+date without body text streams from JSONL and paginates via nextCursor
                page1 = quick_search.archive_page(
                    dict(
                        role="user",
                        query="machine:WORKSTATION-A date:26-07-21..26-08-05 project:DemoTag",
                        days=0,
                        limit=2,
                        before=2**63 - 1,
                    ),
                    cutoff=cutoff,
                    now=now_ms,
                    stop=threading.Event(),
                )
                self.assertEqual(len(page1["hits"]), 2)
                self.assertTrue(page1["more"])
                self.assertTrue(page1["nextCursor"].startswith("v1:"))
                self.assertNotIn("archiveRowid", page1["hits"][0])

                page2 = quick_search.archive_page(
                    dict(
                        role="user",
                        query="machine:WORKSTATION-A date:26-07-21..26-08-05 project:DemoTag",
                        days=0,
                        limit=2,
                        before=2**63 - 1,
                        cursor=page1["nextCursor"],
                    ),
                    cutoff=cutoff,
                    now=now_ms,
                    stop=threading.Event(),
                )
                self.assertEqual(len(page2["hits"]), 1)
                self.assertFalse(page2["more"])

                all_keys = [(h["file"], h["seq"]) for h in page1["hits"] + page2["hits"]]
                self.assertEqual(len(set(all_keys)), 3)

                # 3. copy_message works for disk-streamed hit (no archiveRowid, empty message table) and checks preview
                long_hit = next(h for h in page1["hits"] + page2["hits"] if h["preview"].startswith("First message"))
                copied = quick_search.copy_message(db, long_hit)
                self.assertEqual(copied["body"], long_msg)
                with self.assertRaises(ValueError):
                    quick_search.copy_message(db, dict(long_hit, preview="stale preview"))

                # 4. Leading-* wildcard + metadata query computes displayParts via disk streaming
                wc_arch = quick_search.archive_page(
                    dict(
                        role="user",
                        query="*StarTokenMiddle* project:DemoTag date:26-07-21..26-08-05",
                        days=0,
                        limit=10,
                        before=2**63 - 1,
                    ),
                    cutoff=cutoff,
                    now=now_ms,
                    stop=threading.Event(),
                )
                self.assertEqual(len(wc_arch["hits"]), 1)
                self.assertIn(["StarTokenMiddle", 1], wc_arch["hits"][0]["displayParts"])

    def test_load_conversation_dialog_grouping_windowing_and_detail(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sessions = root / "sessions"
            rel_cursor = "cursor/PC-A/MyProj/2026-11/2026-11-29_10-00_Fix_Shader_ab12cd34.jsonl"
            rel_claude = "claude/PC-A/MyProj/2026-11/s-claude.jsonl"
            rel_t3 = "t3code/PC-A/MyProj/2026-11/s-t3.jsonl"

            fp_cur = sessions / rel_cursor
            fp_cur.parent.mkdir(parents=True, exist_ok=True)
            cur_rows = [
                {"type": "system", "sessionId": "s1", "timestamp": "2026-11-29T10:00:00+08:00", "message": {"role": "system", "content": [{"type": "text", "text": "Fix Shader Bug"}]}},
                {
                    "type": "user", "sessionId": "s1", "timestamp": "2026-11-29T10:00:10+08:00",
                    "cursorUserInput": [{"type": "text", "text": "Check AlphaShader bug"}, {"type": "image", "source": {"type": "file"}}],
                    "message": {"role": "user", "content": [{"type": "text", "text": "<user_query>Check AlphaShader bug</user_query>"}]},
                },
                {
                    "type": "assistant", "sessionId": "s1", "timestamp": "2026-11-29T10:00:15+08:00", "cursorModel": "claude-3-7-sonnet",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "Inspecting shader entry point"},
                            {"type": "tool_use", "name": "read_file", "input": {"Path": "E:\\Proj\\Shader.hlsl"}},
                            {"type": "tool_result", "content": "ok line 1", "is_error": False},
                            {"type": "command", "content": "<command-name>compile</command-name> <command-args>hlsl /check</command-args>"},
                            {"type": "text", "text": "Found the bug in AlphaShader:\n```hlsl\nfloat3 c = 0;\n```"},
                        ],
                    },
                },
                {
                    "type": "user", "sessionId": "s1", "timestamp": "2026-11-29T10:01:00+08:00",
                    "message": {"role": "user", "content": [{"type": "text", "text": "<user_query>Now patch it</user_query>"}]},
                },
                {
                    "type": "assistant", "sessionId": "s1", "timestamp": "2026-11-29T10:01:20+08:00",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_result", "content": "syntax fail", "is_error": True},
                            {"type": "text", "text": "Patched and verified."},
                        ],
                    },
                },
            ]
            fp_cur.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in cur_rows) + "\n", encoding="utf-8")

            fp_cla = sessions / rel_claude
            fp_cla.parent.mkdir(parents=True, exist_ok=True)
            cla_rows = [
                {"type": "user", "sessionId": "c1", "timestamp": "2026-11-29T11:00:00+08:00", "message": {"role": "user", "content": [{"type": "text", "text": "Real prompt\n\n<system-reminder>ignore</system-reminder>"}]}},
                {"type": "user", "sessionId": "c1", "timestamp": "2026-11-29T11:00:02+08:00", "toolUseResult": {"status": "ok"}, "message": {"role": "user", "content": [{"type": "tool_result", "content": "tool output blob"}]}},
                {"type": "assistant", "sessionId": "c1", "timestamp": "2026-11-29T11:00:05+08:00", "message": {"role": "assistant", "model": "claude-sonnet-4", "content": [{"type": "text", "text": "All clean."}]}},
            ]
            fp_cla.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in cla_rows) + "\n", encoding="utf-8")

            fp_t3 = sessions / rel_t3
            fp_t3.parent.mkdir(parents=True, exist_ok=True)
            t3_rows = [
                {"type": "system", "subtype": "t3code_archive_metadata", "sessionId": "t1", "timestamp": "2026-11-29T12:00:00+08:00", "t3codeArchive": {"schema": 2, "project": "MyProj", "title": "T3 Thread Title"}},
                {"type": "user", "sessionId": "t1", "timestamp": "2026-11-29T12:00:05+08:00", "t3CreatedBy": "user", "message": {"role": "user", "content": [{"type": "text", "text": "User ask"}]}},
                {"type": "user", "sessionId": "t1", "timestamp": "2026-11-29T12:00:06+08:00", "t3CreatedBy": "agent", "message": {"role": "user", "content": [{"type": "text", "text": "Delegated child prompt"}]}},
                {"type": "assistant", "sessionId": "t1", "timestamp": "2026-11-29T12:00:10+08:00", "t3Model": "gpt-5", "message": {"role": "assistant", "content": [{"type": "text", "text": "Agent answer"}]}},
            ]
            fp_t3.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in t3_rows) + "\n", encoding="utf-8")

            with patch.multiple(airecall, SESSIONS=sessions), patch.multiple(quick_search, SESSIONS=sessions):
                res = quick_search.load_conversation({"file": rel_cursor.replace("/", "\\"), "anchorSeq": 3, "query": "AlphaShader !noise"})
                self.assertEqual(res["title"], "Fix Shader Bug")
                self.assertEqual(res["sessionId"], "s1")
                self.assertEqual(res["dialogCount"], 4)
                self.assertEqual(
                    [it["dialogIndex"] for it in res["items"] if it["kind"] in ("user", "assistant")],
                    [1, 2, 3, 4],
                )
                self.assertEqual([it["kind"] for it in res["items"]], ["user", "activity", "assistant", "user", "activity", "assistant"])
                self.assertEqual(res["items"][0]["text"], "Check AlphaShader bug")
                self.assertEqual(res["items"][0]["attachments"], ["[图片]"])
                self.assertEqual(res["items"][1]["thinkCount"], 1)
                self.assertEqual(res["items"][1]["toolCount"], 1)
                self.assertEqual(res["items"][1]["commandCount"], 1)
                self.assertEqual(res["items"][1]["resultCount"], 1)
                self.assertIn("read_file", res["items"][1]["summary"])
                self.assertEqual(res["items"][4]["errorCount"], 1)
                self.assertEqual(res["anchorIndex"], 2)
                self.assertEqual(res["highlightTerms"], ["alphashader"])

                # Lazy detail fetch for a single collapsed activity block + path traversal rejection
                act_entry = res["items"][1]["entries"][1]
                detail = quick_search.load_conversation_detail({"file": rel_cursor, "seq": act_entry["seq"], "blockIdx": act_entry["blockIdx"]})
                self.assertIn("Shader.hlsl", detail["text"])
                with self.assertRaises(ValueError):
                    quick_search.load_conversation({"file": "../escape.jsonl"})

                # Generated user rows in Claude & T3 Code do not create user bubbles
                cla_res = quick_search.load_conversation({"file": rel_claude, "anchorSeq": 1})
                self.assertEqual([it["kind"] for it in cla_res["items"]], ["user", "activity", "assistant"])
                self.assertEqual(cla_res["items"][0]["text"], "Real prompt")

                t3_res = quick_search.load_conversation({"file": rel_t3, "anchorSeq": 2})
                self.assertEqual(t3_res["title"], "T3 Thread Title")
                self.assertEqual([it["kind"] for it in t3_res["items"]], ["user", "assistant"])
                self.assertEqual(t3_res["userCount"], 1)

                # Mega-conversation windowing via small windowLimit
                fp_big = sessions / "codex/PC-A/MyProj/2026-11/big.jsonl"
                fp_big.parent.mkdir(parents=True, exist_ok=True)
                big_rows = []
                for turn in range(60):
                    big_rows.append({"type": "user", "sessionId": "b1", "timestamp": f"2026-11-29T10:{turn:02d}:00Z", "message": {"role": "user", "content": [{"type": "text", "text": f"Question {turn}"}]}})
                    big_rows.append({"type": "assistant", "sessionId": "b1", "timestamp": f"2026-11-29T10:{turn:02d}:05Z", "message": {"role": "assistant", "content": [{"type": "text", "text": f"Answer {turn}"}]}})
                fp_big.write_text("\n".join(json.dumps(r) for r in big_rows) + "\n", encoding="utf-8")
                win = quick_search.load_conversation({"file": "codex/PC-A/MyProj/2026-11/big.jsonl", "anchorSeq": 71, "windowLimit": 40})
                self.assertEqual(win["sessionId"], "b1")
                self.assertEqual(win["dialogCount"], 120)
                self.assertTrue(win["hasEarlier"])
                self.assertTrue(win["hasLater"])
                self.assertGreaterEqual(win["anchorIndex"], 0)
                self.assertEqual(win["items"][win["anchorIndex"]]["seq"], 71)
                self.assertEqual(win["items"][win["anchorIndex"]]["dialogIndex"], 71)



class AirecallBuildTest(unittest.TestCase):
    def test_build_batch_delete_and_bulk_rebuild(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sessions = root / "sessions"
            index = root / "data" / "index.sqlite"
            proj_dir = sessions / "codex" / "test-pc" / "sample"
            proj_dir.mkdir(parents=True)

            def write_session(name: str, conv_id: str, text: str) -> None:
                row = {
                    "type": "user",
                    "sessionId": conv_id,
                    "timestamp": "2026-11-27T00:00:00Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": text}]},
                }
                (proj_dir / f"{name}.jsonl").write_text(
                    json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8"
                )

            def run_build() -> tuple[str, dict]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    airecall.build(False)
                out = buf.getvalue()
                return out, json.loads(out.strip().splitlines()[-1])

            def hit_sessions(token: str) -> list[str]:
                with closing(sqlite3.connect(index)) as db:
                    hits = airecall.run_search(db, airecall.build_match([token], "AND"), "", 0, 0, 10, False)
                    return [h["session"] for h in hits]

            write_session("s1", "conv-1", "AlphaOldToken")
            write_session("s2", "conv-2", "BetaOldToken")
            write_session("s3", "conv-3", "GammaKeepToken")

            with patch.multiple(airecall, SESSIONS=sessions, INDEX_PATH=index):
                _, st1 = run_build()
                self.assertEqual((st1["files_scanned"], st1["files_reparsed"], st1["conversations"]), (3, 3, 3))
                self.assertEqual(hit_sessions("AlphaOldToken"), ["conv-1"])
                self.assertEqual(hit_sessions("BetaOldToken"), ["conv-2"])
                self.assertEqual(hit_sessions("GammaKeepToken"), ["conv-3"])

                _, st2 = run_build()
                self.assertEqual((st2["files_scanned"], st2["files_reparsed"], st2["conversations"]), (3, 0, 0))

                # Small batch update (< BULK_REBUILD_THRESHOLD) merges doc DELETEs via temp table.
                write_session("s1", "conv-1", "AlphaUpdatedLongerToken")
                write_session("s2", "conv-2", "BetaUpdatedLongerToken")
                out3, st3 = run_build()
                self.assertNotIn("rebuilding full index", out3)
                self.assertEqual((st3["files_scanned"], st3["files_reparsed"], st3["conversations"]), (3, 2, 2))
                self.assertEqual(hit_sessions("AlphaOldToken"), [])
                self.assertEqual(hit_sessions("BetaOldToken"), [])
                self.assertEqual(hit_sessions("AlphaUpdatedLongerToken"), ["conv-1"])
                self.assertEqual(hit_sessions("BetaUpdatedLongerToken"), ["conv-2"])
                self.assertEqual(hit_sessions("GammaKeepToken"), ["conv-3"])

                # Large batch (>= BULK_REBUILD_THRESHOLD) wipes and rebuilds cleanly.
                write_session("s1", "conv-1", "AlphaBulkRebuiltEvenLongerToken")
                write_session("s2", "conv-2", "BetaBulkRebuiltEvenLongerToken")
                with patch.object(airecall, "BULK_REBUILD_THRESHOLD", 2):
                    out4, st4 = run_build()
                self.assertIn("rebuilding full index (modified=2)", out4)
                self.assertEqual((st4["files_scanned"], st4["files_reparsed"], st4["conversations"]), (3, 3, 3))
                self.assertEqual(hit_sessions("AlphaUpdatedLongerToken"), [])
                self.assertEqual(hit_sessions("BetaUpdatedLongerToken"), [])
                self.assertEqual(hit_sessions("AlphaBulkRebuiltEvenLongerToken"), ["conv-1"])
                self.assertEqual(hit_sessions("BetaBulkRebuiltEvenLongerToken"), ["conv-2"])
                self.assertEqual(hit_sessions("GammaKeepToken"), ["conv-3"])


if __name__ == "__main__":
    unittest.main()

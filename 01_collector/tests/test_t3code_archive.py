"""Unit tests for T3 Code collector: WAL backup, sidecar enrichment, degradation, and Layer 3."""

from base64 import b64encode
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "01_collector"), str(ROOT / "03_retrieval" / "AIrecall")]

from common.archive_shards import iter_lines
from common.claude_sources import digest
from scripts.export_t3code import main as cli_main, run
import airecall
import quick_search


MACHINE = "test-pc"
THREAD_MAIN = "11111111-1111-1111-1111-111111111111"
THREAD_DELEGATED = (
    "thread:delegated-task:command%3Amcp%3A123456%3Adelegate-task%3Aabcdef0123456789abcdef0123456789"
)
AG_CONV_ID = "e8fc13df-6b22-41dd-9547-972ddedddcd2"
STAMP_BASE = 1795500000


def varint(value: int) -> bytes:
    encoded = bytearray()
    while value >= 128:
        encoded.append(128 | (value & 127))
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def proto(*entries) -> bytes:
    data = bytearray()
    for number, value in entries:
        if isinstance(value, int):
            data.extend(varint(number << 3) + varint(value))
        else:
            raw = value.encode("utf-8") if isinstance(value, str) else value
            data.extend(varint((number << 3) | 2) + varint(len(raw)) + raw)
    return bytes(data)


def iso(offset: int) -> str:
    return datetime.fromtimestamp(STAMP_BASE + offset, timezone.utc).isoformat().replace("+00:00", "Z")


class T3CodeArchiveTest(unittest.TestCase):
    def setUp(self):
        (ROOT / "temp").mkdir(exist_ok=True)
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.root = Path(self.resources.enter_context(tempfile.TemporaryDirectory(dir=ROOT / "temp")))
        self.t3_home = self.root / "t3home"
        self.userdata = self.t3_home / "userdata"
        self.userdata.mkdir(parents=True)
        (self.userdata / "desktop-last-started-version").write_text("0.1.12-test.1\n", encoding="utf-8")

        self.att_dir = self.userdata / "attachments"
        self.att_dir.mkdir()
        self.att_id = f"{THREAD_MAIN}-att01"
        self.att_file = self.att_dir / f"{self.att_id}.png"
        self.att_file.write_bytes(b"png-fixture-bytes")

        # Antigravity sidecar directory using sha256("antigravity")
        ag_hash = hashlib.sha256(b"antigravity").hexdigest()
        self.acp_root = self.userdata / "providers" / "antigravity" / ag_hash / "antigravity-acp"
        self.ag_steps_out = self.acp_root / "brain" / AG_CONV_ID / ".system_generated/steps/1/output.txt"
        self.ag_steps_out.parent.mkdir(parents=True)
        self.ag_steps_out.write_text("Expanded sidecar Read output", encoding="utf-8")

        self.ag_db_path = self.acp_root / "conversations" / f"{AG_CONV_ID}.db"
        self.ag_db_path.parent.mkdir(parents=True)
        self.ag_db = self.resources.enter_context(closing(sqlite3.connect(self.ag_db_path)))
        self.ag_db.execute("PRAGMA journal_mode=WAL")
        self.ag_db.execute(
            "CREATE TABLE steps(idx INTEGER PRIMARY KEY, step_type, status, metadata, step_payload, step_format, error_details)"
        )
        self._insert_ag_step(1, "call_read_1", "Read", {}, f"truncated see {self.ag_steps_out.as_uri()}.")
        self._insert_ag_step(
            2,
            "call_edit_1",
            "edit_file",
            {"Path": "foo.py", "Replacement": "bar"},
            "Made 1 replacement in foo.py",
        )
        self._insert_ag_step(3, "call_search_1", "search_web", {"query": "needle"}, "Web search results here")
        self.ag_db.commit()

        # Core statev2.sqlite with WAL
        self.db_path = self.userdata / "statev2.sqlite"
        self.db = self.resources.enter_context(closing(sqlite3.connect(self.db_path)))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(
            """
            CREATE TABLE effect_sql_migrations (migration_id INTEGER PRIMARY KEY, name TEXT, created_at TEXT);
            CREATE TABLE projection_projects (
                project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT,
                scripts_json TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT
            );
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, default_provider TEXT,
                runtime_mode TEXT, interaction_mode TEXT, active_provider_thread_id TEXT,
                created_at TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT,
                payload_json TEXT, provider_instance_id TEXT
            );
                CREATE TABLE orchestration_v2_projection_runs (
                run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, provider TEXT,
                provider_thread_id TEXT, status TEXT, requested_at TEXT, completed_at TEXT,
                payload_json TEXT, provider_instance_id TEXT
            );
            CREATE TABLE orchestration_v2_projection_run_attempts (
                attempt_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, attempt_ordinal INTEGER,
                root_node_id TEXT, provider TEXT, provider_thread_id TEXT, provider_turn_id TEXT,
                status TEXT, payload_json TEXT, provider_instance_id TEXT
            );
            CREATE TABLE orchestration_v2_projection_provider_turns (
                provider_turn_id TEXT PRIMARY KEY, thread_id TEXT, provider_thread_id TEXT,
                node_id TEXT, run_attempt_id TEXT, ordinal INTEGER, status TEXT,
                started_at TEXT, completed_at TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_provider_threads (
                provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, owner_node_id TEXT,
                provider TEXT, provider_session_id TEXT, status TEXT,
                first_run_ordinal INTEGER, last_run_ordinal INTEGER, updated_at TEXT,
                payload_json TEXT, driver TEXT, provider_instance_id TEXT
            );
            CREATE TABLE scheduled_tasks (
                task_id TEXT PRIMARY KEY, title TEXT, prompt TEXT, enabled INTEGER,
                schedule_json TEXT, project_id TEXT, thread_id TEXT,
                workspace_strategy_json TEXT, model_selection_json TEXT,
                runtime_mode TEXT, interaction_mode TEXT, created_by TEXT,
                creation_source TEXT, created_at TEXT, updated_at TEXT,
                next_run_at TEXT, last_run_at TEXT, last_run_status TEXT,
                last_run_error TEXT, run_count INTEGER,
                webhook_token TEXT, webhook_secret TEXT,
                last_run_webhook_delivery_id TEXT, thread_mode TEXT
            );
            CREATE TABLE orchestration_v2_projection_context_transfers (
                context_transfer_id TEXT PRIMARY KEY, source_thread_id TEXT, target_thread_id TEXT,
                target_run_id TEXT, type TEXT, status TEXT, source_provider TEXT, target_provider TEXT,
                updated_at TEXT, payload_json TEXT, source_provider_instance_id TEXT, target_provider_instance_id TEXT
            );
            CREATE TABLE orchestration_v2_projection_turn_items (
                turn_item_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, node_id TEXT,
                provider_thread_id TEXT, provider_turn_id TEXT, parent_item_id TEXT,
                ordinal INTEGER, type TEXT, status TEXT, updated_at TEXT, payload_json TEXT,
                inline_work_output INTEGER DEFAULT 0
            );
            CREATE TABLE orchestration_v2_turn_item_positions (
                thread_id TEXT, turn_item_id TEXT, ordinal INTEGER, PRIMARY KEY (thread_id, turn_item_id)
            );
            CREATE TABLE orchestration_v2_projection_messages (
                message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, node_id TEXT,
                role TEXT, streaming INTEGER, created_at TEXT, updated_at TEXT, payload_json TEXT
            );
            """
        )
        self._seed_db()
        self.sessions = self.root / "02_storage" / "sessions"

    def _insert_ag_step(self, idx: int, call_id: str, name: str, args: dict, output: str):
        call = proto((1, call_id), (2, name), (3, json.dumps(args)))
        meta = proto((1, proto((1, STAMP_BASE + idx))), (4, call))
        payload = proto((1, 132), (4, 3), (5, meta), (140, proto((2, proto((1, output))))))
        self.ag_db.execute("INSERT INTO steps VALUES (?,?,3,?,?,0,NULL)", (idx, 132, meta, payload))

    def _add_item(self, thread_id, run_id, item_id, ordinal, item_type, status, offset, payload, *, pt_id="pt-ag", turn_id=None):
        full = {
            "id": item_id,
            "threadId": thread_id,
            "runId": run_id,
            "nodeId": f"node:{item_id}",
            "providerThreadId": pt_id,
            "providerTurnId": turn_id,
            "ordinal": ordinal,
            "status": status,
            "startedAt": iso(offset),
            "completedAt": iso(offset + 1),
            "updatedAt": iso(offset + 1),
            "type": item_type,
            **payload,
        }
        self.db.execute(
            "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
            (item_id, thread_id, run_id, f"node:{item_id}", pt_id, turn_id, None, ordinal, item_type, status, iso(offset + 1), json.dumps(full)),
        )
        self.db.execute(
            "INSERT INTO orchestration_v2_turn_item_positions VALUES (?,?,?)",
            (thread_id, item_id, ordinal),
        )

    def _seed_db(self):
        self.db.execute("INSERT INTO effect_sql_migrations VALUES (111, 'SupersededRunAttemptIndex', ?)", (iso(0),))
        self.real_proj_dir = str(self.root / "work" / "RealProject")
        self.db.executemany(
            "INSERT INTO projection_projects VALUES (?,?,?,'[]',?,?,NULL)",
            [
                ("proj-real", "RealProject", self.real_proj_dir, iso(0), iso(1)),
                ("proj-none", "No project", str(self.t3_home / "scratch"), iso(0), iso(1)),
            ],
        )
        self.db.executemany(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?,?)",
            [
                (
                    THREAD_MAIN,
                    "proj-real",
                    "Main T3 Session",
                    "antigravity",
                    "full-access",
                    "default",
                    "pt-ag",
                    iso(1),
                    iso(50),
                    None,
                    json.dumps({
                        "createdBy": "user",
                        "creationSource": "web",
                        "runtimeMode": "full-access",
                        "interactionMode": "default",
                        "modelSelection": {"instanceId": "antigravity", "model": "gemini-pro-orchestrator-neon"},
                        "settledAt": iso(50),
                        "pinnedAt": iso(12),
                        "snoozedAt": iso(20),
                        "snoozedUntil": iso(30),
                        "pullRequests": [{"number": 42, "state": "open"}],
                        "lineage": {"parentThreadId": None, "relationshipToParent": None, "rootThreadId": THREAD_MAIN},
                    }),
                    "antigravity",
                ),
                (
                    THREAD_DELEGATED,
                    "proj-none",
                    "Delegated No Project",
                    "codex",
                    "full-access",
                    "default",
                    "pt-codex",
                    iso(10),
                    iso(60),
                    None,
                    json.dumps({
                        "createdBy": "agent",
                        "creationSource": "mcp",
                        "forkedFrom": {"type": "run", "threadId": THREAD_MAIN, "runId": "run-1"},
                        "lineage": {"parentThreadId": THREAD_MAIN, "relationshipToParent": "subagent", "rootThreadId": THREAD_MAIN},
                    }),
                    "codex",
                ),
            ],
        )
        self.db.executemany(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "run-1", THREAD_MAIN, 1, "antigravity", "pt-ag", "completed", iso(1), iso(45),
                    json.dumps({
                        "userMessageId": "msg-user-1",
                        "startedAt": iso(2),
                        "providerInstanceId": "antigravity",
                        "modelSelection": {
                            "instanceId": "antigravity",
                            "model": "gemini-pro-orchestrator-neon",
                            "options": [{"id": "thought_level", "value": "high"}],
                        },
                    }),
                    "antigravity",
                ),
                (
                    "run-2", THREAD_MAIN, 2, "codex", "pt-ag", "rolled_back", iso(46), iso(50),
                    json.dumps({
                        "startedAt": iso(46),
                        "providerInstanceId": "codex",
                        "modelSelection": {
                            "instanceId": "codex",
                            "model": "gpt-6-luna",
                            "options": [{"id": "reasoningEffort", "value": "high"}],
                        },
                    }),
                    "codex",
                ),
                (
                    "run-d1", THREAD_DELEGATED, 1, "codex", "pt-codex", "completed", iso(10), iso(60),
                    json.dumps({
                        "startedAt": iso(10),
                        "modelSelection": {"instanceId": "codex", "model": "gpt-6-luna"},
                    }),
                    "codex",
                ),
            ],
        )
        self.db.executemany(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("att-1", THREAD_MAIN, "run-1", 1, "n-1", "antigravity", "pt-ag", "pturn-1", "completed", "{}", "antigravity"),
                ("att-2", THREAD_MAIN, "run-2", 1, "n-2", "codex", "pt-ag", "pturn-2", "completed", "{}", "codex"),
                ("att-d1", THREAD_DELEGATED, "run-d1", 1, "n-d1", "codex", "pt-codex", "pturn-d1", "completed", "{}", "codex"),
            ],
        )
        self.db.executemany(
            "INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "pturn-1", THREAD_MAIN, "pt-ag", "n-1", "att-1", 1, "completed", iso(2), iso(45),
                    json.dumps({
                        "model": None,
                        "turnTokenUsage": {"inputTokens": 1200, "outputTokens": 300, "cachedInputTokens": 400},
                    }),
                ),
                (
                    "pturn-2", THREAD_MAIN, "pt-ag", "n-2", "att-2", 1, "completed", iso(46), iso(50),
                    json.dumps({
                        "model": "gpt-6-luna",
                        "tokenUsage": {"usedTokens": 500, "maxTokens": 400000, "inputTokens": 450, "outputTokens": 50},
                        "turnTokenUsage": {"models": ["gpt-6-luna"], "inputTokens": 450, "outputTokens": 50},
                    }),
                ),
                (
                    "pturn-d1", THREAD_DELEGATED, "pt-codex", "n-d1", "att-d1", 1, "completed", iso(10), iso(60),
                    json.dumps({"model": "gpt-6-luna"}),
                ),
            ],
        )
        self.db.executemany(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,'node-0',?, 'ps-1','idle',1,2,?,?,?,?)",
            [
                (
                    "pt-ag",
                    THREAD_MAIN,
                    "antigravity",
                    iso(45),
                    json.dumps({
                        "nativeThreadRef": {"driver": "antigravity", "nativeId": AG_CONV_ID},
                        "contextUsage": {"usedTokens": 1500, "maxTokens": 475000},
                    }),
                    "antigravity",
                    "antigravity",
                ),
                (
                    "pt-codex",
                    THREAD_DELEGATED,
                    "codex",
                    iso(60),
                    json.dumps({"nativeThreadRef": {"driver": "codex", "nativeId": "codex-1"}}),
                    "codex",
                    "codex",
                ),
            ],
        )
        self.db.execute(
            "INSERT INTO scheduled_tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "scheduled-task:task-1",
                "Daily Sync",
                "Run sync now",
                1,
                json.dumps({"type": "fixed_time", "timeOfDay": "05:00"}),
                "proj-real",
                THREAD_MAIN,
                json.dumps({"type": "root"}),
                json.dumps({"instanceId": "codex", "model": "gpt-6-luna", "options": [{"id": "reasoningEffort", "value": "high"}]}),
                "full-access",
                "default",
                "user",
                "mcp",
                iso(5),
                iso(6),
                iso(100),
                iso(50),
                "completed",
                None,
                3,
                "SECRET_TOKEN_XYZ",
                "SECRET_KEY_ABC",
                None,
                "fresh_session",
            ),
        )

        # Items for THREAD_MAIN
        self._add_item(
            THREAD_MAIN, "run-1", "it-user", 1, "user_message", "completed", 2,
            {
                "createdBy": "user", "creationSource": "web", "inputIntent": "turn_start",
                "messageId": "msg-user-1", "text": "T3 用户真实问题",
                "attachments": [{"id": self.att_id, "name": "image.png", "type": "image", "mimeType": "image/png"}],
            },
        )
        self._add_item(THREAD_MAIN, "run-1", "it-reason", 2, "reasoning", "completed", 3, {"text": "Inner thought"})
        self._add_item(
            THREAD_MAIN, "run-1", "it-read", 3, "dynamic_tool", "completed", 4,
            {"nativeItemRef": {"driver": "antigravity", "nativeId": "call_read_1"}, "toolName": "Read", "input": {"Path": "foo.py"}},
        )
        self._add_item(
            THREAD_MAIN, "run-1", "it-img", 4, "dynamic_tool", "completed", 5,
            {
                "nativeItemRef": {"driver": "codex", "nativeId": "exec-img"},
                "toolName": "unreal.take_screenshot",
                "input": {"width": 10},
                "output": [
                    {"type": "text", "text": "Captured"},
                    {"type": "image", "data": b64encode(b"fake-png-data").decode(), "mimeType": "image/png"},
                ],
            },
        )
        self._add_item(
            THREAD_MAIN, "run-1", "it-cmd", 5, "command_execution", "completed", 6,
            {"input": "echo hello", "output": "hello\n", "exitCode": 0},
        )
        self._add_item(
            THREAD_MAIN, "run-1", "it-fc", 6, "file_change", "completed", 7,
            {"nativeItemRef": {"driver": "antigravity", "nativeId": "call_edit_1"}, "fileName": "foo.py"},
        )
        self._add_item(
            THREAD_MAIN, "run-1", "it-fs", 7, "file_search", "completed", 8,
            {"nativeItemRef": {"driver": "antigravity", "nativeId": "call_search_1"}, "pattern": "needle"},
        )
        self._add_item(
            THREAD_MAIN, "run-1", "it-uir", 8, "user_input_request", "completed", 9,
            {"requestId": "req-1", "questions": [{"id": "q1", "header": "Pick"}], "questionAnswer": {"answers": {"q1": "1"}}},
        )
        self._add_item(
            THREAD_MAIN, "run-1", "it-sub", 9, "subagent", "completed", 10,
            {"subagentId": "sub-1", "title": "Child", "childThreadId": THREAD_DELEGATED, "prompt": "Do work", "result": "Child done"},
        )
        self._add_item(
            THREAD_MAIN, "run-1", "it-ho", 10, "handoff", "completed", 11,
            {
                "summary": "Handoff summary",
                "fromModelSelections": [{"instanceId": "codex", "model": "gpt-6.2-sol"}],
                "fromProviderThreadIds": ["pt-codex-old"],
                "toProviderThreadId": "pt-ag",
                "fromProviderInstanceIds": ["codex"],
                "toProviderInstanceId": "antigravity",
                "toModel": "gemini-pro-orchestrator-neon",
                "strategy": "full_thread_summary",
            },
            turn_id="pturn-1",
        )
        self._add_item(THREAD_MAIN, "run-1", "it-todo", 11, "todo_list", "completed", 12, {"steps": [{"text": "Step 1", "status": "completed"}]}, turn_id="pturn-1")
        self._add_item(
            THREAD_MAIN, "run-1", "it-cp", 12, "checkpoint", "completed", 13,
            {"files": [{"path": "src/a.py", "kind": "modified", "additions": 3, "deletions": 1}]},
            turn_id="pturn-1",
        )
        self._add_item(THREAD_MAIN, "run-1", "it-notif", 13, "notification", "completed", 14, {"outcome": "updated", "summary": "Resumed thread"})
        self._add_item(THREAD_MAIN, "run-1", "it-sys", 14, "system_notice", "completed", 15, {"message": "Notice text"})
        self._add_item(THREAD_MAIN, "run-1", "it-err", 15, "error", "failed", 16, {"failure": {"class": "err", "message": "Boom"}})
        self._add_item(THREAD_MAIN, "run-1", "it-irq", 16, "run_interrupt_request", "completed", 17, {"message": "Stop"})
        self._add_item(THREAD_MAIN, "run-1", "it-irs", 17, "run_interrupt_result", "interrupted", 18, {"message": "Stopped"})
        self._add_item(THREAD_MAIN, "run-1", "it-cmp", 18, "compaction", "completed", 19, {"driver": "codex", "title": "Compacted"})
        self._add_item(
            THREAD_MAIN, "run-1", "it-asst", 19, "assistant_message", "completed", 20,
            {"messageId": "msg-asst-1", "text": "T3 助手完整回答"},
            turn_id="pturn-1",
        )
        # Rolled-back turn item (second run with Codex GPT-6 Luna High)
        self._add_item(
            THREAD_MAIN, "run-2", "it-rb", 20, "assistant_message", "completed", 48,
            {"messageId": "msg-asst-rb", "text": "Rolled back answer"},
            turn_id="pturn-2",
        )
        # Delegated item in THREAD_DELEGATED (agent-created user prompt)
        self._add_item(
            THREAD_DELEGATED, "run-d1", "it-del-user", 1, "user_message", "completed", 11,
            {"createdBy": "agent", "creationSource": "mcp", "inputIntent": "turn_start", "messageId": "msg-del-1", "text": "Delegated machine prompt"},
            pt_id="pt-codex",
            turn_id="pturn-d1",
        )
        # Messages table: includes a duplicate notification (should dedup) + delegatedCompletion (must merge)
        self.db.executemany(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,0,?,?,?)",
            [
                ("msg-user-1", THREAD_MAIN, "run-1", "n1", "user", iso(2), iso(2), json.dumps({"text": "T3 用户真实问题"})),
                ("msg-asst-1", THREAD_MAIN, "run-1", "n2", "assistant", iso(20), iso(20), json.dumps({"text": "T3 助手完整回答"})),
                (
                    "msg-notif-dup", THREAD_MAIN, "run-1", "n3", "user", iso(14), iso(14),
                    json.dumps({"notification": {"outcome": "updated", "summary": "Resumed thread"}, "text": ""}),
                ),
                (
                    "msg-del-comp", THREAD_MAIN, "run-1", "n4", "user", iso(21), iso(21),
                    json.dumps({
                        "createdBy": "agent", "creationSource": "server",
                        "text": "Delegated completion wake",
                        "delegatedCompletion": {"childThreadId": THREAD_DELEGATED},
                    }),
                ),
            ],
        )
        self.db.commit()

    def test_full_pipeline_wal_sidecar_and_quick_search(self):
        dry = run(self.root, self.t3_home, MACHINE, dry_run=True)
        self.assertEqual(dry["status"], "ok")
        self.assertEqual(dry["collectorSchema"], 2)
        self.assertEqual(dry["exported"], 2)
        self.assertEqual(dry["scheduledTasks"], 1)
        self.assertEqual(dry["scheduledTasksUpdated"], 1)
        self.assertFalse(self.sessions.exists())
        sched_file = self.root / "02_storage" / "sync" / f"t3code-{MACHINE}-scheduled-tasks.json"
        self.assertFalse(sched_file.exists())

        res = run(self.root, self.t3_home, MACHINE)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["collectorSchema"], 2)
        self.assertEqual(res["t3codeVersion"], "0.1.12-test.1")
        self.assertEqual(res["schemaMigration"]["id"], 111)
        self.assertEqual((res["exported"], res["withoutProject"]), (2, 1))
        self.assertEqual(res["sidecar"]["expandedOutputFiles"], 1)
        self.assertEqual(res["inlineImagesExtracted"], 1)
        self.assertEqual(res["attachmentsSaved"], 1)
        self.assertEqual(res["scheduledTasks"], 1)
        self.assertEqual(res["scheduledTasksUpdated"], 1)

        files = sorted(self.sessions.rglob("*.jsonl"))
        self.assertEqual(len(files), 2)
        delegated_file = [p for p in files if p.name.startswith("delegated_")][0]
        main_file = [p for p in files if p.stem == THREAD_MAIN][0]
        self.assertIn("_no_project", delegated_file.parts)

        # Scheduled tasks snapshot exported and scrubbed of webhook secrets/tokens
        self.assertTrue(sched_file.is_file())
        sched_raw = sched_file.read_text(encoding="utf-8")
        self.assertNotIn("SECRET_TOKEN_XYZ", sched_raw)
        self.assertNotIn("SECRET_KEY_ABC", sched_raw)
        sched_data = json.loads(sched_raw)
        self.assertEqual(sched_data["schema"], 2)
        self.assertEqual(len(sched_data["tasks"]), 1)
        task0 = sched_data["tasks"][0]
        self.assertEqual(task0["taskId"], "scheduled-task:task-1")
        self.assertEqual(task0["project"], "RealProject")
        self.assertEqual(task0["threadArchiveId"], f"t3code:{MACHINE}:{THREAD_MAIN}")
        self.assertEqual(task0["threadMode"], "fresh_session")
        self.assertEqual(task0["modelSelection"]["model"], "gpt-6-luna")
        self.assertTrue(task0["hasWebhookToken"])
        self.assertTrue(task0["hasWebhookSecret"])

        # Workspace index updated for real project
        idx = json.loads((self.root / "02_storage/index" / f"{MACHINE}.projects.json").read_text(encoding="utf-8"))
        self.assertEqual(idx.get(self.real_proj_dir), "RealProject")

        # Validate main archive contents
        rows = [json.loads(line) for line in iter_lines(main_file)]
        header = rows[0]["t3codeArchive"]
        self.assertEqual(header["schema"], 2)
        self.assertEqual(header["project"], "RealProject")
        self.assertEqual(header["t3codeVersion"], "0.1.12-test.1")
        self.assertEqual(header["createdBy"], "user")
        self.assertEqual(header["creationSource"], "web")
        self.assertEqual(header["runtimeMode"], "full-access")
        self.assertEqual(header["interactionMode"], "default")
        self.assertEqual(header["settledAt"], iso(50))
        self.assertEqual(header["pinnedAt"], iso(12))
        self.assertEqual(header["snoozedAt"], iso(20))
        self.assertEqual(header["snoozedUntil"], iso(30))
        self.assertEqual(header["pullRequests"], [{"number": 42, "state": "open"}])
        self.assertEqual(header["providerThreads"][0]["contextUsage"], {"usedTokens": 1500, "maxTokens": 475000})
        self.assertEqual(len(header["runs"]), 2)
        self.assertEqual(header["runs"][0]["modelSelection"]["model"], "gemini-pro-orchestrator-neon")
        self.assertEqual(header["runs"][0]["turnTokenUsage"]["inputTokens"], 1200)
        self.assertEqual(header["runs"][1]["executedModel"], "gpt-6-luna")
        self.assertEqual(header["runs"][1]["tokenUsage"]["usedTokens"], 500)
        self.assertEqual(header["attachments"][0]["sha256"], digest(self.att_file))
        att_stored = self.root / "02_storage" / header["attachments"][0]["path"]
        self.assertEqual(att_stored.read_bytes(), self.att_file.read_bytes())

        # Per-message model & options, handoff models, checkpoint files
        user_row = next(r for r in rows if r.get("uuid", "").endswith(":it-user"))
        self.assertEqual(user_row["t3Model"]["model"], "gemini-pro-orchestrator-neon")
        self.assertEqual(user_row["t3Model"]["options"], [{"id": "thought_level", "value": "high"}])
        asst1_row = next(r for r in rows if r.get("uuid", "").endswith(":it-asst"))
        self.assertEqual(asst1_row["message"]["model"], "gemini-pro-orchestrator-neon")
        self.assertEqual(asst1_row["t3Model"]["providerInstanceId"], "antigravity")
        reason_row = next(r for r in rows if r.get("uuid", "").endswith(":it-reason"))
        self.assertEqual(reason_row["message"]["model"], "gemini-pro-orchestrator-neon")
        ho_row = next(r for r in rows if r.get("uuid", "").endswith(":it-ho"))
        self.assertEqual(ho_row["t3TurnItem"]["fromModelSelections"], [{"instanceId": "codex", "model": "gpt-6.2-sol"}])
        self.assertEqual(ho_row["t3TurnItem"]["fromProviderThreadIds"], ["pt-codex-old"])
        self.assertEqual(ho_row["t3TurnItem"]["toProviderThreadId"], "pt-ag")
        cp_row = next(r for r in rows if r.get("uuid", "").endswith(":it-cp"))
        self.assertEqual(cp_row["t3CheckpointFiles"], [{"path": "src/a.py", "kind": "modified", "additions": 3, "deletions": 1}])
        self.assertIn("src/a.py", cp_row["message"]["content"][0]["text"])

        # Sidecar enriched outputs + base64 extraction
        tool_results = [
            blk
            for r in rows
            for blk in (r.get("message") or {}).get("content", [])
            if isinstance(blk, dict) and blk.get("type") == "tool_result"
        ]
        by_call = {b["tool_use_id"]: b for b in tool_results}
        self.assertEqual(by_call["call_read_1"]["content"], "Expanded sidecar Read output")
        self.assertIn("Made 1 replacement in foo.py", by_call["call_edit_1"]["content"])
        self.assertEqual(by_call["call_search_1"]["content"], "Web search results here")
        img_out = by_call["exec-img"]["content"]
        self.assertEqual(img_out[1]["type"], "image_ref")
        self.assertEqual((self.root / "02_storage" / img_out[1]["path"]).read_bytes(), b"fake-png-data")

        # Rolled-back branch (run-2 switches to gpt-6-luna) & delegatedCompletion merge & notification dedup
        rb_rows = [r for r in rows if "Rolled back answer" in json.dumps(r)]
        self.assertTrue(rb_rows[0]["isSidechain"])
        self.assertEqual(rb_rows[0]["t3Branch"]["reason"], "rolled_back")
        self.assertEqual(rb_rows[0]["message"]["model"], "gpt-6-luna")
        self.assertEqual(rb_rows[0]["t3Model"]["executedModel"], "gpt-6-luna")
        self.assertEqual(sum(1 for r in rows if "Resumed thread" in json.dumps(r)), 1)
        self.assertEqual(sum(1 for r in rows if "Delegated completion wake" in json.dumps(r)), 1)

        # Verify delegated archive metadata including forkedFrom
        del_rows = [json.loads(line) for line in iter_lines(delegated_file)]
        del_header = del_rows[0]["t3codeArchive"]
        self.assertEqual(del_header["project"], "无项目")
        self.assertEqual(del_header["lineage"]["parentArchiveId"], f"t3code:{MACHINE}:{THREAD_MAIN}")
        self.assertEqual(del_header["forkedFrom"]["runId"], "run-1")
        self.assertEqual(del_header["forkedFrom"]["archiveId"], f"t3code:{MACHINE}:{THREAD_MAIN}")

        # Verify airecall + quick_search integration
        cache = self.root / "quick.sqlite"
        quick_search.init_cache(cache)
        with patch.object(airecall, "SESSIONS", self.sessions), patch.object(quick_search, "SESSIONS", self.sessions):
            quick_search.scan_archives(cache, 0, {}, lambda **ev: None)
            with closing(quick_search.open_cache(cache)) as db:
                hits_user = quick_search.search(db, "user", "T3", 0, 10, 0)["hits"]
                self.assertEqual([(h["source"], h["project"], h["preview"]) for h in hits_user],
                                 [("t3code", "RealProject", "T3 用户真实问题")])
                # Agent-created delegated prompt must NOT appear in "我的消息"
                self.assertEqual(quick_search.search(db, "user", "Delegated machine", 0, 10, 0)["hits"], [])
                hits_asst = quick_search.search(db, "assistant", "完整回答", 0, 10, 0)["hits"]
                self.assertEqual(len(hits_asst), 1)

        # Idempotent re-run, recent_since skips scheduled_tasks, & path stability after rename
        idle = run(self.root, self.t3_home, MACHINE)
        self.assertEqual(idle["selected"], 0)
        self.assertEqual(idle["scheduledTasksUpdated"], 0)
        sched_file.unlink()
        recent_res = run(self.root, self.t3_home, MACHINE, recent_since=STAMP_BASE * 1000)
        self.assertEqual(recent_res["scheduledTasksUpdated"], 0)
        self.assertFalse(sched_file.exists())
        forced = run(self.root, self.t3_home, MACHINE, force=True)
        self.assertEqual(forced["unchanged"], 2)
        self.assertEqual(forced["scheduledTasksUpdated"], 1)
        self.assertTrue(sched_file.is_file())
        self.db.execute(
            "UPDATE orchestration_v2_projection_threads SET title='Renamed Title', updated_at=? WHERE thread_id=?",
            (iso(80), THREAD_MAIN),
        )
        self.db.commit()
        renamed = run(self.root, self.t3_home, MACHINE)
        self.assertEqual(renamed["exported"], 1)
        self.assertEqual(sorted(self.sessions.rglob("*.jsonl")), files)

    def test_missing_optional_tables_remain_compatible(self):
        self.db.executescript(
            """
            DROP TABLE orchestration_v2_projection_provider_turns;
            DROP TABLE orchestration_v2_projection_run_attempts;
            DROP TABLE scheduled_tasks;
            """
        )
        self.db.commit()
        res = run(self.root, self.t3_home, MACHINE)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["exported"], 2)
        self.assertEqual(res["scheduledTasks"], 0)
        self.assertEqual(res["scheduledTasksUpdated"], 0)
        self.assertFalse((self.root / "02_storage" / "sync" / f"t3code-{MACHINE}-scheduled-tasks.json").exists())

    def test_sidecar_degradation_and_unknown_item_do_not_block(self):
        # Corrupt sidecar DB, remove output.txt, and add an unknown turn_item type
        self.ag_steps_out.unlink()
        self.ag_db.execute("UPDATE steps SET step_payload=X'FFFFFF' WHERE idx=2")
        self.ag_db.commit()
        self._add_item(
            THREAD_MAIN, "run-1", "it-future", 25, "future_widget", "completed", 25,
            {"text": "Future widget text"},
        )
        self.db.commit()

        with patch("scripts.export_t3code.ROOT", self.root):
            rc = cli_main([
                "--t3code-home", str(self.t3_home),
                "--machine", MACHINE,
                "--dry-run",
            ])
            self.assertEqual(rc, 0)
            res = run(self.root, self.t3_home, MACHINE)
        self.assertEqual(res["status"], "ok_with_warnings")
        self.assertEqual(res["sidecar"]["status"], "degraded")
        self.assertGreater(res["sidecar"]["errors"], 0)
        self.assertGreater(res["sidecar"]["missingOutputFiles"], 0)
        self.assertEqual(res["unknownTurnItemTypes"], ["future_widget"])
        self.assertIsNotNone(res["agentNotice"])
        self.assertIn("0.1.12-test.1", res["agentNotice"])
        self.assertIn("111", res["agentNotice"])
        self.assertEqual(res["exported"], 2)

        main_file, = [p for p in self.sessions.rglob("*.jsonl") if p.stem == THREAD_MAIN]
        rows = [json.loads(line) for line in iter_lines(main_file)]
        self.assertTrue(any("Future widget text" in json.dumps(r) for r in rows))

    def test_corrupted_core_db_blocks_publish(self):
        run(self.root, self.t3_home, MACHINE)
        main_file, = [p for p in self.sessions.rglob("*.jsonl") if p.stem == THREAD_MAIN]
        before = main_file.read_bytes()

        self.db.execute(
            "UPDATE orchestration_v2_projection_turn_items SET payload_json='{broken' WHERE turn_item_id='it-user'"
        )
        self.db.execute(
            "UPDATE orchestration_v2_projection_threads SET updated_at=? WHERE thread_id=?",
            (iso(99), THREAD_MAIN),
        )
        self.db.commit()

        with self.assertRaises(ValueError):
            run(self.root, self.t3_home, MACHINE)
        self.assertEqual(main_file.read_bytes(), before)

    def test_string_embedded_data_uri_is_externalized(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x77\x88\x99\xaa" * 900)
        png_b64 = b64encode(png_bytes).decode("ascii")
        png_sha = hashlib.sha256(png_bytes).hexdigest()
        self._add_item(
            THREAD_MAIN,
            "run-1",
            "it-datauri",
            26,
            "command_execution",
            "completed",
            26,
            {
                "input": "render",
                "output": json.dumps({"image_url": f"data:image/png;base64,{png_b64}"}),
                "exitCode": 0,
            },
        )
        self.db.execute(
            "UPDATE orchestration_v2_projection_threads SET updated_at=? WHERE thread_id=?",
            (iso(95), THREAD_MAIN),
        )
        self.db.commit()

        res = run(self.root, self.t3_home, MACHINE)
        self.assertEqual(res["inlineImagesExtracted"], 2)  # 1 existing structured image + 1 data URI
        expected_rel = f"assets/t3code/{MACHINE}/media/{png_sha[:2]}/{png_sha}.png"
        self.assertEqual((self.root / "02_storage" / expected_rel).read_bytes(), png_bytes)
        main_file, = [p for p in self.sessions.rglob("*.jsonl") if p.stem == THREAD_MAIN]
        self.assertIn(f"archive-media://{expected_rel}", main_file.read_text(encoding="utf-8"))
        self.assertNotIn("data:image/png;base64,", main_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

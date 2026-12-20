import json
import unittest

from common.cursor_jsonl import format_session


class CursorJsonlTest(unittest.TestCase):
    def test_splits_thinking_tools_and_shell_and_keeps_bubble_time(self):
        text, last_time = format_session(
            [
                {
                    "type": 1,
                    "text": "hello",
                    "created_at": "2026-10-05T12:48:51.478Z",
                    "bubble_id": "u1",
                },
                {
                    "type": 2,
                    "text": "",
                    "created_at": "2026-10-05T12:48:54.902Z",
                    "bubble_id": "a1",
                    "thinking_content": "plan the copy",
                },
                {
                    "type": 2,
                    "text": "",
                    "created_at": "2026-10-05T12:49:01.000Z",
                    "bubble_id": "a2",
                    "tool_data": {
                        "name": "run_terminal_command_v2",
                        "rawArgs": json.dumps(
                            {"command": "Get-ChildItem", "commandDescription": "list rules"}
                        ),
                        "result": {"output": "rules"},
                    },
                },
                {
                    "type": 2,
                    "text": "",
                    "created_at": "2026-10-05T12:49:05.000Z",
                    "bubble_id": "a3",
                    "tool_data": {
                        "name": "glob_file_search",
                        "rawArgs": json.dumps({"globPattern": "**/*"}),
                        "result": {"directories": []},
                    },
                },
            ],
            "composer-1",
            last_updated_ms=1791204554009,
        )
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(rows[0]["timestamp"], "2026-10-05T12:48:51.478Z")
        self.assertEqual(rows[0]["message"]["content"], [{"type": "text", "text": "hello"}])
        self.assertEqual(rows[1]["message"]["content"][0]["type"], "thinking")
        self.assertEqual(rows[1]["message"]["content"][0]["thinking"], "plan the copy")
        command = rows[2]["message"]["content"][0]
        self.assertEqual(command["type"], "command")
        self.assertIn("<command-name>run_terminal_command_v2</command-name>", command["content"])
        self.assertIn("<command-args>Get-ChildItem</command-args>", command["content"])
        self.assertIn("<local-command-stdout>", command["content"])
        tool = rows[3]["message"]["content"]
        self.assertEqual(tool[0]["type"], "tool_use")
        self.assertEqual(tool[0]["name"], "glob_file_search")
        self.assertEqual(tool[1]["type"], "tool_result")
        self.assertEqual(tool[1]["tool_use_id"], tool[0]["id"])
        # last_time is the last bubble's own stamp (2026-10-05T12:49:05Z),
        # not last_updated_ms (which is a year later and must not overwrite).
        self.assertAlmostEqual(last_time, 1791204545.0, delta=1)

    def test_meta_row_and_branch_and_tool_status(self):
        text, _ = format_session(
            [
                {
                    "type": 1,
                    "text": "keep this",
                    "created_at": "2026-08-18T00:21:00.000Z",
                    "bubble_id": "u-main",
                    "in_header": True,
                },
                {
                    "type": 1,
                    "text": "min(i.hLambert, i.shadow) is wrong",
                    "created_at": "2026-08-18T00:20:00.000Z",
                    "bubble_id": "u-old",
                    "in_header": False,
                },
                {
                    "type": 2,
                    "text": "",
                    "created_at": "2026-08-18T00:20:30.000Z",
                    "bubble_id": "a-old",
                    "in_header": False,
                    "tool_data": {
                        "name": "edit_file_v2",
                        "rawArgs": '{"path":"Skin.usf"}',
                        "result": "ok",
                        "status": "error",
                        "error": "write failed",
                        "userDecision": "rejected",
                    },
                },
            ],
            "cid-1",
            created_at_ms=1755472800000,
            last_updated_ms=1755476400000,
            meta={
                "title": "Shadow and ramp adjustments",
                "subtitle": "Skin.usf",
                "summary": "signed ramp",
                "todos": [{"content": "fix min", "status": "completed"}],
                "out_of_header": 2,
            },
        )
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(rows[0]["type"], "system")
        self.assertIn("标题: Shadow and ramp adjustments", rows[0]["message"]["content"][0]["text"])
        self.assertIn("改动文件: Skin.usf", rows[0]["message"]["content"][0]["text"])
        self.assertIn("摘要: signed ramp", rows[0]["message"]["content"][0]["text"])
        self.assertIn("- [x] fix min", rows[0]["message"]["content"][0]["text"])
        self.assertEqual(rows[1]["uuid"], "u-main")
        self.assertNotIn("isSidechain", rows[1])
        self.assertEqual(rows[2]["uuid"], "u-old")
        self.assertTrue(rows[2]["isSidechain"])
        self.assertEqual(rows[2]["cursorBranch"]["reason"], "edited")
        result = rows[3]["message"]["content"][1]
        self.assertTrue(result["is_error"])
        self.assertIn("[error] write failed", result["content"])
        self.assertIn("[userDecision: rejected]", result["content"])
        self.assertEqual(rows[3]["timestamp"], "2026-08-18T00:20:30.000Z")

    def test_emits_model_config_context_usage_thinking_duration_and_nonzero_tokens(self):
        text, _ = format_session(
            [
                {
                    "type": 1,
                    "text": "question",
                    "created_at": "2026-11-24T20:48:53.591Z",
                    "bubble_id": "u1",
                    "model_info": {"modelName": "grok-4.7"},
                    "context_window": {"percentageRemaining": 69, "tokensUsed": 76875, "tokenLimit": 256000},
                    "token_count": None,
                },
                {
                    "type": 2,
                    "text": "answer",
                    "created_at": "2026-11-24T20:48:55.551Z",
                    "bubble_id": "a1",
                    "thinking_duration_ms": 7632,
                    "token_count": {"inputTokens": 120, "outputTokens": 45},
                },
            ],
            "cid-model",
            meta={
                "title": "Model Test",
                "model_config": {
                    "modelName": "grok-4.6",
                    "maxMode": False,
                    "selectedModels": [
                        {
                            "modelId": "grok-4.7",
                            "parameters": [{"id": "context", "value": "256k"}, {"id": "reasoning_effort", "value": "high"}],
                        }
                    ],
                },
                "context_tokens_used": 89477,
                "context_token_limit": 256000,
                "context_usage_percent": 34.95,
            },
        )
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(rows[0]["cursorMeta"]["schema"], 2)
        self.assertEqual(rows[0]["cursorMeta"]["modelConfig"]["modelName"], "grok-4.6")
        self.assertEqual(rows[0]["cursorMeta"]["contextUsage"], {
            "usedTokens": 89477,
            "maxTokens": 256000,
            "usagePercent": 34.95,
        })
        self.assertEqual(rows[1]["cursorModel"]["modelName"], "grok-4.7")
        self.assertEqual(rows[1]["cursorModel"]["maxMode"], False)
        self.assertEqual(rows[1]["cursorModel"]["parameters"][1]["value"], "high")
        self.assertEqual(rows[1]["cursorContextUsage"]["tokensUsed"], 76875)
        self.assertNotIn("cursorTokenCount", rows[1])
        self.assertEqual(rows[2]["message"]["model"], "grok-4.7")
        self.assertEqual(rows[2]["thinkingDurationMs"], 7632)
        self.assertEqual(rows[2]["cursorTokenCount"], {"inputTokens": 120, "outputTokens": 45})


if __name__ == "__main__":
    unittest.main()

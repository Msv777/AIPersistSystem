"""Exercise the desktop source with WAL, reused step indexes and a tool sidecar."""

from contextlib import closing, ExitStack
from base64 import b64decode, b64encode
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "01_collector"), str(ROOT / "03_retrieval" / "AIrecall")]

from common.archive_shards import iter_lines
from scripts.export_antigravity import run
import airecall
import quick_search


SESSION = "4251fb4a-6013-4b49-a5a3-7eab80dff316"
PARENT = "cc2dddd4-6acd-4cf7-a459-7aee3961346e"
MACHINE = "test-pc"
STAMP = 1795075200


def varint(value):
    encoded = bytearray()
    while value >= 128:
        encoded.append(128 | (value & 127))
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def proto(*entries):
    data = bytearray()
    for number, value in entries:
        if isinstance(value, int):
            data.extend(varint(number << 3) + varint(value))
        else:
            raw = value.encode("utf-8") if isinstance(value, str) else value
            data.extend(varint(number << 3 | 2) + varint(len(raw)) + raw)
    return bytes(data)


def timestamp(second):
    return datetime.fromtimestamp(second, timezone.utc).isoformat().replace("+00:00", "Z")


def save_rows(file, rows):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                    encoding="utf-8", newline="\n")


def unpack(blob):
    if "zlibBase64" in blob:
        return zlib.decompress(b64decode(blob["zlibBase64"]))
    return b64decode(blob["base64"])


class AntigravityArchiveTest(unittest.TestCase):
    def setUp(self):
        (ROOT / "temp").mkdir(exist_ok=True)
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.root = Path(self.resources.enter_context(tempfile.TemporaryDirectory(dir=ROOT / "temp")))
        self.source = self.root / "gemini" / "antigravity"
        self.brain = self.source / "brain" / SESSION
        self.steps_path = self.brain / ".system_generated/steps/2/output.txt"
        self.steps_path.parent.mkdir(parents=True)
        self.steps_path.write_bytes(b"complete stdout\r\nlast line")
        self.attachment = self.brain / ".user_uploaded/example.png"
        self.attachment.parent.mkdir()
        self.attachment.write_bytes(b"fixture media")
        self.log = self.brain / ".system_generated/logs/transcript_full.jsonl"
        self.raw_events = [
            self.event("USER_INPUT", 0, 0, "<USER_REQUEST>真实用户原话</USER_REQUEST>"
                       "<ADDITIONAL_METADATA>不进入快速检索</ADDITIONAL_METADATA>", source="USER_EXPLICIT",
                       media=[{"uri": self.attachment.as_uri(), "mime_type": "image/png"}]),
            self.event("PLANNER_RESPONSE", 1, 1, "真实助手回复\n```py\nprint(1)\n```",
                       thinking="fixture thought", tool_calls=[{"name": "run_command", "args": {"test": 1}}]),
            self.event("GENERIC", 2, 2, "older execution display"),
            self.event("GENERIC", 2, 3, "new execution display"),
        ]
        save_rows(self.log, self.raw_events)
        other = self.brain / ".system_generated/messages/message.json"
        other.parent.mkdir()
        other.write_text(json.dumps({"id": "message", "sender": PARENT, "recipient": SESSION,
                                     "timestamp": timestamp(STAMP + 4), "content": "fixture handoff"}),
                         encoding="utf-8")
        summary = self.resources.enter_context(closing(sqlite3.connect(self.source / "conversation_summaries.db")))
        self.summary = summary
        summary.execute("PRAGMA journal_mode=WAL")
        summary.execute("CREATE TABLE conversation_summaries(conversation_id, project_id, workspace_uris, "
                        "title, last_modified_time, parent_conversation_id, raw_summary)")
        summary.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)",
                        (SESSION, "outside-of-project", "[]", "测试会话", timestamp(STAMP + 4), PARENT, b"\x12"))
        summary.commit()

        db_path = self.source / "conversations" / f"{SESSION}.db"
        db_path.parent.mkdir()
        self.native = self.resources.enter_context(closing(sqlite3.connect(db_path)))
        self.native.execute("PRAGMA journal_mode=WAL")
        self.native.execute("CREATE TABLE steps(idx INTEGER PRIMARY KEY, step_type, status, metadata, "
                            "step_payload, step_format, error_details)")
        call = proto((1, "actual-call-id"), (2, "run_command"), (3, '{"test":1}'))
        self.record(0, 14, 0, 19, proto((2, "真实用户原话")))
        self.record(1, 15, 1, 20, proto((1, "真实助手回复"), (7, call)))
        result = proto((2, proto((1, f"referenced output: {self.steps_path.as_uri()}."))))
        self.record(2, 132, 3, 140, result, call=call)
        self.native.commit()
        self.assertTrue(db_path.with_suffix(".db-wal").is_file())
        self.sessions = self.root / "02_storage/sessions"

    def event(self, kind, index, second, content, **fields):
        return dict(type=kind, step_index=index, created_at=timestamp(STAMP + second),
                    content=content, status="DONE", **fields)

    def record(self, index, kind, second, field, data, *, call=None):
        then = proto((1, proto((1, STAMP + second))))
        if call:
            then += proto((4, call))
        payload = proto((1, kind), (4, 3), (5, then), (field, data))
        self.native.execute("INSERT INTO steps VALUES (?,?,3,?,?,0,NULL)", (index, kind, then, payload))

    def export(self, dry_run=False):
        return run(self.root, self.source, MACHINE, dry_run=dry_run)

    def test_native_pairing_outputs_and_quick_search(self):
        self.assertEqual(self.export(dry_run=True)["exported"], 1)
        self.assertFalse(self.sessions.exists())
        counts = self.export()
        self.assertEqual((counts["nativeSteps"], counts["logEvents"], counts["expandedOutputFiles"]), (3, 4, 1))
        archive, = self.sessions.rglob("*.jsonl")
        self.assertIn("_no_project", archive.parts)
        rows = [json.loads(line) for line in iter_lines(archive)]
        metadata = rows[0]["antigravityArchive"]
        self.assertEqual(metadata["project"], "无项目")
        self.assertIsNone(metadata["projectId"])
        self.assertEqual(metadata["parentArchiveId"], f"antigravity:{MACHINE}:{PARENT}")
        self.assertEqual([row["antigravityEvent"] for row in rows if "antigravityEvent" in row], self.raw_events)
        self.assertEqual(rows[-1]["antigravityMessage"]["sender"], PARENT)
        blocks = [b for row in rows for b in row["message"]["content"]]
        call, = [b for b in blocks if b["type"] == "tool_use"]
        result, = [b for b in blocks if b.get("tool_use_id") == call["id"]]
        self.assertEqual(call["input"], {"test": 1})
        self.assertEqual(result["content"], "complete stdout\r\nlast line")
        duplicate, = [b for b in blocks if b.get("content") == "older execution display"]
        self.assertNotIn("tool_use_id", duplicate)
        asset, = metadata["media"].values()
        self.assertEqual((self.root / "02_storage" / asset["path"]).read_bytes(), self.attachment.read_bytes())
        raw_path = self.root / "02_storage" / metadata["nativeArchive"]
        native = [json.loads(line) for line in iter_lines(raw_path)]
        payloads = [unpack(r["row"]["step_payload"]) for r in native if r.get("table") == "steps"]
        self.assertEqual(payloads, [value for (value,) in self.native.execute("SELECT step_payload FROM steps ORDER BY idx")])
        self.assertEqual(b"".join(unpack(r["content"]) for r in native if "file" in r), self.steps_path.read_bytes())

        cache = self.root / "quick.sqlite"
        quick_search.init_cache(cache)
        with patch.object(airecall, "SESSIONS", self.sessions), patch.object(quick_search, "SESSIONS", self.sessions):
            quick_search.scan_archives(cache, 0, {}, lambda **event: None)
            with closing(quick_search.open_cache(cache)) as db:
                hits = quick_search.search(db, "user", "真实用户", 0, 10, 0)["hits"]
                self.assertEqual([(h["source"], h["project"], h["title"], h["preview"]) for h in hits],
                                 [("antigravity", "无项目", "测试会话", "真实用户原话")])
                self.assertEqual(quick_search.search(db, "user", "不进入快速检索", 0, 10, 0)["hits"], [])
                self.assertEqual(len(quick_search.search(db, "assistant", "真实助手", 0, 10, 0)["hits"]), 1)
        self.assertEqual(self.export()["unchanged"], 1)

    def test_metadata_changes_keep_path_and_unreadable_source_preserves_archive(self):
        self.export()
        archive, = self.sessions.rglob("*.jsonl")
        new_project = self.source.parent / "config/projects/registered.json"
        new_project.parent.mkdir(parents=True)
        new_project.write_text('{"id":"registered","name":"New Project"}', encoding="utf-8")
        self.summary.execute("UPDATE conversation_summaries SET project_id='registered', title='New title'")
        self.summary.commit()
        changed = run(self.root, self.source, MACHINE, recent_since=9_999_999_999_999)
        self.assertEqual(changed["exported"], 1)
        self.assertEqual(list(self.sessions.rglob("*.jsonl")), [archive])
        with patch.object(airecall, "SESSIONS", self.sessions):
            row, _ = airecall.parse_file(archive)
        self.assertEqual((row["project"], row["title"]), ("New Project", "New title"))
        before = archive.read_bytes()
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write('{"damaged"}\n')
        with self.assertRaisesRegex(ValueError, "Invalid Antigravity transcript"):
            self.export()
        self.assertEqual(archive.read_bytes(), before)
        self.log.unlink()
        self.assertEqual(self.export()["retained"], 1)
        self.assertEqual(archive.read_bytes(), before)

    def test_inline_data_uri_extracted_and_idempotent(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x42\x43\x44\x45" * 900)
        png_b64 = b64encode(png_bytes).decode("ascii")
        png_sha = hashlib.sha256(png_bytes).hexdigest()
        payload = json.dumps({"type": "input_image", "image_url": f"data:image/png;base64,{png_b64}"})
        self.steps_path.write_text(f"Output:\n{payload}", encoding="utf-8")

        counts = self.export()
        self.assertEqual(counts["exported"], 1)
        self.assertEqual(counts["newMediaFiles"], 2)  # 1 brain attachment + 1 inline PNG

        archive, = self.sessions.rglob("*.jsonl")
        text = archive.read_text(encoding="utf-8")
        self.assertNotIn("data:image/png;base64,", text)
        expected_rel = f"assets/antigravity/{MACHINE}/media/{png_sha[:2]}/{png_sha}.png"
        self.assertIn(f"archive-media://{expected_rel}", text)
        self.assertEqual((self.root / "02_storage" / expected_rel).read_bytes(), png_bytes)

        rows = [json.loads(line) for line in iter_lines(archive)]
        self.assertEqual(rows[0]["antigravityArchive"]["inlineMedia"][0]["sha256"], png_sha)
        self.assertEqual(self.export()["unchanged"], 1)


if __name__ == "__main__":
    unittest.main()

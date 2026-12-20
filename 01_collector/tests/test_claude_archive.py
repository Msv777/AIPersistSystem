"""Contract tests with the real official SDK; no Claude process is started."""
from contextlib import redirect_stdout
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "01_collector"))
from common.archive_shards import iter_lines, write_lines
from common.claude_archive import SUPPLEMENT, load_sdk
from common.claude_sources import digest
from common.media_assets import LFS_POINTER_PREFIX


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


export = module("export_claude", ROOT / "01_collector/scripts/export_claude.py")
recall = module("claude_recall_test", ROOT / "03_retrieval/AIrecall/airecall.py")


class ClaudeArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sdk = load_sdk(ROOT)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="test-claude-", dir=ROOT / "temp")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "native"
        self.project = self.home / "projects/C--demo"
        self.project.mkdir(parents=True)
        self.desktop = self.root / "desktop"
        self.desktop.mkdir()
        self.native_id = str(uuid.uuid4())
        self.source = self.project / f"{self.native_id}.jsonl"
        self.user = self.row("user", "完整中文代码 ```py\nprint(1)\n```", None)
        self.assistant = self.row("assistant", "answer", self.user["uuid"])
        self.rows = [self.user, self.assistant]
        self.save(self.source, self.rows)

    def row(self, role, text, parent):
        return dict(type=role, uuid=str(uuid.uuid4()), parentUuid=parent,
                    sessionId=self.native_id, timestamp="2026-10-21T01:02:03Z", cwd="C:/demo",
                    message={"role": role, "content": [{"type": "text", "text": text}]})

    def save(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    def run_export(self, dry=False, machine="test-pc"):
        with redirect_stdout(io.StringIO()):
            return export.run(self.root, self.home, [self.desktop], machine, dry, sdk=self.sdk)

    def archives(self):
        return list((self.root / "02_storage/sessions").rglob("*.jsonl"))

    def read(self, path):
        return [json.loads(r) for r in iter_lines(path)]

    def metadata(self, native, data):
        self.save_json(self.desktop / "claude-code-sessions/account" / f"local_{native}.json", data)

    def save_json(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_real_sdk_unknown_fields_and_idempotence(self):
        self.rows.append(dict(type="future-event", timestamp="2026-10-21T01:02:04Z",
                              unknown={"future": [1, 2]}, uuid="future"))
        self.save(self.source, self.rows)
        before = digest(self.source)
        result = self.run_export()
        self.assertEqual(result["exported"], 1)
        archive = self.archives()[0]
        rows = self.read(archive)
        self.assertEqual(rows[1:], self.rows)
        self.assertEqual(rows[0]["claudeArchive"]["sdk"]["messages"], 2)
        saved = digest(archive)
        self.assertEqual(self.run_export()["skipped"], 1)
        self.assertEqual(saved, digest(archive))
        self.assertEqual(before, digest(self.source))

    def test_fork_child_and_machine_identities_do_not_collide(self):
        fork = str(uuid.uuid4())
        self.save(self.project / f"{fork}.jsonl", self.rows)  # inherited IDs deliberately unchanged
        self.metadata(self.native_id, dict(sessionId="local_parent", cliSessionId=self.native_id,
                                          title="Parent", remoteMcpServersConfig=[{"secret": "MUST-NOT-COPY"}]))
        self.metadata(fork, dict(sessionId="local_fork", cliSessionId=fork, title="Fork",
                                forkedFromSessionId="local_parent",
                                spawnedFrom={"sessionId": "local_parent", "userFork": True, "sideSession": True}))
        child = self.project / self.native_id / "subagents/agent-abc123.jsonl"
        child_rows = [dict(r, isSidechain=True) for r in self.rows]
        self.save(child, child_rows)
        self.save_json(child.with_suffix(".meta.json"), {"agentType": "general-purpose", "toolUseId": "tool1"})
        result = self.run_export()
        self.assertEqual(result["kinds"], {"session": 1, "subagent": 1, "user_fork": 1})
        headers = [self.read(p)[0] for p in self.archives()]
        self.assertEqual(len({r["sessionId"] for r in headers}), 3)
        parent = next(r for r in headers if r["claudeArchive"]["kind"] == "session")
        fork_header = next(r for r in headers if r["claudeArchive"]["kind"] == "user_fork")
        self.assertEqual(fork_header["claudeArchive"]["relations"]["forkParentArchiveId"], parent["sessionId"])
        self.assertNotIn("MUST-NOT-COPY", json.dumps(headers))
        prior_sessions = recall.SESSIONS
        recall.SESSIONS = self.root / "02_storage/sessions"
        try:
            self.assertEqual(len({recall.parse_file(p)[0]["conv_id"] for p in self.archives()}), 3)
        finally:
            recall.SESSIONS = prior_sessions
        self.run_export(machine="another-pc")
        self.assertEqual(len({self.read(p)[0]["sessionId"] for p in self.archives()}), 6)

    def test_compaction_keeps_saved_events_and_uuid_edits(self):
        self.run_export()
        original = self.read(self.archives()[0])[1:]
        edited = dict(self.assistant, extraUnknown="revision")
        self.save(self.source, [edited])
        self.run_export()
        rows = self.read(self.archives()[0])[1:]
        self.assertEqual(rows, original + [edited])
        self.assertEqual(self.run_export()["skipped"], 1)

    def test_raw_duplicate_multiplicity_is_preserved(self):
        repeated = dict(type="future", value=1)
        self.save(self.source, self.rows + [repeated, repeated])
        self.run_export()
        self.save(self.source, self.rows + [repeated, repeated, repeated])
        self.run_export()
        self.assertEqual(self.read(self.archives()[0])[1:], self.rows + [repeated] * 3)

    def test_external_tool_output_is_archived_and_searchable(self):
        asset = self.home / "projects/old-session/tool-results/output.txt"
        asset.parent.mkdir(parents=True)
        asset.write_text("FULL-OUTPUT-ONLY 中文\n" * 100, encoding="utf-8")
        result = self.row("user", "", self.assistant["uuid"])
        result["message"]["content"] = [{"type": "tool_result", "tool_use_id": "tool1",
                                        "content": f"<persisted-output>\nFull output saved to: {asset}\npreview\n</persisted-output>"}]
        self.save(self.source, self.rows + [result])
        self.assertEqual(self.run_export()["assets"], 1)
        rows = self.read(self.archives()[0])
        self.assertEqual(rows[-1]["subtype"], SUPPLEMENT)
        self.assertEqual(rows[-1]["message"]["content"][0]["content"], asset.read_text(encoding="utf-8"))
        saved_asset = self.root / "02_storage" / rows[0]["claudeArchive"]["assets"][0]["archivePath"]
        self.assertEqual(digest(asset), digest(saved_asset))
        self.assertEqual(self.run_export()["skipped"], 1)
        self.save(self.source, [self.user])
        self.run_export()
        self.assertEqual(self.read(self.archives()[0])[-1]["subtype"], SUPPLEMENT)
        self.assertTrue(saved_asset.exists())

    def test_malformed_middle_blocks_whole_batch(self):
        invalid = self.project / f"{uuid.uuid4()}.jsonl"
        invalid.write_text('{"type":"user"}\nBROKEN\n{}\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid JSONL"):
            self.run_export()
        self.assertFalse((self.root / "02_storage").exists())

    def test_saved_asset_corruption_is_detected_after_compaction(self):
        asset = self.home / "tool-results/output.txt"
        asset.parent.mkdir(parents=True)
        asset.write_text("full result", encoding="utf-8")
        result = self.row("user", "", self.assistant["uuid"])
        result["message"]["content"] = [{"type": "tool_result", "tool_use_id": "tool1",
                                        "content": f"Full output saved to: {asset}"}]
        self.save(self.source, self.rows + [result])
        self.run_export()
        self.save(self.source, self.rows)
        self.run_export()
        header = self.read(self.archives()[0])[0]
        saved_asset = self.root / "02_storage" / header["claudeArchive"]["assets"][0]["archivePath"]
        saved_asset.unlink()
        with self.assertRaisesRegex(ValueError, "missing or corrupt"):
            self.run_export()

    def test_partial_tail_is_deferred_and_later_collected(self):
        with self.source.open("ab") as stream:
            stream.write(b'{"type":"future","value":')
        self.assertGreater(self.run_export()["deferredBytes"], 0)
        with self.source.open("ab") as stream:
            stream.write(b'42}\n')
        self.run_export()
        self.assertEqual(self.read(self.archives()[0])[-1], {"type": "future", "value": 42})

    def test_corruption_even_with_same_size_and_mtime_blocks(self):
        self.run_export()
        path = self.archives()[0]
        stamp = path.stat()
        path.write_bytes(path.read_bytes().replace(b'answer', b'BROKEN'))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, "modified"):
            self.run_export()

    def test_absent_source_does_not_delete_old_archive(self):
        self.run_export()
        path = self.archives()[0]
        before = digest(path)
        self.source.unlink()
        with self.assertRaisesRegex(ValueError, "No persisted"):
            self.run_export()
        self.assertEqual(digest(path), before)

    def test_dry_run_no_layer_two_writes(self):
        self.assertEqual(self.run_export(dry=True)["exported"], 1)
        self.assertFalse((self.root / "02_storage").exists())

    def test_jsonl_tool_output_is_not_a_subagent(self):
        self.save(self.project / self.native_id / "tool-results/output.jsonl", [{"example": 1}])
        self.assertEqual(self.run_export()["sessions"], 1)

    def test_unseen_saved_archive_is_still_verified(self):
        self.run_export()
        saved = self.archives()[0]
        self.source.unlink()
        self.save(self.project / f"{uuid.uuid4()}.jsonl", self.rows)
        saved.write_bytes(saved.read_bytes().replace(b'answer', b'BROKEN'))
        with self.assertRaisesRegex(ValueError, "modified"):
            self.run_export()

    def test_shards_retain_all_events(self):
        target = self.root / "shards/session.jsonl"
        lines = [json.dumps(r) + "\n" for r in self.rows]
        write_lines(target, lines, max_bytes=max(len(s.encode()) for s in lines) + 1)
        self.assertEqual([json.loads(r) for r in iter_lines(target)], self.rows)

    def test_inline_images_dedup_compaction_and_lfs_pointer_check(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x55\x66\x77\x88" * 120)
        png_b64 = base64.b64encode(png_bytes).decode("ascii")
        png_sha = hashlib.sha256(png_bytes).hexdigest()

        img_row = self.row("user", "", self.assistant["uuid"])
        img_row["message"]["content"] = [
            {"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}}
            ]}
        ]
        img_row["toolUseResult"] = {
            "file": {"base64": png_b64, "type": "image/png", "originalSize": len(png_bytes)}
        }
        self.save(self.source, self.rows + [img_row])

        res = self.run_export()
        self.assertEqual(res["exported"], 1)
        self.assertEqual(res["media"], 1)
        self.assertEqual(res["newMedia"], 1)

        archive = self.archives()[0]
        rows = self.read(archive)
        self.assertEqual(rows[0]["claudeArchive"]["schema"], 2)
        self.assertEqual(len(rows[0]["claudeArchive"]["media"]), 1)
        media_rel = rows[0]["claudeArchive"]["media"][0]["archivePath"]
        saved_media = self.root / "02_storage" / media_rel
        self.assertEqual(saved_media.read_bytes(), png_bytes)
        self.assertNotIn(png_b64, archive.read_text(encoding="utf-8"))

        # Idempotent second pass.
        self.assertEqual(self.run_export()["skipped"], 1)

        # Compaction removes raw event from source and edits another field: must NOT duplicate image row!
        edited_asst = dict(self.assistant, revised=True)
        self.save(self.source, [self.user, edited_asst])
        res2 = self.run_export()
        self.assertEqual(res2["exported"], 1)
        rows2 = self.read(archive)
        self.assertEqual(len(rows2), 5)  # meta + user + assistant + img_row + edited_asst
        self.assertEqual(len(rows2[0]["claudeArchive"]["media"]), 1)

        # Replacing stored media with valid Git LFS pointer still passes check_saved().
        saved_media.write_bytes(
            LFS_POINTER_PREFIX + f"oid sha256:{png_sha}\nsize {len(png_bytes)}\n".encode("ascii")
        )
        self.assertEqual(self.run_export()["skipped"], 1)

        # Corrupting media triggers error.
        saved_media.write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "missing or corrupt"):
            self.run_export()

    def test_schema1_inline_archive_upgrades_cleanly_without_duplicates(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x99\x88\x77\x66" * 120)
        png_b64 = base64.b64encode(png_bytes).decode("ascii")
        img_row = self.row("user", "", self.assistant["uuid"])
        img_row["message"]["content"] = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}}
        ]
        self.save(self.source, self.rows + [img_row])

        # Seed a mock schema=1 archive and state manually before running v2 exporter.
        out_dir = self.root / "02_storage/sessions/claude/test-pc/demo/2026-10"
        archive = out_dir / "old_session.jsonl"
        scope = hashlib.sha256(b"C--demo").hexdigest()[:12]
        key = f"claude:test-pc:{scope}:{self.native_id}"
        header_v1 = {
            "type": "system",
            "subtype": "claude_archive_metadata",
            "uuid": f"{key}:metadata",
            "sessionId": key,
            "timestamp": "2026-10-21T01:02:03Z",
            "message": {"role": "system", "content": [{"type": "text", "text": "old"}]},
            "claudeArchive": {"schema": 1, "identity": key, "nativeSessionId": self.native_id, "assets": []},
        }
        write_lines(archive, [json.dumps(r, ensure_ascii=False) + "\n" for r in [header_v1, *self.rows, img_row]])
        state_file = self.root / "02_storage/sync/claude-test-pc-export-state.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({
            "schema": 1,
            "sessions": {
                key: {
                    "dest": "demo/2026-10/old_session.jsonl",
                    "marker": "legacy-marker",
                    "hashes": {archive.name: digest(archive)},
                }
            },
        }), encoding="utf-8")

        res = self.run_export()
        self.assertEqual(res["exported"], 1)
        rows = self.read(archive)
        self.assertEqual(rows[0]["claudeArchive"]["schema"], 2)
        self.assertEqual(len(rows), 4)
        self.assertEqual(len(rows[0]["claudeArchive"]["media"]), 1)
        self.assertNotIn(png_b64, archive.read_text(encoding="utf-8"))
        self.assertEqual(self.run_export()["skipped"], 1)

    def test_recent_since_no_changes_skips_sdk_load(self):
        future_ms = int((self.source.stat().st_mtime + 3600) * 1000)
        with patch.object(export, "load_sdk", side_effect=AssertionError("SDK should not be loaded")):
            result = export.run(self.root, self.home, [self.desktop], "test-pc", recent_since=future_ms)
        self.assertEqual(result, {"sessions": 0, "exported": 0})


if __name__ == "__main__":
    unittest.main()

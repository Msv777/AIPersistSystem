"""Tests for offline migration and audit script migrate_inline_media.py."""

import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "01_collector"))

from common.archive_shards import iter_lines, write_lines  # noqa: E402
from common.claude_archive import SCHEMA as CLAUDE_SCHEMA, archive_hashes, load_sdk  # noqa: E402


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


migrator = _load("migrate_inline_media", ROOT / "01_collector/scripts/migrate_inline_media.py")
export_claude = _load("export_claude_mig_test", ROOT / "01_collector/scripts/export_claude.py")


class MigrateInlineMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sdk = load_sdk(ROOT)

    def test_migrate_mock_host_codex_and_claude_then_audit_and_export_claude(self):
        (ROOT / "temp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="test-mig-", dir=ROOT / "temp") as tmp:
            root = Path(tmp)
            storage = root / "02_storage"
            machine = "WORKSTATION-A"

            png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\xaa\xbb\xcc\xdd" * 900)
            png_b64 = base64.b64encode(png_bytes).decode("ascii")
            png_sha = hashlib.sha256(png_bytes).hexdigest()

            # 1. Mock Codex inline archive
            codex_path = storage / "sessions/codex" / machine / "Proj/2026-10/sess.jsonl"
            codex_rows = [
                {
                    "timestamp": "2026-10-10T00:00:00Z",
                    "type": "assistant",
                    "uuid": "c1",
                    "sessionId": "sid-codex-1",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "call1",
                                "content": json.dumps({"image_url": f"data:image/png;base64,{png_b64}"}),
                            }
                        ],
                    },
                }
            ]
            write_lines(codex_path, [json.dumps(r) + "\n" for r in codex_rows])

            # 2. Mock Claude schema=1 inline archive + matching native source so export_claude.run() can verify
            native_home = root / "claude_native"
            proj_dir = native_home / "projects/C--demo"
            proj_dir.mkdir(parents=True)
            desktop_dir = root / "desktop"
            desktop_dir.mkdir()
            native_id = str(uuid.uuid4())
            scope = hashlib.sha256(b"C--demo").hexdigest()[:12]
            claude_key = f"claude:{machine}:{scope}:{native_id}"
            u_row = {
                "type": "user",
                "uuid": str(uuid.uuid4()),
                "parentUuid": None,
                "sessionId": native_id,
                "timestamp": "2026-10-10T00:00:00Z",
                "cwd": "C:/demo",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [
                                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}}
                            ],
                        }
                    ],
                },
            }
            (proj_dir / f"{native_id}.jsonl").write_text(json.dumps(u_row) + "\n", encoding="utf-8")

            claude_archive = storage / "sessions/claude" / machine / "demo/2026-10/old.jsonl"
            claude_header = {
                "type": "system",
                "subtype": "claude_archive_metadata",
                "uuid": f"{claude_key}:metadata",
                "sessionId": claude_key,
                "timestamp": "2026-10-10T00:00:00Z",
                "message": {"role": "system", "content": [{"type": "text", "text": "标题: Demo"}]},
                "claudeArchive": {
                    "schema": 1,
                    "identity": claude_key,
                    "nativeSessionId": native_id,
                    "assets": [],
                },
            }
            write_lines(claude_archive, [json.dumps(r) + "\n" for r in [claude_header, u_row]])
            state_path = storage / "sync" / f"claude-{machine}-export-state.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "sessions": {
                            claude_key: {
                                "dest": "demo/2026-10/old.jsonl",
                                "marker": "old-marker",
                                "hashes": archive_hashes(claude_archive),
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Audit before migration must report remaining_inline == 2.
            pre_audit = migrator.audit(root, machines=[machine])
            self.assertEqual(pre_audit["remaining_inline"], 2)

            # Dry run leaves files untouched.
            dry_res = migrator.migrate(root, machines=[machine], dry_run=True)
            self.assertEqual(dry_res["results"][f"codex/{machine}"]["migrated"], 1)
            self.assertEqual(dry_res["results"][f"claude/{machine}"]["migrated"], 1)
            self.assertFalse((storage / "assets").exists())

            # Real migration extracts assets, updates schema=2 & state hashes.
            mig_res = migrator.migrate(root, machines=[machine], dry_run=False)
            self.assertEqual(mig_res["results"][f"codex/{machine}"]["migrated"], 1)
            self.assertEqual(mig_res["results"][f"claude/{machine}"]["migrated"], 1)

            self.assertTrue((storage / f"assets/codex/{machine}/media/{png_sha[:2]}/{png_sha}.png").is_file())
            self.assertTrue((storage / f"assets/claude/{machine}/media/{png_sha[:2]}/{png_sha}.png").is_file())

            migrated_claude = [json.loads(line) for line in iter_lines(claude_archive)]
            self.assertEqual(migrated_claude[0]["claudeArchive"]["schema"], CLAUDE_SCHEMA)
            self.assertEqual(len(migrated_claude[0]["claudeArchive"]["media"]), 1)

            # Audit passes cleanly.
            post_audit = migrator.audit(root, machines=[machine])
            self.assertEqual(post_audit["remaining_inline"], 0)
            self.assertEqual(post_audit["missing_or_corrupt"], 0)
            self.assertEqual(post_audit["media_refs_verified"], 3)  # 1 codex + 1 claude body + 1 claude header.media

            # Subsequent export_claude.run() validates check_saved() cleanly and produces 0 duplicate rows.
            exp_res = export_claude.run(root, native_home, [desktop_dir], machine, sdk=self.sdk)
            self.assertEqual(exp_res["exported"], 1)
            after_export_rows = [json.loads(line) for line in iter_lines(claude_archive)]
            self.assertEqual(len(after_export_rows), 2)


if __name__ == "__main__":
    unittest.main()

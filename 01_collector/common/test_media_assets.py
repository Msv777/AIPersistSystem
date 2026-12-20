"""Unit tests for common.media_assets."""

import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common.media_assets import (  # noqa: E402
    LFS_POINTER_PREFIX,
    MediaAssetStager,
    externalize_json_media,
    iter_media_refs,
    lfs_pointer_sha256,
    verify_asset_sha256,
)


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + (b"\x01\x02\x03\x04" * 900)  # 3608 bytes -> >4096 b64 chars
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")
PNG_SHA = hashlib.sha256(PNG_BYTES).hexdigest()

PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n" + (b"0" * 300)
PDF_B64 = base64.b64encode(PDF_BYTES).decode("ascii")
PDF_SHA = hashlib.sha256(PDF_BYTES).hexdigest()


class MediaAssetsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test-media-assets-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.storage = self.root / "02_storage"
        self.work = self.root / "work"
        self.work.mkdir(parents=True)

    def test_data_uri_extraction_inside_nested_json_and_command_xml(self):
        stager = MediaAssetStager(self.storage, "codex", "PC1", self.work)
        nested = json.dumps(
            {"type": "input_image", "image_url": f"data:image/png;base64,{PNG_B64}", "detail": "high"}
        )
        small_b64 = base64.b64encode(b"tiny" * 20).decode("ascii")
        svg_b64 = base64.b64encode(b"<svg>" + b"a" * 5000 + b"</svg>").decode("ascii")
        row = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_result", "tool_use_id": "c1", "content": f"Output:\n{nested}"},
                    {
                        "type": "command",
                        "content": (
                            "<command-name>exec</command-name>\n"
                            f"<local-command-stdout>{nested}</local-command-stdout>"
                        ),
                    },
                    {
                        "type": "text",
                        "text": (
                            f"small=data:image/png;base64,{small_b64} "
                            f"svg=data:image/svg+xml;base64,{svg_b64} "
                            f"bad=data:image/png;base64,{'!' * 5000}"
                        ),
                    },
                ],
            },
        }
        updated, changed = externalize_json_media(row, stager)
        self.assertTrue(changed)
        self.assertEqual(len(stager.pending), 1)
        self.assertEqual(stager.extracted_count, 2)

        # Nested JSON remains valid JSON and XML wrapper remains intact.
        tr_text = updated["message"]["content"][0]["content"]
        parsed_nested = json.loads(tr_text.split("\n", 1)[1])
        expected_rel = f"assets/codex/PC1/media/{PNG_SHA[:2]}/{PNG_SHA}.png"
        self.assertEqual(
            parsed_nested["image_url"],
            f"archive-media://{expected_rel}#mime=image/png;sha256={PNG_SHA};bytes={len(PNG_BYTES)}",
        )
        cmd_text = updated["message"]["content"][1]["content"]
        self.assertTrue(cmd_text.endswith("</local-command-stdout>"))
        self.assertIn(expected_rel, cmd_text)

        # Small, SVG, and malformed payloads are untouched.
        kept_text = updated["message"]["content"][2]["text"]
        self.assertIn(f"data:image/png;base64,{small_b64}", kept_text)
        self.assertIn(f"data:image/svg+xml;base64,{svg_b64}", kept_text)
        self.assertIn("data:image/png;base64,!", kept_text)

        # Idempotent second pass.
        updated2, changed2 = externalize_json_media(updated, stager)
        self.assertFalse(changed2)
        self.assertEqual(updated2, updated)

        # Publish and audit refs.
        self.assertEqual(stager.publish(), 1)
        saved = self.storage / expected_rel
        self.assertEqual(saved.read_bytes(), PNG_BYTES)
        refs = list(iter_media_refs(updated))
        self.assertEqual(refs, [(expected_rel, PNG_SHA, len(PNG_BYTES))] * 2)

    def test_structured_and_tool_use_result_dedup(self):
        stager = MediaAssetStager(self.storage, "claude", "PC1", self.work)
        session_media = {}
        row = {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": PNG_B64},
                    },
                    {
                        "type": "document",
                        "source": {"type": "base64", "media_type": "application/pdf", "data": PDF_B64},
                    },
                ],
            },
            "toolUseResult": {
                "file": {
                    "base64": PNG_B64,
                    "type": "image/png",
                    "originalSize": 12345,
                    "dimensions": {"originalWidth": 100, "originalHeight": 100},
                }
            },
        }
        updated, changed = externalize_json_media(row, stager, session_media=session_media)
        self.assertTrue(changed)
        self.assertEqual(len(stager.pending), 2)
        self.assertEqual(len(session_media), 2)

        img_src = updated["message"]["content"][0]["source"]
        self.assertNotIn("data", img_src)
        self.assertEqual(img_src["type"], "archive_media_ref")
        self.assertEqual(img_src["sha256"], PNG_SHA)

        doc_src = updated["message"]["content"][1]["source"]
        self.assertEqual(doc_src["type"], "archive_media_ref")
        self.assertEqual(doc_src["sha256"], PDF_SHA)
        self.assertTrue(doc_src["path"].endswith(".pdf"))

        tur_file = updated["toolUseResult"]["file"]
        self.assertNotIn("base64", tur_file)
        self.assertEqual(tur_file["originalSize"], 12345)
        self.assertEqual(tur_file["archiveMedia"]["sha256"], PNG_SHA)
        self.assertEqual(tur_file["archiveMedia"]["path"], img_src["path"])

        refs = list(iter_media_refs(updated))
        self.assertEqual(len(refs), 3)

    def test_lfs_pointer_verification_and_tamper_detection(self):
        rel = Path("assets/codex/PC1/media") / PNG_SHA[:2] / f"{PNG_SHA}.png"
        target = self.storage / rel
        target.parent.mkdir(parents=True)
        pointer = (
            LFS_POINTER_PREFIX
            + f"oid sha256:{PNG_SHA}\nsize {len(PNG_BYTES)}\n".encode("ascii")
        )
        target.write_bytes(pointer)
        self.assertEqual(lfs_pointer_sha256(target), PNG_SHA)
        self.assertTrue(verify_asset_sha256(target, PNG_SHA))
        self.assertFalse(verify_asset_sha256(target, "0" * 64))

        # Staging identical content when LFS pointer already matches succeeds with 0 new files.
        stager = MediaAssetStager(self.storage, "codex", "PC1", self.work)
        entry = stager.stage_bytes(PNG_BYTES, "image/png")
        self.assertEqual(entry["sha256"], PNG_SHA)
        self.assertEqual(len(stager.pending), 0)

        # Tampered binary file on disk raises checksum mismatch.
        target.write_bytes(b"corrupted-binary-payload")
        self.assertIsNone(lfs_pointer_sha256(target))
        self.assertFalse(verify_asset_sha256(target, PNG_SHA))
        stager2 = MediaAssetStager(self.storage, "codex", "PC1", self.work)
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            stager2.stage_bytes(PNG_BYTES, "image/png")

    def test_non_string_type_field_does_not_crash(self):
        stager = MediaAssetStager(self.storage, "claude", "PC1", self.work)
        schema_like = {"type": {"nested": "schema"}, "source": {"type": "base64", "data": PNG_B64}}
        updated, changed = externalize_json_media(schema_like, stager)
        self.assertFalse(changed)
        self.assertEqual(updated, schema_like)


if __name__ == "__main__":
    unittest.main()

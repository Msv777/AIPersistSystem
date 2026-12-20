"""One-time export: the raw text of every prompt still sitting in each
workspace's `aiService.prompts` (the up-arrow prompt-history list), for the
window where Cursor lost the conversation bodies themselves. Only the user's own words survive
here -- no assistant reply, no tool calls, no code changes, and Cursor never
timestamped this list, so no date can be attached per entry.

This intentionally does not try to be clever about de-duplicating against
already-archived sessions or about guessing dates from `aiService.generations`
(that key's `textDescription` turned out, on inspection, to just restate the
trigger prompt as a checkpoint label -- not an actual AI reply -- so it
cannot fill the missing-assistant-text gap and isn't used here for anything
beyond context).

Kept in the glue layer / as a standalone script, not inside cursor_chronicle,
because this reads a completely different ItemTable key that the collector
has no other reason to know about.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COLLECTOR = ROOT / "01_collector"
sys.path.insert(0, str(COLLECTOR / "Cursor"))
sys.path.insert(0, str(COLLECTOR))

from common.archive_shards import write_lines
from cursor_chronicle.exporter import (  # noqa: E402
    build_folder_path,
    build_md_filename,
    sanitize_filename,
    sanitize_project_name,
)


def native_folder(folder_uri: str) -> str:
    text = urllib.parse.unquote(folder_uri or "")
    if text.startswith("file://"):
        text = text[7:]
    text = text.replace("/", "\\")
    return text.lstrip("\\")


def run() -> int:
    machine = sanitize_filename(os.environ.get("COMPUTERNAME") or "unknown-machine", 40)
    out_root = ROOT / "02_storage" / "sessions" / "cursor" / machine
    ws_root = Path(os.path.expandvars(r"%APPDATA%\Cursor\User\workspaceStorage"))

    total_prompts = total_files = 0
    for ws in sorted(ws_root.iterdir()):
        db = ws / "state.vscdb"
        if not db.is_file():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            row = con.execute("SELECT value FROM ItemTable WHERE key='aiService.prompts'").fetchone()
            con.close()
        except sqlite3.DatabaseError:
            continue
        if not row or not row[0]:
            continue
        try:
            prompts = json.loads(row[0])
        except json.JSONDecodeError:
            continue
        texts = [p.get("text", "") for p in prompts if isinstance(p, dict) and (p.get("text") or "").strip()]
        if not texts:
            continue

        wj = ws / "workspace.json"
        folder = ""
        if wj.is_file():
            try:
                folder = native_folder(json.loads(wj.read_text(encoding="utf-8")).get("folder", ""))
            except Exception:
                pass
        project = sanitize_project_name(Path(folder).name) if folder else ws.name[:8]

        created_ms = int(db.stat().st_mtime * 1000)
        stamp = datetime.fromtimestamp(db.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        session_id = ws.name
        rows = [
            {
                "timestamp": stamp,
                "type": "system",
                "uuid": f"{session_id}-meta",
                "sessionId": session_id,
                "message": {"role": "system", "content": [{"type": "text", "text": f"标题: {project}"}]},
            }
        ]
        parent = rows[0]["uuid"]
        for i, text in enumerate(texts):
            uid = f"{session_id}-{i}"
            rows.append(
                {
                    "timestamp": stamp,
                    "type": "user",
                    "uuid": uid,
                    "sessionId": session_id,
                    "parentUuid": parent,
                    "message": {"role": "user", "content": [{"type": "text", "text": text}]},
                }
            )
            parent = uid

        folder = Path(build_folder_path(project, created_ms))
        filename = build_md_filename(created_ms, project)
        stem = filename[:-3] if filename.endswith(".md") else filename
        target = out_root / folder / f"{stem}_{sanitize_filename(session_id, 8)}.jsonl"
        write_lines(target, (json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows))
        total_files += 1
        total_prompts += len(texts)

    print(json.dumps({"files": total_files, "prompts": total_prompts, "out": str(out_root)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(run())

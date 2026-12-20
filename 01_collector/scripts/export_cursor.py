"""Export every Cursor dialog to neutral archive JSONL under 02_storage.

Parsing stays in cursor-chronicle. Each line uses the bubble's createdAt and
splits thinking, tool calls, and shell commands into separate content blocks.
This script does not create ~/.cursor-chronicle.
"""

import argparse
import json
import os
import re
import sys
import traceback
import urllib.parse
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COLLECTOR = ROOT / "01_collector"
sys.path.insert(0, str(COLLECTOR / "Cursor"))
sys.path.insert(0, str(COLLECTOR))

from common.collector_lock import CollectorBusy, collector_lock
from common.archive_shards import complete, iter_lines, session_parts, write_text
from common.cursor_jsonl import FORMAT_SCHEMA as FORMAT_VERSION, format_session  # noqa: E402
from common.cursor_full_history import fetch_composer  # noqa: E402
from common.workspace_index import merge_workspace_index  # noqa: E402
from cursor_chronicle.utils import connect_readonly  # noqa: E402
from cursor_chronicle.exporter import (  # noqa: E402
    build_folder_path,
    build_md_filename,
    sanitize_filename,
    sanitize_project_name,
)
from cursor_chronicle.viewer import CursorChatViewer  # noqa: E402


def _long_path(path: Path) -> str:
    absolute = os.path.abspath(path)
    if os.name == "nt" and not absolute.startswith("\\\\?\\"):
        return "\\\\?\\" + absolute
    return absolute


def _normalize_text(content: str) -> str:
    return content.encode("utf-8", errors="surrogatepass").decode("utf-8", errors="replace")


def _same_text(target: Path, normalized: str) -> bool:
    if not complete(target):
        return False
    try:
        existing = "".join(iter_lines(target))
    except (OSError, ValueError):
        return False
    return existing == normalized


def _write(path: Path, normalized: str) -> None:
    write_text(path, normalized)


def _log(log_path: Path, line: str) -> None:
    print(line, flush=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")


def native_workspace_path(folder: str) -> str:
    """Turn a Cursor URI path into the path as it exists on this computer."""
    text = urllib.parse.unquote(folder.strip())
    if text.startswith("file://"):
        text = text[7:]
    unix = text.replace("\\", "/")
    drive = re.match(r"^/([A-Za-z]):/(.*)$", unix) or re.match(r"^([A-Za-z]):/(.*)$", unix)
    if drive and os.name == "nt":
        rest = drive.group(2).replace("/", "\\")
        return f"{drive.group(1).upper()}:\\{rest}"
    if re.match(r"^[A-Za-z]:\\", text):
        return text
    return text


def write_workspace_index(dialogs: list, machine: str) -> Path:
    """Map each real workspace path to the archive folder name.

    The file is per machine (`index/<machine>.projects.json`) so two computers
    never write the same mapping. When several folders share one basename, the
    path that owns the most dialogs is the one shown in the viewer.
    """
    counts: dict[str, Counter] = {}
    for dialog in dialogs:
        folder = native_workspace_path(dialog.get("folder_path") or "")
        if not folder or folder == "unknown":
            continue
        slug = sanitize_project_name(dialog.get("project_name") or "")
        counts.setdefault(slug, Counter())[folder] += 1

    mapping = {}
    for slug, counter in counts.items():
        path, _count = counter.most_common(1)[0]
        mapping[path] = slug

    return merge_workspace_index(ROOT, machine, mapping)


def export(limit: int, project_filter: str, index_only: bool = False, force: bool = False,
           recent_since: int | None = None) -> int:
    machine = sanitize_filename(os.environ.get("COMPUTERNAME") or "unknown-machine", 40)
    out_root = ROOT / "02_storage" / "sessions" / "cursor" / machine
    cache_root = ROOT / "01_collector" / "state" / machine
    log_path = cache_root / "cursor-export.log"
    _progress("正在读取 Cursor 对话列表")
    viewer = CursorChatViewer()
    dialogs = viewer.get_all_dialogs(
        project_filter=project_filter or None,
        sort_by="date",
        sort_desc=recent_since is not None,
        use_updated=recent_since is not None,
    )
    if recent_since is not None:
        dialogs = [dialog for dialog in dialogs if (dialog.get("last_updated") or 0) >= recent_since]
    if not project_filter and recent_since is None:
        index_path = write_workspace_index(dialogs, machine)
        _log(log_path, f"workspace index {index_path}")
    if index_only:
        return 0
    if limit:
        dialogs = dialogs[:limit]

    exported = skipped = errors = 0
    started = datetime.now().isoformat(timespec="seconds")
    state_path = cache_root / "cursor-export-state.json"
    legacy_state = ROOT / "02_storage" / "sync" / "cursor-export-state.json"
    state = _load_state(state_path if state_path.is_file() else legacy_state)
    upgrade_scan = (
        recent_since is None
        and not limit
        and not project_filter
        and state.get("_format_version") != FORMAT_VERSION
    )
    total = len(dialogs)
    _progress(f"Cursor 0/{total}")
    _log(log_path, f"--- start {started} dialogs={total} out={out_root}")
    db = None

    for index, dialog in enumerate(dialogs, 1):
        composer_id = dialog.get("composer_id") or ""
        name = dialog.get("name") or "Untitled"
        project = dialog.get("project_name") or "Unknown"
        created_at = dialog.get("created_at") or 0
        last_updated = int(dialog.get("last_updated") or 0)
        target = _session_target(out_root, project, created_at, name, composer_id)
        if not force and not upgrade_scan and _unchanged(state, composer_id, last_updated, target):
            skipped += 1
            state[composer_id] = last_updated
            _maybe_progress("Cursor", index, total, exported, skipped, False)
            continue
        try:
            if db is None:
                db = connect_readonly(viewer.global_storage_path)
            meta, messages = fetch_composer(db, composer_id)
        except Exception:
            errors += 1
            _log(log_path, f"{index}/{total} error {project} / {name}")
            _log(log_path, traceback.format_exc().rstrip())
            _maybe_progress("Cursor", index, total, exported, skipped, False)
            continue
        if not messages:
            skipped += 1
            if composer_id:
                state[composer_id] = {"empty": last_updated}
            _maybe_progress("Cursor", index, total, exported, skipped, False)
            continue

        body, last_time = format_session(
            messages,
            composer_id,
            created_at,
            dialog.get("last_updated") or 0,
            meta=meta,
        )
        if not body:
            skipped += 1
            if composer_id:
                state[composer_id] = {"empty": last_updated}
            _maybe_progress("Cursor", index, total, exported, skipped, False)
            continue
        normalized = _normalize_text(body)
        if upgrade_scan and not force and _same_text(target, normalized):
            skipped += 1
            if composer_id:
                state[composer_id] = last_updated
            _maybe_progress("Cursor", index, total, exported, skipped, False)
            continue
        try:
            _write(target, normalized)
            if last_time:
                for part in session_parts(target):
                    os.utime(_long_path(part), (last_time, last_time))
            old_md = target.with_suffix(".md")
            if old_md.exists():
                os.remove(_long_path(old_md))
        except (OSError, ValueError) as error:
            errors += 1
            _log(log_path, f"{index}/{len(dialogs)} error-write {target}: {error}")
            continue
        exported += 1
        if composer_id:
            state[composer_id] = last_updated
        _maybe_progress("Cursor", index, total, exported, skipped, True)
        if index == 1 or index % 25 == 0 or index == total:
            _log(
                log_path,
                f"{index}/{total} exported={exported} skipped={skipped} errors={errors}",
            )

    if recent_since is None and not limit and not project_filter and errors == 0:
        removed = 0
        for path in out_root.rglob("*.md"):
            try:
                os.remove(_long_path(path))
                removed += 1
            except OSError:
                errors += 1
                _log(log_path, f"error-remove {path}")
        if removed:
            _log(log_path, f"removed leftover markdown files={removed}")

    if db is not None:
        db.close()
    if recent_since is None and not limit and not project_filter and errors == 0:
        state["_format_version"] = FORMAT_VERSION
    _save_state(state_path, state)
    _progress(f"Cursor {total}/{total}，更新 {exported}，跳过 {skipped}")
    _log(
        log_path,
        f"done exported={exported} skipped={skipped} errors={errors} out={out_root}",
    )
    return 0 if errors == 0 else 1


def _session_target(out_root: Path, project: str, created_at: int, name: str, composer_id: str) -> Path:
    folder = Path(build_folder_path(project, created_at))
    filename = build_md_filename(created_at, name)
    stem = filename[:-3] if filename.endswith(".md") else filename
    filename = f"{stem}_{sanitize_filename(composer_id, 8)}.jsonl"
    return out_root / folder / filename


def _load_state(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    state = {}
    for key, value in loaded.items():
        if key == "_format_version":
            try:
                state["_format_version"] = int(value)
            except (TypeError, ValueError):
                pass
            continue
        if isinstance(value, dict) and "empty" in value:
            try:
                state[str(key)] = {"empty": int(value["empty"])}
            except (TypeError, ValueError):
                continue
            continue
        try:
            state[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return state


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8", newline="\n")


def _unchanged(state: dict, composer_id: str, last_updated: int, target: Path) -> bool:
    """Skip a dialog whose archive file is already at this last-updated time.

    Some Cursor headers never store lastUpdatedAt. Once that dialog has an
    archive file, there is no newer timestamp to chase, so it stays skipped
    until Cursor starts reporting a real update time.
    """
    if not composer_id:
        return False
    recorded = state.get(composer_id)
    if isinstance(recorded, dict) and recorded.get("empty") == last_updated and not target.is_file():
        return True
    if not complete(target):
        return False
    if last_updated <= 0:
        return True
    if recorded == last_updated:
        return True
    try:
        modified_ms = os.path.getmtime(_long_path(target)) * 1000
    except OSError:
        return False
    return modified_ms + 2000 >= last_updated


def _maybe_progress(label: str, index: int, total: int, exported: int, skipped: int, changed: bool) -> None:
    if changed or index == 1 or index == total or index % 40 == 0:
        _progress(f"{label} {index}/{total}，更新 {exported}，跳过 {skipped}")


def _progress(text: str) -> None:
    print(f"progress {text}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export Cursor dialogs as neutral archive JSONL.")
    parser.add_argument("--limit", type=int, default=0, help="Export only the first N dialogs.")
    parser.add_argument("--project", default="", help="Partial project name filter.")
    parser.add_argument(
        "--index-only",
        action="store_true",
        help="Write index/<machine>.projects.json and skip session files.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-export every dialog regardless of the incremental state file "
        "(use after a format change in cursor_jsonl.py / cursor_full_history.py).",
    )
    parser.add_argument("--recent-since", type=int, help="Minimum last update as Unix milliseconds.")
    args = parser.parse_args()
    try:
        with collector_lock(ROOT, "cursor"):
            return export(args.limit, args.project, args.index_only, args.force, args.recent_since)
    except CollectorBusy as error:
        _progress(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

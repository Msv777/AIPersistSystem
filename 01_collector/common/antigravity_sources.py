"""Discover and freeze only the Antigravity App files used for conversation history."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import time
from urllib.parse import unquote, urlsplit

from common.antigravity_db import read_summaries


SUMMARY = Path("conversation_summaries.db")
LOGS = Path(".system_generated/logs")
FULL = LOGS / "transcript_full.jsonl"
SHORT = LOGS / "transcript.jsonl"
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{15,95}\Z")


def antigravity_home() -> Path:
    return Path(os.environ.get("ANTIGRAVITY_HOME") or Path.home() / ".gemini" / "antigravity")


def timestamp(value) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def milliseconds(value) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000) if value else 0


def database_files(root, db):
    if (root / db).is_file():
        yield db
        wal = db.with_suffix(db.suffix + "-wal")
        if (root / wal).is_file():
            yield wal


def signatures(root, paths):
    result = {}
    for path in paths:
        source = root / path
        stat = source.stat()
        result[path] = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    return result


def snapshot(root, paths, target):
    """Copy the main SQLite file with its WAL, plus related files, only when stable."""
    physical_root = root.resolve()
    for attempt in range(3):
        try:
            before = signatures(root, paths())
            copy = target / str(attempt)
            for relative in before:
                src = root / relative
                if not src.resolve().is_relative_to(physical_root):
                    raise ValueError(f"Antigravity source escapes its data root: {relative}")
                dest = copy / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
            if before == signatures(root, paths()):
                return copy, before
        except FileNotFoundError:
            pass
        time.sleep(0.08)
    raise ValueError(f"Antigravity source changed while being copied: {root}")


def source_metadata(home, temp):
    summary_root, files = snapshot(home, lambda: database_files(home, SUMMARY), temp / "summary")
    summaries = read_summaries(summary_root / SUMMARY) if SUMMARY in files else {}
    registry = (home.parent / "config" / "projects").resolve()
    copy, entries = snapshot(registry, lambda: (p.relative_to(registry) for p in registry.glob("*.json")),
                             temp / "projects")
    projects = {}
    for relative in sorted(entries):
        item = json.loads((copy / relative).read_text(encoding="utf-8-sig"))
        if isinstance(item, dict):
            project_id = item.get("id") or relative.stem
            if isinstance(project_id, str):
                projects[project_id] = item.get("name")
    return summaries, projects


def session_ids(home, summaries):
    physical = {
        path.stem for path in (home / "conversations").iterdir()
        if path.suffix in {".db", ".pb"} and path.is_file()
    } if (home / "conversations").is_dir() else set()
    logs = {
        path.name for path in (home / "brain").iterdir()
        if path.is_dir() and ((path / FULL).is_file() or (path / SHORT).is_file())
    } if (home / "brain").is_dir() else set()
    return sorted(key for key in physical | logs | set(summaries)
                  if isinstance(key, str) and SESSION_ID.fullmatch(key))


def session_files(home, key):
    yield from database_files(home, Path("conversations") / (key + ".db"))
    brain = home / "brain" / key
    for relative in (FULL, SHORT):
        if (brain / relative).is_file():
            yield (brain / relative).relative_to(home)
            break
    for pattern in (
        ".system_generated/steps/*/output.txt",
        ".system_generated/steps/*/media_*",
        ".system_generated/messages/**/*.json",
        ".system_generated/tasks/*.log",
        ".system_generated/logs/media/*",
        ".user_uploaded/*",
    ):
        yield from (path.relative_to(home) for path in brain.glob(pattern) if path.is_file())


def project_info(summary, projects):
    project_id = summary.get("project_id") or None
    uris = json.loads(summary.get("workspace_uris") or "[]")
    if not isinstance(uris, list) or not all(isinstance(uri, str) for uri in uris):
        raise ValueError("Invalid Antigravity workspace URI list")
    if project_id == "outside-of-project":
        return {"project": "无项目", "projectKind": "outside_project", "projectId": None,
                "workspaceUris": uris}
    if project_id in projects:
        return {"project": projects[project_id] or project_id, "projectKind": "project",
                "projectId": project_id, "workspaceUris": uris}
    return {"project": "未知项目", "projectKind": "unknown", "projectId": None, "workspaceUris": uris}


def local_media(uri, brain_roots):
    """Match a recorded media URI against the already discovered local files."""
    if not isinstance(uri, str) or not uri:
        return None
    if uri.startswith("file:"):
        parsed = urlsplit(uri)
        if parsed.netloc not in ("", "localhost"):
            return None
        uri = unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", uri):
            uri = uri[1:]
    elif "://" in uri or uri.startswith("data:"):
        return None
    path = Path(uri)
    if not path.is_absolute():
        path = brain_roots[0] / path
    # Do not resolve through unknown file references. Only enumerated files are copied.
    absolute = Path(os.path.abspath(path))
    return next((absolute.relative_to(root).as_posix() for root in brain_roots
                 if absolute.is_relative_to(root)), None)


def transcript(path):
    if path is None:
        return []
    events = []
    with path.open(encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    raise ValueError("missing event type")
            except ValueError as error:
                raise ValueError(f"Invalid Antigravity transcript {path.name}:{number}: {error}") from error
            events.append(event)
    return events

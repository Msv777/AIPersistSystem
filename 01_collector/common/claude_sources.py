"""Read-only snapshots of persisted Claude Code / Desktop Code data.

Only the Code-session metadata allowlist is read into the archive. Desktop
account configuration, cookies and remote MCP credentials are never copied.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

DESKTOP_FIELDS = (
    "sessionId", "cliSessionId", "priorCliSessionIds", "cwd", "originCwd",
    "title", "previousTitles", "createdAt", "lastActivityAt", "model",
    "userFork", "sideSession", "forkedFromSessionId", "spawnedFrom",
)


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def desktop_roots(explicit: list[str]) -> list[Path]:
    if explicit:
        return [Path(p) for p in explicit]
    home = Path.home()
    roots = [home / "AppData/Roaming/Claude", home / "Library/Application Support/Claude"]
    data = home / "AppData/Local/Claude-Data"
    if data.is_dir():
        roots.extend(p for p in data.iterdir() if p.is_dir())
    if os.environ.get("CLAUDE_USER_DATA_DIR"):
        roots.append(Path(os.environ["CLAUDE_USER_DATA_DIR"]))
    return list(dict.fromkeys(roots))


def desktop_metadata(roots: list[Path]) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for root in roots:
        for path in sorted((root / "claude-code-sessions").rglob("local_*.json")):
            for attempt in range(3):
                try:
                    before = path.stat()
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                    after = path.stat()
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        raise ValueError(f"Desktop metadata changed while reading: {path}")
                    break
                except (ValueError, OSError):
                    if attempt == 2:
                        raise
            item = {key: data[key] for key in DESKTOP_FIELDS if key in data}
            for native in [item.get("cliSessionId"), *(item.get("priorCliSessionIds") or [])]:
                if native:
                    if native in result and result[native] != item:
                        raise ValueError(f"Ambiguous Desktop session mapping: {native}")
                    result[str(native)] = item
    return result


def snapshot_jsonl(source: Path, target: Path) -> dict:
    """Freeze an observed prefix; defer an unfinished final write, never bad middle rows.

    A second hash of that prefix detects replacement / in-place rewrites. Source
    appends beyond the observed size are harmless and picked up on the next run.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        observed = source.stat().st_size
        with source.open("rb") as src, target.open("wb") as dst:
            remaining = observed
            while remaining:
                chunk = src.read(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                dst.write(chunk)
                remaining -= len(chunk)
        frozen_hash = digest(target)
        h = hashlib.sha256()
        with source.open("rb") as src:
            remaining = observed
            while remaining:
                chunk = src.read(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                h.update(chunk)
                remaining -= len(chunk)
        if remaining == 0 and h.hexdigest() == frozen_hash:
            break
        if attempt == 2:
            raise ValueError(f"Source keeps changing; no archives published: {source}")
    rows = 0
    deferred = 0
    with target.open("rb+") as handle:
        while True:
            start = handle.tell()
            raw = handle.readline()
            if not raw:
                break
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
                if not isinstance(row, dict):
                    raise ValueError("Expected an event object")
            except (ValueError, UnicodeDecodeError):
                if not raw.endswith(b"\n") and handle.tell() == observed:
                    deferred = len(raw)
                    handle.truncate(start)
                    break
                raise ValueError(f"Invalid JSONL event at byte {start}: {source}") from None
            rows += 1
    return {"sha256": digest(target), "rows": rows, "observedBytes": observed,
            "deferredBytes": deferred}


def stage_sources(home: Path, temporary: Path, recent_since=None) -> list[dict]:
    projects = home / "projects"
    if not projects.is_dir():
        raise ValueError(f"Claude projects directory does not exist: {projects}")
    items = []
    for project in sorted(p for p in projects.iterdir() if p.is_dir()):
        scope = hashlib.sha256(project.name.encode()).hexdigest()[:12]
        config = temporary / scope
        sources = sorted(project.rglob("*.jsonl"))
        active = None if recent_since is None else {
            path.relative_to(project).parts[0].removesuffix(".jsonl")
            for path in sources if path.stat().st_mtime_ns // 1_000_000 >= recent_since
        }
        for source in sources:
            relative = source.relative_to(project)
            if relative.parts[0].startswith("."):
                continue
            if len(relative.parts) > 1 and not (
                    source.name.startswith("agent-")
                    and any(p in ("subagents", "workflows") for p in relative.parts[:-1])):
                # A tool's saved output can itself be JSONL; it is an asset,
                # not a second conversation. The SDK uses agent-* log names.
                continue
            target = config / "projects" / project.name / relative
            native = relative.parts[0].removesuffix(".jsonl")
            marker = snapshot_jsonl(source, target) if active is None or native in active else None
            agent = source.stem.removeprefix("agent-") if len(relative.parts) > 1 else None
            meta = {}
            sidecar = source.with_suffix(".meta.json")
            if marker is not None and sidecar.is_file():
                # Agent sidecars carry parent/task IDs used by the SDK.
                before = sidecar.read_bytes()
                meta = json.loads(before)
                if before != sidecar.read_bytes():
                    raise ValueError(f"Agent metadata changed while reading: {sidecar}")
                target.with_suffix(".meta.json").write_bytes(before)
            items.append(dict(source=source, path=target, config=config, scope=scope,
                              relative=relative.as_posix(), project=project.name,
                              native=native, agent=agent, agentMeta=meta, marker=marker))
    if not items and recent_since is None:
        raise ValueError("No persisted Claude JSONL found; existing archive is preserved")
    return items


def copy_asset(source: Path, target: Path) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    sha = digest(target)
    if digest(source) != sha:
        raise ValueError(f"Referenced asset changed while reading: {source}")
    return sha

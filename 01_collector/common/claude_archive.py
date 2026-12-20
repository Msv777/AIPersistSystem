"""Thin glue around the official SDK's offline history API and native JSONL.

The SDK resolves the semantic message chain; raw records are archived as well,
including events which the semantic API deliberately omits. No query/client is
constructed, no subprocess or network call is used.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import sys

from common.archive_shards import iter_lines, session_parts, manifest_path
from common.claude_sources import copy_asset, digest
from common.media_assets import externalize_json_media

SDK_VERSION = "0.2.170"
SCHEMA = 2
INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
OUTPUT = re.compile(r"Full output saved to:\s*([^\r\n<]+)")
HEADER = "claude_archive_metadata"
SUPPLEMENT = "claude_archive_asset"


def safe(value, limit=48):
    return INVALID.sub("_", str(value)).strip(" .")[:limit] or "unknown"


def encoded(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def event_hash(row) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def identity(item, machine):
    child = ":" + hashlib.sha256(item["relative"].encode()).hexdigest()[:16] if item["agent"] else ""
    return f"claude:{machine}:{item['scope']}:{item['native']}{child}"


def archive_hashes(path):
    """Check every physical shard, including corruption with unchanged mtime/size."""
    parts = session_parts(path)
    result = {p.name: digest(p) for p in parts}
    manifest = manifest_path(path)
    if manifest.is_file():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for entry in data["parts"]:
            if result[entry["file"]] != entry["sha256"]:
                raise ValueError(f"Archive shard checksum mismatch: {path}")
    return result


@contextmanager
def sdk_config(config):
    previous = os.environ.get("CLAUDE_CONFIG_DIR")
    os.environ["CLAUDE_CONFIG_DIR"] = str(config)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = previous


def load_sdk(root):
    location = root / "temp/tools/claude-python"
    sys.path.insert(0, str(location))
    import claude_agent_sdk
    version = importlib.metadata.version("claude-agent-sdk")
    if version != SDK_VERSION:
        raise ValueError(f"Expected claude-agent-sdk {SDK_VERSION}, got {version}")
    return claude_agent_sdk


def semantic_info(sdk, item):
    with sdk_config(item["config"]):
        if item["agent"]:
            messages = sdk.get_subagent_messages(item["native"], item["agent"])
        else:
            messages = sdk.get_session_messages(item["native"])
    ids = [message.uuid for message in messages]
    native_ids = set()
    with item["path"].open(encoding="utf-8") as stream:
        for raw in stream:
            if raw.strip():
                native_ids.add(json.loads(raw).get("uuid"))
    if not set(ids).issubset(native_ids):
        raise ValueError(f"SDK resolved a different physical session: {item['relative']}")
    return {"name": "claude-agent-sdk", "version": SDK_VERSION, "messages": len(ids),
            "parentToolUseIds": sorted({m.parent_tool_use_id for m in messages if m.parent_tool_use_id}),
            "parentAgentIds": sorted({m.parent_agent_id for m in messages if m.parent_agent_id}),
            "messageUuidSha256": hashlib.sha256("\n".join(ids).encode()).hexdigest()}


def describe(item, desktop, machine):
    cwd = desktop.get("cwd", "")
    title = desktop.get("title", "")
    stamp = ""
    with item["path"].open(encoding="utf-8") as stream:
        for raw in stream:
            if not raw.strip():
                continue
            row = json.loads(raw)
            cwd = cwd or row.get("cwd", "")
            stamp = stamp or row.get("timestamp", "")
            if row.get("type") == "custom-title":
                title = desktop.get("title") or row.get("customTitle") or title
            if not title and row.get("type") == "user":
                content = (row.get("message") or {}).get("content", "")
                if isinstance(content, list):
                    content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
                if content:
                    title = str(content).splitlines()[0][:120]
    if not stamp:
        created = desktop.get("createdAt")
        stamp = datetime.fromtimestamp(created / 1000, timezone.utc).isoformat() if created else "1970-01-01T00:00:00Z"
    kind = "session"
    parent = None
    if item["agent"]:
        kind = "subagent"
        parent = f"claude:{machine}:{item['scope']}:{item['native']}"
        title = f"[子Agent {item['agent']}] {title or item['native']}"
    elif desktop.get("cliSessionId") and item["native"] != desktop["cliSessionId"]:
        kind = "session_segment"
        title = "[旧段] " + title
    elif desktop.get("userFork") or (desktop.get("spawnedFrom") or {}).get("userFork"):
        kind = "user_fork"
        title = "[Fork] " + title
    elif desktop.get("sideSession") or (desktop.get("spawnedFrom") or {}).get("sideSession"):
        kind = "side_session"
        title = "[子对话] " + title
    title = title or item["native"]
    project = safe(cwd.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or item["project"])
    return dict(cwd=cwd, title=title, timestamp=stamp, kind=kind, parentArchiveId=parent,
                project=project)


def references(row):
    """Only explicit persisted outputs / attachment sources, never arbitrary tool args."""
    message = row.get("message") or {}
    blocks = message.get("content", []) if isinstance(message, dict) else []
    if not isinstance(blocks, list):
        blocks = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_result":
            content = block.get("content", "")
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            for match in OUTPUT.finditer(content):
                yield match.group(1).strip().strip('`"'), block.get("tool_use_id"), True
        if block.get("type") in ("image", "document"):
            source = block.get("source") or {}
            if isinstance(source, dict) and source.get("type") == "file":
                path = source.get("path") or source.get("file_path")
                if path:
                    yield path, None, False
    attachment = row.get("attachment") or {}
    if isinstance(attachment, dict) and attachment.get("type") in ("file", "image"):
        path = attachment.get("filePath") or attachment.get("path")
        if path:
            yield path, None, False


def collect_assets(item, home, machine, temporary, storage):
    assets, extra, seen = [], [], set()
    with item["path"].open(encoding="utf-8") as stream:
        for raw in stream:
            if not raw.strip():
                continue
            row = json.loads(raw)
            for name, tool_id, output in references(row):
                key = (name, tool_id)
                if key in seen:
                    continue
                seen.add(key)
                source = Path(name).expanduser()
                entry = {"sourcePath": name, "toolUseId": tool_id, "output": output}
                # Tool outputs must really belong to Claude. Explicit attachment
                # files may be outside the config directory, but are read only.
                if output and not source.resolve().is_relative_to(home.resolve()):
                    entry["status"] = "outside-claude-home"
                elif not source.is_file():
                    entry["status"] = "missing"
                else:
                    target = temporary / f"asset-{len(assets)}"
                    sha = copy_asset(source, target)
                    suffix = "." + safe(source.suffix, 12) if source.suffix else ""
                    relative = Path("assets/claude") / machine / f"{sha}{suffix}"
                    entry.update(status="saved", sha256=sha, bytes=target.stat().st_size,
                                 archivePath=relative.as_posix())
                    if target.stat().st_size > 48 * 1024 * 1024:
                        raise ValueError(f"Referenced file exceeds 48 MiB: {source}")
                    existing = storage / relative
                    if existing.exists() and digest(existing) != sha:
                        raise ValueError(f"Saved asset checksum mismatch: {existing}")
                    entry["_staged"] = str(target)
                    if output:
                        try:
                            content = target.read_text(encoding="utf-8")
                        except UnicodeError:
                            entry["text"] = False
                        else:
                            entry["text"] = True
                            extra.append(dict(type="user", subtype=SUPPLEMENT,
                                sessionId=identity(item, machine),
                                uuid=identity(item, machine) + ":asset:" + sha + ":" + str(tool_id),
                                timestamp=row.get("timestamp"),
                                message={"role": "user", "content": [{"type": "tool_result",
                                    "tool_use_id": tool_id, "content": content}]},
                                claudeArchiveAsset={"sha256": sha, "archivePath": relative.as_posix()}))
                assets.append(entry)
    return assets, extra


def merged_body_lines(source, previous, supplements, media_stager=None, session_media=None):
    """Keep saved events in order and append newly observed event multiplicities.

    Claude may rewrite / compact native history. Saved events are never removed.
    Content hashes include every unknown field. UUID reuse cannot hide edits.
    """
    counts = Counter()
    old_supplements = set()
    if previous:
        for raw in iter_lines(previous):
            if not raw.strip():
                continue
            row = json.loads(raw)
            if row.get("subtype") == HEADER:
                continue
            changed = False
            if media_stager is not None:
                row, changed = externalize_json_media(row, media_stager, session_media=session_media)
            key = event_hash(row)
            counts[key] += 1
            if row.get("subtype") == SUPPLEMENT:
                old_supplements.add(key)
            yield encoded(row) if changed else raw
    with source.open(encoding="utf-8") as stream:
        for raw in stream:
            if not raw.strip():
                continue
            row = json.loads(raw)
            changed = False
            if media_stager is not None:
                row, changed = externalize_json_media(row, media_stager, session_media=session_media)
            key = event_hash(row)
            if counts[key]:
                counts[key] -= 1
            else:
                yield encoded(row) if changed else raw
    for row in supplements:
        if media_stager is not None:
            row, _ = externalize_json_media(row, media_stager, session_media=session_media)
        if event_hash(row) not in old_supplements:
            yield encoded(row)


def merged_lines(header, source, previous, supplements, media_stager=None, session_media=None):
    """Keep saved events in order with opening metadata header."""
    yield encoded(header)
    yield from merged_body_lines(
        source,
        previous,
        supplements,
        media_stager=media_stager,
        session_media=session_media,
    )

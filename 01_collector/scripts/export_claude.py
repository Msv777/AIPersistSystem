"""Archive persisted Claude Code sessions, Desktop forks and subagents offline."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "01_collector"))

from common.archive_shards import iter_lines, write_lines
from common.claude_archive import (HEADER, SCHEMA, SDK_VERSION, archive_hashes, collect_assets,
    describe, encoded, event_hash, identity, load_sdk, merged_body_lines, safe, semantic_info)
from common.claude_sources import desktop_metadata, desktop_roots, digest, stage_sources
from common.media_assets import MediaAssetStager, verify_asset_sha256
from common.workspace_index import merge_workspace_index


def progress(text):
    print(text, flush=True)


def check_saved(storage, out_root, saved):
    headers = {}
    for key, entry in saved.items():
        target = out_root / entry["dest"]
        if not target.resolve().is_relative_to(out_root.resolve()):
            raise ValueError("Archive state path escapes the machine directory")
        if archive_hashes(target) != entry["hashes"]:
            raise ValueError(f"Saved archive was modified; no data published: {target}")
        header = json.loads(next(iter_lines(target)))
        if header.get("subtype") != HEADER or header.get("sessionId") != key:
            raise ValueError(f"Archive identity mismatch: {target}")
        archive_meta = header.get("claudeArchive", {})
        for asset in archive_meta.get("assets", []):
            if asset.get("status") == "saved":
                asset_path = storage / asset["archivePath"]
                if not asset_path.resolve().is_relative_to(storage.resolve()):
                    raise ValueError("Saved asset path escapes the storage directory")
                if not verify_asset_sha256(asset_path, asset["sha256"]):
                    raise ValueError(f"Saved asset is missing or corrupt: {asset_path}")
        for media in archive_meta.get("media", []):
            media_path = storage / media["archivePath"]
            if not media_path.resolve().is_relative_to(storage.resolve()):
                raise ValueError("Saved media path escapes the storage directory")
            if not verify_asset_sha256(media_path, media["sha256"]):
                raise ValueError(f"Saved media is missing or corrupt: {media_path}")
        headers[key] = header
    return headers


@contextmanager
def collector_lock(root):
    path = root / "01_collector/state/claude-export.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        if not handle.read(1):
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("Another Claude collector is running") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _iter_header_and_body(header_bytes: bytes, body_path: Path):
    yield header_bytes
    with body_path.open("rb") as handle:
        yield from handle


def run(root, home, desktops, machine, dry_run=False, sdk=None, recent_since=None):
    storage = root / "02_storage"
    out_root = storage / "sessions/claude" / machine
    state_path = storage / "sync" / f"claude-{machine}-export-state.json"
    previous = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    if previous and previous.get("schema") != 1:
        raise ValueError("Unknown Claude state schema; existing data preserved")
    saved = previous.get("sessions", {})
    state = dict(saved)
    # Includes previously archived sessions no longer present in the native tree.
    old_headers = check_saved(storage, out_root, saved) if recent_since is None else {}
    (root / "temp").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="claude-export-", dir=root / "temp") as temp:
        temp = Path(temp)
        desktop = desktop_metadata(desktops)
        progress("Claude：创建只读前缀快照")
        items = stage_sources(home, temp / "input", recent_since)
        ids = {(item["scope"], item["native"]): identity(item, machine)
               for item in items if not item["agent"]}
        agent_ids = {(item["scope"], item["native"], item["agent"]): identity(item, machine)
                     for item in items if item["agent"]}
        desktop_ids = {desktop.get(item["native"], {}).get("sessionId"): ids[(item["scope"], item["native"])]
                       for item in items if not item["agent"]
                       and desktop.get(item["native"], {}).get("cliSessionId") == item["native"]}
        items = [item for item in items if item["marker"] is not None]
        if recent_since is not None and not items:
            return {"sessions": 0, "exported": 0}
        if recent_since is not None:
            selected = {identity(item, machine) for item in items}
            old_headers = check_saved(storage, out_root, {key: saved[key] for key in selected if key in saved})
        pending, index, paths, all_assets = [], {}, set(), {}
        media_stager = MediaAssetStager(storage, "claude", machine, temp)
        counts = dict(sessions=len(items), exported=0, skipped=0, sourceRows=0,
                      deferredBytes=0, assets=0, missingAssets=0, media=0, newMedia=0, kinds={})
        for number, item in enumerate(items, 1):
            key = identity(item, machine)
            meta = desktop.get(item["native"], {})
            description = describe(item, meta, machine)
            kind = description["kind"]
            counts["kinds"][kind] = counts["kinds"].get(kind, 0) + 1
            counts["sourceRows"] += item["marker"]["rows"]
            counts["deferredBytes"] += item["marker"]["deferredBytes"]
            if description["cwd"]:
                index[description["cwd"]] = description["project"]
            assets, supplements = collect_assets(item, home, machine, temp / "assets" / str(number), storage)
            public_assets = [{k: v for k, v in a.items() if not k.startswith("_")} for a in assets]
            counts["missingAssets"] += sum(a["status"] != "saved" for a in assets)
            for asset in assets:
                if asset["status"] == "saved":
                    all_assets[asset["archivePath"]] = asset["_staged"]
            marker_data = {"schema": SCHEMA, "source": item["marker"], "desktop": meta,
                           "agentMeta": item["agentMeta"], "assets": public_assets,
                           "sdk": SDK_VERSION}
            marker = event_hash(marker_data)
            old = saved.get(key)
            target = None
            old_assets = []
            old_media = []
            if old:
                target = out_root / old["dest"]
                old_header = old_headers[key]
                old_assets = old_header.get("claudeArchive", {}).get("assets", [])
                old_media = old_header.get("claudeArchive", {}).get("media", [])
                if old["marker"] == marker:
                    counts["skipped"] += 1
                    progress(f"Claude {number}/{len(items)}，待发布 {len(pending)}，跳过 {counts['skipped']}")
                    continue
            if target is None:
                stamp = description["timestamp"][:16].replace("T", "_").replace(":", "-")
                suffix = hashlib.sha256(key.encode()).hexdigest()[:8]
                filename = f"{stamp}_{safe(description['title'], 50)}_{suffix}.jsonl"
                target = out_root / description["project"] / stamp[:7] / filename
                if target.exists():
                    raise ValueError(f"Untracked archive already exists: {target}")
            if target in paths:
                raise ValueError(f"Duplicate archive target: {target}")
            paths.add(target)
            if sdk is None:
                sdk = load_sdk(root)
            sdk_info = semantic_info(sdk, item)
            # Keep references to assets retained from a compacted-away raw event.
            if old:
                known = {event_hash(a) for a in public_assets}
                public_assets.extend(a for a in old_assets if event_hash(a) not in known)
            session_media = {
                m["archivePath"]: dict(m)
                for m in old_media
                if isinstance(m, dict) and m.get("archivePath")
            }
            body_stage = temp / "body" / f"{number}.jsonl"
            body_stage.parent.mkdir(parents=True, exist_ok=True)
            with body_stage.open("wb") as body_out:
                for line in merged_body_lines(
                    item["path"],
                    target if old else None,
                    supplements,
                    media_stager=media_stager,
                    session_media=session_media,
                ):
                    raw = line if isinstance(line, bytes) else line.encode("utf-8")
                    if not raw.endswith(b"\n"):
                        raw += b"\n"
                    body_out.write(raw)
            fork_parent = desktop_ids.get(meta.get("forkedFromSessionId"))
            parent_agent = item["agentMeta"].get("parentAgentId")
            if parent_agent:
                description["parentArchiveId"] = agent_ids.get(
                    (item["scope"], item["native"], parent_agent), description["parentArchiveId"])
            relations = {"parentArchiveId": description["parentArchiveId"],
                         "forkParentArchiveId": fork_parent,
                         "spawnedFromArchiveId": desktop_ids.get((meta.get("spawnedFrom") or {}).get("sessionId")),
                         "currentSegmentArchiveId": ids.get((item["scope"], meta.get("cliSessionId")))}
            header = dict(type="system", subtype=HEADER, uuid=key + ":metadata",
                sessionId=key, timestamp=description["timestamp"],
                message={"role": "system", "content": [{"type": "text", "text":
                    f"标题: {description['title']}\n类型: {kind}\n父会话: {relations['parentArchiveId'] or fork_parent or ''}"}]},
                claudeArchive=dict(schema=SCHEMA, identity=key, nativeSessionId=item["native"],
                    kind=kind, agentId=item["agent"], agentMeta=item["agentMeta"],
                    sourceRelativePath=f"projects/{item['project']}/{item['relative']}",
                    sourceSnapshot=item["marker"], cwd=description["cwd"],
                    desktop=meta, relations=relations, sdk=sdk_info, assets=public_assets,
                    media=sorted(session_media.values(), key=lambda m: m["archivePath"])))
            staged = temp / "output" / str(number) / target.name
            write_lines(staged, _iter_header_and_body(encoded(header), body_stage))
            entry = dict(marker=marker, dest=target.relative_to(out_root).as_posix(),
                         hashes=archive_hashes(staged))
            state[key] = entry
            pending.append((staged, target))
            progress(f"Claude {number}/{len(items)}，待发布 {len(pending)}，跳过 {counts['skipped']}")
        counts["exported"] = len(pending)
        counts["assets"] = len(all_assets)
        counts["media"] = len(media_stager.records)
        counts["newMedia"] = len(media_stager.pending)
        if dry_run:
            progress("Claude：整批校验通过，dry-run 未写入归档、索引或状态")
        else:
            # No layer-2 changes occur before all sources, SDK results, history
            # unions, shards and assets have passed validation.
            for relative, staged in all_assets.items():
                target = storage / relative
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(staged, target)
            media_stager.publish()
            for staged, target in pending:
                write_lines(target, iter_lines(staged))
            merge_workspace_index(root, machine, index)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            content = json.dumps(dict(schema=1, sessions=state), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            staged_state = state_path.with_suffix(".json.tmp")
            staged_state.write_text(content, encoding="utf-8", newline="\n")
            os.replace(staged_state, state_path)
        progress(json.dumps(counts, ensure_ascii=False))
        return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-home", type=Path, default=Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))))
    parser.add_argument("--desktop-dir", action="append", default=[], help="Desktop user-data root; repeatable")
    parser.add_argument("--machine", default=os.environ.get("COMPUTERNAME", "unknown-machine"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--recent-since", type=int, help="Minimum source mtime as Unix milliseconds.")
    args = parser.parse_args(argv)
    try:
        with collector_lock(ROOT):
            run(ROOT, args.claude_home, desktop_roots(args.desktop_dir), safe(args.machine, 40), args.dry_run,
                recent_since=args.recent_since)
    except (ValueError, OSError, ImportError) as error:
        print(f"Claude export failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Archive local Antigravity App conversations without opening the live databases."""

from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "01_collector"))

from common.antigravity_archive import HEADER, SCHEMA, identity, make_archive
from common.antigravity_sources import (
    FULL, SHORT, antigravity_home, milliseconds, project_info, session_files,
    session_ids, snapshot, source_metadata, timestamp,
)
from common.archive_shards import complete, is_continuation, iter_lines, session_parts, write_lines
from common.claude_sources import digest
from common.collector_lock import collector_lock
from common.media_assets import MediaAssetStager


SOURCE = "antigravity"
TRACE_LEVEL = {None: 0, "short": 1, "full": 2}
WINDOWS_DEVICE = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.I)


def label_path(label):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(label))[:60].strip(" .")
    if WINDOWS_DEVICE.match(name):
        name = "_" + name
    return name or "_unknown_project"


def stored_archives(folder, machine):
    archives = {}
    for path in folder.rglob("*.jsonl"):
        if is_continuation(path):
            continue
        with path.open(encoding="utf-8") as stream:
            row = json.loads(stream.readline())
        header = row.get("antigravityArchive", {})
        key = header.get("nativeSessionId")
        if (not isinstance(key, str) or key != path.stem or key in archives or
                row.get("subtype") != HEADER or row.get("sessionId") != identity(machine, key)):
            raise ValueError(f"Invalid or duplicate Antigravity archive: {path}")
        archives[key] = (path, header)
    return archives


def same_archive(staged, target):
    if not complete(target):
        return False
    old_parts = session_parts(target)
    new_parts = session_parts(staged)
    return len(old_parts) == len(new_parts) and all(
        old.stat().st_size == new.stat().st_size and digest(old) == digest(new)
        for old, new in zip(old_parts, new_parts)
    )


def collect_media(copied, files, key, machine, storage, pending):
    refs = {}
    brain_dir = Path("brain", key)
    for relative in sorted(files):
        parts = relative.parts
        if parts[:2] != ("brain", key) or not (
            parts[2:3] == (".user_uploaded",) or
            parts[2:5] == (".system_generated", "logs", "media") or
            parts[2:4] == (".system_generated", "steps") and relative.name.startswith("media_")
        ):
            continue
        source = copied / relative
        checksum = digest(source)
        extension = relative.suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,12}", extension):
            extension = ""
        asset = Path("assets", SOURCE, machine, "media", checksum[:2], checksum + extension)
        refs[relative.relative_to(brain_dir).as_posix()] = {
            "path": asset.as_posix(), "sha256": checksum, "bytes": source.stat().st_size,
        }
        target = storage / asset
        if target not in pending and (not target.is_file() or digest(target) != checksum):
            pending[target] = source
    return refs


def should_export(files, home, summary, project, previous, since):
    if since is None:
        return True
    if previous and (previous.get("nativeSummary") != summary or previous.get("project") != project["project"]
                     or previous.get("schema") != SCHEMA):
        return True
    updated = milliseconds(timestamp(summary.get("last_modified_time")))
    return updated >= since or any((home / path).stat().st_mtime_ns // 1_000_000 >= since for path in files)


def remember_stage(changes, staged, target):
    if not same_archive(staged, target):
        changes[target] = staged


def run(root, home, machine, *, dry_run=False, recent_since=None):
    # Persisted file URIs can still use the Windows profile path after a move.
    home = home.absolute()
    if not home.is_dir():
        raise ValueError(f"Antigravity App data directory does not exist: {home}")
    storage = root / "02_storage"
    session_root = storage / "sessions" / SOURCE / machine
    old_archives = stored_archives(session_root, machine)
    counts = Counter(sessions=0, selected=0, exported=0, unchanged=0, retained=0,
                     unsupported=0, withoutProject=0, shortTranscript=0,
                     logEvents=0, nativeSteps=0, unknownStepFormat=0, unpairedResults=0,
                     identicalOutputFiles=0, expandedOutputFiles=0, externalOutputFiles=0, savedSidecars=0,
                     mailboxRecords=0, mediaReferences=0, missingMediaReferences=0)
    (root / "temp").mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="antigravity-export-", dir=root / "temp") as directory:
        temp = Path(directory)
        summaries, projects = source_metadata(home, temp)
        keys = session_ids(home, summaries)
        counts["sessions"] = len(keys)
        if not keys and recent_since is None:
            raise ValueError("No local Antigravity App conversations were discovered")
        media_changes, native_changes, archive_changes = {}, {}, {}
        media_stager = MediaAssetStager(storage, SOURCE, machine, temp)
        for key in keys:
            summary = summaries.get(key, {})
            project = project_info(summary, projects)
            previous_path, previous = old_archives.get(key, (None, {}))
            files = tuple(session_files(home, key))
            if not should_export(files, home, summary, project, previous, recent_since):
                continue
            brain = Path("brain", key)
            db = Path("conversations", f"{key}.db")
            if not any(path in files for path in (db, brain / FULL, brain / SHORT)):
                counts["unsupported"] += 1
                continue
            counts["selected"] += 1
            copied, files = snapshot(home, lambda: session_files(home, key), temp / "input" / key)
            trace = "full" if brain / FULL in files else "short" if brain / SHORT in files else None
            old_source = previous.get("source", {})
            if ((old_source.get("database") and db not in files) or
                    TRACE_LEVEL[old_source.get("transcript")] > TRACE_LEVEL[trace]):
                counts["retained"] += 1
                continue
            if db not in files and trace is None:
                raise ValueError(f"Antigravity source vanished during export: {key}")
            counts["withoutProject"] += project["projectKind"] == "outside_project"
            counts["shortTranscript"] += trace == "short"
            private_media = {}
            media = collect_media(copied, files, key, machine, storage, private_media)
            counts["mediaReferences"] += len(media)
            native_target = Path("assets", SOURCE, machine, "native", f"{key}.jsonl")
            native_stage = temp / "native" / native_target.name
            archive_stage = temp / "archive" / f"{key}.jsonl"
            header, start = make_archive(copied, files, home / brain, key, machine, summary, projects,
                                         media, trace, native_stage, native_target, archive_stage, counts,
                                         media_stager=media_stager)
            if old_source.get("logEvents", 0) and not header["source"]["logEvents"]:
                counts["retained"] += 1
                continue
            media_changes.update(private_media)
            project_folder = "_no_project" if project["projectKind"] == "outside_project" else label_path(project["project"])
            target = previous_path or session_root / project_folder / (start[:7] or "undated") / archive_stage.name
            if header["nativeArchive"]:
                remember_stage(native_changes, native_stage, storage / native_target)
            remember_stage(archive_changes, archive_stage, target)
            if target not in archive_changes:
                counts["unchanged"] += 1

        counts.update(
            exported=len(archive_changes),
            nativeFiles=len(native_changes),
            newMediaFiles=len(media_changes) + len(media_stager.pending),
        )
        if not dry_run:
            for target, staged in media_changes.items():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged, target)
            media_stager.publish()
            for changes in (native_changes, archive_changes):
                for target, staged in changes.items():
                    write_lines(target, iter_lines(staged))
    return dict(counts)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--antigravity-home", type=Path, default=antigravity_home())
    parser.add_argument("--machine", default=os.environ.get("COMPUTERNAME", "unknown-machine"))
    parser.add_argument("--recent-since", type=int, help="Minimum source mtime as Unix milliseconds.")
    parser.add_argument("--dry-run", action="store_true", help="Validate the batch without writing layer 2.")
    args = parser.parse_args(argv)
    try:
        with collector_lock(ROOT, SOURCE):
            result = run(ROOT, args.antigravity_home, label_path(args.machine),
                         dry_run=args.dry_run, recent_since=args.recent_since)
    except (OSError, ValueError, sqlite3.Error, KeyError) as error:
        print(f"Antigravity export failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

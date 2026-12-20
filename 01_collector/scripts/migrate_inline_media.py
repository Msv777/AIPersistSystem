"""Migrate existing inline Base64 media to content-addressed assets, or audit layer 2."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "01_collector"))

from common.archive_shards import is_continuation, iter_lines, write_lines  # noqa: E402
from common.claude_archive import HEADER as CLAUDE_HEADER, SCHEMA as CLAUDE_SCHEMA, archive_hashes, encoded  # noqa: E402
from common.media_assets import (  # noqa: E402
    DATA_URI_RE,
    MEDIA_BLOCK_TYPES,
    MIN_DATA_URI_B64_LEN,
    MIN_STRUCTURED_B64_LEN,
    SKIP_DATA_URI_MIMES,
    MediaAssetStager,
    decode_base64_strict,
    externalize_json_media,
    iter_media_refs,
    verify_asset_sha256,
)

DEFAULT_MIGRATE_SOURCES = ("codex", "claude", "antigravity")
DEFAULT_CHECK_SOURCES = ("codex", "claude", "antigravity", "t3code")


def _iter_header_and_body(header_bytes: bytes, body_path: Path):
    yield header_bytes
    with body_path.open("rb") as handle:
        yield from handle


def _iter_raw_body(body_path: Path):
    with body_path.open("rb") as handle:
        yield from handle


def _write_jsonl_line(handle, obj: dict) -> None:
    handle.write((json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))


def _has_remaining_inline_media(obj) -> bool:
    if isinstance(obj, str):
        if ";base64," not in obj:
            return False
        for match in DATA_URI_RE.finditer(obj):
            mime = match.group(1).strip().lower()
            payload = match.group(2)
            if mime in SKIP_DATA_URI_MIMES or len(payload) < MIN_DATA_URI_B64_LEN:
                continue
            if decode_base64_strict(payload) is not None:
                return True
        return False
    if isinstance(obj, list):
        return any(_has_remaining_inline_media(item) for item in obj)
    if isinstance(obj, dict):
        otype = obj.get("type")
        source = obj.get("source")
        if (
            isinstance(otype, str)
            and otype in MEDIA_BLOCK_TYPES
            and isinstance(source, dict)
            and source.get("type") == "base64"
            and isinstance(source.get("data"), str)
            and len(source["data"]) >= MIN_STRUCTURED_B64_LEN
            and decode_base64_strict(source["data"]) is not None
        ):
            return True
        raw_b64 = obj.get("base64")
        raw_type = obj.get("type")
        if (
            "archiveMedia" not in obj
            and isinstance(raw_b64, str)
            and len(raw_b64) >= MIN_STRUCTURED_B64_LEN
            and isinstance(raw_type, str)
            and "/" in raw_type
            and decode_base64_strict(raw_b64) is not None
        ):
            return True
        return any(_has_remaining_inline_media(val) for val in obj.values())
    return False


def _discover_machines(storage: Path, sources: tuple[str, ...], requested: list[str]) -> list[str]:
    if requested:
        return list(dict.fromkeys(requested))
    found = set()
    for src in sources:
        src_dir = storage / "sessions" / src
        if src_dir.is_dir():
            for child in src_dir.iterdir():
                if child.is_dir():
                    found.add(child.name)
    return sorted(found)


def _migrate_claude_machine(storage: Path, machine: str, temp: Path, *, dry_run: bool) -> dict:
    out_root = storage / "sessions" / "claude" / machine
    state_path = storage / "sync" / f"claude-{machine}-export-state.json"
    if not state_path.is_file():
        if out_root.is_dir() and any(out_root.rglob("*.jsonl")):
            raise ValueError(f"Missing Claude state file for machine {machine}: {state_path}")
        return {"sessions": 0, "migrated": 0, "newMedia": 0}

    state_doc = json.loads(state_path.read_text(encoding="utf-8"))
    if state_doc.get("schema") != 1 or not isinstance(state_doc.get("sessions"), dict):
        raise ValueError(f"Unsupported Claude state schema in {state_path}")
    saved = state_doc["sessions"]

    # Fail-fast validation of all existing tracked Claude archives and assets before modifying anything.
    for key, entry in saved.items():
        target = out_root / entry["dest"]
        if not target.resolve().is_relative_to(out_root.resolve()):
            raise ValueError(f"Archive path escapes machine root: {target}")
        if archive_hashes(target) != entry["hashes"]:
            raise ValueError(f"Saved Claude archive checksum mismatch before migration: {target}")

    stager = MediaAssetStager(storage, "claude", machine, temp)
    pending: list[tuple[str, Path, Path, dict]] = []
    for idx, (key, entry) in enumerate(sorted(saved.items()), 1):
        target = out_root / entry["dest"]
        rows_iter = iter_lines(target)
        first_raw = next(rows_iter, "")
        if not first_raw:
            raise ValueError(f"Empty Claude archive: {target}")
        header = json.loads(first_raw)
        meta = header.get("claudeArchive")
        if header.get("subtype") != CLAUDE_HEADER or header.get("sessionId") != key or not isinstance(meta, dict):
            raise ValueError(f"Invalid Claude archive header: {target}")

        session_media = {
            m["archivePath"]: dict(m)
            for m in (meta.get("media") or [])
            if isinstance(m, dict) and m.get("archivePath")
        }
        body_stage = temp / "claude" / str(idx) / "body.jsonl"
        body_stage.parent.mkdir(parents=True, exist_ok=True)
        body_changed = False
        with body_stage.open("wb") as body_out:
            for raw in rows_iter:
                if not raw.strip():
                    continue
                row = json.loads(raw)
                updated, row_changed = externalize_json_media(row, stager, session_media=session_media)
                if row_changed:
                    body_changed = True
                    body_out.write(encoded(updated))
                else:
                    body_out.write(raw.encode("utf-8") if raw.endswith("\n") else (raw + "\n").encode("utf-8"))

        if body_changed or meta.get("schema") != CLAUDE_SCHEMA:
            meta["schema"] = CLAUDE_SCHEMA
            meta["media"] = sorted(session_media.values(), key=lambda m: m["archivePath"])
            staged = temp / "claude" / str(idx) / target.name
            write_lines(staged, _iter_header_and_body(encoded(header), body_stage))
            pending.append((key, target, staged, archive_hashes(staged)))

    if not dry_run and pending:
        stager.publish()
        next_sessions = {k: dict(v) for k, v in saved.items()}
        for key, target, staged, expected_hashes in pending:
            write_lines(target, iter_lines(staged))
            if archive_hashes(target) != expected_hashes:
                raise ValueError(f"Migrated Claude archive checksum verification failed: {target}")
            next_sessions[key]["hashes"] = expected_hashes
        content = json.dumps({"schema": 1, "sessions": next_sessions}, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        staged_state = state_path.with_suffix(".json.tmp")
        staged_state.write_text(content, encoding="utf-8", newline="\n")
        os.replace(staged_state, state_path)

    return {"sessions": len(saved), "migrated": len(pending), "newMedia": len(stager.pending)}


def _migrate_plain_source_machine(storage: Path, source: str, machine: str, temp: Path, *, dry_run: bool) -> dict:
    out_root = storage / "sessions" / source / machine
    if not out_root.is_dir():
        return {"sessions": 0, "migrated": 0, "newMedia": 0}

    logical = [p for p in sorted(out_root.rglob("*.jsonl")) if not is_continuation(p)]
    stager = MediaAssetStager(storage, source, machine, temp)
    pending: list[tuple[Path, Path]] = []

    for idx, target in enumerate(logical, 1):
        body_stage = temp / source / machine / str(idx) / "body.jsonl"
        body_stage.parent.mkdir(parents=True, exist_ok=True)
        header = None
        inline_media: dict[str, dict] = {}
        changed_any = False

        with body_stage.open("wb") as body_out:
            for line_no, raw in enumerate(iter_lines(target), 1):
                if not raw.strip():
                    continue
                row = json.loads(raw)
                if source == "antigravity" and line_no == 1 and row.get("subtype") == "antigravity_archive_metadata":
                    header = row
                    for existing in (row.get("antigravityArchive") or {}).get("inlineMedia") or []:
                        if isinstance(existing, dict) and existing.get("archivePath"):
                            inline_media[existing["archivePath"]] = dict(existing)
                    continue
                updated, row_changed = externalize_json_media(
                    row,
                    stager,
                    session_media=inline_media if source == "antigravity" else None,
                )
                if row_changed:
                    changed_any = True
                    _write_jsonl_line(body_out, updated)
                else:
                    body_out.write(raw.encode("utf-8") if raw.endswith("\n") else (raw + "\n").encode("utf-8"))

        if changed_any:
            staged = temp / source / machine / str(idx) / target.name
            if header is not None:
                if inline_media:
                    header.setdefault("antigravityArchive", {})["inlineMedia"] = sorted(
                        inline_media.values(), key=lambda m: m["archivePath"]
                    )
                write_lines(staged, _iter_header_and_body(encoded(header), body_stage))
            else:
                write_lines(staged, _iter_raw_body(body_stage))
            pending.append((target, staged))

    if not dry_run and pending:
        stager.publish()
        for target, staged in pending:
            write_lines(target, iter_lines(staged))

    return {"sessions": len(logical), "migrated": len(pending), "newMedia": len(stager.pending)}


def migrate(root: Path, *, sources: tuple[str, ...] = DEFAULT_MIGRATE_SOURCES,
            machines: list[str] | None = None, dry_run: bool = False) -> dict:
    storage = root / "02_storage"
    target_machines = _discover_machines(storage, sources, machines or [])
    (root / "temp").mkdir(exist_ok=True)
    summary: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="migrate-media-", dir=root / "temp") as tmp:
        temp = Path(tmp)
        for source in sources:
            for machine in target_machines:
                if source == "claude":
                    res = _migrate_claude_machine(storage, machine, temp, dry_run=dry_run)
                else:
                    res = _migrate_plain_source_machine(storage, source, machine, temp, dry_run=dry_run)
                if res["sessions"] or res["migrated"] or res["newMedia"]:
                    summary[f"{source}/{machine}"] = res
    return {"dryRun": dry_run, "results": summary}


def audit(root: Path, *, sources: tuple[str, ...] = DEFAULT_CHECK_SOURCES,
          machines: list[str] | None = None) -> dict:
    storage = root / "02_storage"
    storage_resolved = storage.resolve()
    target_machines = _discover_machines(storage, sources, machines or [])

    sessions_checked = 0
    media_refs_verified = 0
    remaining_inline: list[dict] = []
    missing_or_corrupt: list[dict] = []
    verified_cache: dict[tuple[str, str], bool] = {}
    unique_media_files: set[str] = set()

    def check_asset(rel_path: str, sha256: str, location: str) -> None:
        nonlocal media_refs_verified
        key = (rel_path, sha256)
        ok = verified_cache.get(key)
        if ok is None:
            candidate = storage / rel_path
            try:
                in_bounds = candidate.resolve().is_relative_to(storage_resolved)
            except OSError:
                in_bounds = False
            ok = in_bounds and verify_asset_sha256(candidate, sha256)
            verified_cache[key] = ok
        if ok:
            media_refs_verified += 1
            unique_media_files.add(rel_path)
        else:
            missing_or_corrupt.append({"location": location, "path": rel_path, "sha256": sha256})

    for source in sources:
        for machine in target_machines:
            out_root = storage / "sessions" / source / machine
            if out_root.is_dir():
                for path in sorted(out_root.rglob("*.jsonl")):
                    if is_continuation(path):
                        continue
                    sessions_checked += 1
                    rel_session = path.relative_to(storage).as_posix()
                    for line_no, raw in enumerate(iter_lines(path), 1):
                        if not raw.strip():
                            continue
                        row = json.loads(raw)
                        if _has_remaining_inline_media(row):
                            remaining_inline.append({"session": rel_session, "line": line_no})
                        for rel_path, sha256, _size in iter_media_refs(row):
                            check_asset(rel_path, sha256, f"{rel_session}:{line_no}")
                        if line_no == 1 and source == "claude":
                            meta = row.get("claudeArchive") or {}
                            for a in meta.get("assets") or []:
                                if a.get("status") == "saved":
                                    check_asset(a["archivePath"], a["sha256"], f"{rel_session}:header.assets")
                            for m in meta.get("media") or []:
                                check_asset(m["archivePath"], m["sha256"], f"{rel_session}:header.media")
                        elif line_no == 1 and source == "antigravity":
                            meta = row.get("antigravityArchive") or {}
                            for m in (meta.get("media") or {}).values():
                                if isinstance(m, dict) and m.get("path") and m.get("sha256"):
                                    check_asset(m["path"], m["sha256"], f"{rel_session}:header.media")
                            for m in meta.get("inlineMedia") or []:
                                check_asset(m["archivePath"], m["sha256"], f"{rel_session}:header.inlineMedia")
                        elif line_no == 1 and source == "t3code":
                            meta = row.get("t3codeArchive") or {}
                            for att in meta.get("attachments") or []:
                                if not att.get("missing") and att.get("path") and att.get("sha256"):
                                    check_asset(att["path"], att["sha256"], f"{rel_session}:header.attachments")

            if source == "claude":
                state_path = storage / "sync" / f"claude-{machine}-export-state.json"
                if state_path.is_file():
                    state_doc = json.loads(state_path.read_text(encoding="utf-8"))
                    for key, entry in (state_doc.get("sessions") or {}).items():
                        target = out_root / entry["dest"]
                        try:
                            hashes_ok = target.is_file() and archive_hashes(target) == entry["hashes"]
                        except (OSError, ValueError):
                            hashes_ok = False
                        if not hashes_ok:
                            missing_or_corrupt.append({"location": f"sync:{state_path.name}", "session": key})

    return {
        "sessions_checked": sessions_checked,
        "media_refs_verified": media_refs_verified,
        "unique_media_files": len(unique_media_files),
        "remaining_inline": len(remaining_inline),
        "missing_or_corrupt": len(missing_or_corrupt),
        "remaining_inline_samples": remaining_inline[:20],
        "missing_or_corrupt_samples": missing_or_corrupt[:20],
    }


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read-only integrity and inline-media audit.")
    parser.add_argument("--dry-run", action="store_true", help="Validate migration without writing layer 2.")
    parser.add_argument("--machine", action="append", default=[], help="Restrict to machine name; repeatable.")
    parser.add_argument(
        "--source",
        action="append",
        choices=("codex", "claude", "antigravity", "t3code"),
        default=[],
        help="Restrict to source; repeatable.",
    )
    args = parser.parse_args(argv)
    if args.check:
        sources = tuple(args.source) if args.source else DEFAULT_CHECK_SOURCES
        res = audit(ROOT, sources=sources, machines=args.machine)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if (res["remaining_inline"] == 0 and res["missing_or_corrupt"] == 0) else 1
    sources = tuple(args.source) if args.source else DEFAULT_MIGRATE_SOURCES
    res = migrate(ROOT, sources=sources, machines=args.machine, dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Archive local T3 Code threads without pinning WAL or blocking on sidecar errors."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "01_collector"))

from common.antigravity_sources import milliseconds, timestamp
from common.archive_shards import complete, is_continuation, iter_lines, session_parts, write_lines
from common.claude_sources import digest
from common.collector_lock import CollectorBusy, collector_lock
from common.t3code_archive import (
    HEADER,
    SCHEMA,
    SOURCE,
    AntigravitySidecarLoader,
    AssetStager,
    build_scheduled_tasks_snapshot,
    build_thread_archive,
    identity,
    project_info,
    safe_folder_name,
    safe_thread_stem,
    scratch_path_keys,
)
from common.t3code_sources import (
    backup_state_db,
    discover_antigravity_acp_roots,
    index_attachments,
    open_readonly_sqlite,
    quick_scheduled_tasks_signature,
    quick_thread_index,
    read_schema_migration,
    read_t3code_version,
    state_db_path,
    t3code_home,
)
from common.workspace_index import merge_workspace_index


MAX_REPORTED_WARNINGS = 50


def _long_path(path: Path) -> str:
    absolute = os.path.abspath(path)
    if os.name == "nt" and not absolute.startswith("\\\\?\\"):
        return "\\\\?\\" + absolute
    return absolute


def stored_archives(folder: Path, machine: str) -> dict[str, tuple[Path, dict]]:
    archives: dict[str, tuple[Path, dict]] = {}
    if not folder.is_dir():
        return archives
    for path in folder.rglob("*.jsonl"):
        if is_continuation(path):
            continue
        with path.open(encoding="utf-8") as stream:
            first = stream.readline()
        if not first:
            raise ValueError(f"Empty T3 Code archive: {path}")
        row = json.loads(first)
        header = row.get("t3codeArchive") or {}
        key = header.get("nativeThreadId")
        if (
            not isinstance(key, str)
            or not key
            or key in archives
            or row.get("subtype") != HEADER
            or row.get("sessionId") != identity(machine, key)
        ):
            raise ValueError(f"Invalid or duplicate T3 Code archive: {path}")
        archives[key] = (path, header)
    return archives


def same_archive(staged: Path, target: Path) -> bool:
    if not complete(target):
        return False
    old_parts = session_parts(target)
    new_parts = session_parts(staged)
    return len(old_parts) == len(new_parts) and all(
        old.stat().st_size == new.stat().st_size and digest(old) == digest(new)
        for old, new in zip(old_parts, new_parts)
    )


def _load_state(path: Path) -> dict:
    if not path.is_file():
        return {"schema": SCHEMA, "threads": {}}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema": SCHEMA, "threads": {}}
    if not isinstance(loaded, dict) or not isinstance(loaded.get("threads"), dict):
        return {"schema": SCHEMA, "threads": {}}
    return loaded


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _append_log(log_path: Path, payload: dict) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().isoformat(timespec="seconds")
    lines = [
        f"--- {stamp} status={payload['status']} version={payload.get('t3codeVersion')} "
        f"migration={payload.get('schemaMigration', {}).get('id')} "
        f"threads={payload['threads']} selected={payload['selected']} "
        f"exported={payload['exported']} unchanged={payload['unchanged']} "
        f"warnings={payload['totalWarnings']}"
    ]
    for warning in payload.get("warnings") or []:
        lines.append("  WARN " + json.dumps(warning, ensure_ascii=False))
    if payload.get("agentNotice"):
        lines.append("  NOTICE " + payload["agentNotice"])
    with log_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")


def _should_select(
    thread_id: str,
    info: dict,
    old_archives: dict[str, tuple[Path, dict]],
    cached_threads: dict,
    *,
    force: bool,
    recent_since: int | None,
    use_sidecar: bool,
) -> bool:
    updated_ms = milliseconds(timestamp(info.get("updated_at")))
    if recent_since is not None and updated_ms < recent_since:
        return False
    if force:
        return True
    existing = old_archives.get(thread_id)
    if existing is None or not complete(existing[0]):
        return True
    cached = cached_threads.get(thread_id)
    if not isinstance(cached, dict):
        return True
    if cached.get("schema") != SCHEMA or cached.get("sidecar") != use_sidecar:
        return True
    return cached.get("updatedAt") != info.get("updated_at")


def _build_agent_notice(
    *,
    t3_version: str | None,
    schema_migration: dict,
    sidecar_counts: dict,
    warnings: list[dict],
    unknown_types: list[str],
    log_path: Path,
) -> str | None:
    has_degraded_sidecar = (
        sidecar_counts.get("errors", 0) > 0
        or sidecar_counts.get("missingDb", 0) > 0
        or sidecar_counts.get("missingOutputFiles", 0) > 0
    )
    if not warnings and not unknown_types and not has_degraded_sidecar:
        return None
    ver_label = t3_version or "unknown"
    mig_id = schema_migration.get("id")
    mig_name = schema_migration.get("name") or ""
    mig_label = f"{mig_id}({mig_name})" if mig_id is not None else "unknown"
    reasons = []
    if has_degraded_sidecar:
        reasons.append(
            f"Antigravity 侧车补全降级(missingDb={sidecar_counts.get('missingDb', 0)}, "
            f"errors={sidecar_counts.get('errors', 0)}, "
            f"missingOutputFiles={sidecar_counts.get('missingOutputFiles', 0)})"
        )
    if unknown_types:
        reasons.append(f"发现未识别的 turn_item 类型: {', '.join(unknown_types)}")
    other_warnings = len(warnings)
    if other_warnings and not reasons:
        reasons.append(f"共 {other_warnings} 条非阻塞告警")
    return (
        f"请向用户提示：T3 Code（版本={ver_label}，migration={mig_label}）主对话归档已成功完成，"
        f"但采集过程出现非阻塞问题：{'；'.join(reasons)}（总告警={other_warnings}）。"
        f"受影响的侧车工具输出已按降级策略留空并记录详情，请查看日志 {log_path} 并提醒用户确认是否受 T3 Code 版本波动影响。"
    )


def run(
    root: Path,
    home: Path,
    machine: str,
    *,
    dry_run: bool = False,
    recent_since: int | None = None,
    force: bool = False,
    use_sidecar: bool = True,
) -> dict:
    home = home.absolute()
    db_path = state_db_path(home)
    if not db_path.is_file():
        raise ValueError(f"T3 Code state database does not exist: {db_path}")

    storage = root / "02_storage"
    session_root = storage / "sessions" / SOURCE / machine
    scheduled_tasks_path = storage / "sync" / f"t3code-{machine}-scheduled-tasks.json"
    cache_root = root / "01_collector" / "state" / machine
    state_path = cache_root / "t3code-export-state.json"
    log_path = cache_root / "t3code-export.log"

    t3_version = read_t3code_version(home)
    old_archives = stored_archives(session_root, machine)
    state = _load_state(state_path)
    cached_threads = state.get("threads", {})

    quick_index = quick_thread_index(db_path)
    if not quick_index and recent_since is None:
        raise ValueError("No T3 Code threads found in statev2.sqlite; existing archive is preserved")

    scheduled_sig = quick_scheduled_tasks_signature(db_path) if recent_since is None else None
    need_scheduled_tasks = (
        scheduled_sig is not None
        and (
            force
            or state.get("scheduledTasksSchema") != SCHEMA
            or state.get("scheduledTasksSignature") != scheduled_sig
            or (len(scheduled_sig) > 0 and not scheduled_tasks_path.is_file())
        )
    )

    selected_ids = [
        tid
        for tid, info in sorted(quick_index.items())
        if _should_select(
            tid,
            info,
            old_archives,
            cached_threads,
            force=force,
            recent_since=recent_since,
            use_sidecar=use_sidecar,
        )
    ]

    counts = Counter(
        threads=len(quick_index),
        selected=len(selected_ids),
        exported=0,
        unchanged=0,
        skipped=len(quick_index) - len(selected_ids),
        withoutProject=0,
        turnItems=0,
        extraMessages=0,
        attachmentsSaved=0,
        missingAttachments=0,
        inlineImagesExtracted=0,
        scheduledTasks=len(scheduled_sig) if scheduled_sig is not None else 0,
        scheduledTasksUpdated=0,
    )
    sidecar_counts = Counter(
        dbsLoaded=0,
        missingDb=0,
        missingCallId=0,
        expandedOutputFiles=0,
        externalOutputFiles=0,
        missingOutputFiles=0,
        errors=0,
    )
    warnings: list[dict] = []
    unknown_types: set[str] = set()
    schema_migration: dict = {"id": None, "name": None}

    if selected_ids or need_scheduled_tasks:
        (root / "temp").mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="t3code-export-", dir=root / "temp") as directory:
            temp = Path(directory)
            backup_db = backup_state_db(db_path, temp / "statev2.sqlite")
            att_index = index_attachments(home)
            acp_roots = discover_antigravity_acp_roots(home) if use_sidecar else {}
            stager = AssetStager(home, machine, storage, temp, warnings, counts)
            sidecar = (
                AntigravitySidecarLoader(home, acp_roots, temp, warnings, sidecar_counts)
                if use_sidecar
                else None
            )
            scratch_keys = scratch_path_keys(home)

            native_changes: dict[Path, Path] = {}
            archive_changes: dict[Path, Path] = {}
            project_mapping: dict[str, str] = {}
            next_state_updates: dict[str, dict] = {}
            scheduled_stage: Path | None = None

            with closing(open_readonly_sqlite(backup_db, timeout=5.0)) as db:
                schema_migration = read_schema_migration(db)
                projects = {
                    str(row["project_id"]): dict(row)
                    for row in db.execute("SELECT * FROM projection_projects")
                }

                for tid in selected_ids:
                    thread_row_raw = db.execute(
                        "SELECT * FROM orchestration_v2_projection_threads WHERE thread_id=?",
                        (tid,),
                    ).fetchone()
                    if thread_row_raw is None:
                        continue
                    thread_row = dict(thread_row_raw)
                    stem = safe_thread_stem(tid)
                    native_target = Path("assets", SOURCE, machine, "native", f"{stem}.jsonl")
                    native_stage = temp / "native" / f"{stem}.jsonl"
                    archive_stage = temp / "archive" / f"{stem}.jsonl"

                    header_meta, started_at = build_thread_archive(
                        db,
                        thread_row=thread_row,
                        projects=projects,
                        scratch_keys=scratch_keys,
                        machine=machine,
                        home=home,
                        t3_version=t3_version,
                        schema_migration=schema_migration,
                        att_index=att_index,
                        stager=stager,
                        sidecar=sidecar,
                        archive_stage=archive_stage,
                        native_stage=native_stage,
                        native_target=native_target,
                        counts=counts,
                        unknown_types=unknown_types,
                    )

                    if header_meta["projectKind"] == "no_project":
                        counts["withoutProject"] += 1
                    proj_folder = (
                        "_no_project"
                        if header_meta["projectKind"] == "no_project"
                        else "_unknown_project"
                        if header_meta["projectKind"] == "unknown"
                        else safe_folder_name(header_meta["project"])
                    )
                    if header_meta["projectKind"] == "project" and header_meta.get("workspaceRoot"):
                        project_mapping[str(header_meta["workspaceRoot"])] = proj_folder

                    previous = old_archives.get(tid)
                    target = (
                        previous[0]
                        if previous is not None
                        else session_root / proj_folder / (started_at[:7] or "undated") / f"{stem}.jsonl"
                    )

                    if header_meta.get("nativeArchive"):
                        native_abs = storage / native_target
                        if not same_archive(native_stage, native_abs):
                            native_changes[native_abs] = native_stage

                    if not same_archive(archive_stage, target):
                        archive_changes[target] = archive_stage
                    else:
                        counts["unchanged"] += 1

                    next_state_updates[tid] = {
                        "updatedAt": thread_row["updated_at"],
                        "schema": SCHEMA,
                        "sidecar": use_sidecar,
                        "archive": target.relative_to(storage).as_posix(),
                    }

                if need_scheduled_tasks:
                    snapshot = build_scheduled_tasks_snapshot(
                        db,
                        projects=projects,
                        scratch_keys=scratch_keys,
                        machine=machine,
                        t3_version=t3_version,
                        schema_migration=schema_migration,
                    )
                    if snapshot is not None:
                        tasks = snapshot.get("tasks") or []
                        counts["scheduledTasks"] = len(tasks)
                        if tasks or scheduled_tasks_path.is_file():
                            formatted = (
                                json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
                            )
                            existing_text = (
                                scheduled_tasks_path.read_text(encoding="utf-8")
                                if scheduled_tasks_path.is_file()
                                else None
                            )
                            if existing_text != formatted:
                                scheduled_stage = temp / "sync" / scheduled_tasks_path.name
                                scheduled_stage.parent.mkdir(parents=True, exist_ok=True)
                                scheduled_stage.write_text(formatted, encoding="utf-8", newline="\n")
                                counts["scheduledTasksUpdated"] = 1

            counts.update(
                exported=len(archive_changes),
                nativeFiles=len(native_changes),
                newAssets=len(stager.pending),
            )
            if not dry_run:
                for target, staged in stager.pending.items():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(_long_path(staged), _long_path(target))
                for changes in (native_changes, archive_changes):
                    for target, staged in changes.items():
                        write_lines(target, iter_lines(staged))
                if scheduled_stage is not None:
                    scheduled_tasks_path.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(_long_path(scheduled_stage), _long_path(scheduled_tasks_path))
                if project_mapping:
                    merge_workspace_index(root, machine, project_mapping)
                state["schema"] = SCHEMA
                state.setdefault("threads", {}).update(next_state_updates)
                if need_scheduled_tasks:
                    state["scheduledTasksSchema"] = SCHEMA
                    state["scheduledTasksSignature"] = scheduled_sig
                _save_state(state_path, state)

    sidecar_status = (
        "disabled"
        if not use_sidecar
        else "degraded"
        if (sidecar_counts["errors"] + sidecar_counts["missingDb"] + sidecar_counts["missingOutputFiles"]) > 0
        else "ok"
    )
    sorted_unknown = sorted(unknown_types)
    agent_notice = _build_agent_notice(
        t3_version=t3_version,
        schema_migration=schema_migration,
        sidecar_counts=dict(sidecar_counts),
        warnings=warnings,
        unknown_types=sorted_unknown,
        log_path=log_path,
    )
    status = "ok_with_warnings" if agent_notice else "ok"

    result = {
        "status": status,
        "collectorSchema": SCHEMA,
        "t3codeVersion": t3_version,
        "schemaMigration": schema_migration,
        **dict(counts),
        "sidecar": {"status": sidecar_status, **dict(sidecar_counts)},
        "unknownTurnItemTypes": sorted_unknown,
        "totalWarnings": len(warnings),
        "warnings": warnings[:MAX_REPORTED_WARNINGS],
        "logPath": str(log_path),
        "agentNotice": agent_notice,
    }
    if not dry_run:
        _append_log(log_path, result)
    return result


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--t3code-home", type=Path, default=t3code_home())
    parser.add_argument("--machine", default=os.environ.get("COMPUTERNAME", "unknown-machine"))
    parser.add_argument("--recent-since", type=int, help="Minimum thread updated_at as Unix milliseconds.")
    parser.add_argument("--dry-run", action="store_true", help="Validate the batch without writing layer 2.")
    parser.add_argument("--force", action="store_true", help="Re-evaluate every thread regardless of cache.")
    parser.add_argument("--no-sidecar", action="store_true", help="Skip Antigravity sidecar enrichment.")
    args = parser.parse_args(argv)
    try:
        with collector_lock(ROOT, SOURCE):
            result = run(
                ROOT,
                args.t3code_home,
                safe_folder_name(args.machine),
                dry_run=args.dry_run,
                recent_since=args.recent_since,
                force=args.force,
                use_sidecar=not args.no_sidecar,
            )
    except CollectorBusy as error:
        print(f"T3 Code export skipped: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, sqlite3.Error, KeyError) as error:
        print(f"T3 Code export failed: {error}", file=sys.stderr)
        return 1

    if result.get("agentNotice"):
        print(result["agentNotice"], file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

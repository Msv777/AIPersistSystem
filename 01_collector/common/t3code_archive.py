"""Project T3 Code statev2.sqlite threads into the shared searchable JSONL archive."""

from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import json
import mimetypes
from pathlib import Path
import re
import shutil

from common.antigravity_db import decode_step, json_blob, open_snapshot as open_ag_snapshot
from common.antigravity_sources import database_files, milliseconds, snapshot as ag_snapshot, timestamp
from common.archive_shards import write_lines
from common.claude_sources import digest
from common.media_assets import extension_for_mime, externalize_string_data_uris, verify_asset_sha256
from common.t3code_sources import (
    find_antigravity_conv_db,
    parse_antigravity_output_path,
    resolve_attachment_file,
)


HEADER = "t3code_archive_metadata"
SCHEMA = 2
SOURCE = "t3code"
INLINE_OUTPUT_BYTES = 4 * 1024 * 1024

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
OUTPUT_TXT_RE = re.compile(
    r"file:///[^\s\"'<>)\]]+output\.txt|[A-Za-z]:[/\\][^\s\"'<>)\]]+output\.txt"
)
WINDOWS_DEVICE_RE = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.I)

LIGHT_TURN_ITEM_KEYS = (
    "id",
    "type",
    "status",
    "ordinal",
    "runId",
    "nodeId",
    "providerThreadId",
    "providerTurnId",
    "parentItemId",
    "nativeItemRef",
    "startedAt",
    "completedAt",
    "updatedAt",
    "title",
    "exitCode",
    "completionWake",
    "toolName",
    "toolSource",
    "viewedImagePath",
    "fileName",
    "additions",
    "deletions",
    "pattern",
    "checkpointId",
    "scopeId",
    "requestId",
    "contextHandoffId",
    "fromModelSelections",
    "fromProviderThreadIds",
    "fromProviderInstanceIds",
    "toProviderThreadId",
    "toProviderInstanceId",
    "toModel",
    "strategy",
    "subagentId",
    "origin",
    "driver",
    "providerInstanceId",
    "childThreadId",
    "createdBy",
    "creationSource",
    "inputIntent",
    "senderThreadId",
    "outcome",
    "source",
)


def identity(machine: str, thread_id: str) -> str:
    return f"{SOURCE}:{machine}:{thread_id}"


def safe_thread_stem(thread_id: str) -> str:
    if UUID_RE.fullmatch(thread_id):
        return thread_id.lower()
    if thread_id.startswith("mcp:"):
        prefix = "mcp"
    elif thread_id.startswith("thread:subagent:"):
        prefix = "subagent"
    elif thread_id.startswith("thread:delegated-task:"):
        prefix = "delegated"
    else:
        prefix = "thread"
    return f"{prefix}_{hashlib.sha256(thread_id.encode('utf-8')).hexdigest()[:16]}"


def safe_folder_name(label: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(label))[:60].strip(" .")
    if WINDOWS_DEVICE_RE.match(name):
        name = "_" + name
    return name or "_unknown_project"


def normalize_path_key(raw: str | Path | None) -> str:
    if not raw:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    try:
        resolved = Path(text).resolve()
        text = str(resolved)
    except OSError:
        pass
    return text.replace("\\", "/").rstrip("/").casefold()


def scratch_path_keys(home: Path) -> set[str]:
    candidates = [home / "scratch", home / "userdata" / "scratch"]
    keys = set()
    for path in candidates:
        keys.add(str(path).replace("\\", "/").rstrip("/").casefold())
        norm = normalize_path_key(path)
        if norm:
            keys.add(norm)
    return keys


def project_info(project_row: dict | None, project_id: str, scratch_keys: set[str]) -> dict:
    if project_row is None:
        return {
            "project": "未知项目",
            "projectKind": "unknown",
            "projectId": project_id or None,
            "workspaceRoot": None,
            "folder": "_unknown_project",
        }
    title = (project_row.get("title") or "").strip()
    workspace_root = project_row.get("workspace_root") or None
    root_key = normalize_path_key(workspace_root)
    raw_root_key = str(workspace_root or "").strip().replace("\\", "/").rstrip("/").casefold()
    if title == "No project" or root_key in scratch_keys or raw_root_key in scratch_keys:
        return {
            "project": "无项目",
            "projectKind": "no_project",
            "projectId": project_id or None,
            "workspaceRoot": workspace_root,
            "folder": "_no_project",
        }
    label = title or (Path(workspace_root).name if workspace_root else "") or project_id
    return {
        "project": label,
        "projectKind": "project",
        "projectId": project_id or None,
        "workspaceRoot": workspace_root,
        "folder": safe_folder_name(label),
    }


def _json_loads(raw: str | None, *, context: str) -> dict | list:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError(f"Corrupted JSON in T3 Code {context}: {error}") from error
    if not isinstance(value, (dict, list)):
        raise ValueError(f"Unexpected JSON value in T3 Code {context}")
    return value


def _compact_item_meta(payload: dict) -> dict:
    meta = {key: payload[key] for key in LIGHT_TURN_ITEM_KEYS if key in payload and payload[key] is not None}
    return meta


def _json_lines(records):
    for record in records:
        yield json.dumps(record, ensure_ascii=False, separators=(",", ":"))


class AssetStager:
    """Stage binary attachments, inline base64 media, and oversized sidecar files into temp."""

    def __init__(self, home: Path, machine: str, storage: Path, temp_dir: Path, warnings: list[dict], counts: dict):
        self.home = home
        self.machine = machine
        self.storage = storage
        self.temp_dir = temp_dir
        self.warnings = warnings
        self.counts = counts
        self.pending: dict[Path, Path] = {}
        self.staged_hashes: set[str] = set()

    def _stage_bytes(self, bucket: str, data: bytes, extension: str) -> tuple[str, str]:
        checksum = hashlib.sha256(data).hexdigest()
        ext = extension.lower() if re.fullmatch(r"\.[a-z0-9]{1,12}", extension or "", re.I) else ""
        rel = Path("assets", SOURCE, self.machine, bucket, checksum[:2], checksum + ext)
        target = self.storage / rel
        if target not in self.pending and not verify_asset_sha256(target, checksum):
            staged = self.temp_dir / "assets" / bucket / checksum[:2] / (checksum + ext)
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(data)
            self.pending[target] = staged
            self.staged_hashes.add(rel.as_posix())
        return rel.as_posix(), checksum

    def _stage_file(self, bucket: str, source: Path, extension: str) -> tuple[str, str, int]:
        checksum = digest(source)
        size = source.stat().st_size
        ext = extension.lower() if re.fullmatch(r"\.[a-z0-9]{1,12}", extension or "", re.I) else ""
        rel = Path("assets", SOURCE, self.machine, bucket, checksum[:2], checksum + ext)
        target = self.storage / rel
        if target not in self.pending and not verify_asset_sha256(target, checksum):
            staged = self.temp_dir / "assets" / bucket / checksum[:2] / (checksum + ext)
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, staged)
            if digest(source) != checksum:
                raise ValueError(f"T3 Code attachment changed while reading: {source}")
            self.pending[target] = staged
            self.staged_hashes.add(rel.as_posix())
        return rel.as_posix(), checksum, size

    def stage_bytes(self, data: bytes, media_type: str) -> dict:
        mime = (media_type or "").split(";", 1)[0].strip().lower() or "application/octet-stream"
        ext = extension_for_mime(mime, data)
        rel_path, checksum = self._stage_bytes("media", data, ext)
        self.counts["inlineImagesExtracted"] += 1
        return {
            "archivePath": rel_path,
            "sha256": checksum,
            "bytes": len(data),
            "mediaType": mime,
        }

    def stage_attachment(self, item: dict, att_index: dict[str, Path], thread_id: str) -> dict:
        att_id = str(item.get("id") or "")
        name = str(item.get("name") or "")
        mime_type = str(item.get("mimeType") or "")
        att_type = str(item.get("type") or "")
        source = resolve_attachment_file(self.home, att_id, att_index)
        if source is None:
            self.counts["missingAttachments"] += 1
            self.warnings.append({
                "stage": "attachment_missing",
                "threadId": thread_id,
                "attachmentId": att_id,
                "detail": f"Attachment file not found on disk: {att_id}",
            })
            return {"id": att_id, "name": name, "type": att_type, "mimeType": mime_type, "missing": True}
        ext = source.suffix or (mimetypes.guess_extension(mime_type) or "")
        try:
            rel_path, checksum, size = self._stage_file("attachments", source, ext)
        except (OSError, ValueError) as error:
            self.counts["missingAttachments"] += 1
            self.warnings.append({
                "stage": "attachment_read",
                "threadId": thread_id,
                "attachmentId": att_id,
                "detail": str(error),
            })
            return {"id": att_id, "name": name, "type": att_type, "mimeType": mime_type, "missing": True}
        self.counts["attachmentsSaved"] += 1
        return {
            "id": att_id,
            "name": name,
            "type": att_type,
            "mimeType": mime_type,
            "bytes": size,
            "sha256": checksum,
            "path": rel_path,
        }

    def stage_inline_image(self, data_b64: str, mime_type: str, thread_id: str, item_id: str) -> dict:
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except (ValueError, TypeError) as error:
            self.warnings.append({
                "stage": "inline_image_decode",
                "threadId": thread_id,
                "itemId": item_id,
                "detail": str(error),
            })
            return {"type": "image_ref", "mimeType": mime_type, "decodeError": str(error)}
        ext = mimetypes.guess_extension(mime_type or "") or ".bin"
        if ext == ".jpe":
            ext = ".jpg"
        rel_path, checksum = self._stage_bytes("media", raw, ext)
        self.counts["inlineImagesExtracted"] += 1
        return {
            "type": "image_ref",
            "mimeType": mime_type,
            "path": rel_path,
            "sha256": checksum,
            "bytes": len(raw),
        }


class AntigravitySidecarLoader:
    """Non-blocking sidecar enrichment for Antigravity tool outputs and output.txt files."""

    def __init__(self, home: Path, acp_roots: dict[str, Path], temp_dir: Path, warnings: list[dict], counts: dict):
        self.home = home
        self.acp_roots = acp_roots
        self.temp_dir = temp_dir
        self.warnings = warnings
        self.counts = counts
        self._conv_cache: dict[tuple[str | None, str], tuple[dict, str | None]] = {}

    def _load_conv(self, provider_instance_id: str | None, native_conv_id: str, thread_id: str) -> tuple[dict, str | None]:
        key = (provider_instance_id, native_conv_id)
        if key in self._conv_cache:
            return self._conv_cache[key]
        acp_root, db_path = find_antigravity_conv_db(
            self.home, provider_instance_id, native_conv_id, self.acp_roots
        )
        if acp_root is None or db_path is None:
            self.counts["missingDb"] += 1
            msg = f"Antigravity sidecar db not found for conv={native_conv_id} instance={provider_instance_id}"
            self.warnings.append({
                "stage": "sidecar_missing_db",
                "threadId": thread_id,
                "nativeConvId": native_conv_id,
                "providerInstanceId": provider_instance_id,
                "detail": msg,
            })
            self._conv_cache[key] = ({}, msg)
            return self._conv_cache[key]

        self.counts["dbsLoaded"] += 1
        snap_dir = self.temp_dir / "sidecar" / hashlib.sha256(f"{acp_root}:{native_conv_id}".encode()).hexdigest()[:12]
        rel_db = Path("conversations") / f"{native_conv_id}.db"
        try:
            copied, _ = ag_snapshot(acp_root, lambda: database_files(acp_root, rel_db), snap_dir)
        except Exception as error:
            self.counts["errors"] += 1
            msg = f"Antigravity sidecar snapshot failed for {native_conv_id}: {error}"
            self.warnings.append({
                "stage": "sidecar_snapshot",
                "threadId": thread_id,
                "nativeConvId": native_conv_id,
                "detail": msg,
            })
            self._conv_cache[key] = ({}, msg)
            return self._conv_cache[key]

        calls: dict[str, object] = {}
        try:
            with closing(open_ag_snapshot(copied / rel_db)) as db:
                for sql_row in db.execute("SELECT * FROM steps ORDER BY idx"):
                    row = dict(sql_row)
                    try:
                        step = decode_step(row)
                    except Exception as error:
                        self.counts["errors"] += 1
                        self.warnings.append({
                            "stage": "sidecar_decode_step",
                            "threadId": thread_id,
                            "nativeConvId": native_conv_id,
                            "stepIdx": row.get("idx"),
                            "detail": str(error),
                        })
                        continue
                    if step is None or not step.execution:
                        continue
                    call_id = step.execution.get("id")
                    if not call_id:
                        continue
                    prev = calls.get(call_id)
                    if prev is None or (not prev.output and step.output) or step.finished:
                        calls[call_id] = step
        except Exception as error:
            self.counts["errors"] += 1
            msg = f"Antigravity sidecar DB read failed for {native_conv_id}: {error}"
            self.warnings.append({
                "stage": "sidecar_db_read",
                "threadId": thread_id,
                "nativeConvId": native_conv_id,
                "detail": msg,
            })
            self._conv_cache[key] = (calls, msg)
            return self._conv_cache[key]

        self._conv_cache[key] = (calls, None)
        return self._conv_cache[key]

    def lookup_call(
        self,
        provider_instance_id: str | None,
        native_conv_id: str | None,
        call_id: str | None,
        thread_id: str,
        item_id: str,
    ) -> tuple[object | None, str | None]:
        if not native_conv_id or not call_id:
            return None, "missing_native_ref"
        calls, conv_err = self._load_conv(provider_instance_id, native_conv_id, thread_id)
        step = calls.get(call_id)
        if step is not None:
            return step, conv_err
        self.counts["missingCallId"] += 1
        return None, conv_err or "call_id_not_found"

    def expand_output_file(
        self,
        raw_text: str,
        native_rows: list[dict],
        thread_id: str,
        item_id: str,
    ) -> tuple[str, str | None, str | None]:
        if not raw_text or "output.txt" not in raw_text:
            return raw_text, None, None
        matches = [m.group(0) for m in OUTPUT_TXT_RE.finditer(raw_text)]
        if not matches:
            return raw_text, None, None
        resolved = None
        in_scope_match = None
        for match in matches:
            in_scope, candidate = parse_antigravity_output_path(self.home, match)
            if in_scope:
                in_scope_match = in_scope_match or match
                if candidate is not None:
                    resolved = candidate
                    break
        if in_scope_match is None:
            return raw_text, None, None
        if resolved is None:
            self.counts["missingOutputFiles"] += 1
            self.warnings.append({
                "stage": "sidecar_output_file_missing",
                "threadId": thread_id,
                "itemId": item_id,
                "detail": f"Referenced Antigravity output.txt missing on disk: {in_scope_match}",
            })
            return raw_text, None, "missing_output_file"
        try:
            size = resolved.stat().st_size
            rel_key = resolved.relative_to((self.home / "userdata" / "providers" / "antigravity").resolve()).as_posix()
            if size <= INLINE_OUTPUT_BYTES:
                data = resolved.read_bytes()
                try:
                    decoded = data.decode("utf-8")
                except UnicodeDecodeError:
                    self._append_native_chunks(native_rows, rel_key, resolved)
                    self.counts["externalOutputFiles"] += 1
                    return raw_text, rel_key, None
                if decoded == raw_text:
                    return raw_text, rel_key, None
                self.counts["expandedOutputFiles"] += 1
                return decoded, rel_key, None
            self._append_native_chunks(native_rows, rel_key, resolved)
            self.counts["externalOutputFiles"] += 1
            return raw_text, rel_key, None
        except OSError as error:
            self.counts["errors"] += 1
            self.warnings.append({
                "stage": "sidecar_output_file_read",
                "threadId": thread_id,
                "itemId": item_id,
                "detail": str(error),
            })
            return raw_text, None, str(error)

    @staticmethod
    def _append_native_chunks(native_rows: list[dict], rel_key: str, source: Path) -> None:
        with source.open("rb") as stream:
            offset = 0
            for chunk in iter(lambda: stream.read(INLINE_OUTPUT_BYTES), b""):
                native_rows.append({"file": rel_key, "offset": offset, "content": json_blob(chunk, compress=True)})
                offset += len(chunk)
            if offset == 0:
                native_rows.append({"file": rel_key, "offset": 0, "content": {"base64": ""}})


def _sanitize_tool_output(
    output,
    stager: AssetStager,
    sidecar: AntigravitySidecarLoader | None,
    native_rows: list[dict],
    thread_id: str,
    item_id: str,
) -> tuple[object, str | None, str | None]:
    """Extract inline base64 images and expand Antigravity output.txt pointers."""
    output_file_ref = None
    sidecar_err = None
    if isinstance(output, str):
        if sidecar is not None:
            output, output_file_ref, sidecar_err = sidecar.expand_output_file(output, native_rows, thread_id, item_id)
        output, _ = externalize_string_data_uris(output, stager)
        return output, output_file_ref, sidecar_err
    if isinstance(output, list):
        cleaned = []
        for entry in output:
            if isinstance(entry, dict) and entry.get("type") == "image" and isinstance(entry.get("data"), str):
                cleaned.append(stager.stage_inline_image(
                    entry["data"], str(entry.get("mimeType") or "application/octet-stream"), thread_id, item_id
                ))
            elif isinstance(entry, dict) and entry.get("type") == "text" and isinstance(entry.get("text"), str):
                text = entry["text"]
                if sidecar is not None:
                    text, ref, err = sidecar.expand_output_file(text, native_rows, thread_id, item_id)
                    output_file_ref = output_file_ref or ref
                    sidecar_err = sidecar_err or err
                text, _ = externalize_string_data_uris(text, stager)
                cleaned.append({**entry, "text": text})
            else:
                cleaned.append(entry)
        return cleaned, output_file_ref, sidecar_err
    return output, None, None


def _has_value(val) -> bool:
    return val not in (None, "", [], {})


def _render_content_str(val) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False)


def _existing_tables(db) -> set[str]:
    return {str(row[0]) for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def _parse_optional_json(raw: str | None, *, context: str):
    if not raw:
        return None
    return _json_loads(raw, context=context)


def _compact_checkpoint_files(raw_files) -> list[dict]:
    if not isinstance(raw_files, list):
        return []
    compact: list[dict] = []
    for entry in raw_files:
        if not isinstance(entry, dict):
            continue
        item = {
            key: entry[key]
            for key in ("path", "kind", "additions", "deletions")
            if key in entry and entry[key] is not None
        }
        if item:
            compact.append(item)
    return compact


def _first_model_from_usage(usage) -> str | None:
    if isinstance(usage, dict):
        models = usage.get("models")
        if isinstance(models, list):
            for model in models:
                if isinstance(model, str) and model:
                    return model
    return None


def _resolve_item_model(run_info: dict | None, turn_info: dict | None) -> tuple[str | None, dict | None]:
    run_info = run_info or {}
    turn_info = turn_info or {}
    raw_ms = run_info.get("modelSelection")
    ms = raw_ms if isinstance(raw_ms, dict) else {}
    requested_model = ms.get("model") if isinstance(ms.get("model"), str) else None
    executed_model = (
        (turn_info.get("model") if isinstance(turn_info.get("model"), str) else None)
        or _first_model_from_usage(turn_info.get("turnTokenUsage"))
        or (run_info.get("executedModel") if isinstance(run_info.get("executedModel"), str) else None)
    )
    effective_model = executed_model or requested_model
    provider_inst = ms.get("instanceId") or run_info.get("providerInstanceId")
    t3_model: dict | None = None
    if effective_model or provider_inst:
        t3_model = {}
        if provider_inst:
            t3_model["providerInstanceId"] = provider_inst
        if requested_model or effective_model:
            t3_model["model"] = requested_model or effective_model
        if executed_model:
            t3_model["executedModel"] = executed_model
        if ms.get("options"):
            t3_model["options"] = ms["options"]
    return (str(effective_model) if effective_model else None), t3_model


def _format_event_text(item_type: str, payload: dict) -> str:
    if item_type == "handoff":
        return str(payload.get("summary") or payload.get("title") or "Provider handoff")
    if item_type == "todo_list":
        steps = payload.get("steps") or []
        lines = []
        for step in steps:
            if isinstance(step, dict):
                mark = "x" if step.get("status") == "completed" else " "
                lines.append(f"- [{mark}] {step.get('text') or ''}")
        return "待办列表:\n" + "\n".join(lines) if lines else "待办列表 (empty)"
    if item_type == "checkpoint":
        raw_files = payload.get("files")
        file_count = len(raw_files) if isinstance(raw_files, list) else 0
        header = f"[checkpoint] status={payload.get('status')} files={file_count}"
        compact_files = _compact_checkpoint_files(raw_files)
        if not compact_files:
            return header
        lines = [header]
        for entry in compact_files:
            kind = entry.get("kind") or "changed"
            path = entry.get("path") or ""
            adds = entry.get("additions")
            dels = entry.get("deletions")
            stat = (
                f" (+{0 if adds is None else adds}/-{0 if dels is None else dels})"
                if (adds is not None or dels is not None)
                else ""
            )
            lines.append(f"- {kind} {path}{stat}".rstrip())
        return "\n".join(lines)
    if item_type == "notification":
        summary = str(payload.get("summary") or "")
        detail = str(payload.get("detail") or "")
        outcome = str(payload.get("outcome") or "")
        parts = [p for p in (f"[{outcome}] {summary}".strip() if summary or outcome else "", detail) if p]
        return "\n".join(parts)
    if item_type == "system_notice":
        return str(payload.get("message") or payload.get("title") or "")
    if item_type == "error":
        failure = payload.get("failure") or {}
        if isinstance(failure, dict):
            msg = failure.get("message") or payload.get("title") or ""
            code = failure.get("code") or failure.get("class") or ""
            return f"[error:{code}] {msg}".strip() if code else str(msg)
        return str(payload.get("title") or failure)
    if item_type in ("run_interrupt_request", "run_interrupt_result"):
        return f"[{item_type}] {payload.get('message') or payload.get('title') or ''}".strip()
    if item_type == "compaction":
        return f"[compaction] {payload.get('title') or 'Context compacted'} ({payload.get('driver') or ''})".strip()
    return str(
        payload.get("text")
        or payload.get("message")
        or payload.get("summary")
        or payload.get("title")
        or json.dumps(payload, ensure_ascii=False)
    )


def build_thread_archive(
    db,
    *,
    thread_row: dict,
    projects: dict[str, dict],
    scratch_keys: set[str],
    machine: str,
    home: Path,
    t3_version: str | None,
    schema_migration: dict,
    att_index: dict[str, Path],
    stager: AssetStager,
    sidecar: AntigravitySidecarLoader | None,
    archive_stage: Path,
    native_stage: Path,
    native_target: Path,
    counts: dict,
    unknown_types: set[str],
) -> tuple[dict, str]:
    thread_id = str(thread_row["thread_id"])
    thread_payload = _json_loads(thread_row["payload_json"], context=f"thread {thread_id}")
    if not isinstance(thread_payload, dict):
        raise ValueError(f"Invalid thread payload for {thread_id}")

    proj = project_info(projects.get(str(thread_row["project_id"])), str(thread_row["project_id"]), scratch_keys)
    session = identity(machine, thread_id)
    existing_tables = _existing_tables(db)

    provider_turns_by_id: dict[str, dict] = {}
    turns_by_run: dict[str, list[dict]] = {}
    if "orchestration_v2_projection_provider_turns" in existing_tables:
        if "orchestration_v2_projection_run_attempts" in existing_tables:
            pt_query = (
                "SELECT pt.provider_turn_id, pt.provider_thread_id, pt.run_attempt_id, "
                "pt.ordinal, pt.status, pt.started_at, pt.completed_at, pt.payload_json, "
                "ra.run_id AS attempt_run_id "
                "FROM orchestration_v2_projection_provider_turns pt "
                "LEFT JOIN orchestration_v2_projection_run_attempts ra "
                "ON pt.run_attempt_id = ra.attempt_id "
                "WHERE pt.thread_id=? "
                "ORDER BY pt.ordinal ASC, pt.provider_turn_id ASC"
            )
        else:
            pt_query = (
                "SELECT pt.provider_turn_id, pt.provider_thread_id, pt.run_attempt_id, "
                "pt.ordinal, pt.status, pt.started_at, pt.completed_at, pt.payload_json, "
                "NULL AS attempt_run_id "
                "FROM orchestration_v2_projection_provider_turns pt "
                "WHERE pt.thread_id=? "
                "ORDER BY pt.ordinal ASC, pt.provider_turn_id ASC"
            )
        for pt_row in db.execute(pt_query, (thread_id,)):
            pt_id = str(pt_row["provider_turn_id"])
            pt_payload = _json_loads(pt_row["payload_json"], context=f"provider_turn {pt_id}")
            if not isinstance(pt_payload, dict):
                pt_payload = {}
            turn_info = {
                "providerTurnId": pt_id,
                "providerThreadId": pt_row["provider_thread_id"],
                "runAttemptId": pt_row["run_attempt_id"],
                "ordinal": pt_row["ordinal"],
                "status": pt_row["status"],
                "model": pt_payload.get("model"),
                "tokenUsage": pt_payload.get("tokenUsage"),
                "turnTokenUsage": pt_payload.get("turnTokenUsage"),
                "startedAt": timestamp(pt_payload.get("startedAt") or pt_row["started_at"]) or None,
                "completedAt": timestamp(pt_payload.get("completedAt") or pt_row["completed_at"]) or None,
            }
            provider_turns_by_id[pt_id] = turn_info
            if pt_row["attempt_run_id"]:
                turns_by_run.setdefault(str(pt_row["attempt_run_id"]), []).append(turn_info)

    runs = {}
    run_list: list[dict] = []
    rolled_back_runs = set()
    for r in db.execute(
        "SELECT run_id, ordinal, provider, provider_instance_id, provider_thread_id, "
        "status, requested_at, completed_at, payload_json "
        "FROM orchestration_v2_projection_runs WHERE thread_id=? ORDER BY ordinal",
        (thread_id,),
    ):
        run_id_str = str(r["run_id"])
        run_payload = _json_loads(r["payload_json"], context=f"run {run_id_str}")
        if not isinstance(run_payload, dict):
            run_payload = {}
        assoc_turns = turns_by_run.get(run_id_str, [])
        executed_model = None
        token_usage = None
        turn_token_usage = None
        for turn in reversed(assoc_turns):
            if not executed_model:
                executed_model = turn.get("model") or _first_model_from_usage(turn.get("turnTokenUsage"))
            if token_usage is None and turn.get("tokenUsage") is not None:
                token_usage = turn.get("tokenUsage")
            if turn_token_usage is None and turn.get("turnTokenUsage") is not None:
                turn_token_usage = turn.get("turnTokenUsage")

        run_entry = {
            "runId": run_id_str,
            "ordinal": r["ordinal"],
            "provider": r["provider"],
            "providerInstanceId": r["provider_instance_id"] or run_payload.get("providerInstanceId"),
            "providerThreadId": r["provider_thread_id"],
            "status": r["status"],
            "requestedAt": timestamp(run_payload.get("requestedAt") or r["requested_at"]) or None,
            "startedAt": timestamp(run_payload.get("startedAt")) or None,
            "completedAt": timestamp(run_payload.get("completedAt") or r["completed_at"]) or None,
            "userMessageId": run_payload.get("userMessageId"),
            "modelSelection": run_payload.get("modelSelection"),
            "executedModel": executed_model,
            "contextHandoffId": run_payload.get("contextHandoffId"),
            "tokenUsage": token_usage,
            "turnTokenUsage": turn_token_usage,
        }
        if len(assoc_turns) > 1:
            run_entry["providerTurns"] = [
                {
                    key: turn[key]
                    for key in ("providerTurnId", "status", "model", "tokenUsage", "turnTokenUsage")
                    if turn.get(key) is not None
                }
                for turn in assoc_turns
            ]
        runs[run_id_str] = run_entry
        run_list.append(run_entry)
        if r["status"] == "rolled_back":
            rolled_back_runs.add(run_id_str)

    provider_threads = {}
    provider_thread_list = []
    for pt in db.execute(
        "SELECT provider_thread_id, driver, provider, provider_instance_id, status, first_run_ordinal, last_run_ordinal, payload_json "
        "FROM orchestration_v2_projection_provider_threads WHERE thread_id=? ORDER BY updated_at",
        (thread_id,),
    ):
        pt_payload = _json_loads(pt["payload_json"], context=f"provider_thread {pt['provider_thread_id']}")
        pt_dict = pt_payload if isinstance(pt_payload, dict) else {}
        native_ref = pt_dict.get("nativeThreadRef") or {}
        info = {
            "providerThreadId": pt["provider_thread_id"],
            "driver": pt["driver"] or pt["provider"],
            "providerInstanceId": pt["provider_instance_id"],
            "nativeId": native_ref.get("nativeId"),
            "status": pt["status"],
            "firstRunOrdinal": pt["first_run_ordinal"],
            "lastRunOrdinal": pt["last_run_ordinal"],
            "contextUsage": pt_dict.get("contextUsage"),
        }
        provider_threads[pt["provider_thread_id"]] = info
        provider_thread_list.append(info)

    transfers = [
        {
            "id": row["context_transfer_id"],
            "type": row["type"],
            "status": row["status"],
            "sourceThreadId": row["source_thread_id"],
            "targetThreadId": row["target_thread_id"],
            "targetRunId": row["target_run_id"],
            "sourceProviderInstanceId": row["source_provider_instance_id"],
            "targetProviderInstanceId": row["target_provider_instance_id"],
            "updatedAt": row["updated_at"],
        }
        for row in db.execute(
            "SELECT * FROM orchestration_v2_projection_context_transfers "
            "WHERE source_thread_id=? OR target_thread_id=? ORDER BY updated_at",
            (thread_id, thread_id),
        )
    ]

    item_rows = db.execute(
        """
        SELECT ti.turn_item_id, ti.run_id, ti.node_id, ti.provider_thread_id, ti.provider_turn_id,
               ti.parent_item_id, COALESCE(pos.ordinal, ti.ordinal) AS seq_ordinal,
               ti.type, ti.status, ti.updated_at, ti.payload_json
        FROM orchestration_v2_projection_turn_items ti
        LEFT JOIN orchestration_v2_turn_item_positions pos
          ON ti.thread_id = pos.thread_id AND ti.turn_item_id = pos.turn_item_id
        WHERE ti.thread_id = ?
        ORDER BY seq_ordinal ASC, ti.turn_item_id ASC
        """,
        (thread_id,),
    ).fetchall()

    msg_rows = db.execute(
        "SELECT message_id, run_id, node_id, role, created_at, updated_at, payload_json "
        "FROM orchestration_v2_projection_messages WHERE thread_id=? ORDER BY created_at ASC, message_id ASC",
        (thread_id,),
    ).fetchall()

    native_rows: list[dict] = []
    thread_attachments: list[dict] = []
    seen_message_ids: set[str] = set()
    projected_items: list[tuple[int, int, str, dict]] = []
    # Tuple sort key: (run_ordinal_hint, sub_order, timestamp_or_id, record_dict)

    thread_sidecar_hits = 0
    thread_sidecar_degraded = 0
    thread_item_count = 0

    for item_pos, row in enumerate(item_rows):
        thread_item_count += 1
        item_id = str(row["turn_item_id"])
        item_type = str(row["type"])
        run_id = row["run_id"]
        is_branch = run_id in rolled_back_runs
        payload = _json_loads(row["payload_json"], context=f"turn_item {item_id}")
        if not isinstance(payload, dict):
            raise ValueError(f"Invalid turn_item payload for {item_id}")

        if payload.get("messageId"):
            seen_message_ids.add(str(payload["messageId"]))

        stamp = timestamp(payload.get("startedAt") or payload.get("completedAt") or row["updated_at"])
        meta_base = {"t3TurnItem": _compact_item_meta(payload)}
        if is_branch:
            meta_base["isSidechain"] = True
            meta_base["t3Branch"] = {"reason": "rolled_back", "runId": run_id}

        pt_info = provider_threads.get(row["provider_thread_id"] or "") or {}
        driver = ((payload.get("nativeItemRef") or {}).get("driver")) or pt_info.get("driver")
        call_native_id = (payload.get("nativeItemRef") or {}).get("nativeId")
        native_conv_id = pt_info.get("nativeId")
        prov_inst_id = pt_info.get("providerInstanceId") or payload.get("providerInstanceId")

        def enrich_from_sidecar() -> tuple[object | None, str | None]:
            nonlocal thread_sidecar_hits, thread_sidecar_degraded
            if sidecar is None or driver != "antigravity":
                return None, None
            step, err = sidecar.lookup_call(prov_inst_id, native_conv_id, call_native_id, thread_id, item_id)
            if step is not None:
                thread_sidecar_hits += 1
                return step, err
            thread_sidecar_degraded += 1
            return None, err or "sidecar_unavailable"

        records: list[dict] = []
        if item_type == "user_message":
            text = str(payload.get("text") or "")
            staged_atts = []
            for att in payload.get("attachments") or []:
                if isinstance(att, dict):
                    staged = stager.stage_attachment(att, att_index, thread_id)
                    staged_atts.append(staged)
                    thread_attachments.append(staged)
            blocks = [{"type": "text", "text": text}] if text.strip() else []
            extra = dict(meta_base)
            if payload.get("createdBy") is not None:
                extra["t3CreatedBy"] = payload.get("createdBy")
            if payload.get("creationSource") is not None:
                extra["t3CreationSource"] = payload.get("creationSource")
            if payload.get("inputIntent") is not None:
                extra["t3InputIntent"] = payload.get("inputIntent")
            if payload.get("senderThreadId") is not None:
                extra["t3SenderThreadId"] = payload.get("senderThreadId")
            if staged_atts:
                extra["t3Attachments"] = staged_atts
                att_lines = "\n".join(
                    f"[attachment: {a.get('name') or a.get('id')} -> {a.get('path') or 'missing'}]"
                    for a in staged_atts
                )
                if not blocks:
                    blocks = [{"type": "text", "text": att_lines}]
            if blocks:
                records.append({
                    "type": "user",
                    "uuid": f"{session}:{item_id}",
                    "sessionId": session,
                    "timestamp": stamp,
                    "message": {"role": "user", "content": blocks},
                    **extra,
                })

        elif item_type == "assistant_message":
            text = str(payload.get("text") or "")
            if text.strip():
                records.append({
                    "type": "assistant",
                    "uuid": f"{session}:{item_id}",
                    "sessionId": session,
                    "timestamp": stamp,
                    "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
                    **meta_base,
                })

        elif item_type == "reasoning":
            text = str(payload.get("text") or "")
            if text.strip():
                records.append({
                    "type": "assistant",
                    "uuid": f"{session}:{item_id}",
                    "sessionId": session,
                    "timestamp": stamp,
                    "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": text}]},
                    **meta_base,
                })

        elif item_type == "command_execution":
            call_id = call_native_id or item_id
            cmd_input = {"command": payload.get("input") or ""}
            if payload.get("title"):
                cmd_input["title"] = payload["title"]
            records.append({
                "type": "assistant",
                "uuid": f"{session}:{item_id}:call",
                "sessionId": session,
                "timestamp": stamp,
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": call_id, "name": "command_execution", "input": cmd_input}
                ]},
                **meta_base,
            })
            raw_out = payload.get("output")
            sc_err = None
            if not _has_value(raw_out) and driver == "antigravity":
                step, sc_err = enrich_from_sidecar()
                if step is not None:
                    raw_out = step.output or step.error or ""
            sanitized, out_ref, exp_err = _sanitize_tool_output(
                raw_out, stager, sidecar, native_rows, thread_id, item_id
            )
            sc_err = sc_err or exp_err
            exit_code = payload.get("exitCode")
            is_err = (row["status"] == "failed") or (exit_code not in (None, 0))
            if _has_value(sanitized) or is_err or row["status"] in ("completed", "failed", "interrupted"):
                res_extra = dict(meta_base)
                if out_ref:
                    res_extra["t3OutputFile"] = out_ref
                if sc_err:
                    res_extra["t3SidecarStatus"] = "degraded"
                    res_extra["t3SidecarError"] = sc_err
                records.append({
                    "type": "user",
                    "uuid": f"{session}:{item_id}:result",
                    "sessionId": session,
                    "timestamp": timestamp(payload.get("completedAt") or stamp) or stamp,
                    "message": {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": call_id, "content": sanitized if sanitized is not None else "", "is_error": is_err}
                    ]},
                    **res_extra,
                })

        elif item_type == "dynamic_tool":
            call_id = call_native_id or item_id
            tool_name = str(payload.get("toolName") or "dynamic_tool")
            tool_input = payload.get("input")
            if not isinstance(tool_input, dict):
                tool_input = {"input": tool_input} if tool_input is not None else {}
            if payload.get("viewedImagePath") and "viewedImagePath" not in tool_input:
                tool_input = {**tool_input, "viewedImagePath": payload["viewedImagePath"]}
            records.append({
                "type": "assistant",
                "uuid": f"{session}:{item_id}:call",
                "sessionId": session,
                "timestamp": stamp,
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": call_id, "name": tool_name, "input": tool_input}
                ]},
                **meta_base,
            })
            raw_out = payload.get("output")
            sc_err = None
            if not _has_value(raw_out) and driver == "antigravity":
                step, sc_err = enrich_from_sidecar()
                if step is not None:
                    raw_out = step.output or step.error or ""
            sanitized, out_ref, exp_err = _sanitize_tool_output(
                raw_out, stager, sidecar, native_rows, thread_id, item_id
            )
            sc_err = sc_err or exp_err
            is_err = row["status"] == "failed"
            res_extra = dict(meta_base)
            if out_ref:
                res_extra["t3OutputFile"] = out_ref
            if sc_err:
                res_extra["t3SidecarStatus"] = "degraded"
                res_extra["t3SidecarError"] = sc_err
            records.append({
                "type": "user",
                "uuid": f"{session}:{item_id}:result",
                "sessionId": session,
                "timestamp": timestamp(payload.get("completedAt") or stamp) or stamp,
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": call_id, "content": sanitized if sanitized is not None else "", "is_error": is_err}
                ]},
                **res_extra,
            })

        elif item_type == "file_change":
            call_id = call_native_id or item_id
            fc_input = {
                k: payload[k]
                for k in ("fileName", "additions", "deletions", "changes", "title")
                if k in payload and payload[k] is not None
            }
            raw_diff = payload.get("diffStr")
            sc_err = None
            if not _has_value(raw_diff) and driver == "antigravity":
                step, sc_err = enrich_from_sidecar()
                if step is not None:
                    sc_in = (step.execution or {}).get("input")
                    if sc_in:
                        fc_input["sidecarInput"] = sc_in
                    raw_diff = step.output or step.error or ""
            records.append({
                "type": "assistant",
                "uuid": f"{session}:{item_id}:call",
                "sessionId": session,
                "timestamp": stamp,
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": call_id, "name": "file_change", "input": fc_input}
                ]},
                **meta_base,
            })
            res_extra = dict(meta_base)
            if sc_err:
                res_extra["t3SidecarStatus"] = "degraded"
                res_extra["t3SidecarError"] = sc_err
            diff_content = _render_content_str(raw_diff)
            if not diff_content and payload.get("changes"):
                diff_content = _render_content_str(payload.get("changes"))
            records.append({
                "type": "user",
                "uuid": f"{session}:{item_id}:result",
                "sessionId": session,
                "timestamp": timestamp(payload.get("completedAt") or stamp) or stamp,
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": call_id, "content": diff_content, "is_error": row["status"] == "failed"}
                ]},
                **res_extra,
            })

        elif item_type == "file_search":
            call_id = call_native_id or item_id
            fs_input = {k: payload[k] for k in ("pattern", "title") if k in payload and payload[k] is not None}
            raw_res = payload.get("results")
            sc_err = None
            if not _has_value(raw_res) and driver == "antigravity":
                step, sc_err = enrich_from_sidecar()
                if step is not None:
                    raw_res = step.output or step.error or ""
            records.append({
                "type": "assistant",
                "uuid": f"{session}:{item_id}:call",
                "sessionId": session,
                "timestamp": stamp,
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": call_id, "name": "file_search", "input": fs_input}
                ]},
                **meta_base,
            })
            sanitized, out_ref, exp_err = _sanitize_tool_output(
                raw_res, stager, sidecar, native_rows, thread_id, item_id
            )
            sc_err = sc_err or exp_err
            res_extra = dict(meta_base)
            if out_ref:
                res_extra["t3OutputFile"] = out_ref
            if sc_err:
                res_extra["t3SidecarStatus"] = "degraded"
                res_extra["t3SidecarError"] = sc_err
            records.append({
                "type": "user",
                "uuid": f"{session}:{item_id}:result",
                "sessionId": session,
                "timestamp": timestamp(payload.get("completedAt") or stamp) or stamp,
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": call_id, "content": _render_content_str(sanitized), "is_error": row["status"] == "failed"}
                ]},
                **res_extra,
            })

        elif item_type == "subagent":
            call_id = payload.get("subagentId") or item_id
            child_tid = payload.get("childThreadId")
            sa_input = {
                k: payload[k]
                for k in ("title", "childThreadId", "driver", "providerInstanceId", "origin", "prompt")
                if k in payload and payload[k] is not None
            }
            if child_tid:
                sa_input["childArchiveId"] = identity(machine, str(child_tid))
            records.append({
                "type": "assistant",
                "uuid": f"{session}:{item_id}:call",
                "sessionId": session,
                "timestamp": stamp,
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": call_id, "name": "subagent", "input": sa_input}
                ]},
                **meta_base,
            })
            records.append({
                "type": "user",
                "uuid": f"{session}:{item_id}:result",
                "sessionId": session,
                "timestamp": timestamp(payload.get("completedAt") or stamp) or stamp,
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": call_id, "content": _render_content_str(payload.get("result")), "is_error": row["status"] == "failed"}
                ]},
                **meta_base,
            })

        elif item_type == "user_input_request":
            call_id = payload.get("requestId") or item_id
            records.append({
                "type": "assistant",
                "uuid": f"{session}:{item_id}:call",
                "sessionId": session,
                "timestamp": stamp,
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": call_id, "name": "user_input_request", "input": {"questions": payload.get("questions") or []}}
                ]},
                **meta_base,
            })
            if payload.get("questionAnswer") is not None:
                records.append({
                    "type": "user",
                    "uuid": f"{session}:{item_id}:result",
                    "sessionId": session,
                    "timestamp": timestamp(payload.get("completedAt") or stamp) or stamp,
                    "message": {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": call_id, "content": _render_content_str(payload["questionAnswer"]), "is_error": False}
                    ]},
                    **meta_base,
                })

        else:
            known_events = {
                "handoff", "todo_list", "checkpoint", "notification", "system_notice",
                "error", "run_interrupt_request", "run_interrupt_result", "compaction",
            }
            if item_type not in known_events:
                unknown_types.add(item_type)
            event_text = _format_event_text(item_type, payload)
            blocks = [{"type": "text", "text": event_text}] if event_text.strip() else []
            ev_extra = dict(meta_base)
            if item_type == "checkpoint":
                cp_files = _compact_checkpoint_files(payload.get("files"))
                if cp_files:
                    ev_extra["t3CheckpointFiles"] = cp_files
            records.append({
                "type": "event",
                "uuid": f"{session}:{item_id}",
                "sessionId": session,
                "timestamp": stamp,
                "message": {"role": "event", "content": blocks},
                **ev_extra,
            })

        run_info = runs.get(str(run_id or ""))
        turn_info = provider_turns_by_id.get(str(row["provider_turn_id"] or ""))
        effective_model, t3_model = _resolve_item_model(run_info, turn_info)
        for rec in records:
            if rec.get("type") == "assistant" and effective_model:
                msg_obj = rec.get("message")
                if isinstance(msg_obj, dict):
                    msg_obj["model"] = effective_model
            if item_type in ("user_message", "assistant_message") and t3_model is not None:
                rec["t3Model"] = t3_model

        run_ord = (run_info or {}).get("ordinal", 0)
        for sub_idx, rec in enumerate(records):
            projected_items.append((run_ord, 0, f"{item_pos:09d}:{sub_idx}", rec))

    # Merge any messages (such as delegatedCompletion) not represented in turn_items
    extra_msg_count = 0
    notif_keys: set[tuple[str | None, str | None]] = set()
    for row in item_rows:
        if row["type"] == "notification":
            notif_payload = _json_loads(row["payload_json"], context=f"notification {row['turn_item_id']}")
            if isinstance(notif_payload, dict):
                notif_keys.add((row["run_id"], notif_payload.get("summary")))

    for msg in msg_rows:
        mid = str(msg["message_id"])
        if mid in seen_message_ids:
            continue
        payload = _json_loads(msg["payload_json"], context=f"message {mid}")
        if not isinstance(payload, dict):
            continue
        notif = payload.get("notification")
        if isinstance(notif, dict) and (msg["run_id"], notif.get("summary")) in notif_keys:
            continue
        extra_msg_count += 1
        run_id = msg["run_id"]
        run_ord = (runs.get(run_id) or {}).get("ordinal", 0)
        stamp = timestamp(payload.get("createdAt") or msg["created_at"])
        text = str(payload.get("text") or "")
        if not text and payload.get("notification"):
            notif = payload["notification"]
            text = f"[{notif.get('outcome') or 'notice'}] {notif.get('summary') or ''}".strip()
        blocks = [{"type": "text", "text": text}] if text.strip() else []
        extra = {
            "t3Message": {
                "id": mid,
                "role": msg["role"],
                "runId": run_id,
                "nodeId": msg["node_id"],
                "createdBy": payload.get("createdBy"),
                "creationSource": payload.get("creationSource"),
                "delegatedCompletion": payload.get("delegatedCompletion"),
                "notification": payload.get("notification"),
            }
        }
        if run_id in rolled_back_runs:
            extra["isSidechain"] = True
            extra["t3Branch"] = {"reason": "rolled_back", "runId": run_id}
        rec = {
            "type": "event",
            "uuid": f"{session}:msg:{mid}",
            "sessionId": session,
            "timestamp": stamp,
            "message": {"role": "event", "content": blocks},
            **extra,
        }
        projected_items.append((run_ord, 1, f"{stamp}:{mid}", rec))

    projected_items.sort(key=lambda entry: (entry[0], entry[1], entry[2]))

    has_native_rows = False
    if native_rows:
        write_lines(native_stage, _json_lines(native_rows))
        has_native_rows = native_stage.is_file() and native_stage.stat().st_size > 0

    title = str(thread_row["title"] or thread_id).strip() or thread_id
    started_at = timestamp(thread_row["created_at"]) or next(
        (rec["timestamp"] for _, _, _, rec in projected_items if rec.get("timestamp")),
        timestamp(thread_row["updated_at"]),
    )
    lineage = thread_payload.get("lineage") or {}
    parent_tid = lineage.get("parentThreadId")
    root_tid = lineage.get("rootThreadId")

    raw_forked = thread_payload.get("forkedFrom")
    forked_from = None
    if isinstance(raw_forked, dict):
        forked_from = dict(raw_forked)
        if forked_from.get("threadId"):
            forked_from["archiveId"] = identity(machine, str(forked_from["threadId"]))

    header_meta = {
        "schema": SCHEMA,
        "nativeThreadId": thread_id,
        "title": title,
        "project": proj["project"],
        "projectKind": proj["projectKind"],
        "projectId": proj["projectId"],
        "workspaceRoot": proj["workspaceRoot"],
        "branch": thread_payload.get("branch"),
        "worktreePath": thread_payload.get("worktreePath"),
        "defaultProvider": thread_row["default_provider"],
        "providerInstanceId": thread_row["provider_instance_id"],
        "modelSelection": thread_payload.get("modelSelection"),
        "runtimeMode": thread_row.get("runtime_mode") or thread_payload.get("runtimeMode"),
        "interactionMode": thread_row.get("interaction_mode") or thread_payload.get("interactionMode"),
        "createdBy": thread_payload.get("createdBy"),
        "creationSource": thread_payload.get("creationSource"),
        "createdAt": timestamp(thread_row["created_at"]),
        "updatedAt": timestamp(thread_row["updated_at"]),
        "archivedAt": timestamp(thread_row["archived_at"]),
        "deletedAt": timestamp(thread_row["deleted_at"]),
        "settledAt": timestamp(thread_payload.get("settledAt")) or None,
        "pinnedAt": timestamp(thread_payload.get("pinnedAt")) or None,
        "snoozedAt": timestamp(thread_payload.get("snoozedAt")) or None,
        "snoozedUntil": timestamp(thread_payload.get("snoozedUntil")) or None,
        "linkedPullRequest": thread_payload.get("linkedPullRequest"),
        "pullRequests": thread_payload.get("pullRequests") if isinstance(thread_payload.get("pullRequests"), list) else [],
        "forkedFrom": forked_from,
        "lineage": {
            "parentThreadId": parent_tid,
            "parentArchiveId": identity(machine, parent_tid) if parent_tid else None,
            "rootThreadId": root_tid,
            "rootArchiveId": identity(machine, root_tid) if root_tid else None,
            "relationshipToParent": lineage.get("relationshipToParent"),
        },
        "providerThreads": provider_thread_list,
        "runs": run_list,
        "contextTransfers": transfers,
        "t3codeVersion": t3_version,
        "schemaMigration": schema_migration,
        "nativeArchive": native_target.as_posix() if has_native_rows else None,
        "attachments": thread_attachments,
        "coverage": {
            "turnItems": thread_item_count,
            "extraMessages": extra_msg_count,
            "sidecarHits": thread_sidecar_hits,
            "sidecarDegraded": thread_sidecar_degraded,
            "rolledBackRuns": sorted(rolled_back_runs),
        },
    }
    header = {
        "type": "system",
        "subtype": HEADER,
        "uuid": f"{session}:metadata",
        "sessionId": session,
        "timestamp": started_at,
        "message": {"role": "system", "content": [{"type": "text", "text": f"标题: {title}"}]},
        "t3codeArchive": header_meta,
    }

    def all_records():
        yield header
        for _, _, _, rec in projected_items:
            yield rec

    write_lines(archive_stage, _json_lines(all_records()))
    counts["turnItems"] += thread_item_count
    counts["extraMessages"] += extra_msg_count
    return header_meta, started_at


def build_scheduled_tasks_snapshot(
    db,
    *,
    projects: dict[str, dict],
    scratch_keys: set[str],
    machine: str,
    t3_version: str | None,
    schema_migration: dict,
) -> dict | None:
    """Export scheduled_tasks definitions while strictly stripping webhook secrets/tokens."""
    if "scheduled_tasks" not in _existing_tables(db):
        return None
    tasks: list[dict] = []
    for sql_row in db.execute("SELECT * FROM scheduled_tasks ORDER BY created_at ASC, task_id ASC"):
        row = dict(sql_row)
        task_id = str(row.get("task_id") or "")
        pid = str(row.get("project_id") or "")
        proj = project_info(projects.get(pid), pid, scratch_keys)
        bound_tid = row.get("thread_id")
        tasks.append({
            "taskId": task_id,
            "title": row.get("title"),
            "prompt": row.get("prompt"),
            "enabled": bool(row.get("enabled")),
            "schedule": _parse_optional_json(
                row.get("schedule_json"), context=f"scheduled_task {task_id} schedule"
            ),
            "projectId": proj["projectId"],
            "project": proj["project"],
            "threadId": bound_tid,
            "threadArchiveId": identity(machine, str(bound_tid)) if bound_tid else None,
            "threadMode": row.get("thread_mode"),
            "workspaceStrategy": _parse_optional_json(
                row.get("workspace_strategy_json"), context=f"scheduled_task {task_id} workspaceStrategy"
            ),
            "modelSelection": _parse_optional_json(
                row.get("model_selection_json"), context=f"scheduled_task {task_id} modelSelection"
            ),
            "runtimeMode": row.get("runtime_mode"),
            "interactionMode": row.get("interaction_mode"),
            "createdBy": row.get("created_by"),
            "creationSource": row.get("creation_source"),
            "createdAt": timestamp(row.get("created_at")) or None,
            "updatedAt": timestamp(row.get("updated_at")) or None,
            "nextRunAt": timestamp(row.get("next_run_at")) or None,
            "lastRunAt": timestamp(row.get("last_run_at")) or None,
            "lastRunStatus": row.get("last_run_status"),
            "lastRunError": row.get("last_run_error"),
            "runCount": row.get("run_count"),
            "hasWebhookToken": bool(row.get("webhook_token")),
            "hasWebhookSecret": bool(row.get("webhook_secret")),
        })
    return {
        "schema": SCHEMA,
        "source": SOURCE,
        "machine": machine,
        "t3codeVersion": t3_version,
        "schemaMigration": schema_migration,
        "tasks": tasks,
    }

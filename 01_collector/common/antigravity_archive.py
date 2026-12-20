"""Project persisted Antigravity events into the shared searchable JSONL format."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
from urllib.parse import unquote

from common.antigravity_db import json_blob, native_rows, open_snapshot
from common.antigravity_sources import FULL, SHORT, local_media, milliseconds, project_info, timestamp, transcript
from common.archive_shards import session_parts, write_lines
from common.media_assets import externalize_json_media


HEADER = "antigravity_archive_metadata"
SCHEMA = 1
USER_REQUEST = re.compile(r"\A<USER_REQUEST>\s*([\s\S]*)</USER_REQUEST>\s*<ADDITIONAL_METADATA>")
TERMINAL_STATES = {"DONE", "ERROR", "CANCELED"}
INLINE_OUTPUT_BYTES = 4 * 1024 * 1024


def json_lines(records):
    for record in records:
        yield json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def identity(machine, key):
    return f"antigravity:{machine}:{key}"


def text_block(value):
    return [{"type": "text", "text": value}] if isinstance(value, str) and value.strip() else []


def tool_block(call, fallback):
    return {"type": "tool_use", "id": call.get("id") or fallback, "name": call["name"],
            "input": call["input"]}


def tool_result(output, call=None, is_error=False):
    block = {"type": "tool_result", "content": output, "is_error": is_error}
    if call and call["id"]:
        block["tool_use_id"] = call["id"]
    return block


def message(session, row_id, stamp, role, blocks, **native):
    return {"type": role, "uuid": f"{session}:{row_id}", "sessionId": session,
            "timestamp": stamp, "message": {"role": role, "content": blocks}, **native}


def user_request(value):
    if not isinstance(value, str):
        return ""
    match = USER_REQUEST.match(value)
    return match[1].strip() if match else value


def event_key(event):
    return event.get("type"), event.get("step_index"), timestamp(event.get("created_at"))


def projection(events, steps, session, media, brain_roots, counts):
    occurrences = Counter(event_key(event) for event in events)
    matched = {step.key: step for step in steps if occurrences[step.key] == 1}
    planned = {call["id"] for step in steps for call in step.calls if call.get("id")}

    def render(row_id, event, step):
        kind = event["type"] if event is not None else step.kind
        stamp = timestamp(event.get("created_at")) if event is not None else step.timestamp
        content = (event or {}).get("content") or ""
        raw = {"antigravityEvent": event} if event is not None else {}
        if step is not None:
            raw["antigravityStep"] = step.index
        media_refs = []
        for item in (event or {}).get("media") or []:
            saved = media.get(local_media(item.get("uri"), brain_roots)) if isinstance(item, dict) else None
            if saved:
                media_refs.append(saved)
            else:
                counts["missingMediaReferences"] += 1
        if media_refs:
            raw["antigravityMedia"] = media_refs

        if kind == "USER_INPUT":
            role = "user" if (event or {}).get("source", "USER_EXPLICIT") == "USER_EXPLICIT" else "event"
            blocks = text_block((step.text if step else "") or user_request(content))
        elif kind == "PLANNER_RESPONSE":
            role = "assistant"
            blocks = text_block(content or (step.text if step else ""))
            thinking = (event or {}).get("thinking") or (step.thinking if step else "")
            if isinstance(thinking, str) and thinking:
                blocks.append({"type": "thinking", "thinking": thinking})
            calls = step.calls if step is not None else [
                {"id": item.get("id"), "name": item["name"], "input": item.get("args")}
                for item in (event or {}).get("tool_calls") or []
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
            ]
            blocks.extend(tool_block(call, f"{session}:{row_id}:{i}") for i, call in enumerate(calls))
        elif step is not None and step.execution:
            call = step.execution
            if step.finished and call["id"] not in planned:
                yield message(session, row_id + ":call", stamp, "assistant",
                              [tool_block(call, f"{session}:{row_id}:call")], antigravityStep=step.index)
                if call["id"]:
                    planned.add(call["id"])
            role = "user"
            blocks = [tool_result(step.output or step.error or content, call,
                                  step.status in {6, 7} or bool(step.error))] if step.finished else []
            if step.output_file:
                raw["antigravityOutputFile"] = step.output_file
        elif kind == "GENERIC" and (event or {}).get("status") in TERMINAL_STATES:
            role = "user"
            blocks = [tool_result(content or event.get("error") or "", is_error=event["status"] != "DONE")]
            counts["unpairedResults"] += 1
        else:
            role = "event"
            blocks = text_block(content or (step.error if step else ""))
        yield message(session, row_id, stamp, role, blocks, **raw)

    for number, event in enumerate(events, 1):
        yield from render(f"log:{number}", event, matched.get(event_key(event)))
    for step in steps:
        if step.key in matched:
            continue
        if not occurrences[step.key] or step.execution:
            yield from render(f"db:{step.index}", None, step)


def sidecar_rows(copied, files, brain_roots, steps, counts):
    """Retain task logs and distinct step outputs, including large or non-UTF-8 files."""
    by_index = {step.index: step for step in steps}
    for relative in sorted(files):
        parts = relative.parts
        if parts[:2] not in {(".system_generated", "steps"), (".system_generated", "tasks")}:
            continue
        if parts[1] == "steps" and relative.name != "output.txt":
            continue
        source = copied / relative
        if parts[1] == "steps" and relative.parent.name.isdecimal():
            step = by_index.get(int(relative.parent.name))
            if step is not None and step.output and step.finished and step.execution:
                output = unquote(step.output).replace("\\", "/").casefold()
                # The terminal result may end with a period just after the filename.
                if any(re.search(re.escape((root / relative).as_posix().casefold()) + r"(?![\w/-]|\.\w)", output)
                       for root in brain_roots):
                    step.output_file = relative.as_posix()
                if source.stat().st_size <= INLINE_OUTPUT_BYTES:
                    data = source.read_bytes()
                    if data == step.output.encode("utf-8"):
                        counts["identicalOutputFiles"] += 1
                        continue
                    if step.output_file:
                        try:
                            step.output = data.decode("utf-8")
                        except UnicodeDecodeError:
                            pass
                        else:
                            counts["expandedOutputFiles"] += 1
                elif step.output_file:
                    counts["externalOutputFiles"] += 1
        counts["savedSidecars"] += 1
        with source.open("rb") as stream:
            offset = 0
            for chunk in iter(lambda: stream.read(INLINE_OUTPUT_BYTES), b""):
                yield {"file": relative.as_posix(), "offset": offset, "content": json_blob(chunk, compress=True)}
                offset += len(chunk)
            if offset == 0:
                yield {"file": relative.as_posix(), "offset": 0, "content": {"base64": ""}}


def mailbox_rows(copy, files, session, counts):
    for relative in sorted(files):
        if relative.parts[:2] != (".system_generated", "messages"):
            continue
        raw = json.loads((copy / relative).read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError(f"Invalid Antigravity mailbox record: {relative}")
        counts["mailboxRecords"] += 1
        yield message(session, f"mail:{relative.as_posix()}", timestamp(raw.get("timestamp")), "event",
                      text_block(raw.get("content")), antigravityMessage=raw,
                      antigravityMessageFile=relative.as_posix())


def make_archive(copied, files, brain, key, machine, summary, projects, media,
                 trace_kind, native_path, native_target, archive_path, counts, media_stager=None):
    brain_roots = tuple(dict.fromkeys((brain, brain.resolve())))
    db_path = Path("conversations") / f"{key}.db"
    trace = {"full": FULL, "short": SHORT}.get(trace_kind)
    copied_brain = copied / "brain" / key
    events = transcript(copied_brain / trace if trace else None)
    brain_dir = Path("brain", key)
    brain_files = [p.relative_to(brain_dir) for p in files if p.is_relative_to(brain_dir)]
    steps = []

    def sources():
        if db_path in files:
            with closing(open_snapshot(copied / db_path)) as db:
                yield from native_rows(db, steps, counts)
        yield from sidecar_rows(copied_brain, brain_files, brain_roots, steps, counts)

    write_lines(native_path, json_lines(sources()))
    native_parts = session_parts(native_path)
    has_native_rows = native_parts[0].stat().st_size > 0
    counts["logEvents"] += len(events)
    project = project_info(summary, projects)
    session = identity(machine, key)
    stamps = [stamp for record in events if (stamp := timestamp(record.get("created_at")))]
    stamps.extend(step.timestamp for step in steps if step.timestamp)
    started = min(stamps, key=milliseconds) if stamps else timestamp(summary.get("last_modified_time"))
    log_title = next((
        prompt.splitlines()[0][:120] for event in events if event["type"] == "USER_INPUT"
        and isinstance(event.get("content"), str) and (prompt := user_request(event["content"]).strip())
    ), "")
    db_title = next((step.text.strip().splitlines()[0][:120] for step in steps
                     if step.kind == "USER_INPUT" and step.text.strip()), "")
    title = summary.get("title") or log_title or db_title or key
    parent = summary.get("parent_conversation_id") or None
    header = message(session, "metadata", started, "system", text_block(f"标题: {title}"))
    header["subtype"] = HEADER
    header["antigravityArchive"] = {
        "schema": SCHEMA, "nativeSessionId": key, "title": title, **project,
        "parentArchiveId": identity(machine, parent) if parent else None,
        "nativeSummary": summary,
        "source": {"database": db_path in files, "transcript": trace_kind, "logEvents": len(events)},
        "nativeArchive": native_target.as_posix() if has_native_rows else None,
        "media": media,
    }

    inline_media: dict[str, dict] = {}
    body_stage = archive_path.with_suffix(".body.tmp")
    body_stage.parent.mkdir(parents=True, exist_ok=True)
    with body_stage.open("wb") as body_out:
        for row in projection(events, steps, session, media, brain_roots, counts):
            if media_stager is not None:
                row, _ = externalize_json_media(row, media_stager, session_media=inline_media)
            body_out.write((json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        for row in mailbox_rows(copied_brain, brain_files, session, counts):
            if media_stager is not None:
                row, _ = externalize_json_media(row, media_stager, session_media=inline_media)
            body_out.write((json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))

    if inline_media:
        header["antigravityArchive"]["inlineMedia"] = sorted(
            inline_media.values(), key=lambda item: item["archivePath"]
        )

    def converted():
        yield json.dumps(header, ensure_ascii=False, separators=(",", ":")) + "\n"
        with body_stage.open(encoding="utf-8") as body_in:
            yield from body_in

    try:
        write_lines(archive_path, converted())
    finally:
        body_stage.unlink(missing_ok=True)
    return header["antigravityArchive"], started

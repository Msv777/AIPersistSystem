"""Neutral layer-2 JSONL formatter for Cursor sessions.

Each line is one Cursor bubble using its own createdAt. Thinking, tool calls,
shell commands, model metadata, and context usage are written as structured
blocks in the shared archive format.
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from cursor_chronicle.tool_args import extract_tool_args

FORMAT_SCHEMA = 2

SHELL_TOOLS = {
    "bash",
    "run_terminal_command",
    "run_terminal_command_v2",
    "shell",
}


def format_session(
    messages: List[Dict],
    composer_id: str,
    created_at_ms: int = 0,
    last_updated_ms: int = 0,
    meta: Optional[Dict] = None,
) -> Tuple[str, Optional[float]]:
    """Return JSONL text and the conversation's last time as a POSIX timestamp."""
    rows = []
    fallback = _from_millis(created_at_ms) or datetime.now(timezone.utc)
    meta_row = _format_meta_row(meta, composer_id, fallback, last_updated_ms) if meta else None
    if meta_row:
        rows.append(meta_row)

    model_cfg = meta.get("model_config") if isinstance(meta, dict) else None
    active_model = ""
    params_by_model: Dict[str, List] = {}
    max_mode: Optional[bool] = None
    if isinstance(model_cfg, dict):
        if isinstance(model_cfg.get("modelName"), str) and model_cfg["modelName"].strip():
            active_model = model_cfg["modelName"].strip()
        if model_cfg.get("maxMode") is not None:
            max_mode = bool(model_cfg["maxMode"])
        for entry in model_cfg.get("selectedModels") or []:
            if isinstance(entry, dict) and isinstance(entry.get("modelId"), str) and entry.get("parameters"):
                params_by_model[entry["modelId"]] = entry["parameters"]

    previous: Optional[datetime] = _parse_stamp(meta_row["timestamp"]) if meta_row else None
    for index, message in enumerate(messages):
        stamp = _message_time(message.get("created_at"), previous, fallback, index)
        previous = stamp
        raw_mi = message.get("model_info")
        bubble_model = ""
        if isinstance(raw_mi, dict) and isinstance(raw_mi.get("modelName"), str) and raw_mi["modelName"].strip():
            bubble_model = raw_mi["modelName"].strip()
            active_model = bubble_model
        row = _format_message(
            message,
            composer_id,
            stamp,
            index,
            rows[-1]["uuid"] if rows else None,
            resolved_model=bubble_model or active_model,
            params_by_model=params_by_model,
            max_mode=max_mode,
        )
        if row:
            rows.append(row)
    if not rows:
        return "", None
    text = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows)
    return text, _parse_stamp(rows[-1]["timestamp"]).timestamp()


def _format_meta_row(meta: Dict, composer_id: str, fallback: datetime, last_updated_ms: int) -> Optional[Dict]:
    """Build the opening system metadata row carrying title, workspace deltas, and Cursor model config."""
    lines = []
    title = (meta.get("title") or "").strip()
    if title:
        lines.append(f"标题: {title}")
    changed = (meta.get("subtitle") or "").strip()
    if changed:
        lines.append(f"改动文件: {changed}")
    created = meta.get("newly_created_files") or []
    if created:
        lines.append("新建文件: " + ", ".join(created[:20]))
    deleted = meta.get("deleted_files") or []
    if deleted:
        lines.append("删除文件: " + ", ".join(deleted[:20]))
    summary = (meta.get("summary") or "").strip()
    if summary:
        lines.append(f"摘要: {summary}")
    todos = meta.get("todos") or []
    if todos:
        checklist = []
        for item in todos[:30]:
            if not isinstance(item, dict):
                continue
            mark = "x" if item.get("status") == "completed" else " "
            checklist.append(f"- [{mark}] {item.get('content') or ''}")
        if checklist:
            lines.append("待办:\n" + "\n".join(checklist))
    plan_title = (meta.get("plan_title") or "").strip()
    if plan_title:
        plan_uri = (meta.get("plan_uri") or "").strip()
        lines.append(f"计划: {plan_title}" + (f" ({plan_uri})" if plan_uri else ""))
    if meta.get("out_of_header"):
        lines.append(f"注意: 另有 {meta['out_of_header']} 条消息因改写/回退未保留在主线，已追加在本文件末尾并标记 isSidechain。")
    last_dialog = _from_millis(last_updated_ms)
    if last_dialog:
        lines.append(f"最后更新: {_format_stamp(last_dialog)}")

    cursor_meta: Dict = {}
    model_cfg = meta.get("model_config")
    if isinstance(model_cfg, dict) and model_cfg:
        cursor_meta["modelConfig"] = model_cfg
    used = meta.get("context_tokens_used")
    limit = meta.get("context_token_limit")
    pct = meta.get("context_usage_percent")
    if used is not None or limit is not None or pct is not None:
        ctx_usage: Dict = {}
        if used is not None:
            ctx_usage["usedTokens"] = used
        if limit is not None:
            ctx_usage["maxTokens"] = limit
        if pct is not None:
            ctx_usage["usagePercent"] = pct
        cursor_meta["contextUsage"] = ctx_usage

    if not lines and not cursor_meta:
        return None
    row: Dict = {
        "timestamp": _format_stamp(fallback),
        "type": "system",
        "uuid": f"{composer_id}-meta",
        "sessionId": composer_id,
        "message": {
            "role": "system",
            "content": [{"type": "text", "text": "\n".join(lines)}] if lines else [],
        },
    }
    if cursor_meta:
        row["cursorMeta"] = {"schema": FORMAT_SCHEMA, **cursor_meta}
    return row


def _format_message(
    message: Dict,
    composer_id: str,
    stamp: datetime,
    index: int,
    parent: Optional[str],
    *,
    resolved_model: str = "",
    params_by_model: Optional[Dict[str, List]] = None,
    max_mode: Optional[bool] = None,
):
    role = {1: "user", 2: "assistant"}.get(message.get("type"), "system")
    content = []

    thinking = message.get("thinking_content") or ""
    if isinstance(thinking, str) and thinking.strip():
        content.append({"type": "thinking", "thinking": thinking.strip()})

    text_parts = []
    text = message.get("text") or ""
    if isinstance(text, str) and text.strip():
        text_parts.append(text.strip())
    for block in message.get("code_blocks") or []:
        rendered = _format_code_block(block)
        if rendered:
            text_parts.append(rendered)
    attached = _format_attached(message.get("attached_files") or [])
    if attached:
        text_parts.append(attached)
    if text_parts:
        content.append({"type": "text", "text": "\n\n".join(text_parts)})

    tool = _format_tool(message.get("tool_data"), index)
    if tool:
        content.extend(tool)

    if not content:
        return None
    bubble_id = message.get("bubble_id") or f"{composer_id}-{index}"
    msg_obj: Dict = {"role": role, "content": content}
    if role == "assistant" and resolved_model:
        msg_obj["model"] = resolved_model

    row: Dict = {
        "timestamp": _format_stamp(stamp),
        "type": role,
        "uuid": str(bubble_id),
        "sessionId": composer_id,
        "message": msg_obj,
    }
    if parent:
        row["parentUuid"] = parent
    if role == "user":
        original = text if isinstance(text, str) else ""
        if original.strip() != "\n\n".join(text_parts):
            row["cursorUserInput"] = original

    model_info = message.get("model_info")
    if isinstance(model_info, dict) and model_info:
        cursor_model = dict(model_info)
        mname = cursor_model.get("modelName")
        if params_by_model and isinstance(mname, str) and mname in params_by_model and "parameters" not in cursor_model:
            cursor_model["parameters"] = params_by_model[mname]
        if max_mode is not None and "maxMode" not in cursor_model:
            cursor_model["maxMode"] = max_mode
        row["cursorModel"] = cursor_model

    ctx_window = message.get("context_window")
    if isinstance(ctx_window, dict) and ctx_window:
        row["cursorContextUsage"] = ctx_window

    thinking_ms = message.get("thinking_duration_ms")
    if isinstance(thinking_ms, (int, float)) and not isinstance(thinking_ms, bool) and thinking_ms > 0:
        row["thinkingDurationMs"] = thinking_ms

    token_count = message.get("token_count")
    if (
        isinstance(token_count, dict)
        and ((token_count.get("inputTokens") or 0) > 0 or (token_count.get("outputTokens") or 0) > 0)
    ):
        row["cursorTokenCount"] = token_count

    if message.get("in_header") is False:
        # Superseded by an edit-and-resend or copied branch; retain marked as sidechain.
        row["isSidechain"] = True
        row["cursorBranch"] = {"reason": "edited", "forkedAfter": parent}
    return row


def _format_tool(tool_data, index: int) -> List[Dict]:
    if not isinstance(tool_data, dict):
        return []
    name = str(tool_data.get("name") or "tool")
    args = _tool_args(tool_data)
    result = _tool_result(tool_data.get("result"))
    is_error, note = _tool_outcome(tool_data)
    if _is_shell(name):
        content = _command_xml(name, args, result)
        if note:
            content += f"\n<command-note>{_xml_text(note)}</command-note>"
        return [{"type": "command", "content": content}]
    tool_id = f"toolu_{index}"
    tool_input = args if isinstance(args, dict) else {"input": args}
    blocks = [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}]
    if result or note:
        block = {"type": "tool_result", "tool_use_id": tool_id, "content": result}
        if is_error:
            block["is_error"] = True
        if note:
            block["content"] = (result + "\n\n" if result else "") + note
        blocks.append(block)
    return blocks


def _tool_outcome(tool_data: Dict) -> Tuple[bool, str]:
    """Surface status/error/userDecision instead of silently dropping them."""
    status = tool_data.get("status")
    error = tool_data.get("error")
    decision = tool_data.get("userDecision")
    is_error = bool(error) or status in ("error", "failed")
    notes = []
    if error:
        notes.append(f"[error] {error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)}")
    elif status and status not in ("completed", "success", ""):
        notes.append(f"[status: {status}]")
    if decision:
        notes.append(f"[userDecision: {decision}]")
    return is_error, "\n".join(notes)


def _is_shell(name: str) -> bool:
    lowered = name.lower().replace("-", "_")
    return lowered in SHELL_TOOLS or "terminal_command" in lowered


def _command_xml(name: str, args, result: str) -> str:
    command = ""
    description = ""
    if isinstance(args, dict):
        raw_command = args.get("command") or ""
        command = raw_command if isinstance(raw_command, str) else json.dumps(raw_command, ensure_ascii=False)
        raw_description = args.get("commandDescription") or ""
        description = raw_description if isinstance(raw_description, str) else ""
    elif isinstance(args, str):
        command = args
    parts = [f"<command-name>{_xml_text(name)}</command-name>"]
    if description.strip():
        parts.append(f"<command-message>{_xml_text(description.strip())}</command-message>")
    if command.strip():
        parts.append(f"<command-args>{_xml_text(command.strip())}</command-args>")
    if result:
        parts.append(f"<local-command-stdout>{_xml_text(result)}</local-command-stdout>")
    return "\n".join(parts)


def _xml_text(value: str) -> str:
    for tag in (
        "command-name",
        "command-message",
        "command-args",
        "local-command-stdout",
    ):
        value = value.replace(f"</{tag}>", "")
    return value


def _message_time(value, previous: Optional[datetime], fallback: datetime, index: int) -> datetime:
    parsed = _parse_any(value)
    if parsed:
        return parsed
    if previous:
        return previous + timedelta(seconds=1)
    return fallback + timedelta(seconds=index)


def _parse_any(value) -> Optional[datetime]:
    if isinstance(value, str) and value.strip():
        return _parse_stamp(value.strip())
    if isinstance(value, (int, float)) and value > 0:
        return _from_millis(value)
    return None


def _parse_stamp(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _from_millis(value) -> Optional[datetime]:
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    millis = value if value > 10_000_000_000 else value * 1000
    return datetime.fromtimestamp(millis / 1000, timezone.utc)


def _format_stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _format_code_block(block: Dict) -> str:
    content = block.get("content") or ""
    if not isinstance(content, str) or not content.strip():
        return ""
    language = block.get("language") or ""
    path = block.get("path") or ""
    body = _fence(content.rstrip("\n"), language if isinstance(language, str) else "")
    if path:
        return f"**Code:** `{path}`\n\n{body}"
    return body


def _tool_args(tool_data: Dict):
    raw = tool_data.get("rawArgs")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if isinstance(parsed, dict) and "args" in parsed and parsed["args"] not in (None, "", {}):
            return parsed["args"]
        return parsed
    if isinstance(raw, dict) and raw:
        if "args" in raw and raw["args"] not in (None, "", {}):
            return raw["args"]
        return raw
    extracted = extract_tool_args(tool_data)
    return extracted or ""


def _tool_result(result) -> str:
    if result is None or result == "":
        return ""
    if isinstance(result, (dict, list)):
        return json.dumps(result, indent=2, ensure_ascii=False)
    if isinstance(result, str):
        stripped = result.strip()
        if not stripped:
            return ""
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return result
        if isinstance(parsed, (dict, list)):
            return json.dumps(parsed, indent=2, ensure_ascii=False)
        return result
    return str(result)


def _format_attached(attached_files: List[Dict]) -> str:
    chunks = []
    for item in attached_files:
        content = item.get("content") or ""
        if not isinstance(content, str) or not content.strip():
            continue
        path = item.get("path") or "attachment"
        chunks.append(f"**Attached:** `{path}`\n\n{_fence(content.rstrip(chr(10)))}")
    return "\n\n".join(chunks)


def _fence(text: str, language: str = "") -> str:
    tick = "```"
    while tick in text:
        tick += "`"
    if len(tick) == 3 and language:
        return f"```{language}\n{text}\n```"
    return f"{tick}\n{text}\n{tick}"

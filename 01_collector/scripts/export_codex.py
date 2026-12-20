"""Turn MeXenon/codex-session-export into the shared neutral archive JSONL.

The vendored parser stays unchanged in 01_collector/CodexSessionExport.
This file only chooses user threads, joins slices of the same session, and
writes the shared neutral archive JSONL.
"""

import argparse
from bisect import bisect_right
import importlib.util
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = ROOT / "01_collector" / "CodexSessionExport" / "codex-md.py"
sys.path.insert(0, str(ROOT / "01_collector"))

from common.archive_shards import complete, fingerprint, iter_lines, write_lines, write_text
from common.codex_archive import existing_sessions, extract_turn_metadata, stage_sources
from common.collector_lock import CollectorBusy, collector_lock
from common.media_assets import MediaAssetStager, externalize_json_media
from common.workspace_index import merge_workspace_index  # noqa: E402

MARKER_PREFIX = "v5|"
LEGACY_MARKER_PREFIXES = ("v5|", "v4|", "v3|")

INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
TEXT_ROLES = {
    "user_message": "user",
    "agent_message": "assistant",
    "agent_reasoning": "thinking",
    "reasoning": "thinking",
}
CALLS = {"terminal_cmd", "custom_tool_call", "mcp_tool", "other_tool", "web_search"}
OUTPUT_FIELD = {
    "terminal_output": "output",
    "custom_tool_output": "content",
    "mcp_tool_output": "output",
    "other_tool_output": "output",
}


def main(argv=()) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Validate the full batch without publishing archives or state.")
    parser.add_argument("--recent-since", type=int, help="Minimum source mtime as Unix milliseconds.")
    parser.add_argument(
        "--codex-home",
        type=Path,
        help="Override Codex home directory (default: ~/.codex; ignores T3 Code injected CODEX_HOME).",
    )
    args = parser.parse_args(argv)
    try:
        with collector_lock(ROOT, "codex"):
            return export(args)
    except CollectorBusy as error:
        _progress(str(error))
        return 1


def _norm_path(path: Path) -> Path:
    expanded = path.expanduser()
    try:
        resolved = expanded.resolve()
    except OSError:
        resolved = Path(os.path.abspath(expanded))
    return Path(os.path.normcase(str(resolved)))


def _same_path(left: Path, right: Path) -> bool:
    return _norm_path(left) == _norm_path(right)


def _path_under(candidate: Path, parent: Path) -> bool:
    return _norm_path(candidate).is_relative_to(_norm_path(parent))


def _is_t3code_managed_codex_home(codex_home: Path, default_home: Path, environ) -> bool:
    if _same_path(codex_home, default_home):
        return False
    t3_env = (environ.get("T3CODE_HOME") or "").strip()
    t3_home = Path(t3_env) if t3_env else (Path.home() / ".t3")
    if _path_under(codex_home, t3_home):
        return True
    if t3_env:
        t3_parent = _norm_path(t3_home).parent
        if not _same_path(t3_parent, Path.home()) and t3_parent != t3_parent.parent and _path_under(codex_home, t3_parent):
            return True
    return any((environ.get(key) or "").strip() for key in ("T3CODE_THREAD_ID", "T3CODE_DESKTOP_HOST_SCOPE", "T3_ACP_MCP_ENDPOINT"))


T3CODE_ORIGINATORS = frozenset({"t3 code", "t3code", "t3-code", "t3_code"})
T3CODE_WORKTREE_RE = re.compile(r"/(?:\.t3|t3code(?:/[^/]+)?)/worktrees(?:/|$)", re.IGNORECASE)


def _is_t3code_session_meta(meta, cwd: str = "") -> bool:
    """Return True if raw Codex session_meta/cwd indicates a T3 Code managed session."""
    if isinstance(meta, dict):
        originator = str(meta.get("originator") or "").strip().lower()
        if originator in T3CODE_ORIGINATORS:
            return True
        if not cwd:
            cwd = str(meta.get("cwd") or "")
    norm_cwd = (cwd or "").replace("\\", "/").lower()
    if T3CODE_WORKTREE_RE.search(norm_cwd):
        return True
    parts = [part for part in norm_cwd.split("/") if part]
    if "worktrees" in parts:
        idx = parts.index("worktrees")
        if any(part.startswith("t3-") for part in parts[idx + 1:]):
            return True
    return False


def _resolve_sessions_dir(upstream, codex_home_arg: Path | None, environ=None) -> Path:
    """Resolve the Codex sessions directory while ignoring T3 Code's injected CODEX_HOME."""
    if codex_home_arg is not None:
        return codex_home_arg.expanduser() / "sessions"
    env_codex = getattr(upstream, "ENV_CODEX_HOME", None)
    if env_codex:
        env = os.environ if environ is None else environ
        default_home = Path(getattr(upstream, "DEFAULT_CODEX_HOME", str(Path.home() / ".codex")))
        if _is_t3code_managed_codex_home(Path(env_codex), default_home, env):
            fallback = default_home / "sessions"
            _progress(f"忽略 T3 Code 注入的 CODEX_HOME ({env_codex})，改用 {fallback}")
            return fallback
    return Path(upstream.SESSIONS_DIR)


def _strip_marker(value: str) -> str | None:
    for prefix in LEGACY_MARKER_PREFIXES:
        if value.startswith(prefix):
            return value.removeprefix(prefix)
    return None


def _stamp_ms(value: str) -> int | None:
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def _match_turn(msg_ms: int | None, turn_times: list[int], timed_turns: list[tuple[int, dict]]) -> dict | None:
    if msg_ms is None or not timed_turns:
        return None
    idx = bisect_right(turn_times, msg_ms) - 1
    if idx >= 0:
        return timed_turns[idx][1]
    if turn_times[0] - msg_ms <= 2000:
        return timed_turns[0][1]
    return None


def export(args) -> int:
    machine = _sanitize(os.environ.get("COMPUTERNAME") or "unknown-machine", 40)
    out_root = ROOT / "02_storage" / "sessions" / "codex" / machine
    state_path = ROOT / "01_collector" / "state" / machine / "codex-export-state.json"
    legacy_state = ROOT / "02_storage" / "sync" / "codex-export-state.json"
    exported = skipped = 0
    incomplete = 0
    try:
        if not UPSTREAM.is_file():
            raise ValueError("Missing vendored codex-session-export parser")
        upstream = _load_upstream()
        temporary_root = ROOT / "temp"
        temporary_root.mkdir(exist_ok=True)
        _progress("正在创建 Codex 只读快照（含压缩源和已归档会话）")
        with tempfile.TemporaryDirectory(prefix="codex-export-", dir=temporary_root) as temporary:
            temporary = Path(temporary)
            previous = _load_state(state_path if state_path.is_file() else legacy_state)
            known_markers = []
            available_names = set() if args.recent_since is not None else None
            if args.recent_since is not None:
                for entry in previous.values():
                    stripped = _strip_marker(entry.get("marker", "")) if isinstance(entry, dict) else None
                    if stripped is None:
                        continue
                    marker = stripped.split("|")
                    target = out_root / str(entry.get("dest", ""))
                    valid = False
                    if target.resolve().is_relative_to(out_root.resolve()) and complete(target) and target.is_file():
                        valid = tuple(entry.get("archive", ())) == fingerprint(target)
                    known_markers.append((marker, valid))
            source_dir = _resolve_sessions_dir(upstream, getattr(args, "codex_home", None))
            counts = stage_sources(source_dir, temporary / "input", args.recent_since,
                                   known_markers, available_names)
            if args.recent_since is not None and not any(counts.values()):
                return 0
            _progress(f"源文件 plain={counts['plain']} compressed={counts['compressed']}")
            upstream.SESSIONS_DIR = temporary / "input"
            excluded_t3: set[str] = set()
            groups = _user_groups(upstream, excluded_out=excluded_t3)
            if excluded_t3:
                _progress(f"已忽略 {len(excluded_t3)} 个 T3 Code 托管 Codex 会话")
            if not groups and args.recent_since is not None:
                return 0
            if not groups and excluded_t3:
                print(
                    f"done exported=0 skipped={len(excluded_t3)} errors=0 dry_run={int(args.dry_run)} out={out_root}",
                    flush=True,
                )
                return 0
            if not groups:
                raise ValueError("No user sessions discovered; saved archives and state were preserved")
            state = dict(previous)
            saved = existing_sessions(out_root)
            index: dict[str, str] = {}
            pending = []
            planned_paths = set()
            media_stager = MediaAssetStager(ROOT / "02_storage", "codex", machine, temporary)
            total = len(groups)
            _progress(f"Codex 0/{total}")
            for number, (session_id, records) in enumerate(groups.items(), 1):
                # A compression job changes mtimes. Slice names retain source chronology.
                records.sort(key=lambda record: (record.path.name, str(record.path.parent)))
                marker = MARKER_PREFIX + _marker(records)
                recorded = previous.get(session_id)
                target = saved.get(session_id)
                if target is not None and isinstance(recorded, dict):
                    if args.recent_since is not None:
                        old_marker = _strip_marker(recorded.get("marker", "")) or ""
                        old_names = {part.split(":", 1)[0] for part in old_marker.split("|") if part}
                        if not (old_names & available_names).issubset({record.path.name for record in records}):
                            incomplete += 1
                            continue
                    relative = str(target.relative_to(out_root))
                    if (recorded.get("marker") == marker and recorded.get("dest") == relative
                            and complete(target) and tuple(recorded.get("archive", ())) == fingerprint(target)):
                        skipped += 1
                        _remember_project(index, records[-1].cwd)
                        _progress(f"Codex {number}/{total}，待发布 {len(pending)}，跳过 {skipped}")
                        continue
                session = _session(upstream, session_id, records, media_stager=media_stager)
                if session is None:
                    skipped += 1
                    continue
                if target is None:
                    slug = _sanitize(session["project"], 80)
                    filename = f"{session['stamp']}_{_sanitize(session['title'], 80)}_{_short_id(session_id)}.jsonl"
                    target = out_root / slug / session["stamp"][:7] / filename
                    if target.exists():
                        raise ValueError(f"Archive path belongs to another session: {target}")
                relative = str(target.relative_to(out_root))
                if target in planned_paths:
                    raise ValueError(f"Multiple sessions would overwrite the same archive: {target}")
                planned_paths.add(target)
                staged = temporary / "output" / relative
                _write(staged, session["body"])
                pending.append((session_id, target, staged))
                state[session_id] = {"marker": marker, "dest": relative}
                _remember_project(index, session["cwd"])
                _progress(f"Codex {number}/{total}，待发布 {len(pending)}，跳过 {skipped}")

            # No layer-2 write happens until every source and saved history passes.
            if not args.dry_run:
                media_stager.publish()
                for session_id, target, staged in pending:
                    write_lines(target, iter_lines(staged))
                    state[session_id]["archive"] = list(fingerprint(target))
                    exported += 1
                if index:
                    merge_workspace_index(ROOT, machine, index)
                _save_state(state_path, state)
            else:
                exported = len(pending)
        print(f"done exported={exported} skipped={skipped} errors=0 dry_run={int(args.dry_run)} out={out_root}", flush=True)
        if incomplete:
            _progress(f"Preserved {incomplete} Codex archive(s) with missing source slices")
        return int(bool(incomplete))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        print(f"error {error}", flush=True)
        print(f"done exported={exported} skipped={skipped} errors=1 dry_run={int(args.dry_run)} out={out_root}", flush=True)
        return 1


def _load_upstream():
    spec = importlib.util.spec_from_file_location("codex_session_export", UPSTREAM)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _user_groups(upstream, excluded_out: set[str] | None = None) -> dict:
    groups: dict = {}
    excluded: set[str] = set()
    for record in upstream.scan_sessions():
        meta, _, _ = upstream.read_session_summary(record.path)
        source = meta.get("thread_source") if isinstance(meta, dict) else None
        if isinstance(source, str) and source.lower() != "user":
            continue
        if _is_t3code_session_meta(meta, getattr(record, "cwd", "") or ""):
            excluded.add(record.session_id)
            continue
        groups.setdefault(record.session_id, []).append(record)
    for session_id in excluded:
        groups.pop(session_id, None)
    if excluded_out is not None:
        excluded_out.update(excluded)
    return groups


def _session(upstream, session_id: str, records, media_stager=None) -> dict | None:
    items = []
    seen = set()
    title = ""
    cwd = ""
    started = ""
    for record in records:
        parser = upstream.SessionParser(record.path)
        title = parser.title or title
        cwd = record.cwd or cwd
        if not started and parser.start_time:
            started = str(parser.start_time)
        for item in parser.data:
            key = json.dumps(
                {name: item.get(name) for name in ("type", "timestamp", "call_id", "name", "content", "arguments", "output")},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
    turn_meta = extract_turn_metadata([record.path for record in records])
    messages = _messages(session_id, items, turn_meta.get("turns") or ())
    if not messages:
        return None
    if media_stager is not None:
        cleaned = []
        for row in messages:
            updated, _ = externalize_json_media(row, media_stager)
            cleaned.append(updated)
        messages = cleaned
    project = (Path(cwd).name if cwd else "unknown") or "unknown"
    title_text = title or "Codex"
    first_stamp = started or messages[0]["timestamp"]
    if turn_meta:
        meta_payload = {
            "schema": 1,
            "title": title_text,
            "cwd": cwd,
            "project": project,
            "models": turn_meta.get("models") or [],
        }
        if "modelContextWindow" in turn_meta:
            meta_payload["modelContextWindow"] = turn_meta["modelContextWindow"]
        if "threadTokenUsage" in turn_meta:
            meta_payload["threadTokenUsage"] = turn_meta["threadTokenUsage"]
        meta_payload["turns"] = turn_meta.get("turns") or []
        meta_row = {
            "timestamp": first_stamp,
            "type": "system",
            "subtype": "codex_archive_metadata",
            "uuid": f"{session_id}:metadata",
            "sessionId": session_id,
            "message": {"role": "system", "content": [{"type": "text", "text": f"标题: {title_text}"}]},
            "codexArchive": meta_payload,
        }
        messages = [meta_row, *messages]
    body = "".join(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n" for message in messages)
    return {
        "title": title_text,
        "cwd": cwd,
        "project": project,
        "stamp": _file_stamp(first_stamp),
        "body": body,
    }


def _messages(session_id: str, items: list, turns=()) -> list:
    outputs: dict[str, list] = {}
    for item in items:
        call_id = item.get("call_id")
        if item.get("type") in OUTPUT_FIELD and call_id:
            outputs.setdefault(str(call_id), []).append(item)
    timed_turns = sorted(
        ((ms, turn) for turn in turns if (ms := _stamp_ms(str(turn.get("timestamp") or ""))) is not None),
        key=lambda pair: pair[0],
    )
    turn_times = [pair[0] for pair in timed_turns]
    used: set[int] = set()
    messages = []
    for index, item in enumerate(items):
        if index in used:
            continue
        kind = item.get("type")
        stamp = str(item.get("timestamp") or "")
        matched = _match_turn(_stamp_ms(stamp), turn_times, timed_turns)
        if kind in TEXT_ROLES:
            text = _text(item.get("content"))
            if not text or text.startswith("<environment_context>"):
                continue
            role = TEXT_ROLES[kind]
            if role == "thinking":
                content = [{"type": "thinking", "thinking": text}]
                role = "assistant"
            else:
                content = [{"type": "text", "text": text}]
            row = _row(f"{session_id}-{index}", stamp, role, content, session_id, messages)
            if role == "assistant" and matched and matched.get("model"):
                row["message"]["model"] = matched["model"]
            if TEXT_ROLES[kind] in ("user", "assistant") and matched:
                codex_turn = {k: matched[k] for k in ("turnId", "model", "effort") if matched.get(k)}
                if codex_turn:
                    row["codexTurn"] = codex_turn
            messages.append(row)
            continue
        if kind not in CALLS:
            continue
        call_id = str(item.get("call_id") or f"{session_id}-{index}")
        output = _pop_output(outputs, call_id)
        if kind == "terminal_cmd":
            block = {"type": "command", "content": _command_xml(item.get("name") or "exec", _text(item.get("arguments")), output)}
        else:
            name = "WebSearch" if kind == "web_search" else str(item.get("name") or "tool")
            block = {
                "type": "tool_use",
                "id": call_id,
                "name": name,
                "input": {"input": _text(item.get("arguments") or item.get("content"))},
            }
            if output:
                row = _row(call_id, stamp, "assistant", [block, {"type": "tool_result", "tool_use_id": call_id, "content": output}], session_id, messages)
                if matched and matched.get("model"):
                    row["message"]["model"] = matched["model"]
                messages.append(row)
                continue
        row = _row(call_id, stamp, "assistant", [block], session_id, messages)
        if matched and matched.get("model"):
            row["message"]["model"] = matched["model"]
        messages.append(row)
    return messages


def _pop_output(outputs: dict, call_id: str) -> str:
    queued = outputs.get(call_id) or []
    if not queued:
        return ""
    item = queued.pop(0)
    field = OUTPUT_FIELD.get(item.get("type"), "output")
    return _text(item.get(field) or item.get("content") or item.get("output"))


def _row(uuid: str, stamp: str, role: str, content: list, session_id: str, previous: list) -> dict:
    row = {
        "timestamp": stamp,
        "type": role,
        "uuid": uuid,
        "sessionId": session_id,
        "message": {"role": role, "content": content},
    }
    if previous:
        row["parentUuid"] = previous[-1]["uuid"]
    return row


def _command_xml(name: str, command: str, output: str) -> str:
    parts = [f"<command-name>{name}</command-name>"]
    if command.strip():
        parts.append(f"<command-args>{command.strip()}</command-args>")
    if output:
        parts.append(f"<local-command-stdout>{output}</local-command-stdout>")
    return "\n".join(parts)


def _text(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if value in (None, "", [], {}):
        return ""
    return json.dumps(value, ensure_ascii=False)


def _marker(records) -> str:
    parts = []
    for record in records:
        try:
            stat = record.path.stat()
            parts.append(f"{record.path.name}:{stat.st_mtime_ns}:{stat.st_size}")
        except OSError:
            parts.append(record.path.name)
    return "|".join(parts)


def _remember_project(index: dict, cwd: str) -> None:
    if cwd:
        index[cwd] = _sanitize(Path(cwd).name, 80)


def _file_stamp(value: str) -> str:
    text = value.strip().replace("Z", "+00:00")
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        match = re.match(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})", value)
        if not match:
            return datetime.now().strftime("%Y-%m-%d_%H-%M")
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}_{match.group(4)}-{match.group(5)}"
    if when.tzinfo is not None:
        when = when.astimezone()
    return when.strftime("%Y-%m-%d_%H-%M")


def _short_id(value: str) -> str:
    digits = re.sub(r"[^0-9a-fA-F]", "", value)
    return (digits or "00000000")[:8].lower()


def _sanitize(name: str, limit: int) -> str:
    text = INVALID.sub("_", name).strip(" .")
    text = re.sub(r"\s+", " ", text)
    return (text or "untitled")[:limit].rstrip(" .")


def _write(path: Path, content: str) -> None:
    write_text(path, content)


def _load_state(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8", newline="\n")


def _progress(text: str) -> None:
    print(f"progress {text}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

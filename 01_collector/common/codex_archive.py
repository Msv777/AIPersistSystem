"""Read-only Codex source snapshots, validation and archive discovery."""
import json
import os
import re
import sys
from pathlib import Path

from common.archive_shards import is_continuation

ROOT = Path(__file__).resolve().parents[2]
DEPENDENCIES = ROOT / "temp" / "tools" / "python"


def load_zstandard():
    sys.path.insert(0, str(DEPENDENCIES))
    try:
        import zstandard
    except ImportError as error:
        raise RuntimeError(
            "Compressed Codex sources require zstandard. Install inside the project: "
            "python -m pip install --target temp/tools/python "
            "-r 01_collector/requirements-codex.txt"
        ) from error
    return zstandard


def _decompress(source, target, zstandard):
    """Check every Zstandard frame, including its end, before accepting output."""
    decoder = zstandard.ZstdDecompressor()
    frame = None
    frames = 0
    with source.open("rb") as incoming, target.open("wb") as outgoing:
        while chunk := incoming.read(128 * 1024):
            while chunk:
                if frame is None:
                    frame = decoder.decompressobj()
                outgoing.write(frame.decompress(chunk))
                if frame.eof:
                    chunk = frame.unused_data
                    frames += 1
                    frame = None
                else:
                    chunk = b""
    if frame is not None or not frames:
        raise ValueError(f"Incomplete Zstandard frame: {source}")


def _copy_prefix(source, target, size):
    """Freeze the size observed at the start, even when an active log grows."""
    with source.open("rb") as incoming, target.open("wb") as outgoing:
        remaining = size
        while remaining:
            chunk = incoming.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError(f"Source became shorter while reading: {source}")
            outgoing.write(chunk)
            remaining -= len(chunk)


def _is_prefix(shorter, longer):
    with shorter.open("rb") as left, longer.open("rb") as right:
        while chunk := left.read(1024 * 1024):
            if chunk != right.read(len(chunk)):
                return False
    return True


def _validate_jsonl(path, *, defer_tail=False):
    count = 0
    offset = 0
    with path.open("r+b" if defer_tail else "rb") as stream:
        for number, line in enumerate(stream, 1):
            start = offset
            offset += len(line)
            if not line.strip():
                continue
            try:
                row = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeError) as error:
                if defer_tail and not line.endswith(b"\n") and count:
                    stream.truncate(start)
                    break
                raise ValueError(f"Invalid source JSONL: {path}:{number}") from error
            if not isinstance(row, dict):
                raise ValueError(f"Non-object source JSONL: {path}:{number}")
            count += 1
    if not count:
        raise ValueError(f"Empty source JSONL: {path}")


def stage_sources(source_dir, target_dir, recent_since=None, known_markers=(), available_names=None):
    """Materialize plain and compressed logs; never write to the native store."""
    source_dir, target_dir = Path(source_dir), Path(target_dir)
    roots = [p for p in (source_dir, source_dir.parent / "archived_sessions") if p.is_dir()]
    if not source_dir.is_dir():
        raise ValueError(f"Codex source directories are unavailable: {source_dir}")
    plain, compressed = [], []
    for root in roots:
        prefix = Path("archived") if root.name == "archived_sessions" else Path("active")
        plain.extend((p, prefix / p.relative_to(root)) for p in root.rglob("rollout-*.jsonl"))
        compressed.extend((p, prefix / p.relative_to(root).with_suffix("")) for p in root.rglob("rollout-*.jsonl.zst"))
    if not plain and not compressed:
        raise ValueError(f"No Codex source logs found: {source_dir}")
    if available_names is not None:
        available_names.update(relative.name for _, relative in plain + compressed)
    if recent_since is not None:
        # Keep every old slice and compressed copy of each recently changed rollout ID.
        def identity(relative):
            match = re.search(r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$", relative.stem)
            return match.group(1).lower() if match else relative.name

        aliases = {}
        known_by_name = {}
        for marker, _verified_archive in known_markers:
            names = [part.split(":", 1)[0] for part in marker]
            if names:
                family = identity(Path(names[0]))
                aliases.update((identity(Path(name)), family) for name in names)
                for name, signature in zip(names, marker):
                    known_by_name.setdefault(name, set()).add(signature)

        def family(relative):
            alias = identity(relative)
            return aliases.get(alias, alias)

        stats = {path: path.stat() for path, _ in plain + compressed}
        def signature(path, relative):
            stat = stats[path]
            return f"{relative.name}:{stat.st_mtime_ns}:{stat.st_size}"

        active = {family(relative) for path, relative in plain + compressed
                  if stats[path].st_mtime_ns // 1_000_000 >= recent_since}
        # A Windows rollout can keep its creation-time mtime while it grows.
        active.update(family(relative) for path, relative in plain
                      if relative.name in known_by_name
                      and signature(path, relative) not in known_by_name[relative.name])
        plain = [(path, relative) for path, relative in plain if family(relative) in active]
        compressed = [(path, relative) for path, relative in compressed if family(relative) in active]
        has_compressed = {family(relative) for _, relative in compressed}
        signatures = {}
        for path, relative in plain:
            signatures.setdefault(family(relative), []).append(signature(path, relative))
        verified = {tuple(sorted(marker)) for marker, valid in known_markers if valid}
        unchanged = {group for group, parts in signatures.items()
                     if group not in has_compressed and tuple(sorted(parts)) in verified}
        plain = [(path, relative) for path, relative in plain if family(relative) not in unchanged]
    zstandard = load_zstandard() if compressed else None
    target_dir.mkdir(parents=True, exist_ok=True)
    for source, relative in plain + compressed:
        target = target_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        before = source.stat()
        if source.name.endswith(".zst"):
            decoded = target.with_name(target.name + ".decoded")
            try:
                try:
                    _decompress(source, decoded, zstandard)
                except zstandard.ZstdError as error:
                    raise ValueError(f"Invalid Zstandard source: {source}: {error}") from error
                after = source.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise ValueError(f"Compressed source changed while reading: {source}")
                _validate_jsonl(decoded)
                if target.exists():
                    if not _is_prefix(decoded, target):
                        raise ValueError(f"Plain and compressed sources disagree: {source}")
                else:
                    os.replace(decoded, target)
                    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            finally:
                decoded.unlink(missing_ok=True)
        else:
            _copy_prefix(source, target, before.st_size)
            _validate_jsonl(target, defer_tail=recent_since is not None)
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    return {"plain": len(plain), "compressed": len(compressed)}


def existing_sessions(out_root):
    sessions = {}
    if not out_root.exists():
        return sessions
    for path in out_root.rglob("*.jsonl"):
        if is_continuation(path):
            continue
        with path.open(encoding="utf-8") as stream:
            row = json.loads(next(stream, "{}"))
        session_id = row.get("sessionId")
        if not session_id:
            raise ValueError(f"Saved archive has no session ID: {path}")
        if session_id in sessions:
            raise ValueError(f"Multiple saved paths for session {session_id}: {path}")
        sessions[session_id] = path
    return sessions


def _clean_dict(data: dict) -> dict:
    return {key: value for key, value in data.items() if value is not None}


def extract_turn_metadata(paths) -> dict:
    """Extract per-turn model, effort, and token usage from frozen Codex rollout JSONLs."""
    turns_by_id: dict[str, dict] = {}
    turn_order: list[str] = []
    anon_turns: list[dict] = []
    active_turn_id: str | None = None
    latest_context_window: int | None = None
    latest_thread_usage: dict | None = None
    fallback_thread_usage: dict | None = None

    def ensure_turn(turn_id: str) -> dict:
        if turn_id not in turns_by_id:
            turns_by_id[turn_id] = {"turnId": turn_id}
            turn_order.append(turn_id)
        return turns_by_id[turn_id]

    for raw_path in paths:
        path = Path(raw_path)
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                kind = obj.get("type")
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                stamp = obj.get("timestamp") if isinstance(obj.get("timestamp"), str) else None

                if kind == "turn_context":
                    turn_id = payload.get("turn_id")
                    collab = payload.get("collaboration_mode")
                    collab_mode = collab.get("mode") if isinstance(collab, dict) else None
                    collab_settings = collab.get("settings") if isinstance(collab, dict) else None
                    if not isinstance(collab_settings, dict):
                        collab_settings = {}
                    model = payload.get("model") or collab_settings.get("model")
                    effort = (
                        payload.get("effort")
                        or payload.get("reasoning_effort")
                        or collab_settings.get("reasoning_effort")
                    )
                    sandbox = payload.get("sandbox_policy")
                    if isinstance(sandbox, dict):
                        sandbox = sandbox.get("type")
                    fields = {
                        "timestamp": stamp,
                        "model": model,
                        "effort": effort,
                        "summary": payload.get("summary"),
                        "collaborationMode": collab_mode,
                        "approvalPolicy": payload.get("approval_policy"),
                        "sandboxPolicy": sandbox if isinstance(sandbox, str) else None,
                    }
                    if isinstance(turn_id, str) and turn_id:
                        active_turn_id = turn_id
                        entry = ensure_turn(turn_id)
                        if stamp and not entry.get("timestamp"):
                            entry["timestamp"] = stamp
                        for key, val in fields.items():
                            if key != "timestamp" and val is not None:
                                entry[key] = val
                    else:
                        anon_turns.append(_clean_dict(fields))

                elif kind == "token_usage_record":
                    turn_id = payload.get("turn_id")
                    if isinstance(turn_id, str) and turn_id:
                        active_turn_id = turn_id
                        entry = ensure_turn(turn_id)
                        if stamp and not entry.get("timestamp"):
                            entry["timestamp"] = stamp
                    else:
                        if not anon_turns:
                            anon_turns.append(_clean_dict({"timestamp": stamp}))
                        entry = anon_turns[-1]
                    entry["apiCalls"] = int(entry.get("apiCalls") or 0) + 1
                    if isinstance(payload.get("usage"), dict):
                        entry["lastUsage"] = payload["usage"]
                    if isinstance(payload.get("turn_token_usage"), dict):
                        entry["turnTokenUsage"] = payload["turn_token_usage"]
                    if isinstance(payload.get("thread_token_usage"), dict):
                        latest_thread_usage = payload["thread_token_usage"]

                elif kind == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info")
                    if not isinstance(info, dict):
                        continue
                    ctx_win = info.get("model_context_window")
                    if isinstance(ctx_win, int):
                        latest_context_window = ctx_win
                        if active_turn_id and active_turn_id in turns_by_id:
                            turns_by_id[active_turn_id]["modelContextWindow"] = ctx_win
                        elif anon_turns:
                            anon_turns[-1]["modelContextWindow"] = ctx_win
                    last_u = info.get("last_token_usage")
                    if isinstance(last_u, dict):
                        target_entry = (
                            turns_by_id[active_turn_id]
                            if active_turn_id and active_turn_id in turns_by_id
                            else (anon_turns[-1] if anon_turns else None)
                        )
                        if target_entry is not None and not target_entry.get("turnTokenUsage"):
                            target_entry["lastUsage"] = last_u
                    total_u = info.get("total_token_usage")
                    if isinstance(total_u, dict):
                        fallback_thread_usage = total_u

    thread_usage = latest_thread_usage if latest_thread_usage is not None else fallback_thread_usage
    ordered_turns = [_clean_dict(turns_by_id[tid]) for tid in turn_order] + [
        t for t in (_clean_dict(a) for a in anon_turns) if t
    ]
    models = sorted({t["model"] for t in ordered_turns if isinstance(t.get("model"), str) and t["model"]})
    if not ordered_turns and not models and thread_usage is None and latest_context_window is None:
        return {}
    result: dict = {
        "schema": 1,
        "models": models,
        "turns": ordered_turns,
    }
    if latest_context_window is not None:
        result["modelContextWindow"] = latest_context_window
    if thread_usage is not None:
        result["threadTokenUsage"] = thread_usage
    return result

"""Read the known Antigravity trajectory fields and retain the original SQL rows."""

from __future__ import annotations

import base64
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import zlib


STEP_TYPES = {
    7: "GREP_SEARCH", 8: "VIEW_FILE", 14: "USER_INPUT", 15: "PLANNER_RESPONSE",
    17: "ERROR_MESSAGE", 21: "RUN_COMMAND", 23: "CHECKPOINT", 38: "MCP_TOOL",
    90: "EPHEMERAL_MESSAGE", 98: "CONVERSATION_HISTORY", 101: "SYSTEM_MESSAGE",
    132: "GENERIC",
}
TABLES = {
    "trajectory_meta": "trajectory_id",
    "steps": "idx",
    "gen_metadata": "idx",
    "executor_metadata": "idx",
    "parent_references": "idx",
    "battle_mode_infos": "idx",
    "trajectory_metadata_blob": "id",
}


def open_snapshot(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def sqlite_tables(db):
    return {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def json_blob(value, compress=False):
    if compress and len(value) > 64:
        compressed = zlib.compress(value, level=3)
        if len(compressed) < len(value):
            return {"zlibBase64": base64.b64encode(compressed).decode("ascii")}
    return {"base64": base64.b64encode(value).decode("ascii")}


def json_row(row, *, compress=False):
    return {key: json_blob(value, compress) if isinstance(value, bytes) else value for key, value in row.items()}


def read_summaries(path: Path) -> dict:
    with closing(open_snapshot(path)) as db:
        summaries = {}
        for row in db.execute("SELECT * FROM conversation_summaries"):
            summary = dict(row)
            session = summary["conversation_id"]
            if session in summaries:
                raise ValueError(f"Duplicate Antigravity summary: {session}")
            summaries[session] = json_row(summary)
        if "conversation_parents" in sqlite_tables(db):
            for session, parent in db.execute("SELECT conversation_id, parent_id FROM conversation_parents"):
                if session in summaries:
                    summaries[session].setdefault("parents", []).append(parent)
        return summaries


def varint(buf, pos):
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(buf):
            break
        byte = buf[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128 and value < 1 << 64:
            return value, pos
    raise ValueError("Malformed Antigravity protobuf varint")


def fields(buf):
    """Read wire fields without dropping unknown native data from the archive."""
    out = defaultdict(list)
    pos = 0
    while pos < len(buf):
        tag, pos = varint(buf, pos)
        number, wire = tag >> 3, tag & 7
        if not number or wire not in (0, 1, 2, 5):
            raise ValueError("Unsupported Antigravity protobuf field")
        if wire == 0:
            value, pos = varint(buf, pos)
        else:
            size, pos = varint(buf, pos) if wire == 2 else (8 if wire == 1 else 4, pos)
            end = pos + size
            if end > len(buf):
                raise ValueError("Truncated Antigravity protobuf field")
            value, pos = buf[pos:end], end
        out[number].append(value)
    return out


def first(message, number, default=b""):
    return next(iter(message.get(number, ())), default)


def embedded(message, number):
    return fields(first(message, number))


def text(message, number):
    return first(message, number).decode("utf-8")


def read_call(buf):
    call = fields(buf)
    name = text(call, 2)
    if not name:
        return None
    args = text(call, 3)
    if args:
        try:
            args = json.loads(args)
        except ValueError:
            pass
    return {"id": text(call, 1), "name": name, "input": args if args != "" else {}}


@dataclass
class Step:
    index: int
    kind: str
    status: int
    timestamp: str
    text: str = ""
    thinking: str = ""
    calls: list[dict] = field(default_factory=list)
    execution: dict | None = None
    output: str = ""
    output_file: str = ""
    error: str = ""

    @property
    def key(self):
        return self.kind, self.index, self.timestamp

    @property
    def finished(self):
        return self.status in {3, 6, 7}


def decode_step(row) -> Step | None:
    if row["step_format"] != 0:
        return None
    # The txcript Antigravity format notes document these message field numbers.
    # The desktop store uses the same envelope, including the executing call's ID.
    payload = fields(row["step_payload"] or b"")
    metadata = embedded(payload, 5) or fields(row["metadata"] or b"")
    stamp = embedded(metadata, 1)
    seconds = first(stamp, 1, None)
    timestamp = datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z") if seconds else ""
    kind = STEP_TYPES.get(row["step_type"], f"STEP_{row['step_type']}")
    step = Step(row["idx"], kind, row["status"], timestamp)
    if kind == "USER_INPUT":
        user = embedded(payload, 19)
        items = [text(fields(item), 1) for item in user.get(3, ())]
        step.text = text(user, 2) or "\n".join(item for item in items if item) or text(user, 1)
    elif kind == "PLANNER_RESPONSE":
        planner = embedded(payload, 20)
        step.text = text(planner, 1)
        step.thinking = text(planner, 3)
        step.calls = [call for buf in planner.get(7, ()) if (call := read_call(buf))]
    else:
        step.execution = read_call(first(metadata, 4))
        if kind == "GENERIC":
            step.output = text(embedded(embedded(payload, 140), 2), 1)
        elif kind == "RUN_COMMAND":
            command = embedded(payload, 28)
            step.output = text(embedded(command, 21), 1) or text(command, 4)
        elif kind == "VIEW_FILE":
            body = embedded(payload, 14)
            step.output = text(body, 4) or text(body, 9)
        elif kind == "GREP_SEARCH":
            step.output = text(embedded(payload, 13), 3)
        elif kind == "MCP_TOOL":
            step.output = text(embedded(payload, 47), 3)
        errors = fields(row.get("error_details") or b"")
        step.error = text(errors, 9) or text(errors, 1) or text(errors, 2)
    return step


def native_rows(db, steps, counts):
    available = sqlite_tables(db)
    if "steps" not in available:
        raise ValueError("Antigravity conversation database has no steps table")
    for table, order in TABLES.items():
        if table not in available:
            continue
        for sql_row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
            row = dict(sql_row)
            if table == "steps":
                counts["nativeSteps"] += 1
                try:
                    step = decode_step(row)
                except (ValueError, TypeError, AttributeError, OverflowError, KeyError) as error:
                    raise ValueError(f"Invalid native Antigravity step {row.get('idx')}: {error}") from error
                if step is None:
                    counts["unknownStepFormat"] += 1
                else:
                    steps.append(step)
            yield {"table": table, "row": json_row(row, compress=True)}

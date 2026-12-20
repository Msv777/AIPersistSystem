"""Read every bubble for a Cursor composer, not just the ones `fullConversationHeadersOnly`
still lists, and surface the metadata the header-only reader never sees.

Stays in the glue layer instead of changing vendored cursor_chronicle.
Read the exact composer key prefix through the existing key index, then
sort its bubbles by rowid. Unlike SQLite default LIKE, the binary range
can use the existing index without changing source database settings.
Read header IDs separately only to tag which bubbles remain on the main line.

Why this matters: when a user
edits an earlier message and resends it, Cursor truncates
`fullConversationHeadersOnly` at that point and the superseded bubbles stay
in `cursorDiskKV` forever, invisible to the header-only reader. Those
bubbles are read here too, in true chronological order (`cursorDiskKV`
rowid == insertion order), and flagged `in_header=False` so the caller can
mark them as a branch instead of silently dropping or silently merging
them into the main line.
"""

from __future__ import annotations

import base64
import json
from typing import Dict, List, Tuple

from cursor_chronicle.messages import extract_attached_files, extract_code_blocks


def _thinking_text(thinking_data) -> str:
    if not thinking_data:
        return ""
    if isinstance(thinking_data, dict):
        text = (
            thinking_data.get("content")
            or thinking_data.get("text")
            or thinking_data.get("thinking")
            or thinking_data.get("signature")
            or ""
        )
        if isinstance(text, str) and text.startswith("AVSoXO"):
            try:
                text = base64.b64decode(text).decode("utf-8")
            except Exception:
                pass
        return text
    if isinstance(thinking_data, str):
        return thinking_data
    return ""


def _file_list(entries) -> List[str]:
    """newlyCreatedFiles / deletedFiles: list of {"uri": {"fsPath": ...}} or strings."""
    out = []
    for entry in entries or []:
        if isinstance(entry, str):
            out.append(entry)
        elif isinstance(entry, dict):
            uri = entry.get("uri") or {}
            path = uri.get("fsPath") or uri.get("path") or entry.get("path") or ""
            if path:
                out.append(path)
    return out


def fetch_composer(conn, composer_id: str) -> Tuple[Dict, List[Dict]]:
    """Return (meta, messages). messages cover every bubble in rowid (chronological)
    order; each has an extra `in_header` flag. meta carries title/subtitle/summary/
    todos/plan — the fields the header-only path never surfaces."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT value FROM cursorDiskKV WHERE key = ? AND LENGTH(value) > 50",
        (f"composerData:{composer_id}",),
    )
    row = cursor.fetchone()
    composer: Dict = {}
    header_ids: set = set()
    if row and row[0]:
        try:
            composer = json.loads(row[0])
        except json.JSONDecodeError:
            composer = {}
        for bubble in composer.get("fullConversationHeadersOnly") or []:
            bubble_id = bubble.get("bubbleId")
            if bubble_id:
                header_ids.add(bubble_id)

    prefix = f"bubbleId:{composer_id}:"
    # All keys beginning with prefix sort before the same prefix ending in ;.
    # The existing UNIQUE(key) index makes this a per-composer range lookup.
    cursor.execute(
        """SELECT rowid, key, value FROM cursorDiskKV
        WHERE key >= ? AND key < ? AND LENGTH(value) > 100
        ORDER BY rowid""",
        (prefix, prefix[:-1] + ";"),
    )
    messages: List[Dict] = []
    for _rowid, key, value in cursor.fetchall():
        try:
            bubble = json.loads(value)
        except json.JSONDecodeError:
            continue
        bubble_id = bubble.get("bubbleId") or key.rsplit(":", 1)[-1]
        raw_text = bubble.get("text") or bubble.get("inputText") or ""
        text = raw_text.strip() if isinstance(raw_text, str) else str(raw_text).strip()
        raw_model = bubble.get("modelInfo")
        raw_ctx = bubble.get("contextWindowStatusAtCreation")
        raw_td = bubble.get("thinkingDurationMs")
        raw_tc = bubble.get("tokenCount")
        token_count = (
            raw_tc
            if isinstance(raw_tc, dict)
            and ((raw_tc.get("inputTokens") or 0) > 0 or (raw_tc.get("outputTokens") or 0) > 0)
            else None
        )
        messages.append(
            {
                "text": text,
                "type": bubble.get("type"),
                "created_at": bubble.get("createdAt") or "",
                "bubble_id": bubble_id,
                "tool_data": bubble.get("toolFormerData"),
                "attached_files": extract_attached_files(bubble),
                "code_blocks": extract_code_blocks(bubble),
                "thinking_content": _thinking_text(bubble.get("thinking")),
                "model_info": raw_model if isinstance(raw_model, dict) and raw_model else None,
                "context_window": raw_ctx if isinstance(raw_ctx, dict) and raw_ctx else None,
                "thinking_duration_ms": (
                    raw_td
                    if isinstance(raw_td, (int, float)) and not isinstance(raw_td, bool) and raw_td > 0
                    else None
                ),
                "token_count": token_count,
                # No header list at all (old/legacy composer) -> nothing to compare
                # against, so every bubble counts as the main line.
                "in_header": (bubble_id in header_ids) if header_ids else True,
            }
        )

    out_of_header = sum(1 for m in messages if not m["in_header"])
    raw_mc = composer.get("modelConfig")
    meta = {
        "title": composer.get("name") or "",
        "subtitle": composer.get("subtitle") or "",
        "summary": composer.get("conversationSummary") or "",
        "todos": composer.get("todos") or composer.get("latestTodos") or [],
        "plan_title": composer.get("planTitle") or "",
        "plan_uri": composer.get("planUri") or "",
        "newly_created_files": _file_list(composer.get("newlyCreatedFiles")),
        "deleted_files": _file_list(composer.get("deletedFiles")),
        "created_at": composer.get("createdAt") or 0,
        "last_updated_at": composer.get("lastUpdatedAt") or 0,
        "has_headers": bool(header_ids),
        "total_bubbles": len(messages),
        "out_of_header": out_of_header,
        "model_config": raw_mc if isinstance(raw_mc, dict) and raw_mc else None,
        "context_tokens_used": composer.get("contextTokensUsed"),
        "context_token_limit": composer.get("contextTokenLimit"),
        "context_usage_percent": composer.get("contextUsagePercent"),
    }
    return meta, messages

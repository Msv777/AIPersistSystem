"""Local full-text recall over 02_storage — no server, no binary, no cache DB to babysit.

Replaces the Meilisearch-based AIrecall. Architecture copies the old
chat-history-recall skill (SQLite FTS5, unicode61, one unified table ranked
by kind) almost verbatim — that design was already proven faster and more
complete than the Meilisearch rewrite. The only real change is the source:
instead of reading Cursor's live vscdb, this reads the already-exported
02_storage/sessions/**/*.jsonl archive directly, so results work for every
collector (Cursor, Claude, Codex, ...) that writes that same JSONL shape.

Why SQLite FTS5 and not another GitHub project: it ships with Python's
stdlib (zero extra dependency, zero maintenance, nothing to update), and it
is the same mature full-text engine the old recall already validated. A
dedicated server (Meilisearch, Typesense, ...) buys ranking features this
use case does not need, at the cost of a background process, an HTTP
round-trip, and hours-long batch indexing. Reusing a stdlib engine is the
smaller-is-better choice under this workspace's own "low maintenance /
reuse mature solutions" rule.

Key differences from the old recall:
  - Source is 02_storage JSONL, not the live Cursor vscdb. Works across
    machines and across every collector, not just this computer's Cursor.
  - No text length cap when indexing. "context" re-reads the archive file
    directly, so expansion is always the full original text, never a
    truncated fragment.
  - Title is indexed as its own doc row (kind='title', boosted to the top)
    so a session can be found by name, not just by body text.
  - Branch rows (isSidechain / cursorBranch — edited-then-resubmitted or
    forked history, see 01_collector/common/cursor_jsonl.py) are still
    searched by default, but ranked after the main line and labelled
    "branch": true in output, so they do not crowd out current information
    without hiding the rare cases where only a dropped branch has the
    answer.

Incremental rebuild: index file mtime+size are tracked per source file; an
unchanged file is skipped, a changed file has its old rows deleted and is
re-parsed whole (files are small — a handful of MB at most — so this is
cheap and far simpler than tracking append offsets across possible
rewrites).

Commands:
  python airecall.py build [--rebuild]
  python airecall.py search <keywords...> [--project P] [--since D] [--until D]
                            [--main-only] [--limit N] [--format md|json]
  python airecall.py context --session ID --seq N [--window N]
  python airecall.py list-conv [--keyword K] [--limit N]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
sys.path.insert(0, str(REPO / "01_collector"))
from common.archive_shards import iter_lines, is_continuation, fingerprint

SESSIONS = REPO / "02_storage" / "sessions"
INDEX_PATH = ROOT / "data" / "index.sqlite"
MONTH = re.compile(r"^\d{4}-\d{2}$")
FTS_SPECIAL = re.compile(r'["():*^]')
BULK_REBUILD_THRESHOLD = 100


def _stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")


# --------------------------------------------------------------------------- schema

def open_index(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS conv (
            conv_id      TEXT PRIMARY KEY,
            file         TEXT NOT NULL,
            source       TEXT,
            machine      TEXT,
            project      TEXT,
            title        TEXT,
            created_at   INTEGER,
            last_at      INTEGER,
            bubble_count INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_conv_file ON conv(file);
        CREATE INDEX IF NOT EXISTS idx_conv_last ON conv(last_at);
        CREATE INDEX IF NOT EXISTS idx_conv_project ON conv(project);

        CREATE VIRTUAL TABLE IF NOT EXISTS doc USING fts5(
            conv_id   UNINDEXED,
            file      UNINDEXED,
            seq       UNINDEXED,
            role      UNINDEXED,
            kind      UNINDEXED,
            ts        UNINDEXED,
            branch    UNINDEXED,
            text,
            tokenize='unicode61 remove_diacritics 0'
        );

        CREATE TABLE IF NOT EXISTS indexed_file (
            file     TEXT PRIMARY KEY,
            mtime    REAL,
            size     INTEGER
        );
        """
    )
    return con


# --------------------------------------------------------------------------- parsing helpers

def parse_meta(path: Path) -> Optional[tuple[str, str, str]]:
    """(source, machine, project) from the archive path, same layout rule as before."""
    try:
        relative = path.relative_to(SESSIONS)
    except ValueError:
        return None
    parts = relative.parts
    if len(parts) < 2:
        return None
    source, machine = parts[0], parts[1]
    project_parts = []
    for part in parts[2:-1]:
        if MONTH.match(part):
            break
        project_parts.append(part)
    project = "/".join(project_parts) if project_parts else (parts[2] if len(parts) > 2 else "")
    return source, machine, project


def stamp_ms(value: str) -> int:
    text = (value or "").strip()
    if not text:
        return 0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        return 0


def block_kind_text(block: dict) -> tuple[str, str]:
    """(kind, text) for one content block. Empty kind means skip (no text, e.g. image)."""
    t = block.get("type") or ""
    if t == "text":
        return "text", str(block.get("text") or "")
    if t == "thinking":
        return "think", str(block.get("thinking") or "")
    if t == "tool_use":
        name = str(block.get("name") or "tool")
        raw = block.get("input")
        body = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        return f"tool:{name}", body
    if t == "tool_result":
        raw = block.get("content")
        body = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        if block.get("is_error"):
            body = "[ERROR] " + body
        return "tool_result", body
    if t == "command":
        return "command", str(block.get("content") or "")
    return "", ""


def kind_rank_sql(column: str = "kind", role_column: str = "role") -> str:
    """CASE expression ranking kinds the way the old recall preferred."""
    return (
        f"CASE WHEN {column}='title' THEN 0"
        f" WHEN {role_column}='user' AND {column}='text' THEN 1"
        f" WHEN {role_column}='assistant' AND {column}='text' THEN 2"
        f" WHEN {column} LIKE 'tool:%' OR {column}='tool_result' OR {column}='command' THEN 3"
        f" WHEN {column}='think' THEN 4"
        f" ELSE 5 END"
    )


def iter_session_files():
    if not SESSIONS.is_dir():
        return
    for path in SESSIONS.rglob("*.jsonl"):
        if not is_continuation(path):
            yield path


def parse_file(path: Path, *, text_since: int | None = None) -> tuple[Optional[dict], list[dict]]:
    """Return (conv_row or None, doc_rows). Tolerates partial/garbled lines."""
    if text_since is not None:
        from user_input import generated_user_row, original_user_text
    meta = parse_meta(path)
    if meta is None:
        return None, []
    source, machine, project = meta
    conv_id = ""
    archive_id = ""
    title = ""
    created_at = 0
    last_at = 0
    bubble_count = 0
    docs: list[dict] = []
    try:
        lines = list(iter_lines(path))
    except OSError:
        return None, []
    for seq, raw in enumerate(lines, 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        bubble_count += 1
        if source == "antigravity" and row.get("subtype") == "antigravity_archive_metadata":
            metadata = row.get("antigravityArchive") or {}
            if metadata.get("schema") == 1:
                project = metadata.get("project") or project
                title = metadata.get("title") or title
                last_at = max(last_at, stamp_ms((metadata.get("nativeSummary") or {}).get("last_modified_time")))
        if (source == "claude" and row.get("subtype") == "claude_archive_metadata"
                and (row.get("claudeArchive") or {}).get("schema") in (1, 2)):
            archive_id = str(row.get("sessionId") or "")
        if source == "t3code" and row.get("subtype") == "t3code_archive_metadata":
            metadata = row.get("t3codeArchive") or {}
            if metadata.get("schema") in (1, 2):
                archive_id = str(row.get("sessionId") or archive_id)
                project = metadata.get("project") or project
                title = metadata.get("title") or title
                last_at = max(last_at, stamp_ms(str(metadata.get("updatedAt") or "")))
        # Forks and subagents inherit native sessionIds in their raw history.
        # The explicit archive identity remains stable across those records.
        conv_id = archive_id or str(row.get("sessionId") or conv_id)
        ts = stamp_ms(str(row.get("timestamp") or ""))
        if ts:
            created_at = created_at or ts
            last_at = max(last_at, ts)
        role = str(row.get("type") or "")
        branch = 1 if (row.get("isSidechain") or row.get("cursorBranch")) else 0
        content = ((row.get("message") or {}).get("content")) or []
        if text_since is not None and role == "user":
            if generated_user_row(source, row):
                continue
            if source == "cursor" and "cursorUserInput" in row:
                content = row["cursorUserInput"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            content = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if text_since is not None and role != "system" and (
                    role not in {"user", "assistant"} or ts < text_since or block.get("type") != "text"):
                continue
            kind, text = block_kind_text(block)
            if text_since is not None and role == "user" and kind == "text":
                text = original_user_text(source, text)
            if not kind or not text.strip():
                continue
            if kind == "meta" or role == "system":
                kind = "title"
                if not title:
                    first_line = text.strip().splitlines()[0] if text.strip() else ""
                    first_line = re.sub(r"^标题[：:]\s*", "", first_line)
                    title = first_line[:300]
            if text_since is not None and kind != "text":
                continue
            docs.append({"seq": seq, "role": role, "kind": kind, "ts": ts, "branch": branch, "text": text})
    if not conv_id:
        return None, []
    if not title:
        # Fall back to the filename stem (export writes "<title>_<id8>.jsonl").
        title = re.sub(r"_[0-9a-fA-F]{6,8}$", "", path.stem).replace("_", " ")
    conv = {
        "conv_id": conv_id,
        "file": str(path.relative_to(SESSIONS)),
        "source": source,
        "machine": machine,
        "project": project,
        "title": title,
        "created_at": created_at,
        "last_at": last_at,
        "bubble_count": bubble_count,
    }
    return conv, docs


# --------------------------------------------------------------------------- build

def _wipe_index(con: sqlite3.Connection, path: Path) -> sqlite3.Connection:
    """Drop the SQLite index files to reclaim space, falling back to DELETE if locked."""
    con.close()
    clean = False
    try:
        if path.exists():
            path.unlink()
        if not path.exists():
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(path) + suffix)
                if sidecar.exists():
                    sidecar.unlink()
            clean = not any(Path(str(path) + s).exists() for s in ("-wal", "-shm"))
    except OSError:
        clean = False
    fresh = open_index(path)
    if not clean:
        fresh.executescript("DELETE FROM doc; DELETE FROM conv; DELETE FROM indexed_file;")
        fresh.commit()
    return fresh


def build(rebuild: bool) -> None:
    con = open_index(INDEX_PATH)
    if rebuild:
        con = _wipe_index(con, INDEX_PATH)

    known = {row[0]: (row[1], row[2]) for row in con.execute("SELECT file, mtime, size FROM indexed_file")}
    n_changed = n_docs = n_conv = 0
    t0 = time.time()

    entries: list[tuple[Path, str, float, int]] = []
    for path in iter_session_files():
        rel = str(path.relative_to(SESSIONS))
        try:
            file_mtime, file_size = fingerprint(path)
        except OSError:
            continue
        entries.append((path, rel, file_mtime, file_size))

    n_files = len(entries)
    current_files = {rel for _, rel, _, _ in entries}
    removed = set(known) - current_files
    n_removed = len(removed)
    changed = [item for item in entries if known.get(item[1]) != (item[2], item[3])]
    modified_known = [rel for _, rel, _, _ in changed if rel in known]

    # file and conv_id are UNINDEXED in FTS5, so per-file DELETE scans the whole doc table.
    # Wipe and rebuild when many tracked files changed or any file was removed.
    bulk_wipe = (not rebuild) and (bool(removed) or len(modified_known) >= BULK_REBUILD_THRESHOLD)
    if bulk_wipe:
        reason = f"removed={n_removed}" if removed else f"modified={len(modified_known)}"
        print(f"rebuilding full index ({reason})", flush=True)
        con = _wipe_index(con, INDEX_PATH)
        known = {}
        changed = entries
        modified_known = []
    elif modified_known:
        con.execute("CREATE TEMP TABLE IF NOT EXISTS _drop_conv (conv_id TEXT PRIMARY KEY)")
        con.execute("DELETE FROM _drop_conv")
        for rel in modified_known:
            old = con.execute("SELECT conv_id FROM conv WHERE file=?", (rel,)).fetchone()
            if old:
                con.execute("INSERT OR IGNORE INTO _drop_conv VALUES (?)", (old[0],))
            con.execute("DELETE FROM conv WHERE file=?", (rel,))
            con.execute("DELETE FROM indexed_file WHERE file=?", (rel,))
        if con.execute("SELECT 1 FROM _drop_conv LIMIT 1").fetchone() is not None:
            con.execute("DELETE FROM doc WHERE conv_id IN (SELECT conv_id FROM _drop_conv)")
        con.execute("DROP TABLE _drop_conv")
        con.commit()

    for path, rel, file_mtime, file_size in changed:
        n_changed += 1
        conv, docs = parse_file(path)
        if conv is None:
            con.execute(
                "INSERT INTO indexed_file VALUES (?,?,?) ON CONFLICT(file) DO UPDATE SET mtime=excluded.mtime, size=excluded.size",
                (rel, file_mtime, file_size),
            )
            continue
        con.execute(
            "INSERT OR REPLACE INTO conv VALUES (?,?,?,?,?,?,?,?,?)",
            (
                conv["conv_id"], conv["file"], conv["source"], conv["machine"], conv["project"],
                conv["title"], conv["created_at"], conv["last_at"], conv["bubble_count"],
            ),
        )
        n_conv += 1
        if conv["title"]:
            con.execute(
                "INSERT INTO doc VALUES (?,?,?,?,?,?,?,?)",
                (conv["conv_id"], rel, 0, "meta", "title", conv["created_at"], 0, conv["title"]),
            )
            n_docs += 1
        if docs:
            con.executemany(
                "INSERT INTO doc VALUES (?,?,?,?,?,?,?,?)",
                [
                    (conv["conv_id"], rel, doc["seq"], doc["role"], doc["kind"], doc["ts"], doc["branch"], doc["text"])
                    for doc in docs
                ],
            )
            n_docs += len(docs)
        con.execute(
            "INSERT INTO indexed_file VALUES (?,?,?) ON CONFLICT(file) DO UPDATE SET mtime=excluded.mtime, size=excluded.size",
            (rel, file_mtime, file_size),
        )
        if n_changed % 500 == 0:
            con.commit()
            print(f"...{n_changed} files re-parsed, {n_docs} doc rows so far", flush=True)

    con.commit()
    if n_changed > 0 or rebuild or bulk_wipe:
        con.execute("INSERT INTO doc(doc) VALUES('optimize')")
        con.commit()
    con.close()
    print(json.dumps({
        "files_scanned": n_files, "files_reparsed": n_changed, "files_removed": n_removed,
        "conversations": n_conv, "doc_rows": n_docs, "seconds": round(time.time() - t0, 1),
        "index": str(INDEX_PATH),
    }, ensure_ascii=False))


# --------------------------------------------------------------------------- search

def fts_escape(token: str) -> str:
    if FTS_SPECIAL.search(token) or " " in token:
        return '"' + token.replace('"', '""') + '"'
    return token


def build_match(keywords: list[str], op: str) -> str:
    parts = [fts_escape(k) for k in keywords if k]
    return (" OR " if op == "OR" else " ").join(parts)


def fmt_ts(ms: int) -> str:
    if not ms:
        return "?"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def run_search(con, match_expr: str, project: str, since_ms: int, until_ms: int,
                limit: int, main_only: bool) -> list[dict]:
    """Branches (edited-and-superseded or forked-in history, see
    01_collector/common/cursor_jsonl.py) are searched by default — a few of them
    hold information nowhere else in the archive — but always rank behind the
    main line at the same priority. Pass main_only=True to drop them entirely."""
    where = ["doc MATCH ?"]
    params: list = [match_expr]
    if project:
        where.append("conv_id IN (SELECT conv_id FROM conv WHERE project LIKE ?)")
        params.append(f"%{project}%")
    if since_ms:
        where.append("ts >= ?")
        params.append(since_ms)
    if until_ms:
        where.append("ts <= ?")
        params.append(until_ms)
    if main_only:
        where.append("branch = 0")
    rank = kind_rank_sql()
    sql = (
        f"SELECT conv_id, file, seq, role, kind, ts, branch, "
        f"snippet(doc, 7, '⟦', '⟧', '…', 20) "
        f"FROM doc WHERE {' AND '.join(where)} "
        f"ORDER BY {rank} ASC, branch ASC, ts DESC LIMIT ?"
    )
    params.append(limit)
    rows = con.execute(sql, params).fetchall()
    out = []
    for conv_id, file, seq, role, kind, ts, branch, snippet in rows:
        out.append({
            "session": conv_id, "file": file, "seq": seq, "role": role, "kind": kind,
            "ts": ts, "when": fmt_ts(ts), "branch": bool(branch), "snippet": snippet,
        })
    return out


def conv_info(con, conv_id: str) -> Optional[dict]:
    row = con.execute(
        "SELECT source, machine, project, title, file, created_at, last_at, bubble_count FROM conv WHERE conv_id=?",
        (conv_id,),
    ).fetchone()
    if not row:
        return None
    keys = ("source", "machine", "project", "title", "file", "created_at", "last_at", "bubble_count")
    return dict(zip(keys, row))


def cmd_search(args) -> None:
    if not Path(INDEX_PATH).is_file():
        print("ERR: 索引不存在，先运行 `python airecall.py build`", file=sys.stderr)
        raise SystemExit(2)
    con = sqlite3.connect(f"file:{INDEX_PATH}?mode=ro", uri=True, timeout=30)
    since_ms = int(datetime.fromisoformat(args.since).timestamp() * 1000) if args.since else 0
    until_ms = int(datetime.fromisoformat(args.until).timestamp() * 1000) if args.until else 0
    t0 = time.time()
    expr = build_match(args.keywords, "AND")
    hits = run_search(con, expr, args.project, since_ms, until_ms, args.limit, args.main_only)
    used_op = "AND"
    if not hits and len(args.keywords) > 1:
        expr = build_match(args.keywords, "OR")
        hits = run_search(con, expr, args.project, since_ms, until_ms, args.limit, args.main_only)
        used_op = "OR (fallback)"
    elapsed_ms = (time.time() - t0) * 1000
    for h in hits:
        info = conv_info(con, h["session"])
        h["title"] = info["title"] if info else ""
        h["project"] = info["project"] if info else ""
        h["source"] = info["source"] if info else ""
        h["machine"] = info["machine"] if info else ""
    con.close()
    if args.format == "json":
        print(json.dumps({"query": args.keywords, "op": used_op, "elapsed_ms": round(elapsed_ms, 1), "hits": hits},
                          ensure_ascii=False, indent=2))
        return
    print(f"# query: {' '.join(args.keywords)}  (op: {used_op}, {elapsed_ms:.1f} ms, {len(hits)} hits)")
    print()
    for h in hits:
        tag = " [branch]" if h["branch"] else ""
        print(f"## {h['role']}/{h['kind']}{tag}  session={h['session']}  seq={h['seq']}  {h['when']}")
        print(f"- title: {h['title']}")
        print(f"- project: {h['project']}  ({h['source']}/{h['machine']})")
        print(f"- snippet: {h['snippet']}")
        print(f"- context: python airecall.py context --session {h['session']} --seq {h['seq']} --window 8")
        print()


def cmd_context(args) -> None:
    con = sqlite3.connect(f"file:{INDEX_PATH}?mode=ro", uri=True, timeout=30)
    info = conv_info(con, args.session)
    con.close()
    if not info:
        print(f"ERR: session 不在索引里：{args.session}", file=sys.stderr)
        raise SystemExit(2)
    path = SESSIONS / info["file"]
    lo, hi = max(1, args.seq - args.window), args.seq + args.window
    rows = []
    for seq, raw in enumerate(iter_lines(path), 1):
        if seq < lo:
            continue
        if seq > hi:
            break
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        rows.append((seq, row))
    print(json.dumps({
        "session": args.session, "seq": args.seq, "title": info["title"], "file": info["file"],
        "rows": [{"seq": seq, **row} for seq, row in rows],
    }, ensure_ascii=False, indent=2))


def cmd_list_conv(args) -> None:
    con = sqlite3.connect(f"file:{INDEX_PATH}?mode=ro", uri=True, timeout=30)
    if args.keyword:
        rows = con.execute(
            "SELECT conv_id, source, machine, project, title, last_at, bubble_count FROM conv "
            "WHERE title LIKE ? OR project LIKE ? ORDER BY last_at DESC LIMIT ?",
            (f"%{args.keyword}%", f"%{args.keyword}%", args.limit),
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT conv_id, source, machine, project, title, last_at, bubble_count FROM conv "
            "ORDER BY last_at DESC LIMIT ?", (args.limit,),
        ).fetchall()
    con.close()
    print(f'{"session":<10}  {"last_at":<20}  {"#":<5}  project / title')
    print("-" * 120)
    for conv_id, source, machine, project, title, last_at, n in rows:
        print(f"{conv_id[:8]}…  {fmt_ts(last_at):<20}  {n or 0:<5}  {project} :: {title}")


def main() -> None:
    _stdout()
    parser = argparse.ArgumentParser(description="查询 02_storage 的本机 SQLite FTS5 索引")
    sub = parser.add_subparsers(dest="cmd", required=True)

    build_cmd = sub.add_parser("build", help="增量重建索引（默认），--rebuild 全量")
    build_cmd.add_argument("--rebuild", action="store_true")

    search_cmd = sub.add_parser("search")
    search_cmd.add_argument("keywords", nargs="+")
    search_cmd.add_argument("--project", default="")
    search_cmd.add_argument("--since")
    search_cmd.add_argument("--until")
    search_cmd.add_argument("--limit", type=int, default=15)
    search_cmd.add_argument("--main-only", action="store_true", help="排除已回退的改写分支/fork 历史（默认会搜，只是排在主线后面）")
    search_cmd.add_argument("--format", choices=("md", "json"), default="md")

    context_cmd = sub.add_parser("context")
    context_cmd.add_argument("--session", required=True)
    context_cmd.add_argument("--seq", type=int, required=True)
    context_cmd.add_argument("--window", type=int, default=8)

    list_cmd = sub.add_parser("list-conv")
    list_cmd.add_argument("--keyword", default="")
    list_cmd.add_argument("--limit", type=int, default=30)

    args = parser.parse_args()
    if args.cmd == "build":
        build(args.rebuild)
    elif args.cmd == "search":
        cmd_search(args)
    elif args.cmd == "context":
        cmd_context(args)
    elif args.cmd == "list-conv":
        cmd_list_conv(args)


if __name__ == "__main__":
    main()

"""Discover and safely snapshot T3 Code statev2.sqlite, attachments, and Antigravity sidecars."""

from __future__ import annotations

from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import unquote, urlsplit


SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,160}\Z")
DRIVE_PREFIX = re.compile(r"^/([A-Za-z]:[/\\])")
RETRY_DELAYS = (0.1, 0.25, 0.5)
CORE_TABLES = (
    "orchestration_v2_projection_threads",
    "orchestration_v2_projection_turn_items",
    "orchestration_v2_projection_messages",
    "orchestration_v2_projection_runs",
    "orchestration_v2_projection_provider_threads",
    "projection_projects",
)


def t3code_home() -> Path:
    return Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")


def state_db_path(home: Path) -> Path:
    return home / "userdata" / "statev2.sqlite"


def read_t3code_version(home: Path) -> str | None:
    version_file = home / "userdata" / "desktop-last-started-version"
    try:
        if version_file.is_file():
            value = version_file.read_text(encoding="utf-8", errors="replace").strip()
            return value or None
    except OSError:
        return None
    return None


def open_readonly_sqlite(db_path: Path, *, timeout: float = 2.0) -> sqlite3.Connection:
    con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
    con.execute("PRAGMA query_only = ON")
    con.row_factory = sqlite3.Row
    return con


def read_schema_migration(db: sqlite3.Connection) -> dict:
    try:
        row = db.execute(
            "SELECT migration_id, name, created_at FROM effect_sql_migrations ORDER BY migration_id DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error as error:
        return {"id": None, "name": None, "createdAt": None, "error": str(error)}
    if not row:
        return {"id": None, "name": None, "createdAt": None}
    return {"id": row[0], "name": row[1], "createdAt": row[2]}


def _run_quick_query(db_path: Path, reader, *, error_context: str):
    last_error: Exception | None = None
    for attempt in range(len(RETRY_DELAYS)):
        try:
            with closing(open_readonly_sqlite(db_path, timeout=2.0)) as db:
                return reader(db)
        except sqlite3.OperationalError as error:
            last_error = error
            if attempt + 1 < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
    raise sqlite3.OperationalError(f"Failed to read T3 Code {error_context}: {last_error}")


def quick_thread_index(db_path: Path) -> dict[str, dict]:
    """Read only thread_id + updated_at metadata briefly to avoid pinning WAL."""
    def _read(db: sqlite3.Connection) -> dict[str, dict]:
        rows = db.execute(
            "SELECT thread_id, project_id, title, updated_at, archived_at, deleted_at "
            "FROM orchestration_v2_projection_threads"
        ).fetchall()
        return {str(row["thread_id"]): dict(row) for row in rows}

    return _run_quick_query(db_path, _read, error_context="thread index")


def quick_scheduled_tasks_signature(db_path: Path) -> list[dict] | None:
    """Read lightweight non-secret scheduled_tasks fields briefly, or None if table is absent."""
    def _read(db: sqlite3.Connection) -> list[dict] | None:
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='scheduled_tasks'"
        ).fetchone()
        if exists is None:
            return None
        rows = db.execute(
            "SELECT task_id, updated_at, enabled, run_count, last_run_at, "
            "last_run_status, next_run_at, thread_id, thread_mode "
            "FROM scheduled_tasks ORDER BY task_id"
        ).fetchall()
        return [dict(row) for row in rows]

    return _run_quick_query(db_path, _read, error_context="scheduled tasks")


def backup_state_db(db_path: Path, dest: Path, retries: int = 3) -> Path:
    """Copy statev2.sqlite + WAL consistently using SQLite Online Backup API."""
    if not db_path.is_file():
        raise FileNotFoundError(f"T3 Code database does not exist: {db_path}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    delays = RETRY_DELAYS[: max(1, retries)]
    last_error: Exception | None = None
    for attempt, delay in enumerate(delays):
        if dest.exists():
            dest.unlink()
        src = None
        dst = None
        try:
            src = open_readonly_sqlite(db_path, timeout=5.0)
            dst = sqlite3.connect(str(dest))
            src.backup(dst, pages=512, sleep=0.005)
            dst.commit()
            break
        except sqlite3.Error as error:
            last_error = error
            if dest.exists():
                try:
                    dest.unlink()
                except OSError:
                    pass
            if isinstance(error, sqlite3.OperationalError) and attempt + 1 < len(delays):
                time.sleep(delay)
                continue
            raise ValueError(f"T3 Code database backup failed: {error}") from error
        finally:
            if dst is not None:
                dst.close()
            if src is not None:
                src.close()
    else:
        raise ValueError(f"T3 Code database backup failed: {last_error}")

    with closing(open_readonly_sqlite(dest, timeout=5.0)) as verify:
        existing = {
            row[0]
            for row in verify.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        }
        missing = [table for table in CORE_TABLES if table not in existing]
        if missing:
            raise ValueError(f"T3 Code database missing core tables: {', '.join(missing)}")
        for table in CORE_TABLES:
            verify.execute(f'SELECT count(*) FROM "{table}"').fetchone()
    return dest


def index_attachments(home: Path) -> dict[str, Path]:
    """Map attachment id/stem/filename -> physical path under userdata/attachments."""
    att_dir = home / "userdata" / "attachments"
    if not att_dir.is_dir():
        return {}
    att_root = att_dir.resolve()
    mapping: dict[str, Path] = {}
    for entry in sorted(att_dir.iterdir()):
        if not entry.is_file():
            continue
        resolved = entry.resolve()
        if not resolved.is_relative_to(att_root):
            continue
        mapping[entry.name] = resolved
        mapping.setdefault(entry.stem, resolved)
    return mapping


def resolve_attachment_file(
    home: Path,
    attachment_id: str,
    index: dict[str, Path] | None = None,
) -> Path | None:
    if not isinstance(attachment_id, str) or not SAFE_ID.fullmatch(attachment_id):
        return None
    mapping = index if index is not None else index_attachments(home)
    if attachment_id in mapping:
        return mapping[attachment_id]
    prefix = f"{attachment_id}-"
    for name, path in mapping.items():
        if name.startswith(prefix):
            return path
    return None


def discover_antigravity_acp_roots(home: Path) -> dict[str, Path]:
    base = home / "userdata" / "providers" / "antigravity"
    if not base.is_dir():
        return {}
    roots: dict[str, Path] = {}
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        acp = entry / "antigravity-acp"
        if acp.is_dir():
            roots[entry.name] = acp
    return roots


def find_antigravity_conv_db(
    home: Path,
    provider_instance_id: str | None,
    native_conv_id: str,
    acp_roots: dict[str, Path] | None = None,
) -> tuple[Path | None, Path | None]:
    if not isinstance(native_conv_id, str) or not SAFE_ID.fullmatch(native_conv_id):
        return None, None
    roots = acp_roots if acp_roots is not None else discover_antigravity_acp_roots(home)
    if not roots:
        return None, None
    candidates: list[Path] = []
    if isinstance(provider_instance_id, str) and provider_instance_id:
        inst_hash = hashlib.sha256(provider_instance_id.encode("utf-8")).hexdigest()
        if inst_hash in roots:
            candidates.append(roots[inst_hash])
    for key in sorted(roots):
        acp = roots[key]
        if acp not in candidates:
            candidates.append(acp)
    for acp in candidates:
        db = acp / "conversations" / f"{native_conv_id}.db"
        if db.is_file():
            return acp, db
    return None, None


def parse_antigravity_output_path(home: Path, raw_path: str) -> tuple[bool, Path | None]:
    """Check whether raw_path targets a providers/antigravity output.txt, and return it if present."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False, None
    text = raw_path.strip()
    if text.startswith("file:"):
        parsed = urlsplit(text)
        if parsed.netloc not in ("", "localhost"):
            return False, None
        text = unquote(parsed.path)
    elif "://" in text or text.startswith("data:"):
        return False, None
    if os.name == "nt":
        match = DRIVE_PREFIX.match(text)
        if match:
            text = text[1:]
    base = home / "userdata" / "providers" / "antigravity"
    if not base.is_dir():
        return False, None
    try:
        ag_base = base.resolve()
        ag_abs = Path(os.path.abspath(base))
        candidate_abs = Path(os.path.abspath(text))
        candidate = Path(text).resolve()
    except OSError:
        return False, None
    in_scope = candidate.is_relative_to(ag_base) or candidate_abs.is_relative_to(ag_abs)
    if not in_scope or candidate_abs.name != "output.txt":
        return False, None
    if not candidate.is_file():
        return True, None
    return True, candidate


def resolve_antigravity_output_file(home: Path, raw_path: str) -> Path | None:
    in_scope, candidate = parse_antigravity_output_path(home, raw_path)
    return candidate if in_scope else None

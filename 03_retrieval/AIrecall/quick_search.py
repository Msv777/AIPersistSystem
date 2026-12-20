"""Recent plain-text search for the Windows quick-search window."""

import argparse
from bisect import bisect_right
import calendar
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import zip_longest
from pathlib import Path
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from typing import NamedTuple

from airecall import (
    INDEX_PATH, REPO, SESSIONS,
    block_kind_text, fingerprint, fts_escape, iter_lines, iter_session_files,
    parse_file, parse_meta, stamp_ms,
)
from common.antigravity_sources import antigravity_home
from common.archive_shards import is_continuation
from common.collector_lock import CollectorBusy, collector_lock
from common.t3code_sources import state_db_path, t3code_home
from user_input import generated_user_row, original_user_text


CACHE = INDEX_PATH.with_name("quick-search.sqlite")
REFRESH_LOG = INDEX_PATH.with_name("adias-refresh.log")
_LOG_LOCK = threading.Lock()
DAY = 86400
ROLES = {"user", "assistant"}
CACHE_VERSION = 2
QUERY_TOKEN = re.compile(
    r'(!?)([^\s"&|:：]+)[:：]"((?:[^"]|"")*)"'
    r'|(!?)"((?:[^"]|"")*)"'
    r'|([&|])'
    r'|([^\s"&|]+)'
    r'|(")'
)
CHINESE_WORD = re.compile(r"[\u3400-\u9fff]+")
_FIELD_ALIASES = {
    "machine": "machine",
    "机器": "machine",
    "title": "title",
    "标题": "title",
    "project": "project",
    "项目": "project",
    "工程": "project",
    "date": "date",
    "日期": "date",
}
_CHIP_LABELS = {
    "machine": "机器",
    "title": "标题",
    "project": "项目",
}
_RELATIVE_DATE = re.compile(r"^(\d+)\s*(d|天|w|周|m|月|y|年)$", re.IGNORECASE)


class QueryTerm(NamedTuple):
    text: str
    negated: bool = False
    wildcard: bool = False
    field: str = "body"
    raw_value: str = ""
    date_range: tuple | None = None


class ParsedQuery(NamedTuple):
    groups: list
    has_date: bool
    date_since_ms: int | None
    date_until_ms: int | None
    date_label: str | None
    date_detail: str | None
    filter_chips: list


def _core_pattern(term):
    return term.text.strip("*") if term.wildcard else term.text


def _has_inner_wildcard(term):
    return term.wildcard and "*" in term.text.strip("*")


def _wildcard_parts(pattern):
    return tuple(part for part in pattern.strip("*").split("*") if part)


@lru_cache(maxsize=256)
def _wildcard_regex(core_pattern):
    parts = [f"({re.escape(part)})" for part in core_pattern.split("*") if part]
    return re.compile(r"[^\r\n]*?".join(parts))


def _wildcard_match(folded_text, core_pattern):
    if not folded_text or not core_pattern:
        return 0
    return 1 if _wildcard_regex(core_pattern).search(folded_text) else 0


def refresh_log_path(cache=None):
    return Path(cache).with_name("adias-refresh.log") if cache is not None else REFRESH_LOG


def open_cache(path):
    con = sqlite3.connect(path, timeout=2)
    con.row_factory = sqlite3.Row
    con.create_function("casefold", 1, str.casefold, deterministic=True)
    con.create_function("archive_name", 1, lambda path: path.rpartition("/")[2].casefold(), deterministic=True)
    con.create_function("wildcard_match", 2, _wildcard_match, deterministic=True)
    return con


def init_cache(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(open_cache(path)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
            CREATE TABLE IF NOT EXISTS archive (
                file TEXT PRIMARY KEY, mtime REAL NOT NULL, size INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS last_collection (source TEXT PRIMARY KEY, started INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS message (
                file TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL,
                ts INTEGER NOT NULL, body TEXT NOT NULL, folded TEXT NOT NULL,
                source TEXT, machine TEXT, project TEXT, title TEXT,
                PRIMARY KEY (file, seq)
            );
            CREATE INDEX IF NOT EXISTS message_recent ON message(role, ts DESC, file, seq);
        """)
        if con.execute("PRAGMA user_version").fetchone()[0] < CACHE_VERSION:
            with con:
                con.execute("BEGIN IMMEDIATE")
                if con.execute("PRAGMA user_version").fetchone()[0] < CACHE_VERSION:
                    migrate_user_messages(con)
                    con.execute(f"PRAGMA user_version = {CACHE_VERSION}")


def migrate_user_messages(con):
    """Clean warm results immediately and reread archives for source-level flags."""
    rows = con.execute("SELECT file, seq, source, body FROM message WHERE role='user'").fetchall()
    for file, seq, source, body in rows:
        prompt = original_user_text(source, body)
        if not prompt:
            con.execute("DELETE FROM message WHERE file=? AND seq=?", (file, seq))
        elif prompt != body:
            con.execute("UPDATE message SET body=?, folded=? WHERE file=? AND seq=?",
                        (prompt, prompt.casefold(), file, seq))
    # Preserve the list of already known paths, even if the old FTS index is missing.
    con.execute("UPDATE archive SET size=-1")


def _parse_date_atom(token, today, tz):
    raw = token.strip()
    low = raw.casefold()
    if low in {"today", "今天"}:
        d0, d1 = today, today + timedelta(days=1)
        return _bounds_for_dates(d0, d1, tz, "今天", f"{d0:%Y-%m-%d}")
    if low in {"yesterday", "昨天"}:
        d0, d1 = today - timedelta(days=1), today
        return _bounds_for_dates(d0, d1, tz, "昨天", f"{d0:%Y-%m-%d}")

    norm = raw.replace("/", "-")
    if norm.isdigit() and len(norm) == 4:
        year = int(norm)
        if not 1970 <= year <= 2100:
            raise ValueError("date: 年份需在 1970 到 2100 之间")
        return _bounds_for_dates(date(year, 1, 1), date(year + 1, 1, 1), tz, f"{year:04d}", f"{year:04d}全年")
    if norm.isdigit() and len(norm) in (6, 8):
        year = (2000 + int(norm[:2])) if len(norm) == 6 else int(norm[:4])
        off = 2 if len(norm) == 6 else 4
        try:
            d0 = date(year, int(norm[off:off + 2]), int(norm[off + 2:off + 4]))
            return _bounds_for_dates(d0, d0 + timedelta(days=1), tz, f"{d0.year % 100:02d}/{d0.month:02d}/{d0.day:02d}", f"{d0:%Y-%m-%d}")
        except ValueError as err:
            raise ValueError(f"date: 无效日期「{token}」，支持 YYMMDD、YYYY-MM-DD、7d、today、A..B") from err

    parts = norm.split("-")
    try:
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            y_str, m_str, d_str = parts
            if len(y_str) == 4:
                year = int(y_str)
            elif len(y_str) == 2:
                year = 2000 + int(y_str)
            else:
                raise ValueError
            d0 = date(year, int(m_str), int(d_str))
            return _bounds_for_dates(d0, d0 + timedelta(days=1), tz, f"{d0.year % 100:02d}/{d0.month:02d}/{d0.day:02d}", f"{d0:%Y-%m-%d}")
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            a_str, b_str = parts
            a_val, b_val = int(a_str), int(b_str)
            if len(a_str) == 4:
                year, month = a_val, b_val
                d0 = date(year, month, 1)
                d1 = d0 + timedelta(days=calendar.monthrange(year, month)[1])
                return _bounds_for_dates(d0, d1, tz, f"{year % 100:02d}/{month:02d}", f"{year:04d}-{month:02d}")
            if len(a_str) <= 2 and len(b_str) <= 2:
                if a_val > 12:
                    year, month = 2000 + a_val, b_val
                    d0 = date(year, month, 1)
                    d1 = d0 + timedelta(days=calendar.monthrange(year, month)[1])
                    return _bounds_for_dates(d0, d1, tz, f"{year % 100:02d}/{month:02d}", f"{year:04d}-{month:02d}")
                d0 = date(today.year, a_val, b_val)
                return _bounds_for_dates(d0, d0 + timedelta(days=1), tz, f"{d0.year % 100:02d}/{d0.month:02d}/{d0.day:02d}", f"{d0:%Y-%m-%d}")
    except ValueError as err:
        raise ValueError(f"date: 无效日期「{token}」，支持 YYYY-MM-DD、YYYY-MM、YYYY、today、7d、A..B") from err
    raise ValueError(f"date: 无法识别「{token}」，支持 YYYY-MM-DD、YYYY-MM、YYYY、today、7d、A..B")


def _bounds_for_dates(d0, d1, tz, short_label, detail):
    s_dt = datetime(d0.year, d0.month, d0.day, 0, 0, 0, tzinfo=tz)
    e_dt = datetime(d1.year, d1.month, d1.day, 0, 0, 0, tzinfo=tz)
    return int(s_dt.timestamp() * 1000), int(e_dt.timestamp() * 1000), short_label, detail


def _parse_date_spec(raw, now_ms):
    spec = raw.strip()
    if not spec:
        raise ValueError("请在 date: 后输入日期，例如 2026-11-28、2026-11、7d、today")
    now_dt = datetime.fromtimestamp(now_ms / 1000.0).astimezone()
    tz = now_dt.tzinfo
    today = now_dt.date()

    rel = _RELATIVE_DATE.fullmatch(spec)
    if rel:
        num = int(rel.group(1))
        unit = rel.group(2).casefold()
        if num <= 0 or num > 10000:
            raise ValueError("date: 相对天数需在 1 到 10000 之间")
        mult = 1 if unit in {"d", "天"} else 7 if unit in {"w", "周"} else 30 if unit in {"m", "月"} else 365
        days = num * mult
        start_ms = max(0, now_ms - days * DAY * 1000)
        start_dt = datetime.fromtimestamp(start_ms / 1000.0).astimezone()
        short_label = f"近{days}天" if days <= 365 else f"{start_dt:%y/%m}->now"
        return start_ms, None, short_label, f"最近 {days} 天（自 {start_dt:%Y-%m-%d} 至今）"

    for sep in ("..", "->", "~"):
        if sep in spec:
            lhs, rhs = (part.strip() for part in spec.split(sep, 1))
            if not lhs and not rhs:
                raise ValueError("date: 请在范围分隔符两侧至少输入一端日期")
            if not lhs:
                _, e_ms, r_short, r_detail = _parse_date_atom(rhs, today, tz)
                return None, e_ms, f"->{r_short}", f"截止 {r_detail}"
            s_ms, _, l_short, l_detail = _parse_date_atom(lhs, today, tz)
            if not rhs or rhs.casefold() in {"now", "至今"}:
                return s_ms, None, f"{l_short}->now", f"自 {l_detail} 至今"
            _, e_ms, r_short, r_detail = _parse_date_atom(rhs, today, tz)
            if s_ms >= e_ms:
                raise ValueError("date: 结束日期不能早于开始日期")
            return s_ms, e_ms, f"{l_short}->{r_short}", f"{l_detail} 至 {r_detail}"

    if spec.startswith(">="):
        s_ms, _, short, detail = _parse_date_atom(spec[2:], today, tz)
        return s_ms, None, f"{short}->now", f"自 {detail} 至今"
    if spec.startswith("<="):
        _, e_ms, short, detail = _parse_date_atom(spec[2:], today, tz)
        return None, e_ms, f"->{short}", f"截止 {detail}"
    if spec.startswith(">"):
        _, e_ms, short, detail = _parse_date_atom(spec[1:], today, tz)
        return e_ms, None, f">{short}", f"{detail} 之后"
    if spec.startswith("<"):
        s_ms, _, short, detail = _parse_date_atom(spec[1:], today, tz)
        return None, s_ms, f"<{short}", f"{detail} 之前"

    return _parse_date_atom(spec, today, tz)


def _format_ms_short(ms, inclusive_end=False):
    adj = (ms - 1000) if inclusive_end and ms > 1000 else ms
    dt = datetime.fromtimestamp(adj / 1000.0).astimezone()
    return f"{dt.year % 100:02d}/{dt.month:02d}/{dt.day:02d}", f"{dt:%Y-%m-%d}"


def _build_query_meta(groups):
    chips = []
    seen_chips = set()
    has_date = False
    branch_ranges = []
    branch_labels = []
    branch_details = []

    for group in groups:
        for term in group:
            if term.field in _CHIP_LABELS:
                prefix = f"排除{_CHIP_LABELS[term.field]}" if term.negated else _CHIP_LABELS[term.field]
                label = f"{prefix}: {term.raw_value}"
                chip_key = (term.field, term.negated, term.raw_value.casefold())
                if chip_key not in seen_chips:
                    seen_chips.add(chip_key)
                    chips.append({"field": term.field, "label": label, "negated": term.negated})

        date_terms = [term for term in group if term.field == "date" and term.date_range is not None]
        if not date_terms:
            continue
        has_date = True
        pos_dates = [term for term in date_terms if not term.negated]
        neg_dates = [term for term in date_terms if term.negated]
        if pos_dates:
            lo = None
            hi = None
            for dt_term in pos_dates:
                ds, de, _, _ = dt_term.date_range
                if ds is not None:
                    lo = ds if lo is None else max(lo, ds)
                if de is not None:
                    hi = de if hi is None else min(hi, de)
            if lo is not None and hi is not None and lo >= hi:
                raise ValueError("date: 同一条件中的多个日期范围没有交集")
            branch_ranges.append((lo, hi))
            if len(pos_dates) == 1 and not neg_dates:
                _, _, short, detail = pos_dates[0].date_range
            else:
                if lo is not None and hi is not None:
                    ls, ld = _format_ms_short(lo)
                    rs, rd = _format_ms_short(hi, inclusive_end=True)
                    short, detail = (ls if ls == rs else f"{ls}->{rs}"), (ld if ld == rd else f"{ld} 至 {rd}")
                elif lo is not None:
                    ls, ld = _format_ms_short(lo)
                    short, detail = f"{ls}->now", f"自 {ld} 至今"
                else:
                    rs, rd = _format_ms_short(hi, inclusive_end=True)
                    short, detail = f"->{rs}", f"截止 {rd}"
                if neg_dates:
                    excl = ",".join(t.date_range[2] for t in neg_dates[:2])
                    short = f"{short} !{excl}"
                    detail = f"{detail}（排除 {excl}）"
            branch_labels.append(short)
            branch_details.append(detail)
        else:
            branch_ranges.append((None, None))
            first_neg = neg_dates[0].date_range
            short = f"!{first_neg[2]}"
            detail = f"排除 {first_neg[3]}"
            branch_labels.append(short)
            branch_details.append(detail)

    if not has_date:
        return ParsedQuery(groups, False, None, None, None, None, chips[:6])

    if len(branch_ranges) < len(groups):
        # Another OR branch has no date restriction -> overall query needs unbounded range envelope
        env_since, env_until = None, None
    else:
        env_since = None if any(lo is None for lo, _ in branch_ranges) else min(lo for lo, _ in branch_ranges)
        env_until = None if any(hi is None for _, hi in branch_ranges) else max(hi for _, hi in branch_ranges)

    uniq_labels = list(dict.fromkeys(branch_labels))
    uniq_details = list(dict.fromkeys(branch_details))
    date_label = " | ".join(uniq_labels[:2]) + (" | …" if len(uniq_labels) > 2 else "")
    date_detail = " 或 ".join(uniq_details[:2]) + (" 等" if len(uniq_details) > 2 else "")
    return ParsedQuery(groups, True, env_since, env_until, date_label, date_detail, chips[:6])


def _make_text_term(raw_val, *, negated, quoted, field):
    if quoted:
        text = raw_val.replace('""', '"')
        if not text:
            raise ValueError("引号内请输入关键词")
        return QueryTerm(text.casefold(), negated=negated, wildcard=False, field=field, raw_value=text)
    norm = re.sub(r"\*+", "*", raw_val)
    is_wc = "*" in norm
    if is_wc and not norm.strip("*"):
        raise ValueError("通配符 * 需要搭配关键词使用")
    return QueryTerm(norm.casefold(), negated=negated, wildcard=is_wc, field=field, raw_value=norm)


def parse_query(query, now=None):
    """Parse query text into OR groups of QueryTerm (body words, operators, metadata/date filters)."""
    now_ms = int(time.time() * 1000) if now is None else int(now)
    groups = [[]]
    need_term = False
    negate_next = False
    pending_join_star = False

    def ensure_no_join_star():
        if pending_join_star:
            raise ValueError("通配符 * 需要搭配关键词使用")

    for match in QUERY_TOKEN.finditer(query):
        f_bang, f_key, f_phrase, q_bang, q_phrase, symbol, word, bad_quote = match.groups()
        if bad_quote:
            raise ValueError("请补上引号")

        if f_key is not None:
            ensure_no_join_star()
            field = _FIELD_ALIASES.get(f_key.casefold())
            neg = bool(f_bang) or negate_next
            if f_bang and negate_next:
                raise ValueError("请在 ! 后输入要排除的关键词")
            val_text = f_phrase.replace('""', '"')
            if not val_text:
                raise ValueError("引号内请输入关键词")
            if field is None:
                term = QueryTerm(f"{f_key}:{val_text}".casefold(), negated=neg, wildcard=False)
            elif field == "date":
                dr = _parse_date_spec(val_text, now_ms)
                term = QueryTerm(val_text.casefold(), negated=neg, wildcard=False, field="date", raw_value=val_text, date_range=dr)
            else:
                term = _make_text_term(f_phrase, negated=neg, quoted=True, field=field)
            groups[-1].append(term)
            need_term = False
            negate_next = False
            continue

        if q_phrase is not None:
            ensure_no_join_star()
            neg = bool(q_bang) or negate_next
            if q_bang and negate_next:
                raise ValueError("请在 ! 后输入要排除的关键词")
            groups[-1].append(_make_text_term(q_phrase, negated=neg, quoted=True, field="body"))
            need_term = False
            negate_next = False
            continue

        if symbol or word in {"AND", "OR", "与", "或"}:
            ensure_no_join_star()
            if negate_next:
                raise ValueError("请在 ! 后输入要排除的关键词")
            if need_term or not groups[-1]:
                raise ValueError("请在运算符两侧输入关键词")
            if symbol == "|" or word in {"OR", "或"}:
                groups.append([])
            need_term = True
            continue

        if set(word) == {"*"}:
            if negate_next or need_term or not groups[-1] or pending_join_star:
                raise ValueError("通配符 * 需要搭配关键词使用")
            prev = groups[-1][-1]
            if prev.field != "body" or prev.negated:
                raise ValueError("通配符 * 需要搭配关键词使用")
            pending_join_star = True
            continue

        if word.startswith("!"):
            ensure_no_join_star()
            if negate_next:
                raise ValueError("请在 ! 后输入要排除的关键词")
            rest = word[1:]
            if not rest:
                negate_next = True
                need_term = True
                continue
            if rest.startswith("!"):
                raise ValueError("请在 ! 后输入要排除的关键词")
            neg = True
            word = rest
        else:
            neg = negate_next

        field = None
        val_part = None
        for sep_idx, ch in enumerate(word):
            if ch in (":", "：") and sep_idx > 0:
                candidate = _FIELD_ALIASES.get(word[:sep_idx].casefold())
                if candidate is not None:
                    field = candidate
                    val_part = word[sep_idx + 1:]
                break

        if field is not None:
            ensure_no_join_star()
            if not val_part:
                raise ValueError(f"请在 {word} 后输入筛选值")
            if field == "date":
                dr = _parse_date_spec(val_part, now_ms)
                groups[-1].append(QueryTerm(val_part.casefold(), negated=neg, wildcard=False, field="date", raw_value=val_part, date_range=dr))
            else:
                groups[-1].append(_make_text_term(val_part, negated=neg, quoted=False, field=field))
            need_term = False
            negate_next = False
            continue

        term = _make_text_term(word, negated=neg, quoted=False, field="body")
        if pending_join_star:
            if term.negated:
                raise ValueError("通配符 * 需要搭配关键词使用")
            prev = groups[-1][-1]
            combined = re.sub(r"\*+", "*", prev.text + "*" + term.text)
            groups[-1][-1] = QueryTerm(combined, negated=False, wildcard=True, field="body", raw_value=prev.raw_value + "*" + term.raw_value)
            pending_join_star = False
        else:
            groups[-1].append(term)
        need_term = False
        negate_next = False

    if pending_join_star:
        raise ValueError("通配符 * 需要搭配关键词使用")
    if negate_next:
        raise ValueError("请在 ! 后输入要排除的关键词")
    if need_term:
        raise ValueError("请在运算符后输入关键词")
    clean_groups = [group for group in groups if group]
    return _build_query_meta(clean_groups)


def terms(query, now=None):
    """Return OR groups of AND QueryTerms."""
    return parse_query(query, now=now).groups


def _sql_text_cond(col_expr, term, params, prefix):
    if _has_inner_wildcard(term):
        core = _core_pattern(term)
        parts = _wildcard_parts(core)
        sub_clauses = []
        for pidx, part in enumerate(parts):
            pname = f"{prefix}_p{pidx}"
            params[pname] = part
            sub_clauses.append(f"instr({col_expr}, :{pname}) > 0")
        pat_name = f"{prefix}_pat"
        params[pat_name] = core
        sub_clauses.append(f"wildcard_match({col_expr}, :{pat_name}) = 1")
        pos_sql = "(" + " AND ".join(sub_clauses) + ")"
        return f"NOT {pos_sql}" if term.negated else pos_sql
    params[prefix] = _core_pattern(term)
    op = "= 0" if term.negated else "> 0"
    return f"instr({col_expr}, :{prefix}) {op}"


def _row_matches_term(folded, machine_cf, title_cf, project_cf, ts, term):
    if term.field == "date":
        ds, de, _, _ = term.date_range
        hit = (ds is None or ts >= ds) and (de is None or ts < de)
        return (not hit) if term.negated else hit
    hay = (
        folded if term.field == "body"
        else machine_cf if term.field == "machine"
        else title_cf if term.field == "title"
        else project_cf
    )
    if _has_inner_wildcard(term):
        hit = bool(_wildcard_regex(_core_pattern(term)).search(hay))
    else:
        hit = _core_pattern(term) in hay
    return (not hit) if term.negated else hit


def _row_matches_groups(folded, machine_cf, title_cf, project_cf, ts, groups):
    return any(
        all(_row_matches_term(folded, machine_cf, title_cf, project_cf, ts, t) for t in group)
        for group in groups
    )


def ranked_predicate(groups, params):
    clauses = []
    scores = []
    has_score = False
    for index, group in enumerate(groups):
        term_clauses = []
        pos_body = []
        for number, term in enumerate(group):
            prefix = f"t_{index}_{number}"
            if term.field == "date":
                ds, de, _, _ = term.date_range
                d_parts = []
                if ds is not None:
                    lo_k = f"{prefix}_lo"
                    params[lo_k] = ds
                    d_parts.append(f"ts >= :{lo_k}")
                if de is not None:
                    hi_k = f"{prefix}_hi"
                    params[hi_k] = de
                    d_parts.append(f"ts < :{hi_k}")
                d_sql = "(" + " AND ".join(d_parts) + ")" if d_parts else "1=1"
                term_clauses.append(f"NOT {d_sql}" if term.negated else d_sql)
            elif term.field == "body":
                term_clauses.append(_sql_text_cond("folded", term, params, prefix))
                if not term.negated:
                    if _has_inner_wildcard(term):
                        pos_body.extend(_wildcard_parts(_core_pattern(term)))
                    else:
                        pos_body.append(_core_pattern(term))
            else:
                col = (
                    "casefold(coalesce(machine, ''))" if term.field == "machine"
                    else "casefold(coalesce(title, ''))" if term.field == "title"
                    else "casefold(coalesce(project, ''))"
                )
                term_clauses.append(_sql_text_cond(col, term, params, prefix))

        clause = " AND ".join(term_clauses)
        clauses.append(f"({clause})")

        if not pos_body:
            score = "0"
        else:
            has_score = True
            phrase = f"phrase_{index}"
            params[phrase] = " ".join(pos_body)
            phrase_match = f"instr(folded, :{phrase}) > 0"
            if len(pos_body) > 1 and all(CHINESE_WORD.fullmatch(tok) for tok in pos_body):
                compact = f"compact_{index}"
                params[compact] = "".join(pos_body)
                phrase_match += f" OR instr(folded, :{compact}) > 0"
            body_score = f"4 * ({phrase_match})" if len(pos_body) > 1 else "4"
            score = (f"{body_score} + 2 * (instr(casefold(coalesce(project, '')), :{phrase}) > 0) "
                     f"+ (instr(casefold(coalesce(title, '')), :{phrase}) > 0 "
                     f"OR instr(archive_name(file), :{phrase}) > 0)")
        scores.append(f"CASE WHEN {clause} THEN {score} ELSE 0 END" if len(groups) > 1 else score)
    where_sql = " AND (" + " OR ".join(clauses) + ")"
    if not has_score:
        return where_sql, ""
    # Only a matching OR branch contributes, using its best score.
    # Older SQLite versions limit functions to 127 arguments.
    if len(scores) > 127:
        scores = [f"max(0, {', '.join(scores[start:start + 126])})"
                  for start in range(0, len(scores), 126)]
    relevance = scores[0] if len(scores) == 1 else f"max({', '.join(scores)})"
    return where_sql, f"{relevance} DESC, "


def _char_width(ch):
    return 1.8 if ord(ch) > 127 else 1.0


def _visual_width_collapsed(text):
    total = 0.0
    in_space = False
    for ch in text:
        if ch.isspace():
            if not in_space:
                total += 1.0
                in_space = True
        else:
            in_space = False
            total += _char_width(ch)
    return total


def _active_terms(groups, folded, machine="", title="", project="", ts=0):
    machine_cf = (machine or "").casefold()
    title_cf = (title or "").casefold()
    project_cf = (project or "").casefold()
    found = {}
    for group in groups:
        if all(_row_matches_term(folded, machine_cf, title_cf, project_cf, ts, term) for term in group):
            for term in group:
                if term.field == "body" and not term.negated:
                    key = (term.text, term.wildcard)
                    if key not in found:
                        found[key] = term
    return sorted(found.values(), key=lambda t: (-len(_core_pattern(t)), t.text))


def _find_match_spans(body, folded, active_terms, per_term_cap=256):
    if not folded or not active_terms:
        return []
    same_len = len(folded) == len(body)
    orig_map = None if same_len else [
        idx for idx, ch in enumerate(body) for _ in range(len(ch.casefold()))
    ]
    if not same_len and len(orig_map) != len(folded):
        orig_map = None

    def map_span(fs, fe):
        if same_len:
            return fs, fe
        if orig_map is not None and fe <= len(orig_map) and fs < fe:
            return orig_map[fs], orig_map[fe - 1] + 1
        return min(fs, len(body)), min(fe, len(body))

    raw = []
    for term_idx, term in enumerate(active_terms):
        core = _core_pattern(term)
        if not core:
            continue
        if _has_inner_wildcard(term):
            rx = _wildcard_regex(core)
            hits = 0
            for m in rx.finditer(folded):
                if hits >= per_term_cap:
                    break
                hits += 1
                if m.end() - m.start() <= 40:
                    bs, be = map_span(m.start(), m.end())
                    if bs < be:
                        raw.append((bs, be, term_idx))
                else:
                    for g in range(1, rx.groups + 1):
                        gs, ge = m.start(g), m.end(g)
                        if gs < ge:
                            bs, be = map_span(gs, ge)
                            if bs < be:
                                raw.append((bs, be, term_idx))
        else:
            pos = 0
            hits = 0
            step = max(1, len(core))
            while hits < per_term_cap:
                idx = folded.find(core, pos)
                if idx < 0:
                    break
                bs, be = map_span(idx, idx + len(core))
                if bs < be:
                    raw.append((bs, be, term_idx))
                hits += 1
                pos = idx + step
    if not raw:
        return []
    raw.sort(key=lambda item: (item[0], -item[1]))
    merged = []
    cur_s, cur_e, cur_terms = raw[0][0], raw[0][1], {raw[0][2]}
    for s, e, t_idx in raw[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
            cur_terms.add(t_idx)
        else:
            merged.append((cur_s, cur_e, cur_terms))
            cur_s, cur_e, cur_terms = s, e, {t_idx}
    merged.append((cur_s, cur_e, cur_terms))
    return merged


_ASCII_WORD_OR_PATH = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./\\-")
_CLOSING_PUNCT = frozenset("”’\"'）】)>」』》")
_STRONG_SENT_PUNCT = frozenset("。！？!?；;")
_CLAUSE_BREAKS = frozenset("，,、：:")


def _is_sentence_period(body, idx):
    n = len(body)
    if (idx > 0 and body[idx - 1] == ".") or (idx + 1 < n and body[idx + 1] == "."):
        return False
    line_start = body.rfind("\n", 0, idx) + 1
    prefix = body[line_start:idx].lstrip()
    if prefix and prefix.isdigit():
        return False
    if idx + 1 >= n:
        return True
    nxt = body[idx + 1]
    if nxt in _ASCII_WORD_OR_PATH:
        return False
    return nxt.isspace() or nxt in _CLOSING_PUNCT or ord(nxt) > 127


def _split_sentences(body):
    n = len(body)
    sentences = []
    seg_start = 0

    def flush(end_pos):
        s = seg_start
        e = end_pos
        while s < e and body[s].isspace():
            s += 1
        while e > s and body[e - 1].isspace():
            e -= 1
        if s < e:
            sentences.append((s, e, _visual_width_collapsed(body[s:e])))

    i = 0
    while i < n:
        ch = body[i]
        if ch == "\r" or ch == "\n":
            flush(i)
            i += 2 if (ch == "\r" and i + 1 < n and body[i + 1] == "\n") else 1
            seg_start = i
            continue
        if ch in _STRONG_SENT_PUNCT or (ch == "." and _is_sentence_period(body, i)):
            j = i + 1
            while j < n and body[j] in _CLOSING_PUNCT:
                j += 1
            flush(j)
            i = j
            seg_start = j
            continue
        i += 1
    flush(n)
    return sentences


def _trim_long_span(body, start, end, max_width, anchor=None, from_right=False):
    if _visual_width_collapsed(body[start:end]) <= max_width:
        return start, end, False, False

    if from_right:
        ws = end
        w = 0.0
        in_space = False
        while ws > start and w < max_width:
            ch = body[ws - 1]
            if ch.isspace():
                if not in_space:
                    w += 1.0
                    in_space = True
            else:
                in_space = False
                w += _char_width(ch)
            ws -= 1
        if ws > start and body[ws - 1].isascii() and body[ws - 1].isalnum():
            moved = 0
            while ws < end and moved < 8 and body[ws].isascii() and body[ws].isalnum():
                ws += 1
                moved += 1
        while ws < end and body[ws].isspace():
            ws += 1
        return ws, end, ws > start, False

    if anchor is None:
        we = start
        w = 0.0
        in_space = True
        last_soft = None
        while we < end and w < max_width:
            ch = body[we]
            if ch.isspace():
                if not in_space:
                    w += 1.0
                    in_space = True
                    if w >= max_width - 20.0:
                        last_soft = we
            else:
                in_space = False
                w += _char_width(ch)
                if ch in _CLAUSE_BREAKS and w >= max_width - 20.0:
                    last_soft = we + 1
            we += 1
        if we < end and last_soft is not None and last_soft > start:
            we = last_soft
        while we > start and body[we - 1].isspace():
            we -= 1
        return start, we, False, we < end

    a_start = max(start, anchor[0])
    a_end = min(end, anchor[1])
    cluster_w = _visual_width_collapsed(body[a_start:a_end])
    lead_budget = 24.0 if cluster_w <= 42.0 else 12.0
    ws = a_start
    lw = 0.0
    in_space = False
    while ws > start and lw < lead_budget:
        ch = body[ws - 1]
        if ch.isspace():
            if not in_space:
                lw += 1.0
                in_space = True
        else:
            in_space = False
            lw += _char_width(ch)
        ws -= 1
    if ws > start and body[ws - 1].isascii() and body[ws - 1].isalnum():
        moved = 0
        while ws < a_start and moved < 6 and body[ws].isascii() and body[ws].isalnum():
            ws += 1
            moved += 1
    while ws < a_start and body[ws].isspace():
        ws += 1

    we = ws
    w = 0.0
    in_space = True
    while we < end:
        if we >= a_end and w >= max_width:
            break
        ch = body[we]
        if ch.isspace():
            if not in_space:
                w += 1.0
                in_space = True
        else:
            in_space = False
            w += _char_width(ch)
        we += 1
    if we < end and we > a_end and body[we - 1].isascii() and body[we - 1].isalnum():
        back = 0
        pos = we
        while pos > a_end and back < 8 and body[pos - 1].isascii() and body[pos - 1].isalnum():
            pos -= 1
            back += 1
        if pos > a_end and (pos == we or not body[pos - 1].isascii() or not body[pos - 1].isalnum()):
            we = pos
    while we > a_end and body[we - 1].isspace():
        we -= 1
    return ws, we, ws > start, we < end


def _is_duplicate_passage(norm, seen_norms):
    if not norm:
        return True
    for seen in seen_norms:
        if norm == seen:
            return True
        if len(norm) >= 16 and len(seen) >= 16:
            if norm in seen:
                return True
            shorter, longer = (norm, seen) if len(norm) <= len(seen) else (seen, norm)
            if shorter in longer and len(shorter) >= 0.72 * len(longer):
                return True
            a, b = norm[:240], seen[:240]
            sm = SequenceMatcher(None, a, b)
            if sm.quick_ratio() >= 0.86 and sm.ratio() >= 0.86:
                return True
    return False


def _build_regions(body, spans):
    sentences = _split_sentences(body)
    if not sentences:
        return []
    body_start, body_end = sentences[0][0], sentences[-1][1]
    full_text = body[body_start:body_end]
    total_w = _visual_width_collapsed(full_text)
    line_count = sum(1 for ln in full_text.splitlines() if ln.strip())
    if total_w <= 210.0 and line_count <= 4:
        return [(body_start, body_end, False, False, True)]

    # 1. Head region (keep standalone full sentence >= 36 units; expand short openers)
    h_idx = 0
    while h_idx + 1 < len(sentences):
        cur_w = _visual_width_collapsed(body[sentences[0][0]:sentences[h_idx][1]])
        cand_w = _visual_width_collapsed(body[sentences[0][0]:sentences[h_idx + 1][1]])
        if (cur_w < 36.0 and cand_w <= 118.0) or (cur_w < 20.0 and cand_w <= 135.0):
            h_idx += 1
        else:
            break
    h_start, h_end, h_cl, h_cr = _trim_long_span(body, sentences[0][0], sentences[h_idx][1], 118.0)

    # 2. Tail region (expand short closing sentences)
    t_idx = len(sentences) - 1
    while t_idx > 0:
        cur_w = _visual_width_collapsed(body[sentences[t_idx][0]:sentences[-1][1]])
        cand_w = _visual_width_collapsed(body[sentences[t_idx - 1][0]:sentences[-1][1]])
        if (cur_w < 44.0 and cand_w <= 112.0) or (cur_w < 28.0 and cand_w <= 125.0):
            t_idx -= 1
        else:
            break
    t_start, t_end, t_cl, t_cr = _trim_long_span(body, sentences[t_idx][0], sentences[-1][1], 106.0, from_right=True)

    # Track terms already covered inside visible Head / Tail
    covered_terms = set()
    mid_spans = []
    for s, e, t_set in spans:
        if (h_start <= s and e <= h_end) or (t_start <= s and e <= t_end):
            covered_terms.update(t_set)
        else:
            mid_spans.append((s, e, t_set))

    # 3. Middle keyword clusters (up to 2 unique passages)
    picked_middles = []
    if mid_spans:
        sent_ends = [sent[1] for sent in sentences]
        clusters = []
        for s, e, t_set in mid_spans:
            si_s = min(len(sentences) - 1, bisect_right(sent_ends, s))
            si_e = min(len(sentences) - 1, bisect_right(sent_ends, max(s, e - 1)))
            if si_e < si_s:
                si_e = si_s
            should_merge = False
            if clusters:
                prev_c = clusters[-1]
                if si_s == prev_c[3]:
                    should_merge = _visual_width_collapsed(body[prev_c[0]:e]) <= 72.0
                elif si_s == prev_c[3] + 1 and _visual_width_collapsed(body[prev_c[0]:e]) <= 72.0:
                    prev_sn = " ".join(body[sentences[prev_c[3]][0]:sentences[prev_c[3]][1]].casefold().split())
                    cur_sn = " ".join(body[sentences[si_s][0]:sentences[si_s][1]].casefold().split())
                    should_merge = not _is_duplicate_passage(cur_sn, [prev_sn])
            if should_merge:
                prev = clusters[-1]
                prev[1] = max(prev[1], e)
                prev[3] = max(prev[3], si_e)
                prev[4].update(t_set)
            else:
                clusters.append([s, e, si_s, si_e, set(t_set)])

        seen_norms = [
            " ".join(body[h_start:h_end].casefold().split()),
            " ".join(body[t_start:t_end].casefold().split()),
        ]
        seen_core_norms = list(seen_norms)
        candidates = []
        for c_start, c_end, si_s, si_e, c_terms in clusters:
            core_norm = " ".join(body[sentences[si_s][0]:sentences[si_e][1]].casefold().split())
            if len(core_norm) >= 12 and _is_duplicate_passage(core_norm, seen_core_norms):
                continue
            orig_si_s, orig_si_e = si_s, si_e
            while _visual_width_collapsed(body[sentences[si_s][0]:sentences[si_e][1]]) < 48.0:
                expanded = False
                cur_norm = " ".join(body[sentences[si_s][0]:sentences[si_e][1]].casefold().split())
                if si_s > 0 and sentences[si_s - 1][0] >= h_end:
                    prev_norm = " ".join(body[sentences[si_s - 1][0]:sentences[si_s - 1][1]].casefold().split())
                    if (
                        not _is_duplicate_passage(prev_norm, seen_core_norms + [cur_norm])
                        and _visual_width_collapsed(body[sentences[si_s - 1][0]:sentences[si_e][1]]) <= 118.0
                    ):
                        si_s -= 1
                        expanded = True
                if (
                    _visual_width_collapsed(body[sentences[si_s][0]:sentences[si_e][1]]) < 48.0
                    and si_e + 1 < len(sentences)
                    and sentences[si_e + 1][1] <= t_start
                ):
                    cur_norm = " ".join(body[sentences[si_s][0]:sentences[si_e][1]].casefold().split())
                    next_norm = " ".join(body[sentences[si_e + 1][0]:sentences[si_e + 1][1]].casefold().split())
                    if (
                        not _is_duplicate_passage(next_norm, seen_core_norms + [cur_norm])
                        and _visual_width_collapsed(body[sentences[si_s][0]:sentences[si_e + 1][1]]) <= 118.0
                    ):
                        si_e += 1
                        expanded = True
                if not expanded:
                    break
            ws, we, cl, cr = _trim_long_span(
                body, sentences[si_s][0], sentences[si_e][1], 118.0, anchor=(c_start, c_end),
            )
            norm = " ".join(body[ws:we].casefold().split())
            if _is_duplicate_passage(norm, seen_norms):
                continue
            seen_norms.append(norm)
            if len(core_norm) >= 12:
                seen_core_norms.append(core_norm)
            elif orig_si_s != si_s or orig_si_e != si_e:
                seen_core_norms.append(norm)
            candidates.append((ws, we, cl, cr, c_terms))

        if candidates:
            first_idx = max(
                range(len(candidates)),
                key=lambda idx: (len(candidates[idx][4] - covered_terms), -candidates[idx][0]),
            )
            chosen_indices = [first_idx]
            if len(candidates) > 1:
                f_ws, f_we, _, _, f_terms = candidates[first_idx]
                covered_after = covered_terms | f_terms
                others = [idx for idx in range(len(candidates)) if idx != first_idx]
                new_term_others = [idx for idx in others if candidates[idx][4] - covered_after]
                if new_term_others:
                    chosen_indices.append(
                        max(new_term_others, key=lambda idx: (len(candidates[idx][4] - covered_after), -candidates[idx][0]))
                    )
                else:
                    spaced = [
                        idx for idx in others
                        if _visual_width_collapsed(
                            body[min(f_we, candidates[idx][0]):max(f_ws, candidates[idx][1])]
                        ) >= 45.0
                    ]
                    if spaced:
                        chosen_indices.append(min(spaced, key=lambda idx: candidates[idx][0]))
            for idx in chosen_indices:
                ws, we, cl, cr, _ = candidates[idx]
                picked_middles.append((ws, we, cl, cr, False))

    # 4. Merge overlapping / touching / tiny-gap regions
    raw = [(h_start, h_end, h_cl, h_cr, False), *picked_middles, (t_start, t_end, t_cl, t_cr, False)]
    raw.sort(key=lambda r: (r[0], r[1]))
    merged = [raw[0]]
    for cur_s, cur_e, cur_cl, cur_cr, cur_short in raw[1:]:
        prev_s, prev_e, prev_cl, prev_cr, prev_short = merged[-1]
        if cur_s <= prev_e or _visual_width_collapsed(body[prev_e:cur_s]) < 32.0:
            new_e = max(prev_e, cur_e)
            new_cr = cur_cr if cur_e >= prev_e else prev_cr
            merged[-1] = (prev_s, new_e, prev_cl, new_cr, prev_short and cur_short)
        else:
            merged.append((cur_s, cur_e, cur_cl, cur_cr, cur_short))
    return merged


def _normalize_region_chars(body, start, end, spans, max_newlines):
    chars = []
    span_idx = 0
    n_spans = len(spans)
    newline_count = 0
    in_space = True
    pending_nl = False
    for i in range(start, end):
        while span_idx < n_spans and spans[span_idx][1] <= i:
            span_idx += 1
        hl = span_idx < n_spans and spans[span_idx][0] <= i < spans[span_idx][1]
        ch = body[i]
        if ch == "\r":
            continue
        if ch == "\n":
            if not in_space or pending_nl:
                pending_nl = True
            in_space = True
            continue
        if ch.isspace():
            if not in_space and not pending_nl:
                in_space = True
                chars.append((" ", hl))
            continue
        if pending_nl:
            pending_nl = False
            if chars and newline_count < max_newlines:
                if chars[-1][0] == " ":
                    chars.pop()
                chars.append(("\n", False))
                newline_count += 1
            elif chars and chars[-1][0] != " ":
                chars.append((" ", False))
        chars.append((ch, hl))
        in_space = False
    while chars and chars[-1][0] in (" ", "\n"):
        chars.pop()
    return chars


def _peek_mosaic_after(body, pos, limit_pos, target_width=13.5):
    if pos >= limit_pos:
        return "", pos
    p = pos
    had_sep = False
    while p < limit_pos and body[p].isspace():
        had_sep = True
        p += 1
    if p >= limit_pos:
        return "", pos
    out = []
    width = 0.0
    in_space = True
    non_space_count = 0
    while p < limit_pos:
        if width >= target_width and non_space_count >= 4:
            break
        ch = body[p]
        if ch.isspace():
            if not in_space:
                out.append(" ")
                width += 1.0
                in_space = True
        else:
            in_space = False
            out.append(ch)
            width += _char_width(ch)
            non_space_count += 1
        p += 1
    text = "".join(out).rstrip()
    if not text:
        return "", pos
    return ((" " + text) if had_sep else text), p


def _peek_mosaic_before(body, pos, min_pos, target_width=11.5):
    if pos <= min_pos:
        return ""
    p = pos
    had_sep = False
    while p > min_pos and body[p - 1].isspace():
        had_sep = True
        p -= 1
    if p <= min_pos:
        return ""
    ws = p
    width = 0.0
    in_space = False
    non_space_count = 0
    while ws > min_pos and (width < target_width or non_space_count < 4):
        ch = body[ws - 1]
        if ch.isspace():
            if not in_space:
                width += 1.0
                in_space = True
        else:
            in_space = False
            width += _char_width(ch)
            non_space_count += 1
        ws -= 1
    if ws > min_pos and body[ws - 1].isascii() and body[ws - 1].isalnum():
        moved = 0
        probe = ws
        while probe < p and moved < 4 and body[probe].isascii() and body[probe].isalnum():
            probe += 1
            moved += 1
        if len(body[probe:p].strip()) >= 4:
            ws = probe
    while ws < p and body[ws].isspace():
        ws += 1
    raw = body[ws:p]
    collapsed = " ".join(raw.split())
    if not collapsed:
        return ""
    return collapsed + (" " if had_sep else "")


def _hidden_match_badges(body, folded, active_terms, spans, regions):
    first_case = {}
    for s, e, t_set in spans:
        sub = body[s:e]
        sub_cf = sub.casefold()
        for t_idx in t_set:
            if t_idx not in first_case:
                term = active_terms[t_idx]
                core = _core_pattern(term)
                if _has_inner_wildcard(term):
                    label = term.text
                else:
                    label = sub if sub_cf == core else core
                if len(label) > 14:
                    label = label[:12] + "…"
                first_case[t_idx] = (s, label)
    shown_parts = [body[r_s:r_e].casefold() for r_s, r_e, *_ in regions]
    badges = []
    for t_idx, term in enumerate(active_terms):
        core = _core_pattern(term)
        if _has_inner_wildcard(term):
            rx = _wildcard_regex(core)
            total = sum(1 for _ in rx.finditer(folded))
            shown = sum(sum(1 for _ in rx.finditer(part)) for part in shown_parts)
        else:
            total = folded.count(core)
            shown = sum(part.count(core) for part in shown_parts)
        hidden = total - shown
        if hidden > 0:
            default_lbl = (core[:12] + "…") if len(core) > 14 else core
            first_pos, label = first_case.get(t_idx, (0, default_lbl))
            badges.append((hidden, first_pos, f"+{hidden} {label}"))
    badges.sort(key=lambda item: (-item[0], item[1]))
    return [text for _, _, text in badges[:2]]


def _render_display_parts(body, regions, spans, badges=()):
    tokens = []
    body_len = len(body)
    n_regions = len(regions)
    omitted_flags = [
        (not is_short) and r_end < body_len and bool(body[r_end:].strip())
        for _, r_end, _, _, is_short in regions
    ]
    last_omitted_after = max((idx for idx, flag in enumerate(omitted_flags) if flag), default=None)
    prev_consumed_end = 0

    for r_idx, (r_start, r_end, _, _, is_full_short) in enumerate(regions):
        if r_idx > 0:
            tokens.append(("\n", 0))
        max_nl = 3 if is_full_short else (1 if (r_idx == 0 or r_idx == n_regions - 1) else 0)
        chars = _normalize_region_chars(body, r_start, r_end, spans, max_newlines=max_nl)
        if not chars:
            prev_consumed_end = max(prev_consumed_end, r_end)
            continue
        omitted_before = (not is_full_short) and r_start > 0 and bool(body[:r_start].strip())
        omitted_after = omitted_flags[r_idx]

        before_mosaic = ""
        if omitted_before:
            min_pos = prev_consumed_end
            before_mosaic = _peek_mosaic_before(body, r_start, min_pos)
            if not before_mosaic:
                # Carve a non-highlighted leading strip inside the region as fallback
                carve = 0
                w = 0.0
                while carve < len(chars) and chars[carve][0] != "\n" and not chars[carve][1] and w < 9.5:
                    w += _char_width(chars[carve][0])
                    carve += 1
                if carve >= 2 and carve < len(chars):
                    before_mosaic = "".join(ch for ch, _ in chars[:carve])
                    chars = chars[carve:]

        after_mosaic = ""
        consumed_end = r_end
        if omitted_after:
            next_limit = regions[r_idx + 1][0] if r_idx + 1 < n_regions else body_len
            after_mosaic, consumed_end = _peek_mosaic_after(body, r_end, next_limit)
            if not after_mosaic:
                carve = len(chars)
                w = 0.0
                while carve > 0 and chars[carve - 1][0] != "\n" and not chars[carve - 1][1] and w < 9.5:
                    w += _char_width(chars[carve - 1][0])
                    carve -= 1
                removed = len(chars) - carve
                if removed >= 2 and carve > 0:
                    after_mosaic = "".join(ch for ch, _ in chars[carve:])
                    chars = chars[:carve]

        if before_mosaic:
            tokens.append((before_mosaic, 4))
        for ch, hl in chars:
            tokens.append((ch, 1 if hl else 0))
        if after_mosaic:
            tokens.append((after_mosaic, 3))
        if badges and r_idx == last_omitted_after:
            for badge_text in badges:
                tokens.append((badge_text, 5))
        prev_consumed_end = max(prev_consumed_end, consumed_end)

    if badges and last_omitted_after is None:
        for badge_text in badges:
            tokens.append((badge_text, 5))

    merged = []
    for text, style in tokens:
        if not text:
            continue
        if style in (3, 4, 5):
            merged.append([text, style])
        elif merged and merged[-1][1] == style:
            merged[-1][0] += text
        else:
            merged.append([text, style])
    return merged


def _build_display_parts(body, groups, *, machine="", title="", project="", ts=0):
    if not groups or not body:
        return None
    folded = body.casefold()
    active = _active_terms(groups, folded, machine=machine, title=title, project=project, ts=ts)
    if not active:
        return None
    spans = _find_match_spans(body, folded, active)
    if not spans:
        return None
    regions = _build_regions(body, spans)
    if not regions:
        return None
    badges = _hidden_match_badges(body, folded, active, spans, regions)
    return _render_display_parts(body, regions, spans, badges=badges) or None


def _query_meta_payload(parsed, archive_cutoff):
    if not parsed.has_date and not parsed.filter_chips:
        return None
    meta = {}
    if parsed.has_date:
        needs_archive = parsed.date_since_ms is None or parsed.date_since_ms < archive_cutoff
        meta["date"] = {
            "label": parsed.date_label,
            "detail": parsed.date_detail,
            "needsArchive": needs_archive,
        }
    if parsed.filter_chips:
        meta["filters"] = parsed.filter_chips
    return meta


def search(con, role, query, offset, limit, cutoff, until=None, *, now=None, parsed=None, cache_cutoff=None):
    if role not in ROLES or len(query) > 512:
        raise ValueError("搜索条件无效，关键词最长 512 字符")
    if parsed is None:
        parsed = parse_query(query, now=now)
    groups = parsed.groups
    params = {"role": role, "cutoff": cutoff, "limit": limit + 1, "offset": offset}
    predicate, relevance = ranked_predicate(groups, params) if groups else ("", "")
    if until is not None:
        predicate += " AND ts<:until"
        params["until"] = until
    has_body_pos = any(t.field == "body" and not t.negated for group in groups for t in group)
    body_col = "body" if has_body_pos else "substr(body, 1, 450) AS preview"
    sql = (f"SELECT file, seq, ts, {body_col}, source, machine, project, title FROM message "
           f"WHERE role=:role AND ts>=:cutoff{predicate} "
           f"ORDER BY {relevance}ts DESC, file, seq LIMIT :limit OFFSET :offset")
    rows = list(con.execute(sql, params))
    if not has_body_pos:
        result = {"hits": [dict(row) for row in rows[:limit]], "more": len(rows) > limit}
    else:
        hits = []
        for row in rows[:limit]:
            body = row["body"]
            hit = {
                "file": row["file"],
                "seq": row["seq"],
                "ts": row["ts"],
                "preview": body[:450],
                "source": row["source"],
                "machine": row["machine"],
                "project": row["project"],
                "title": row["title"],
            }
            display_parts = _build_display_parts(
                body, groups,
                machine=row["machine"] or "", title=row["title"] or "",
                project=row["project"] or "", ts=row["ts"],
            )
            if display_parts:
                hit["displayParts"] = display_parts
            hits.append(hit)
        result = {"hits": hits, "more": len(rows) > limit}
    meta = _query_meta_payload(parsed, cutoff if cache_cutoff is None else cache_cutoff)
    if meta:
        result["queryMeta"] = meta
    return result


def evidence_excerpt(body, groups):
    folded = body.casefold()
    positions = []
    for group in groups:
        for term in group:
            if term.field != "body" or term.negated:
                continue
            core = _core_pattern(term)
            if _has_inner_wildcard(term):
                m = _wildcard_regex(core).search(folded)
                if m:
                    positions.append(m.start())
            else:
                idx = folded.find(core)
                if idx >= 0:
                    positions.append(idx)
    start = max(0, min(positions, default=0) - 90)
    return ("…" if start else "") + body[start:start + 650] + ("…" if len(body) > start + 650 else "")


def interleave_hits(first, second):
    return [hit for pair in zip_longest(first, second) for hit in pair if hit is not None][:4]


def query_cutoff(days, now):
    days = int(days)
    if days < 0:
        raise ValueError("查询天数必须是非负整数")
    return max(0, now - days * DAY * 1000) if days else 0


def archive_match(groups):
    branch_exprs = []
    for group in groups:
        anchors = []
        for term in group:
            if term.field != "body" or term.negated:
                continue
            if term.wildcard:
                if term.text.startswith("*"):
                    continue
                head = term.text.split("*", 1)[0]
                if any(ch.isalnum() or ord(ch) > 127 for ch in head):
                    anchors.append('"' + head.replace('"', '""') + '"*')
            else:
                anchors.append(fts_escape(term.text))
        if not anchors:
            return None
        branch_exprs.append("(" + " AND ".join(anchors) + ")")
    return " OR ".join(branch_exprs) if branch_exprs else None


def main_index_status(cutoff):
    if not INDEX_PATH.is_file():
        return {"indexUpdatedAt": None, "indexStale": True}
    try:
        mtime = INDEX_PATH.stat().st_mtime
        wal = Path(str(INDEX_PATH) + "-wal")
        if wal.is_file() and wal.stat().st_size > 0:
            mtime = max(mtime, wal.stat().st_mtime)
        updated_ms = int(mtime * 1000)
        return {"indexUpdatedAt": updated_ms, "indexStale": updated_ms < cutoff}
    except OSError:
        return {"indexUpdatedAt": None, "indexStale": True}


_EARLIEST_CACHE = {"key": None, "ts": None}


def earliest_history_ts(con=None):
    """Return earliest conversation/message timestamp in epoch ms for the time-range pill."""
    if INDEX_PATH.is_file():
        try:
            st = INDEX_PATH.stat()
            wal = Path(str(INDEX_PATH) + "-wal")
            wal_sig = (wal.stat().st_mtime, wal.st_size) if wal.is_file() and wal.stat().st_size > 0 else (0, 0)
            key = (str(INDEX_PATH), st.st_mtime, st.st_size, wal_sig)
            if _EARLIEST_CACHE["key"] == key:
                cached = _EARLIEST_CACHE["ts"]
                if cached is not None:
                    return cached
            else:
                with closing(sqlite3.connect(INDEX_PATH.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
                    row = db.execute(
                        "SELECT MIN(CASE WHEN created_at > 0 THEN created_at ELSE last_at END) "
                        "FROM conv WHERE created_at > 0 OR last_at > 0"
                    ).fetchone()
                val = int(row[0]) if row and row[0] is not None else None
                _EARLIEST_CACHE["key"] = key
                _EARLIEST_CACHE["ts"] = val
                if val is not None:
                    return val
        except (OSError, sqlite3.Error):
            pass
    if con is not None:
        try:
            row = con.execute("SELECT MIN(ts) FROM message WHERE ts > 0").fetchone()
            if row and row[0] is not None:
                return int(row[0])
        except sqlite3.Error:
            pass
    return None


def _conv_matches_groups(machine_cf, title_cf, project_cf, created_at, last_at, since, upper, groups):
    if (last_at > 0 and last_at < since) or (created_at > 0 and created_at >= upper):
        return False
    for group in groups:
        ok = True
        for term in group:
            if term.field in ("machine", "title", "project"):
                if not _row_matches_term("", machine_cf, title_cf, project_cf, 0, term):
                    ok = False
                    break
            elif term.field == "date":
                ds, de, _, _ = term.date_range
                if not term.negated:
                    if (ds is not None and last_at > 0 and last_at < ds) or (
                        de is not None and created_at > 0 and created_at >= de
                    ):
                        ok = False
                        break
                else:
                    if created_at > 0 and last_at > 0 and (ds is None or created_at >= ds) and (de is None or last_at < de):
                        ok = False
                        break
        if ok:
            return True
    return False


def _parse_archive_cursor(cursor):
    if isinstance(cursor, str) and cursor.startswith("v1:"):
        parts = cursor.split(":")
        if len(parts) == 3:
            try:
                c_idx, m_idx = int(parts[1]), int(parts[2])
                if c_idx >= 0 and m_idx >= 0:
                    return c_idx, m_idx
            except ValueError:
                pass
    return 0, 0


def archive_page(request, cutoff, now, stop):
    role, query = request["role"], request["query"]
    if role not in ROLES or len(query) > 512:
        raise ValueError("搜索条件无效，关键词最长 512 字符")
    parsed = parse_query(query, now=now)
    groups = parsed.groups
    if parsed.has_date:
        since = parsed.date_since_ms if parsed.date_since_ms is not None else 0
        upper = min(cutoff, parsed.date_until_ms) if parsed.date_until_ms is not None else cutoff
    else:
        since = query_cutoff(request.get("days", 0), now)
        until_days = request.get("until_days")
        upper = min(cutoff, query_cutoff(until_days, now)) if until_days else cutoff
    status = main_index_status(cutoff)
    page = {"hits": [], "more": False, "earliestTs": earliest_history_ts(), **status}
    if since >= upper or not groups or stop.is_set():
        return page
    if not INDEX_PATH.is_file():
        return page

    has_body_pos = any(t.field == "body" and not t.negated for group in groups for t in group)
    match_expr = archive_match(groups)
    limit = min(100, max(1, int(request["limit"])))
    before = int(request["before"])
    seen = set()
    deadline = time.monotonic() + 20
    with closing(sqlite3.connect(INDEX_PATH.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        db.set_progress_handler(lambda: stop.is_set() or time.monotonic() >= deadline, 1000)
        conv_rows = db.execute(
            "SELECT conv_id, file, source, machine, project, title, coalesce(created_at, 0), coalesce(last_at, 0) FROM conv"
        ).fetchall()
        matched_convs = [
            (cid, rel.replace("\\", "/"), source, machine, project, title, int(created_at or 0), int(last_at or 0))
            for cid, rel, source, machine, project, title, created_at, last_at in conv_rows
            if _conv_matches_groups(
                (machine or "").casefold(),
                (title or "").casefold(),
                (project or "").casefold(),
                int(created_at or 0),
                int(last_at or 0),
                since,
                upper,
                groups,
            )
        ]
        if not matched_convs:
            return page
        matched_conv_ids = {row[0] for row in matched_convs}

        if match_expr is None:
            matched_convs.sort(
                key=lambda r: (
                    -(r[7] if (0 < r[7] < upper) else (r[6] if r[6] > 0 else r[7])),
                    r[1],
                )
            )
            on_disk = []
            if SESSIONS.is_dir():
                sessions_root = SESSIONS.resolve()
                for row in matched_convs:
                    norm_file = row[1]
                    try:
                        fp = (sessions_root / norm_file).resolve()
                    except (OSError, ValueError):
                        continue
                    if fp.is_relative_to(sessions_root) and fp.suffix == ".jsonl" and fp.is_file():
                        on_disk.append((row, fp))
            if on_disk:
                start_conv, start_msg = _parse_archive_cursor(request.get("cursor"))
                for c_idx in range(start_conv, len(on_disk)):
                    if stop.is_set():
                        return page
                    if time.monotonic() >= deadline:
                        if page["hits"]:
                            page["more"] = True
                            page["nextCursor"] = f"v1:{c_idx}:0"
                            return page
                        raise TimeoutError("全库查询超时，已保留近期结果")
                    (_, norm_file, source, machine, project, title, _, _), fp = on_disk[c_idx]
                    _, docs = parse_file(fp, text_since=since)
                    grouped = {}
                    for seq, msg_role, ts, text in archive_messages(docs, since):
                        if msg_role == role and since <= ts < upper:
                            grouped.setdefault((seq, ts), []).append(text)
                    machine_cf = (machine or "").casefold()
                    title_cf = (title or "").casefold()
                    project_cf = (project or "").casefold()
                    matched_msgs = []
                    for (seq, ts), blocks in sorted(grouped.items(), key=lambda kv: (-kv[0][1], -kv[0][0])):
                        body = "\n".join(blocks)
                        if _row_matches_groups(body.casefold(), machine_cf, title_cf, project_cf, ts, groups):
                            matched_msgs.append((seq, ts, body))
                    m_start = start_msg if c_idx == start_conv else 0
                    for m_idx in range(m_start, len(matched_msgs)):
                        if stop.is_set():
                            return page
                        seq, ts, body = matched_msgs[m_idx]
                        if (norm_file, seq) in seen:
                            continue
                        if len(page["hits"]) == limit:
                            page["more"] = True
                            page["nextCursor"] = f"v1:{c_idx}:{m_idx}"
                            return page
                        hit = dict(
                            file=norm_file, seq=seq, ts=ts, preview=body[:450],
                            source=source, machine=machine, project=project, title=title,
                        )
                        if has_body_pos:
                            display_parts = _build_display_parts(
                                body, groups,
                                machine=machine or "", title=title or "", project=project or "", ts=ts,
                            )
                            if display_parts:
                                hit["displayParts"] = display_parts
                        page["hits"].append(hit)
                        seen.add((norm_file, seq))
                return page

        if match_expr is not None:
            rows = db.execute("""
                SELECT doc.rowid, doc.conv_id, doc.file, doc.seq, doc.ts, doc.text, conv.source, conv.machine, conv.project, conv.title
                FROM doc JOIN conv ON doc.conv_id=conv.conv_id
                WHERE doc MATCH ? AND doc.kind='text' AND doc.role=? AND doc.ts>=? AND doc.ts<? AND doc.rowid<?
                ORDER BY doc.rowid DESC
            """, (match_expr, role, since, upper, before))
        else:
            rows = db.execute("""
                SELECT doc.rowid, doc.conv_id, doc.file, doc.seq, doc.ts, doc.text, conv.source, conv.machine, conv.project, conv.title
                FROM doc JOIN conv ON doc.conv_id=conv.conv_id
                WHERE doc.kind='text' AND doc.role=? AND doc.ts>=? AND doc.ts<? AND doc.rowid<?
                ORDER BY doc.rowid DESC
            """, (role, since, upper, before))
        for rowid, conv_id, file, seq, ts, body, source, machine, project, title in rows:
            if stop.is_set():
                return page
            if conv_id not in matched_conv_ids:
                continue
            file = file.replace("\\", "/")
            if (file, seq) in seen:
                continue
            if role == "user":
                body = original_user_text(source, body)
            folded = body.casefold()
            machine_cf = (machine or "").casefold()
            title_cf = (title or "").casefold()
            project_cf = (project or "").casefold()
            if not _row_matches_groups(folded, machine_cf, title_cf, project_cf, ts, groups):
                continue
            if len(page["hits"]) == limit:
                page["more"] = True
                break
            hit = dict(file=file, seq=seq, ts=ts, preview=body[:450], archiveRowid=rowid,
                       source=source, machine=machine, project=project, title=title)
            if has_body_pos:
                display_parts = _build_display_parts(
                    body, groups,
                    machine=machine or "", title=title or "", project=project or "", ts=ts,
                )
                if display_parts:
                    hit["displayParts"] = display_parts
            page["hits"].append(hit)
            seen.add((file, seq))
    return page


def copy_archived(con, request):
    with closing(sqlite3.connect(INDEX_PATH.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        row = db.execute("""
            SELECT doc.file, doc.seq, doc.ts, doc.text, doc.role, conv.source
            FROM doc JOIN conv ON doc.conv_id=conv.conv_id
            WHERE doc.rowid=? AND doc.kind='text' AND doc.role IN ('user', 'assistant')
        """, (request["archiveRowid"],)).fetchone()
    if row is None:
        raise ValueError("这条消息已更新，请重新选择")
    file, seq, ts, body, role, source = row
    body = original_user_text(source, body) if role == "user" else body
    if (file.replace("\\", "/"), seq, ts, body[:450]) != (
            request["file"], request["seq"], request["ts"], request["preview"]):
        raise ValueError("这条消息已更新，请重新选择")
    original = evidence_context(con, dict(request, full=True))["rows"]
    return {"body": original[0]["body"] if original and body in original[0]["body"] else body}


def copy_message(con, request):
    if request.get("archiveRowid") is not None:
        return copy_archived(con, request)
    row = con.execute(
        "SELECT body FROM message WHERE file=? AND seq=? AND ts=? AND substr(body, 1, 450)=?",
        (request["file"], request["seq"], request["ts"], request["preview"]),
    ).fetchone()
    if row is not None:
        return {"body": row["body"]}
    seq = int(request["seq"])
    preview = request["preview"]
    rows = evidence_context(con, dict(request, full=True))["rows"]
    for item in rows:
        if item["seq"] == seq and item["body"][:450] == preview:
            return {"body": item["body"]}
    raise ValueError("这条消息已更新，请重新选择")


def search_evidence(con, request, cutoff):
    role = request["role"]
    since = int(request["since"])
    until = int(request["until"])
    if role not in ROLES or since >= until:
        return {"batches": []}
    include_older = since < cutoff and INDEX_PATH.is_file()
    alternate_role = "assistant" if role == "user" else "user"
    batches = []
    for query in request["queries"][:3]:
        try:
            groups = terms(query) if isinstance(query, str) and len(query) <= 180 else []
        except ValueError:
            groups = []
        if not groups or len(groups) > 6 or any(len(group) > 6 for group in groups):
            batches.append([])
            continue
        def recent_hits(author):
            results = search(con, author, query, 0, 4, max(cutoff, since), until)["hits"]
            return [dict(hit, role=author) for hit in results]

        hits = interleave_hits(recent_hits(role), recent_hits(alternate_role))
        for hit in hits:
            row = con.execute("SELECT body FROM message WHERE file=? AND seq=? AND ts=?",
                              (hit["file"], hit["seq"], hit["ts"])).fetchone()
            if row:
                hit["preview"] = evidence_excerpt(row["body"], groups)
        if include_older:
            older = archive_evidence(role, groups, since, min(cutoff, until))
            hits = interleave_hits(hits, older)
        batches.append(hits)
    return {"batches": batches}


def archive_evidence(role, groups, since, until):
    match = archive_match(groups)
    if match is None:
        return []
    deadline = time.monotonic() + 1.25
    rows = []
    try:
        with closing(sqlite3.connect(INDEX_PATH.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
            db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
            result = db.execute("""
                SELECT doc.file, doc.seq, doc.ts, doc.text, conv.source, conv.machine, conv.project, conv.title,
                       doc.role, doc.branch
                FROM doc JOIN conv ON doc.conv_id=conv.conv_id
                WHERE doc MATCH ? AND doc.kind='text' AND doc.role IN ('user', 'assistant') AND doc.ts>=? AND doc.ts<?
                ORDER BY doc.rowid DESC LIMIT 48
            """, (match, since, until))
            rows.extend(result)
    except sqlite3.OperationalError:
        pass
    # Stream FTS candidates in rowid order, then rank the small window by branch and timestamp.
    hits = {"user": {}, "assistant": {}}
    for file, seq, ts, body, source, machine, project, title, author, branch in sorted(
            rows, key=lambda row: (row[-1], -row[2])):
        if author == "user":
            body = original_user_text(source, body)
        folded = body.casefold()
        if _row_matches_groups(folded, (machine or "").casefold(), (title or "").casefold(), (project or "").casefold(), ts, groups):
            file = file.replace("\\", "/")
            hits[author].setdefault((file, seq), dict(file=file, seq=seq, ts=ts, preview=evidence_excerpt(body, groups),
                                                     source=source, machine=machine, project=project, title=title, role=author))
    other = "assistant" if role == "user" else "user"
    return interleave_hits(hits[role].values(), hits[other].values())


def evidence_context(con, request):
    file, seq, ts = request["file"], int(request["seq"]), int(request["ts"])
    full = request.get("full", False)
    complete_anchor = request.get("complete_anchor", False)
    lo, hi = (seq, seq) if full else (seq - 4, seq + 4)
    rows = con.execute("SELECT seq, role, ts, body FROM message WHERE file=? AND seq BETWEEN ? AND ? ORDER BY seq",
                       (file, lo, hi)).fetchall()
    if not any(row[0] == seq and row[2] == ts for row in rows):
        path = (SESSIONS / file).resolve()
        if not path.is_relative_to(SESSIONS.resolve()) or path.suffix != ".jsonl":
            return {"rows": []}
        _, docs = parse_file(path, text_since=0)
        messages = {}
        for number, role, stamp, text in archive_messages(docs, 0):
            if lo <= number <= hi:
                messages.setdefault((number, role, stamp), []).append(text)
        rows = [(*key, "\n".join(blocks)) for key, blocks in messages.items()]
        if not any(row[0] == seq and row[2] == ts for row in rows):
            return {"rows": []}
    rows = [row for row in rows if row[0] != seq or row[2] == ts]
    rows = sorted(sorted(rows, key=lambda row: abs(row[0] - seq))[:5], key=lambda row: row[0])
    context = []
    for number, role, _, body in rows:
        limit = len(body) if full else (12000 if complete_anchor and number == seq else 650)
        context.append(dict(seq=number, role=role, body=body[:limit], truncated=len(body) > limit))
    return {"rows": context}


_TOOL_BRIEF_KEYS = (
    "file_path", "TargetFile", "Path", "path", "command", "CommandLine",
    "pattern", "query", "SearchPath", "title", "url",
)
_CMD_NAME_RE = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
_CMD_ARGS_RE = re.compile(r"<command-args>\s*(.*?)\s*</command-args>", re.S)
_ATTACHMENT_LABELS = {"image": "图片", "document": "文档", "audio": "音频", "video": "视频"}


def _compact_brief(text, limit=120):
    collapsed = " ".join((text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit - 1] + "…"


def _resolve_session_path(rel_file):
    if not isinstance(rel_file, str) or not rel_file.strip():
        raise ValueError("缺少会话路径")
    sessions_root = SESSIONS.resolve()
    rel = rel_file.replace("\\", "/")
    try:
        path = (sessions_root / rel).resolve()
    except (OSError, ValueError) as error:
        raise ValueError("会话路径无效") from error
    if not path.is_relative_to(sessions_root) or path.suffix != ".jsonl" or not path.is_file():
        raise ValueError("找不到该对话的归档文件")
    return path


def _summarize_activity_block(kind, text, block):
    if kind == "think":
        return "思考", _compact_brief(text), False
    if kind.startswith("tool:"):
        tool_name = kind[5:] or "tool"
        brief = ""
        raw_input = block.get("input") if isinstance(block, dict) else None
        if isinstance(raw_input, dict):
            for key in _TOOL_BRIEF_KEYS:
                val = raw_input.get(key)
                if isinstance(val, (str, int, float)) and str(val).strip():
                    brief = _compact_brief(str(val))
                    break
        if not brief:
            brief = _compact_brief(text)
        return tool_name, brief, False
    if kind == "command":
        name_m = _CMD_NAME_RE.search(text)
        args_m = _CMD_ARGS_RE.search(text)
        if name_m:
            cname = _compact_brief(name_m.group(1), 40) or "命令"
            cargs = _compact_brief(args_m.group(1), 120) if args_m else _compact_brief(text)
            return cname, cargs, False
        return "命令", _compact_brief(text), False
    if kind == "tool_result":
        is_error = (isinstance(block, dict) and bool(block.get("is_error"))) or text.startswith("[ERROR]")
        clean = text[8:].lstrip() if text.startswith("[ERROR] ") else text
        return ("错误" if is_error else "工具结果"), _compact_brief(clean), is_error
    return kind, _compact_brief(text), False


def _build_activity_group(entries):
    think_count = 0
    tool_count = 0
    command_count = 0
    result_count = 0
    error_count = 0
    tool_names = []
    seen_tools = set()
    for entry in entries:
        k = entry["kind"]
        if k == "think":
            think_count += 1
        elif k.startswith("tool:"):
            tool_count += 1
            tname = entry["name"]
            if tname and tname not in seen_tools:
                seen_tools.add(tname)
                tool_names.append(tname)
        elif k == "command":
            command_count += 1
        elif k == "tool_result":
            result_count += 1
        if entry["isError"]:
            error_count += 1

    parts = []
    if think_count:
        parts.append(f"思考 {think_count}")
    if tool_count:
        names_preview = ", ".join(tool_names[:4])
        if len(tool_names) > 4:
            names_preview += f" 等{len(tool_names)}种"
        parts.append(f"工具调用 {tool_count} ({names_preview})" if names_preview else f"工具调用 {tool_count}")
    if command_count:
        parts.append(f"命令 {command_count}")
    if result_count and not tool_count and not command_count:
        parts.append(f"工具结果 {result_count}")
    elif result_count and (error_count > 0 or (tool_count == 0)):
        parts.append(f"返回 {result_count}")
    if error_count:
        parts.append(f"含 {error_count} 错误")

    summary = " · ".join(parts) if parts else f"中间步骤 {len(entries)}"
    cap = 60
    return {
        "kind": "activity",
        "seq": entries[0]["seq"],
        "ts": entries[0]["ts"],
        "thinkCount": think_count,
        "toolCount": tool_count,
        "commandCount": command_count,
        "resultCount": result_count,
        "errorCount": error_count,
        "summary": summary,
        "totalEntries": len(entries),
        "truncatedEntries": max(0, len(entries) - cap),
        "entries": [
            {k: v for k, v in e.items() if k != "ts"}
            for e in entries[:cap]
        ],
    }


def _collect_dialog_items(path, source, project):
    conv_id = ""
    archive_id = ""
    title = ""
    items = []
    pending_activities = []

    def flush_activities():
        if pending_activities:
            items.append(_build_activity_group(pending_activities))
            pending_activities.clear()

    for seq, raw in enumerate(iter_lines(path), 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue

        if source == "antigravity" and row.get("subtype") == "antigravity_archive_metadata":
            metadata = row.get("antigravityArchive") or {}
            if metadata.get("schema") == 1:
                project = metadata.get("project") or project
                title = metadata.get("title") or title
        elif source == "claude" and row.get("subtype") == "claude_archive_metadata":
            metadata = row.get("claudeArchive") or {}
            if metadata.get("schema") in (1, 2):
                archive_id = str(row.get("sessionId") or "")
        elif source == "t3code" and row.get("subtype") == "t3code_archive_metadata":
            metadata = row.get("t3codeArchive") or {}
            if metadata.get("schema") in (1, 2):
                archive_id = str(row.get("sessionId") or archive_id)
                project = metadata.get("project") or project
                title = metadata.get("title") or title
        conv_id = archive_id or str(row.get("sessionId") or conv_id)

        ts = stamp_ms(str(row.get("timestamp") or ""))
        role = str(row.get("type") or "")
        branch = bool(row.get("isSidechain") or row.get("cursorBranch"))
        msg_obj = row.get("message") if isinstance(row.get("message"), dict) else {}
        msg_content = msg_obj.get("content") or []
        if isinstance(msg_content, str):
            msg_content = [{"type": "text", "text": msg_content}]
        if not isinstance(msg_content, list):
            msg_content = []

        if role == "system" or role == "meta":
            for block in msg_content:
                if not isinstance(block, dict):
                    continue
                _, btext = block_kind_text(block)
                if btext and btext.strip() and not title:
                    first_line = btext.strip().splitlines()[0]
                    title = re.sub(r"^标题[：:]\s*", "", first_line)[:300]
            continue

        if role == "user":
            if generated_user_row(source, row):
                for bidx, block in enumerate(msg_content):
                    if not isinstance(block, dict):
                        continue
                    bkind, btext = block_kind_text(block)
                    if bkind and bkind != "text" and btext.strip():
                        name, brief, is_err = _summarize_activity_block(bkind, btext, block)
                        pending_activities.append({
                            "seq": seq, "blockIdx": bidx, "ts": ts,
                            "kind": bkind, "name": name, "brief": brief, "isError": is_err,
                        })
                continue

            user_blocks = row["cursorUserInput"] if (source == "cursor" and "cursorUserInput" in row) else msg_content
            if isinstance(user_blocks, str):
                user_blocks = [{"type": "text", "text": user_blocks}]
            if not isinstance(user_blocks, list):
                user_blocks = []

            texts = []
            attachments = []
            for block in user_blocks:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "")
                if btype == "text":
                    cleaned = original_user_text(source, str(block.get("text") or ""))
                    if cleaned:
                        texts.append(cleaned)
                elif btype in _ATTACHMENT_LABELS:
                    attachments.append(f"[{_ATTACHMENT_LABELS[btype]}]")

            if texts or attachments:
                flush_activities()
                body = "\n".join(texts)
                full_len = len(body)
                clipped = body[:32000]
                if items and items[-1]["kind"] == "user" and items[-1]["seq"] == seq:
                    prev_text = items[-1]["text"]
                    combined = (prev_text + "\n" + body) if prev_text else body
                    items[-1]["text"] = combined[:32000]
                    items[-1]["fullLength"] = len(combined)
                    items[-1]["truncated"] = len(combined) > 32000
                    if attachments:
                        items[-1]["attachments"].extend(attachments)
                else:
                    items.append({
                        "kind": "user",
                        "seq": seq,
                        "ts": ts,
                        "text": clipped,
                        "truncated": full_len > 32000,
                        "fullLength": full_len,
                        "branch": branch,
                        "attachments": attachments,
                    })

            # Collect any tool_result blocks carried inside raw user messages.
            for bidx, block in enumerate(msg_content):
                if not isinstance(block, dict):
                    continue
                bkind, btext = block_kind_text(block)
                if bkind and bkind != "text" and btext.strip():
                    name, brief, is_err = _summarize_activity_block(bkind, btext, block)
                    pending_activities.append({
                        "seq": seq, "blockIdx": bidx, "ts": ts,
                        "kind": bkind, "name": name, "brief": brief, "isError": is_err,
                    })
            continue

        if role == "assistant":
            model = str(msg_obj.get("model") or row.get("t3Model") or row.get("cursorModel") or "").strip()
            if model in ("<synthetic>", "default"):
                model = ""
            for bidx, block in enumerate(msg_content):
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "")
                if btype == "text":
                    btext = str(block.get("text") or "").strip()
                    if not btext:
                        continue
                    flush_activities()
                    if items and items[-1]["kind"] == "assistant" and items[-1]["seq"] == seq:
                        combined = items[-1]["text"] + "\n" + btext
                        items[-1]["text"] = combined[:32000]
                        items[-1]["fullLength"] = len(combined)
                        items[-1]["truncated"] = len(combined) > 32000
                    else:
                        items.append({
                            "kind": "assistant",
                            "seq": seq,
                            "ts": ts,
                            "text": btext[:32000],
                            "truncated": len(btext) > 32000,
                            "fullLength": len(btext),
                            "branch": branch,
                            "model": model,
                        })
                else:
                    bkind, btext = block_kind_text(block)
                    if bkind and btext.strip():
                        name, brief, is_err = _summarize_activity_block(bkind, btext, block)
                        pending_activities.append({
                            "seq": seq, "blockIdx": bidx, "ts": ts,
                            "kind": bkind, "name": name, "brief": brief, "isError": is_err,
                        })

    flush_activities()
    if not conv_id:
        conv_id = path.stem
    if not title:
        title = re.sub(r"_[0-9a-fA-F]{6,8}$", "", path.stem).replace("_", " ")
    return project, title, items, conv_id


def load_conversation(request):
    path = _resolve_session_path(request["file"])
    meta = parse_meta(path)
    source, machine, project = meta if meta else ("", "", "")
    project, title, items, conv_id = _collect_dialog_items(path, source, project)

    anchor_seq = int(request.get("anchorSeq") or 0)
    dialog_indices = [idx for idx, it in enumerate(items) if it["kind"] in ("user", "assistant")]
    for d_num, idx in enumerate(dialog_indices, 1):
        items[idx]["dialogIndex"] = d_num
    dialog_count = len(dialog_indices)
    if anchor_seq > 0 and dialog_indices:
        exact = [idx for idx in dialog_indices if items[idx]["seq"] == anchor_seq]
        anchor_idx = exact[0] if exact else min(dialog_indices, key=lambda idx: abs(items[idx]["seq"] - anchor_seq))
    elif anchor_seq > 0 and items:
        anchor_idx = min(range(len(items)), key=lambda idx: abs(items[idx]["seq"] - anchor_seq))
    else:
        anchor_idx = 0

    total_items = len(items)
    window_limit = min(400, max(40, int(request.get("windowLimit") or 300)))
    req_start = request.get("windowStart")
    if total_items <= window_limit and req_start is None:
        w_start, w_end = 0, total_items
    elif req_start is not None:
        w_start = max(0, min(max(0, total_items - 1), int(req_start)))
        w_end = min(total_items, w_start + window_limit)
    else:
        half = window_limit // 2
        w_start = max(0, min(total_items - window_limit, anchor_idx - half))
        w_end = min(total_items, w_start + window_limit)

    window_items = items[w_start:w_end]
    local_anchor = (anchor_idx - w_start) if (items and w_start <= anchor_idx < w_end) else -1

    highlight_terms = []
    raw_query = (request.get("query") or "").strip()
    if raw_query:
        try:
            parsed = parse_query(raw_query)
            seen_terms = set()
            for group in parsed.groups:
                for term in group:
                    if term.field == "body" and not term.negated and not _has_inner_wildcard(term):
                        core = _core_pattern(term)
                        if core and core not in seen_terms:
                            seen_terms.add(core)
                            highlight_terms.append(core)
                            if len(highlight_terms) >= 6:
                                break
                if len(highlight_terms) >= 6:
                    break
        except ValueError:
            pass

    return {
        "file": request["file"].replace("\\", "/"),
        "sessionId": conv_id,
        "source": source,
        "machine": machine,
        "project": project,
        "title": title,
        "userCount": sum(1 for it in items if it["kind"] == "user"),
        "assistantCount": sum(1 for it in items if it["kind"] == "assistant"),
        "dialogCount": dialog_count,
        "activityCount": sum(it["totalEntries"] for it in items if it["kind"] == "activity"),
        "totalItems": total_items,
        "windowStart": w_start,
        "windowEnd": w_end,
        "hasEarlier": w_start > 0,
        "hasLater": w_end < total_items,
        "anchorSeq": anchor_seq,
        "anchorIndex": local_anchor,
        "highlightTerms": highlight_terms,
        "items": window_items,
    }


def load_conversation_detail(request):
    path = _resolve_session_path(request["file"])
    meta = parse_meta(path)
    source = meta[0] if meta else ""
    target_seq = int(request["seq"])
    block_idx = request.get("blockIdx")
    full = bool(request.get("full", False))

    for seq, raw in enumerate(iter_lines(path), 1):
        if seq != target_seq:
            continue
        raw = raw.strip()
        if not raw:
            break
        row = json.loads(raw)
        role = str(row.get("type") or "")
        msg_content = ((row.get("message") or {}).get("content")) or []
        if isinstance(msg_content, str):
            msg_content = [{"type": "text", "text": msg_content}]
        if not isinstance(msg_content, list):
            msg_content = []

        if block_idx is not None:
            idx = int(block_idx)
            if 0 <= idx < len(msg_content) and isinstance(msg_content[idx], dict):
                _, btext = block_kind_text(msg_content[idx])
                full_len = len(btext)
                clipped = btext if full else btext[:24000]
                return {"text": clipped, "truncated": (not full) and full_len > 24000, "fullLength": full_len}
            raise ValueError("找不到对应的步骤详情")

        user_blocks = row["cursorUserInput"] if (role == "user" and source == "cursor" and "cursorUserInput" in row) else msg_content
        if isinstance(user_blocks, str):
            user_blocks = [{"type": "text", "text": user_blocks}]
        parts = []
        for block in user_blocks:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            txt = str(block.get("text") or "")
            if role == "user":
                txt = original_user_text(source, txt)
            else:
                txt = txt.strip()
            if txt:
                parts.append(txt)
        body = "\n".join(parts)
        full_len = len(body)
        clipped = body if full else body[:24000]
        return {"text": clipped, "truncated": (not full) and full_len > 24000, "fullLength": full_len}

    raise ValueError("找不到对应的对话条目")


def indexed_activity(cutoff):
    if not INDEX_PATH.is_file():
        return {}
    try:
        with closing(sqlite3.connect(INDEX_PATH.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as con:
            return {file.replace("\\", "/"): timestamp for file, timestamp in
                    con.execute("SELECT file, last_at FROM conv WHERE last_at >= ?", (cutoff,))}
    except sqlite3.Error:
        return {}


def archive_messages(docs, cutoff):
    for doc in docs:
        if doc["kind"] != "text" or doc["role"] not in ROLES or doc["ts"] < cutoff:
            continue
        yield doc["seq"], doc["role"], doc["ts"], doc["text"]


def replace_archive(con, relative, version, conv, docs, cutoff):
    messages = {}
    for seq, role, ts, body in archive_messages(docs, cutoff):
        messages.setdefault((seq, role, ts), []).append(body)
    rows = []
    for (seq, role, ts), blocks in messages.items():
        body = "\n".join(blocks)
        rows.append((relative, seq, role, ts, body, body.casefold(),
                     conv["source"], conv["machine"], conv["project"], conv["title"]))
    with con:
        con.execute("DELETE FROM message WHERE file=?", (relative,))
        con.executemany("INSERT INTO message VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        con.execute("INSERT OR REPLACE INTO archive VALUES (?, ?, ?)", (relative, *version))


def _iter_archive_fingerprints(roots):
    sessions_root = SESSIONS
    for root in roots:
        if not root.is_dir():
            continue
        base_prefix = "" if root == sessions_root else root.relative_to(sessions_root).as_posix().rstrip("/") + "/"
        stack = [(root, base_prefix)]
        while stack:
            directory, prefix = stack.pop()
            try:
                with os.scandir(directory) as iterator:
                    entries = list(iterator)
            except OSError:
                continue
            manifests = {entry.name for entry in entries if entry.name.endswith(".parts.json")}
            subdirs = []
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append((Path(entry.path), f"{prefix}{entry.name}/"))
                    elif entry.name.endswith(".jsonl") and not is_continuation(entry.name):
                        path = Path(entry.path)
                        relative = f"{prefix}{entry.name}"
                        if (entry.name[:-6] + ".parts.json") in manifests:
                            version = fingerprint(path)
                        else:
                            stat = entry.stat(follow_symlinks=False)
                            version = (stat.st_mtime, stat.st_size)
                        yield path, relative, version
                except (OSError, ValueError):
                    continue
            for sub in reversed(subdirs):
                stack.append(sub)


def scan_archives(cache, cutoff, known_recent, emit, report=None, unresolved=None, stats=None, sources=None):
    if not SESSIONS.is_dir():
        if stats is not None:
            stats.update(
                total_files=0, candidates=0, candidate_mb=0.0, changed=0,
                removed=0, unresolved=0, walk_s=0.0, parse_s=0.0,
                replace_s=0.0, prune_s=0.0, slowest=[],
            )
        return 0
    roots = [SESSIONS] if sources is None else [SESSIONS / src for src in sources]
    seen = set()
    changed = 0
    parse_s = 0.0
    replace_s = 0.0
    unresolved_count = 0
    slow_items = []
    with closing(open_cache(cache)) as con:
        walk_started = time.monotonic()
        known = {row["file"]: (row["mtime"], row["size"]) for row in con.execute("SELECT * FROM archive")}
        candidates = []
        for path, relative, version in _iter_archive_fingerprints(roots):
            seen.add(relative)
            if version == known.get(relative):
                continue
            if relative not in known and relative not in known_recent and version[0] * 1000 < cutoff:
                continue
            active_at = max(version[0] * 1000, known_recent.get(relative, 0))
            candidates.append((active_at, path, relative, version))
        candidates.sort(key=lambda item: item[0], reverse=True)
        walk_s = time.monotonic() - walk_started
        candidate_mb = sum(item[3][1] for item in candidates) / (1024 * 1024)
        last_update = time.monotonic()
        last_report = last_update
        total = len(candidates) + 1  # The last unit includes deletions and pruning.
        if report:
            report(0, total)
        for index, (_, path, relative, version) in enumerate(candidates, 1):
            item_started = time.monotonic()
            try:
                parse_started = time.monotonic()
                conv, docs = parse_file(path, text_since=cutoff)
                valid = bool(conv) and version == fingerprint(path)
                parse_s += time.monotonic() - parse_started
                if not valid:
                    unresolved_count += 1
                    if unresolved is not None:
                        unresolved.add(relative)
                    continue
                replace_started = time.monotonic()
                replace_archive(con, relative, version, conv, docs, cutoff)
                replace_s += time.monotonic() - replace_started
                changed += 1
                item_elapsed = time.monotonic() - item_started
                if item_elapsed >= 0.2:
                    slow_items.append((item_elapsed, version[1], relative))
                if changed == 1 or time.monotonic() - last_update > 0.20:
                    emit(event="updated")
                    last_update = time.monotonic()
            except (OSError, ValueError):
                unresolved_count += 1
                if unresolved is not None:
                    unresolved.add(relative)
                continue
            finally:
                if report and (index == len(candidates) or time.monotonic() - last_report >= 0.2):
                    report(index, total)
                    last_report = time.monotonic()
        prune_started = time.monotonic()
        if sources is None:
            removed = [(file,) for file in known.keys() - seen]
        else:
            prefixes = tuple(f"{src}/" for src in sources)
            scoped_known = {file for file in known if file.startswith(prefixes)}
            removed = [(file,) for file in scoped_known - seen]
        with con:
            if removed:
                con.executemany("DELETE FROM message WHERE file=?", removed)
                con.executemany("DELETE FROM archive WHERE file=?", removed)
            if sources is None:
                con.execute("DELETE FROM message WHERE ts < ?", (cutoff,))
        prune_s = time.monotonic() - prune_started
        if stats is not None:
            slow_items.sort(key=lambda item: item[0], reverse=True)
            stats.update(
                total_files=len(seen),
                candidates=len(candidates),
                candidate_mb=candidate_mb,
                changed=changed,
                removed=len(removed),
                unresolved=unresolved_count,
                walk_s=walk_s,
                parse_s=parse_s,
                replace_s=replace_s,
                prune_s=prune_s,
                slowest=[
                    f"{rel}:{sec:.2f}s({size / 1048576:.1f}MB)"
                    for sec, size, rel in slow_items[:3]
                ],
            )
        if changed or removed:
            emit(event="updated")
        return changed + len(removed)


def log_refresh(message, log_path=None):
    target = Path(log_path) if log_path is not None else REFRESH_LOG
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"{stamp} [pid={os.getpid()}] {message}\n"
    with _LOG_LOCK:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError:
            pass


def collect(source, cutoff, log_path=None):
    started = time.monotonic()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if source == "cursor":
        env["PYTHONPATH"] = str(REPO / "01_collector" / "Cursor")
    script = REPO / "01_collector" / "scripts" / f"export_{source}.py"
    process = subprocess.run(
        [sys.executable, "-B", "-u", str(script), "--recent-since", str(cutoff)],
        cwd=REPO, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if os.name == "nt" else 0)
    elapsed = time.monotonic() - started
    detail = ""
    stderr = getattr(process, "stderr", None)
    if process.returncode != 0 and isinstance(stderr, str) and stderr:
        lines = [line.strip() for line in stderr.splitlines() if line.strip()]
        if lines:
            tail = " ".join(lines[-1].split())[:200]
            detail = f" stderr={tail}"
    log_refresh(
        f"collect source={source} since={cutoff} exit={process.returncode} "
        f"seconds={elapsed:.3f}{detail}",
        log_path=log_path,
    )
    return process.returncode


def refresh(cache, cutoff, sources, emit, *, launch_ms=None, log_path=None):
    start = time.monotonic()
    log_path = Path(log_path) if log_path is not None else refresh_log_path(cache)
    total_units = len(sources) + 1
    completed = 0
    started_ms = int(time.time() * 1000)
    with closing(open_cache(cache)) as con:
        checkpoints = dict(con.execute("SELECT source, started FROM last_collection"))
    checkpoint_desc = []
    source_since = {}
    for source in sources:
        if source in checkpoints:
            age_s = max(0, int((started_ms - checkpoints[source]) / 1000))
            checkpoint_desc.append(f"{source}:-{age_s}s")
            previous = checkpoints[source]
        else:
            checkpoint_desc.append(f"{source}:default-2d")
            previous = started_ms - 2 * DAY * 1000
        source_since[source] = max(cutoff, previous - 2000)
    log_refresh(
        f"refresh start sources={','.join(sources) or '-'} cutoff={cutoff} "
        f"checkpoints={','.join(checkpoint_desc) or '-'}",
        log_path=log_path,
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {
            source: pool.submit(collect, source, source_since[source], log_path)
            for source in sources
        }

        def index_batch(units, stage, scan_sources=None):
            unresolved = set()
            stats = {}
            batch_started = time.monotonic()

            def report(done, total):
                fraction = (completed + units * done / total) / total_units
                emit(event="progress", fraction=fraction, phase="index",
                     done=done, total=total - 1, pending=list(jobs))

            scan_archives(cache, cutoff, recent, emit, report, unresolved, stats=stats, sources=scan_sources)
            slow_part = f" slowest={','.join(stats['slowest'])}" if stats.get("slowest") else ""
            log_refresh(
                f"index stage={stage} total_s={time.monotonic() - batch_started:.3f} "
                f"walk_s={stats['walk_s']:.3f} parse_s={stats['parse_s']:.3f} "
                f"replace_s={stats['replace_s']:.3f} prune_s={stats['prune_s']:.3f} "
                f"files={stats['total_files']} candidates={stats['candidates']} "
                f"cand_mb={stats['candidate_mb']:.1f} changed={stats['changed']} "
                f"removed={stats['removed']} unresolved={len(unresolved)}{slow_part}",
                log_path=log_path,
            )
            return unresolved

        def report_collection():
            emit(event="progress", fraction=completed / total_units,
                 phase="collect", pending=list(jobs))

        report_collection()
        recent_started = time.monotonic()
        recent = indexed_activity(cutoff)
        log_refresh(
            f"indexed_activity seconds={time.monotonic() - recent_started:.3f} count={len(recent)}",
            log_path=log_path,
        )
        unresolved = index_batch(1, "initial", scan_sources=None)
        completed += 1
        errors = []
        while jobs:
            report_collection()
            # Wait for at least one collector without polling or publishing
            # duplicate progress events while the pending set is unchanged.
            wait(jobs.values(), return_when=FIRST_COMPLETED)
            done = [source for source, job in jobs.items() if job.done()]
            for source in done:
                try:
                    if jobs.pop(source).result() != 0:
                        errors.append(source)
                    else:
                        with closing(open_cache(cache)) as con, con:
                            con.execute("INSERT OR REPLACE INTO last_collection VALUES (?, ?)",
                                        (source, started_ms))
                except OSError:
                    errors.append(source)
            unresolved = index_batch(len(done), f"after={','.join(done)}", scan_sources=done)
            completed += len(done)
        if unresolved:
            errors.append("归档索引")
    elapsed = time.monotonic() - start
    launch_part = (
        f" launch_to_done_s={max(0.0, (time.time() * 1000 - launch_ms) / 1000):.3f}"
        if launch_ms is not None
        else ""
    )
    log_refresh(
        f"refresh finished seconds={elapsed:.3f}{launch_part} errors={','.join(errors) or '-'}",
        log_path=log_path,
    )
    emit(event="finished", errors=errors, seconds=round(elapsed, 3))


_FACETS_CACHE = {"key": None, "data": None}


def collect_facets(con):
    """Collect distinct machines and project roots sorted by unique conversation count."""
    index_sig = None
    if INDEX_PATH.is_file():
        try:
            st = INDEX_PATH.stat()
            wal = Path(str(INDEX_PATH) + "-wal")
            wal_sig = (wal.stat().st_mtime, wal.stat().st_size) if wal.is_file() and wal.stat().st_size > 0 else (0, 0)
            index_sig = (str(INDEX_PATH), st.st_mtime, st.st_size, wal_sig)
        except OSError:
            index_sig = None
    cache_row = con.execute("SELECT COUNT(*), COALESCE(MAX(ts), 0) FROM message").fetchone()
    cache_sig = (int(cache_row[0]), int(cache_row[1])) if cache_row else (0, 0)
    key = (index_sig, cache_sig)
    if _FACETS_CACHE["key"] == key and _FACETS_CACHE["data"] is not None:
        return _FACETS_CACHE["data"]

    by_file = {}
    if INDEX_PATH.is_file():
        try:
            with closing(sqlite3.connect(INDEX_PATH.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                for file, machine, project in db.execute(
                    "SELECT file, machine, project FROM conv WHERE coalesce(machine, '') != '' OR coalesce(project, '') != ''"
                ):
                    norm_file = (file or "").replace("\\", "/")
                    if norm_file:
                        by_file[norm_file] = (machine or "", project or "")
        except (OSError, sqlite3.Error):
            pass

    for file, machine, project in con.execute(
        "SELECT DISTINCT file, machine, project FROM message WHERE coalesce(machine, '') != '' OR coalesce(project, '') != ''"
    ):
        norm_file = (file or "").replace("\\", "/")
        if norm_file:
            prev_m, prev_p = by_file.get(norm_file, ("", ""))
            by_file[norm_file] = (machine or prev_m, project or prev_p)

    def aggregate(col_idx, placeholders=frozenset()):
        buckets = {}
        for pair in by_file.values():
            val = pair[col_idx].strip()
            if not val:
                continue
            low = val.casefold()
            entry = buckets.get(low)
            if entry is None:
                buckets[low] = [1, {val: 1}]
            else:
                entry[0] += 1
                entry[1][val] = entry[1].get(val, 0) + 1
        rows = []
        for low, (total, spellings) in buckets.items():
            canonical = max(spellings.items(), key=lambda kv: (kv[1], kv[0]))[0]
            rows.append((low in placeholders, -total, low, {"value": canonical, "count": total}))
        rows.sort(key=lambda row: (row[0], row[1], row[2]))
        return [row[3] for row in rows]

    data = {
        "machines": aggregate(0),
        "projects": aggregate(1, placeholders=frozenset({"无项目", "unknown", "_no_project"})),
    }
    _FACETS_CACHE["key"] = key
    _FACETS_CACHE["data"] = data
    return data


def main():
    py_start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--archive-only", action="store_true")
    parser.add_argument("--refresh-only", action="store_true")
    parser.add_argument("--launch-ms", type=int, default=None)
    args = parser.parse_args()
    log_path = refresh_log_path(args.cache)
    now = int(time.time() * 1000)
    cutoff = query_cutoff(30, now)
    sources = () if args.archive_only else ("cursor", "codex", "claude")
    if not args.archive_only and antigravity_home().is_dir():
        sources += ("antigravity",)
    if not args.archive_only and state_db_path(t3code_home()).is_file():
        sources += ("t3code",)
    lock = threading.Lock()
    first_response = threading.Event()

    def emit(**message):
        with lock:
            try:
                print(json.dumps(message, ensure_ascii=False), flush=True)
            except (BrokenPipeError, OSError):
                pass

    def update():
        try:
            if args.archive_only and args.cache != CACHE:
                refresh(args.cache, cutoff, sources, emit, launch_ms=args.launch_ms, log_path=log_path)
            else:
                with collector_lock(REPO, "quick-search"):
                    refresh(args.cache, cutoff, sources, emit, launch_ms=args.launch_ms, log_path=log_path)
        except CollectorBusy:
            log_refresh("refresh busy", log_path=log_path)
            emit(event="busy")
        except (OSError, sqlite3.Error, ValueError) as error:
            log_refresh(f"refresh failed detail={error}", log_path=log_path)
            emit(event="failed", detail=str(error))

    init_started = time.monotonic()
    init_cache(args.cache)
    init_s = time.monotonic() - init_started
    launch_part = (
        f" launch_to_py_s={max(0.0, (time.time() * 1000 - args.launch_ms) / 1000):.3f}"
        if args.launch_ms is not None
        else ""
    )
    log_refresh(
        f"startup sources={','.join(sources) or '-'} init_cache_s={init_s:.3f}{launch_part} cache={args.cache}",
        log_path=log_path,
    )
    if args.refresh_only:
        update()
        return
    def update_after_first_response():
        first_response.wait(timeout=4.0)
        update()

    def find_archived(request, stop):
        try:
            response = archive_page(request, cutoff, now, stop)
        except sqlite3.OperationalError as error:
            response = {"error": ("全库查询超时，已保留近期结果" if error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
                                  else "暂时无法读取全库索引，已保留近期结果")}
        except (ValueError, TimeoutError, sqlite3.Error) as error:
            response = {"error": str(error)}
        if not stop.is_set():
            emit(id=request["id"], **response)

    thread = threading.Thread(target=update_after_first_response)
    thread.start()
    with ThreadPoolExecutor(max_workers=1) as archive_worker, closing(open_cache(args.cache)) as con:
        archive_stop = threading.Event()
        for line in sys.stdin:
            request = json.loads(line)
            if request.get("cancel_archive"):
                archive_stop.set()
                continue
            if request.get("archive_page"):
                archive_stop.set()
                archive_stop = threading.Event()
                archive_worker.submit(find_archived, request, archive_stop)
                continue
            is_first = not first_response.is_set()
            req_started = time.monotonic() if is_first else 0.0
            req_kind = (
                "research" if request.get("research")
                else "context" if request.get("context")
                else "conversation" if request.get("conversation")
                else "conversation_detail" if request.get("conversation_detail")
                else "copy" if request.get("copy")
                else "facets" if request.get("facets")
                else "search"
            )
            hits_part = ""
            try:
                if request.get("research"):
                    result = search_evidence(con, request, cutoff)
                elif request.get("context"):
                    result = evidence_context(con, request)
                elif request.get("conversation"):
                    result = load_conversation(request)
                elif request.get("conversation_detail"):
                    result = load_conversation_detail(request)
                elif request.get("facets"):
                    result = collect_facets(con)
                elif request.get("copy"):
                    result = copy_message(con, request)
                else:
                    parsed = parse_query(request["query"], now=now)
                    limit_val = min(1000, max(1, int(request["limit"])))
                    offset_val = max(0, int(request["offset"]))
                    if parsed.has_date:
                        eff_since = max(cutoff, parsed.date_since_ms or 0)
                        eff_until = parsed.date_until_ms
                        if eff_until is not None and eff_since >= eff_until:
                            result = {"hits": [], "more": False}
                            meta = _query_meta_payload(parsed, cutoff)
                            if meta:
                                result["queryMeta"] = meta
                        else:
                            result = search(con, request["role"], request["query"],
                                            offset_val, limit_val, eff_since, until=eff_until,
                                            now=now, parsed=parsed, cache_cutoff=cutoff)
                    else:
                        until_days = request.get("until_days")
                        until = query_cutoff(until_days, now) if until_days else None
                        since = max(cutoff, query_cutoff(request.get("days", 0), now))
                        if until is not None and since >= until:
                            result = {"hits": [], "more": False}
                            meta = _query_meta_payload(parsed, cutoff)
                            if meta:
                                result["queryMeta"] = meta
                        else:
                            result = search(con, request["role"], request["query"],
                                            offset_val, limit_val, since, until=until,
                                            now=now, parsed=parsed, cache_cutoff=cutoff)
                    result["earliestTs"] = earliest_history_ts(con)
                    if is_first:
                        hits_part = f" hits={len(result.get('hits', []))}"
                emit(id=request["id"], **result)
            except (ValueError, sqlite3.Error) as error:
                if is_first:
                    hits_part = f" error={error}"
                emit(id=request["id"], error=str(error))
            finally:
                if is_first:
                    query_s = time.monotonic() - req_started
                    py_to_first_s = time.monotonic() - py_start
                    launch_first = (
                        f" launch_to_first_s={max(0.0, (time.time() * 1000 - args.launch_ms) / 1000):.3f}"
                        if args.launch_ms is not None
                        else ""
                    )
                    ui_ctor = request.get("ui_ctor_ms")
                    ui_loaded = request.get("ui_loaded_ms")
                    ui_part = ""
                    if ui_ctor is not None:
                        ui_part += f" ui_ctor_s={max(0.0, int(ui_ctor) / 1000):.3f}"
                    if ui_loaded is not None:
                        ui_part += f" ui_loaded_s={max(0.0, int(ui_loaded) / 1000):.3f}"
                    log_refresh(
                        f"first_request kind={req_kind} query_s={query_s:.3f} "
                        f"py_to_first_s={py_to_first_s:.3f}{launch_first}{ui_part}{hits_part}",
                        log_path=log_path,
                    )
                first_response.set()
        archive_stop.set()
    first_response.set()
    thread.join()


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    main()

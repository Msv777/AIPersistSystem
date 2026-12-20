"""Extract textbox input from the envelopes persisted by each client."""

import re


_CODEX_RULES = re.compile(
    r"^# AGENTS\.md instructions\b[^\n]*\r?\n\s*<INSTRUCTIONS>", re.I)
_CODEX_ENVELOPE = re.compile(
    r"^<(environment_context|external_codex_apps_[\w-]+|heartbeat|"
    r"send_user_message_question_reply|in-app-browser-context|codex_internal_context)"
    r"\b[^>]*>", re.I)
_CURSOR_ENVELOPE = re.compile(r"^<(timestamp|system_notification)\b[^>]*>", re.I)
_CURSOR_QUERY = re.compile(r"^<user_query>\s*(.*?)\s*</user_query>(?=\s|$)", re.I | re.S)
_CURSOR_ATTACHMENT = re.compile(r"(?:\A|\r?\n\r?\n)\*\*Attached:\*\* `[^\r\n`]+`\r?\n\r?\n`{3,}")
_CLAUDE_ENVELOPE = re.compile(r"^<(system-reminder|task-notification)\b[^>]*>", re.I)
_CLAUDE_COMMAND = re.compile(r"^<(?:local-command-(?:caveat|stdout|stderr)|command-name)\b", re.I)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CLAUDE_REMINDER_TAIL = re.compile(r"^\s*<system-reminder>", re.I)
_CODEX_IDE = re.compile(r"^# Context from my IDE setup:\s*", re.I)


def _after_envelope(text, tag, start):
    close = re.search(rf"</{re.escape(tag)}\s*>", text[start:], re.I)
    return text[start + close.end():].lstrip() if close else ""


def _strip_prefixes(text, pattern):
    while match := pattern.match(text):
        text = _after_envelope(text, match[1], match.end())
    return text


def _cursor_text(text):
    text = _strip_prefixes(text, _CURSOR_ENVELOPE)
    if match := _CURSOR_QUERY.match(text):
        return match[1]
    if attachment := _CURSOR_ATTACHMENT.search(text):
        text = text[:attachment.start()]
    return text


def _claude_reminder_tail(text):
    # Avoid interpreting user-pasted tags inside Markdown code fences.
    offset = 0
    fence = ""
    for line in text.splitlines(keepends=True):
        if marker := _FENCE.match(line):
            token = marker[1]
            if not fence:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence) and not line[marker.end():].strip():
                fence = ""
        elif not fence and _CLAUDE_REMINDER_TAIL.match(line):
            tail = _strip_prefixes(text[offset:].lstrip(), _CLAUDE_ENVELOPE)
            if not tail:
                return text[:offset]
        offset += len(line)
    return text


def original_user_text(source, text):
    # Only examine known client envelopes at message boundaries.
    text = text.lstrip("\ufeff").strip()
    if source == "codex":
        if rule := _CODEX_RULES.match(text):
            text = _after_envelope(text, "INSTRUCTIONS", rule.end())
        text = _strip_prefixes(text, _CODEX_ENVELOPE)
        if _CODEX_IDE.match(text):
            _, divider, prompt = text.partition("## My request for Codex:")
            if divider:
                text = prompt
    elif source == "cursor":
        text = _cursor_text(text)
    elif source == "claude":
        text = _strip_prefixes(text, _CLAUDE_ENVELOPE)
        if _CLAUDE_COMMAND.match(text):
            return ""
        if "<system-reminder>" in text.lower():
            text = _claude_reminder_tail(text)
    return text.strip()


def generated_user_row(source, row):
    if source == "t3code":
        return row.get("t3CreatedBy") == "agent"
    return source == "claude" and (
        row.get("isMeta") or row.get("isSynthetic") or row.get("isCompactSummary")
        or row.get("toolUseResult") is not None
    )

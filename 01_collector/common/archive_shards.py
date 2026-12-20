"""Uncompressed JSONL shards: first file keeps its name; a manifest orders parts."""
import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path

MAX_BYTES = 48 * 1024 * 1024
PART = re.compile(r'\.part\d{6}\.jsonl$')


def manifest_path(path):
    return Path(path).with_suffix('.parts.json')


def is_continuation(path):
    return bool(PART.search(Path(path).name))


def session_parts(path):
    path = Path(path)
    marker = manifest_path(path)
    if not marker.exists():
        return [path]
    data = json.loads(marker.read_text(encoding='utf-8'))
    if data.get('schema') != 1 or not isinstance(data.get('parts'), list) or not data['parts']:
        raise ValueError(f'Invalid shard manifest: {marker}')
    paths = []
    for number, part in enumerate(data['parts'], 1):
        name = path.name if number == 1 else f'{path.stem}.part{number:06d}.jsonl'
        if not isinstance(part, dict) or part.get('file') != name:
            raise ValueError(f'Invalid shard order or path: {marker}')
        target = path.with_name(name)
        if target.stat().st_size != part['bytes']:
            raise ValueError(f'Incomplete shard: {target}')
        paths.append(target)
    return paths


def complete(path):
    try:
        parts = session_parts(path)
        return all(p.is_file() and p.stat().st_size <= MAX_BYTES for p in parts)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def iter_lines(path):
    for part in session_parts(path):
        with part.open(encoding='utf-8') as handle:
            yield from handle


def fingerprint(path):
    files = session_parts(path)
    marker = manifest_path(path)
    if marker.exists():
        files.append(marker)
    stats = [p.stat() for p in files]
    return max(s.st_mtime for s in stats), sum(s.st_size for s in stats)


def _replace_if_changed(source, target):
    if target.exists() and source.read_bytes() == target.read_bytes():
        return
    os.replace(source, target)


def write_lines(path, lines, max_bytes=MAX_BYTES):
    """Stage everything before publishing. Never truncate an oversized event."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    records = []
    with tempfile.TemporaryDirectory(prefix='.shards-', dir=path.parent) as staging:
        staging = Path(staging)
        number = 1
        size = rows = 0
        digest = hashlib.sha256()
        handle = (staging / '1').open('wb')
        try:
            for line in lines:
                raw = line if isinstance(line, bytes) else line.encode('utf-8')
                if not raw.endswith(b'\n'):
                    raw += b'\n'
                if len(raw) > max_bytes:
                    raise ValueError(f'One JSONL event exceeds {max_bytes} bytes: {path}; no data was published')
                if size and size + len(raw) > max_bytes:
                    handle.close()
                    records.append((number, size, rows, digest.hexdigest()))
                    number += 1
                    size = rows = 0
                    digest = hashlib.sha256()
                    handle = (staging / str(number)).open('wb')
                handle.write(raw)
                size += len(raw)
                rows += 1
                digest.update(raw)
        finally:
            handle.close()
        records.append((number, size, rows, digest.hexdigest()))
        parts = []
        for number, size, rows, checksum in records:
            target = path if number == 1 else path.with_name(f'{path.stem}.part{number:06d}.jsonl')
            _replace_if_changed(staging / str(number), target)
            parts.append({'file': target.name, 'bytes': size, 'rows': rows, 'sha256': checksum})
        marker = manifest_path(path)
        if len(parts) > 1:
            staged_marker = staging / 'manifest'
            staged_marker.write_text(json.dumps({'schema': 1, 'parts': parts}, ensure_ascii=False, indent=2)+'\n', encoding='utf-8', newline='\n')
            _replace_if_changed(staged_marker, marker)
        elif marker.exists():
            marker.unlink()
        kept = {p['file'] for p in parts}
        for old in path.parent.iterdir():
            if old.name.startswith(path.stem + '.part') and is_continuation(old) and old.name not in kept:
                old.unlink()
    return session_parts(path)


def write_text(path, text):
    return write_lines(path, io.StringIO(text))

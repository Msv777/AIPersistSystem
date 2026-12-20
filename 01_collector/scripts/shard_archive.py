"""Migrate existing archives to shards, or verify all manifests and file sizes."""
import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'01_collector'))
from common.archive_shards import MAX_BYTES, is_continuation, manifest_path, session_parts, write_lines


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for data in iter(lambda: f.read(1024*1024), b''):
            h.update(data)
    return h.hexdigest()


def lines(path):
    with path.open('rb') as f:
        yield from f


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Read-only validation; never migrate files.')
    args = parser.parse_args()
    sessions = ROOT/'02_storage'/'sessions'
    logical = physical = migrated = 0
    for path in list(sessions.rglob('*.jsonl')):
        physical += 1
        if is_continuation(path):
            if path.stat().st_size > MAX_BYTES:
                raise ValueError(f'Oversized continuation: {path}')
            continue
        logical += 1
        if path.stat().st_size > MAX_BYTES:
            if args.check:
                raise ValueError(f'Oversized archive: {path}')
            before = digest(path)
            parts = write_lines(path, lines(path))
            after = hashlib.sha256()
            for part in parts:
                with part.open('rb') as f:
                    for data in iter(lambda: f.read(1024*1024), b''):
                        after.update(data)
            if after.hexdigest() != before:
                raise ValueError(f'Migration content mismatch: {path}')
            migrated += 1
        parts = session_parts(path)
        marker = manifest_path(path)
        if marker.exists():
            records = json.loads(marker.read_text(encoding='utf-8'))['parts']
            for part, record in zip(parts, records):
                if part.stat().st_size > MAX_BYTES or digest(part) != record['sha256']:
                    raise ValueError(f'Shard validation failed: {part}')
    print(json.dumps({'sessions':logical,'files_before_migration':physical,'migrated':migrated,'max_bytes':MAX_BYTES}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

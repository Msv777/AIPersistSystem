import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from common.archive_shards import write_text, session_parts, iter_lines, fingerprint, manifest_path


class ArchiveShardsTest(unittest.TestCase):
    def test_roundtrip_update_and_shrink(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'chat.jsonl'
            body = ''.join(json.dumps({'sessionId':'abc','uuid':str(i),'message':{'content':[{'type':'text','text':'你好'*8}]}},ensure_ascii=False)+'\n' for i in range(8))
            from common.archive_shards import write_lines
            write_lines(path, body.splitlines(keepends=True), max_bytes=300)
            parts = session_parts(path)
            self.assertGreater(len(parts), 1)
            self.assertTrue(all(p.stat().st_size <= 300 for p in parts))
            self.assertEqual(''.join(iter_lines(path)),body)
            first_mtime = path.stat().st_mtime_ns
            write_lines(path, body.splitlines(keepends=True), max_bytes=300)
            self.assertEqual(path.stat().st_mtime_ns, first_mtime)
            write_text(path,body.splitlines(keepends=True)[0])
            self.assertFalse(manifest_path(path).exists())
            self.assertEqual(list(Path(d).glob('*.jsonl')),[path])

    def test_missing_and_oversized_event_do_not_silently_lose_data(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'chat.jsonl'
            write_text(path,'{}\n')
            from common.archive_shards import write_lines
            with self.assertRaises(ValueError):write_lines(path,['x'*301],max_bytes=300)
            self.assertEqual(path.read_text(),'{}\n')
            write_lines(path,['{"x":"'+('y'*100)+'"}\n']*4,max_bytes=150)
            session_parts(path)[-1].unlink()
            with self.assertRaises(OSError):list(iter_lines(path))

    def test_fts_merges_parts_and_detects_tail_change(self):
        root=Path(__file__).resolve().parents[2]
        spec=importlib.util.spec_from_file_location('test_recall',root/'03_retrieval/AIrecall/airecall.py')
        recall=importlib.util.module_from_spec(spec);spec.loader.exec_module(recall)
        with tempfile.TemporaryDirectory() as d:
            recall.SESSIONS=Path(d)
            path=Path(d)/'cursor'/'PC'/'repo'/'2026-10'/'chat.jsonl'
            rows=[json.dumps({'timestamp':'2026-10-12T00:00:00Z','type':'user','sessionId':'abc','uuid':str(i),'message':{'content':[{'type':'text','text':f'line-{i}'}]}})+'\n' for i in range(5)]
            from common.archive_shards import write_lines
            write_lines(path,rows,max_bytes=200)
            self.assertEqual(list(recall.iter_session_files()),[path])
            conv, docs=recall.parse_file(path)
            self.assertEqual(conv['bubble_count'],5)
            self.assertEqual([doc['seq'] for doc in docs],[1,2,3,4,5])
            old=fingerprint(path)
            rows[-1]=rows[-1].replace('line-4','changed-last-line')
            write_lines(path,rows,max_bytes=200)
            self.assertNotEqual(fingerprint(path),old)
            recall.INDEX_PATH=Path(d)/'index.sqlite'
            import contextlib,io
            from types import SimpleNamespace
            with contextlib.redirect_stdout(io.StringIO()):recall.build(True)
            output=io.StringIO()
            with contextlib.redirect_stdout(output):
                recall.cmd_context(SimpleNamespace(session='abc',seq=3,window=1))
            self.assertEqual([r['seq'] for r in json.loads(output.getvalue())['rows']],[2,3,4])

    def test_codex_failed_write_preserves_previous_archive(self):
        import os, contextlib, io
        from types import SimpleNamespace
        root = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location('test_codex_export', root/'01_collector/scripts/export_codex.py')
        exporter = importlib.util.module_from_spec(spec); spec.loader.exec_module(exporter)
        with tempfile.TemporaryDirectory() as d:
            exporter.ROOT = Path(d)
            machine = exporter._sanitize(os.environ.get('COMPUTERNAME') or 'unknown-machine', 40)
            old = Path(d)/'02_storage'/'sessions'/'codex'/machine/'old.jsonl'
            row = {'timestamp': '2026-10-12T00:00:00Z', 'type': 'user', 'uuid': 'old',
                   'sessionId': 'abc', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': 'saved'}]}}
            content = json.dumps(row) + '\n'
            old.parent.mkdir(parents=True); old.write_text(content, encoding='utf-8')
            source = Path(d)/'native'/'sessions'; source.mkdir(parents=True)
            native = source/'rollout-one.jsonl'; native.write_text('{}\n', encoding='utf-8')
            exporter._load_upstream = lambda: SimpleNamespace(SESSIONS_DIR=source)
            exporter._user_groups = lambda upstream: {'abc': [SimpleNamespace(path=native, mtime=0, cwd=str(root))]}
            exporter._marker = lambda records: 'changed'
            exporter._session = lambda *args: {
                'project': 'repo', 'stamp': '2026-10-12_00-00', 'title': 'test',
                'body': content, 'cwd': str(root)}
            def fail(*args):
                raise ValueError('event too large')
            exporter._write = fail
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(exporter.main(), 1)
            self.assertEqual(old.read_text(encoding='utf-8'), content)
            self.assertFalse((Path(d)/'02_storage'/'sync'/'codex-export-state.json').exists())

    def test_invalid_unicode_does_not_silently_replace_archive_text(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'chat.jsonl'
            write_text(path,'{}\n')
            with self.assertRaises(UnicodeEncodeError):
                write_text(path,'\ud800\n')
            self.assertEqual(path.read_text(),'{}\n')

import json
import sqlite3
import unittest
from common.cursor_full_history import fetch_composer


class CursorFullHistoryTest(unittest.TestCase):
    def test_indexed_read_keeps_branches_and_insertion_order(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE cursorDiskKV (key TEXT UNIQUE, value TEXT)')
        composer = {
            'name': 'Test',
            'fullConversationHeadersOnly': [{'bubbleId': 'main'}],
            'modelConfig': {
                'modelName': 'grok-4.7',
                'maxMode': False,
                'selectedModels': [
                    {'modelId': 'grok-4.7', 'parameters': [{'id': 'reasoning_effort', 'value': 'high'}]}
                ],
            },
            'contextTokensUsed': 1234,
            'contextTokenLimit': 256000,
            'contextUsagePercent': 0.48,
            'promptContextUsageTree': {'huge': 'ignored'},
            'promptTokenBreakdown': {'huge': 'ignored'},
            'padding': 'x' * 100,
        }
        db.execute('INSERT INTO cursorDiskKV VALUES (?, ?)', ('composerData:abc', json.dumps(composer)))
        for cid, bid, extra in [
            ('abc', 'branch', {'tokenCount': {'inputTokens': 0, 'outputTokens': 0}}),
            ('abcd', 'other', {}),
            ('abc', 'main', {
                'modelInfo': {'modelName': 'grok-4.7'},
                'contextWindowStatusAtCreation': {'percentageRemaining': 99, 'tokensUsed': 1000, 'tokenLimit': 256000},
                'thinkingDurationMs': 4321,
                'tokenCount': {'inputTokens': 100, 'outputTokens': 50},
            }),
        ]:
            bubble = {'bubbleId': bid, 'type': 1, 'text': bid, 'padding': 'x' * 100, **extra}
            db.execute('INSERT INTO cursorDiskKV VALUES (?, ?)', (f'bubbleId:{cid}:{bid}', json.dumps(bubble)))
        meta, messages = fetch_composer(db, 'abc')
        self.assertEqual([m['bubble_id'] for m in messages], ['branch', 'main'])
        self.assertEqual([m['in_header'] for m in messages], [False, True])
        self.assertEqual(meta['out_of_header'], 1)
        self.assertEqual(meta['model_config']['modelName'], 'grok-4.7')
        self.assertEqual(meta['context_tokens_used'], 1234)
        self.assertEqual(meta['context_token_limit'], 256000)
        self.assertNotIn('promptContextUsageTree', meta)
        self.assertNotIn('promptTokenBreakdown', meta)
        self.assertIsNone(messages[0]['token_count'])
        self.assertEqual(messages[1]['model_info'], {'modelName': 'grok-4.7'})
        self.assertEqual(messages[1]['context_window']['tokensUsed'], 1000)
        self.assertEqual(messages[1]['thinking_duration_ms'], 4321)
        self.assertEqual(messages[1]['token_count'], {'inputTokens': 100, 'outputTokens': 50})
        plan = db.execute('EXPLAIN QUERY PLAN SELECT rowid,key,value FROM cursorDiskKV WHERE key >= ? AND key < ? AND LENGTH(value)>100 ORDER BY rowid', ('bubbleId:abc:', 'bubbleId:abc;')).fetchall()
        self.assertTrue(any('SEARCH' in row[3] and 'INDEX' in row[3] for row in plan), plan)

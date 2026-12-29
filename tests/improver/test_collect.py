import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

SCHEMA = '''
CREATE TABLE sessions(id TEXT PRIMARY KEY,source,model,parent_session_id,started_at,ended_at,end_reason,message_count,tool_call_count,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens);
CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,role,content,tool_name,tool_calls,timestamp,finish_reason,_compressed_summary DEFAULT 0,active DEFAULT 1,compacted DEFAULT 0);
CREATE TABLE session_model_usage(session_id,model,billing_provider,task,api_call_count,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens);
'''


class CollectorTests(unittest.TestCase):
    def test_bounded_incremental_metadata_and_latency(self):
        from whetstone.improver.collect import collect

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / 'state db.sqlite'
            cron = root / 'jobs.json'
            cron.write_text(json.dumps({'jobs': [{'id': 'job-example', 'name': 'not in digest', 'last_status': 'error', 'last_error': 'request timed out: private detail'}]}))
            with closing(sqlite3.connect(database)) as c, c:
                c.executescript(SCHEMA)
                c.executemany('INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', [
                    ('session-a', 'cli', 'sample-model', None, 100, 200, None, 10, 3, 100, 20, 30, 5),
                    ('session-b', 'cron', 'sample-model', None, 100, None, None, 2, 0, 20, 10, 0, 0),
                ])
                c.execute('INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?)', ('session-a','sample-model','sample-vendor','chat',3,100,20,30,5))
                rows = [
                    ('session-a','user','[injected]',None,None,101,None),
                    ('session-a','user','Não foi isso, private detail',None,None,110,None),
                    ('session-a','assistant','intermediate',None,'[]',111,'tool_calls'),
                    ('session-a','tool','{"exit_code":1,"output":"private detail"}','terminal',None,112,None),
                    ('session-a','tool','{"exit_code":1,"output":"private detail"}','terminal',None,113,None),
                    ('session-a','tool','{"success":true}','skill_view',None,114,None),
                    ('session-a','assistant','final private detail',None,None,118,'stop'),
                    ('session-a','user',"That's not what I asked",None,None,120,None),
                    ('session-a','assistant','ok',None,None,122,'stop'),
                    ('session-b','user','not a human',None,None,125,None),
                    ('session-b','tool','x' * 32001,'generic',None,126,None),
                ]
                c.executemany('INSERT INTO messages(session_id,role,content,tool_name,tool_calls,timestamp,finish_reason) VALUES(?,?,?,?,?,?,?)', rows)
            home = root / 'private'
            digest = collect(database, cron, home=home, now=140, lookback_seconds=40, oversized_bytes=32000)
            self.assertEqual(digest['turn_latency_seconds']['p50'], 2)
            self.assertEqual(digest['turn_latency_seconds']['p95'], 8)
            self.assertEqual(digest['tools']['failures'], 2)
            self.assertEqual(digest['tools']['repeated_failures'], 1)
            self.assertEqual(digest['tools']['oversized'], 1)
            self.assertEqual(digest['skills']['loads_per_completed_turn'], .5)
            self.assertEqual(len(digest['corrections']), 2)
            self.assertEqual(digest['cron']['failed'][0]['error_class'], 'timeout')
            self.assertEqual(digest['model_mix'][0]['api_calls'], 3)
            self.assertNotIn('private detail', json.dumps(digest))
            self.assertTrue((home / 'digest.json').exists())
            self.assertEqual((home / 'digest.json').stat().st_mode & 0o777, 0o600)
            with closing(sqlite3.connect(database)) as c, c:
                c.execute("INSERT INTO messages(session_id,role,content,timestamp,finish_reason) VALUES('session-a','user','New',141,NULL)")
                c.execute("INSERT INTO messages(session_id,role,content,timestamp,finish_reason) VALUES('session-a','assistant','New reply',144,'stop')")
            delta = collect(database, cron, home=home, now=150, lookback_seconds=40)
            self.assertEqual(delta['turn_latency_seconds']['count'], 1)
            self.assertEqual(delta['turn_latency_seconds']['p95'], 3)
            self.assertEqual(delta['message_rows'], 2)

    def test_split_turn_keeps_context_without_recounting_tools(self):
        from whetstone.improver.collect import collect

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with closing(sqlite3.connect(root / 'state')) as c, c:
                c.executescript(SCHEMA)
                c.execute("INSERT INTO sessions(id,source,started_at) VALUES('session','local',1)")
                c.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES('session','user','question',10)")
                c.execute("INSERT INTO messages(session_id,role,content,tool_name,timestamp) VALUES('session','tool','{}','skill_view',11)")
            args = (root / 'state', root / 'cron')
            home = root / 'private'
            first = collect(*args, home=home, now=12)
            self.assertEqual(first['turn_latency_seconds']['count'], 0)
            with closing(sqlite3.connect(root / 'state')) as c, c:
                c.execute("INSERT INTO messages(session_id,role,content,timestamp,finish_reason) VALUES('session','assistant','answer',16,'stop')")
            second = collect(*args, home=home, now=17)
            self.assertEqual(second['turn_latency_seconds']['p95'], 6)
            self.assertEqual(second['tools']['outputs'], 0)
            self.assertEqual(second['skills']['loads_per_completed_turn'], 1)

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class CliTests(unittest.TestCase):
    def test_cli_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ,WHETSTONE_HOME=str(Path(tmp)/'data'))
            def cli(*args, edit=False, ok=True):
                cmd = [sys.executable,'-m','whetstone','memory',*args,'--json']
                if edit:
                    cmd.extend(['--reason','synthetic'])
                p = subprocess.run(cmd,env=env,capture_output=True,text=True)
                self.assertEqual(p.returncode==0,ok,p.stderr)
                return json.loads(p.stdout)
            a = cli('add','topic','Silver',edit=True)['id']
            b = cli('add','fact','Petal',edit=True)['id']
            cli('link',a,b,'describes','--evidence','test-01',edit=True)
            r = cli('recall','Silver','--session-id','fixture')
            self.assertEqual(cli('why','--recall-id',r['recall_id'])['items'][0]['node_id'],a)
            self.assertEqual(cli('show',a)['label'],'Silver')
            c = cli('correct',a,'New',edit=True)['id']
            cli('retract',c,edit=True)
            self.assertEqual(cli('stats')['nodes'],3)
            cli('purge',a,edit=True)
            self.assertTrue(cli('verify')['ok'])
            self.assertIn('error',cli('show',a,ok=False))

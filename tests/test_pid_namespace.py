"""Linux integration tests: a client is allowed to be its namespace's PID 1."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform == 'linux' and shutil.which('unshare'), 'Linux unshare required')
class PidNamespaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        probe = subprocess.run(['unshare', '-Urpf', '--mount-proc', '/bin/true'], capture_output=True)
        if probe.returncode:
            raise unittest.SkipTest('unprivileged PID namespaces are unavailable')

    def run_namespace(self, code, *args):
        return subprocess.run(['unshare', '-Urpf', '--mount-proc', sys.executable,
                               '-c', code, *args], capture_output=True, text=True,
                              env=dict(os.environ, SECOND_BRAIN_TOKEN=''), timeout=20)

    def test_pid1_client_can_initialize_and_close_server(self):
        code = '''
import json, os, select, subprocess, sys
assert os.getpid() == 1
child = subprocess.Popen([sys.executable, '-m', 'second_brain_mcp.server'],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
try:
    request = {'jsonrpc':'2.0','id':1,'method':'initialize','params':{
        'protocolVersion':'2024-11-05','capabilities':{},'clientInfo':{'name':'pid1-test','version':'1'}}}
    child.stdin.write((json.dumps(request)+'\\n').encode());child.stdin.flush()
    assert select.select([child.stdout],[],[],8)[0], 'no initialize response'
    reply = child.stdout.readline()
    assert reply, 'live PID 1 client lost its server'
    assert 'result' in json.loads(reply)
    child.stdin.close()
    assert child.wait(timeout=8) == 0
finally:
    if child.poll() is None:child.kill();child.wait()
'''
        result = self.run_namespace(code)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_reaper_refuses_live_server_under_pid1_client(self):
        code = '''
import json, os, subprocess, sys
assert os.getpid() == 1
child = subprocess.Popen([sys.executable, sys.argv[1]], stdin=subprocess.PIPE)
try:
    result = subprocess.run([sys.executable,'-m','second_brain_mcp.reaper'], capture_output=True, text=True)
    print(json.dumps({'code':result.returncode,'init_refusal':'PID 1' in result.stderr,
                      'child_alive':child.poll() is None}))
finally:
    child.stdin.close()
    child.wait(timeout=5)
'''
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory)/'second-brain-mcp'
            script.write_text('import sys\nsys.stdin.buffer.read()\n')
            result = self.run_namespace(code, str(script))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report, {'code': 2, 'init_refusal': True, 'child_alive': True})

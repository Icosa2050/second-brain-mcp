import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import psutil


READY_SERVER = '''
from second_brain_mcp import server
run = server.mcp.run
def ready():
    print('ready', flush=True)
    run()
server.mcp.run = ready
server.main()
'''


def environment():
    return dict(os.environ, SECOND_BRAIN_TOKEN='', SECOND_BRAIN_TIMEOUT_SECONDS='20')


def alive(process):
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


class LifecycleTests(unittest.TestCase):
    def test_pipe_eof_exits_cleanly(self):
        result = subprocess.run([sys.executable, '-m', 'second_brain_mcp.server'],
                                input=b'', capture_output=True, env=environment(), timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout, b'')

    def test_socket_eof_exits_cleanly(self):
        client, server = socket.socketpair()
        try:
            with subprocess.Popen([sys.executable, '-m', 'second_brain_mcp.server'],
                                  stdin=server, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=environment()) as child:
                server.close()
                client.shutdown(socket.SHUT_WR)
                try:
                    self.assertEqual(child.wait(timeout=8), 0)
                finally:
                    if child.poll() is None:
                        child.kill()
        finally:
            client.close()
            server.close()

    def test_live_parent_and_open_stdin_are_not_reaped(self):
        with subprocess.Popen([sys.executable, '-u', '-c', READY_SERVER], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment()) as child:
            try:
                self.assertEqual(child.stdout.readline(), b'ready\n')
                with self.assertRaises(subprocess.TimeoutExpired):
                    child.wait(timeout=1.5)
                child.stdin.close()
                self.assertEqual(child.wait(timeout=8), 0)
            finally:
                if child.poll() is None:
                    child.kill()

    def test_parent_loss_exits_even_when_stdin_writer_stays_open(self):
        helper = '''
import json, pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-u', '-c', sys.argv[2]], stdin=sys.stdin,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
assert child.stdout.readline() == b'ready\\n'
print(json.dumps(child.pid), flush=True)
while not pathlib.Path(sys.argv[1]).exists():
    time.sleep(0.02)
'''
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)/'release-parent'
            with subprocess.Popen([sys.executable, '-u', '-c', helper, str(release), READY_SERVER],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=environment()) as parent:
                process = None
                try:
                    process = psutil.Process(json.loads(parent.stdout.readline()))
                    release.touch()
                    self.assertEqual(parent.wait(timeout=5), 0)
                    # Retain parent.stdin: the server cannot rely on pipe EOF here.
                    deadline = time.monotonic()+4
                    while alive(process) and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertFalse(alive(process), 'server survived losing its parent with stdin held open')
                finally:
                    release.touch()
                    if process is not None and alive(process):
                        process.kill()  # Only the local test child, never a deployed process.
                    if parent.poll() is None:
                        parent.kill()

    def test_parent_loss_during_imports_exits_with_stdin_held_open(self):
        # The child stalls in its first heavy import until it has been reparented.
        child = '''
import os, pathlib, sys, time
parent = os.getppid()
class Stall:
    def find_spec(self, name, path=None, target=None):
        if name == 'requests':
            sys.meta_path.remove(self)
            print(os.getpid(), flush=True)
            deadline = time.monotonic()+10
            while os.getppid() == parent and time.monotonic() < deadline:
                time.sleep(0.02)
sys.meta_path.insert(0, Stall())
from second_brain_mcp.server import main
pathlib.Path(sys.argv[1]).write_text('orphaned' if os.getppid() != parent else 'not orphaned')
main()
'''
        helper = '''
import subprocess, sys
child = subprocess.Popen([sys.executable, '-u', '-c', *sys.argv[1:]], stdin=sys.stdin,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
print(child.stdout.readline().decode().strip(), flush=True)
sys.stdin.read(1)
'''
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory)/'imports-done'
            with subprocess.Popen([sys.executable, '-u', '-c', helper, child, str(marker)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=environment()) as parent:
                process = None
                try:
                    process = psutil.Process(int(parent.stdout.readline()))
                    parent.stdin.write(b'x')  # Release the parent, but keep the pipe open.
                    parent.stdin.flush()
                    self.assertEqual(parent.wait(timeout=5), 0)
                    deadline = time.monotonic()+10
                    while alive(process) and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertEqual(marker.read_text(), 'orphaned')
                    self.assertFalse(alive(process), 'server survived losing its parent during imports')
                finally:
                    if process is not None and alive(process):
                        process.kill()  # Only the local test child, never a deployed process.
                    if parent.poll() is None:
                        parent.kill()

    def test_initialized_session_exits_on_eof(self):
        message = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                              'params': {'protocolVersion': '2024-11-05', 'capabilities': {},
                                         'clientInfo': {'name': 'lifecycle-test', 'version': '1'}}})
        result = subprocess.run([sys.executable, '-m', 'second_brain_mcp.server'],
                                input=(message+'\n').encode(), capture_output=True,
                                env=environment(), timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertTrue(any(reply.get('id') == 1 and 'result' in reply for reply in replies))

    def test_guard_keeps_legitimate_pid1_parent_alive(self):
        from second_brain_mcp.lifecycle import _monitor_parent
        from unittest.mock import Mock
        stopped = Mock()
        stopped.is_set.side_effect = [False, True]
        with patch('second_brain_mcp.lifecycle.os.getppid', return_value=1), patch(
                'second_brain_mcp.lifecycle.os._exit', side_effect=AssertionError('live PID 1 parent was killed')) as exit_process:
            _monitor_parent(1, stopped, 0.5)
        exit_process.assert_not_called()

    def test_guard_detects_reparenting_to_a_non_init_subreaper(self):
        from second_brain_mcp.lifecycle import _monitor_parent
        import threading
        with patch('second_brain_mcp.lifecycle.os.getppid', return_value=99), patch(
                'second_brain_mcp.lifecycle.os._exit', side_effect=SystemExit(0)):
            with self.assertRaises(SystemExit) as error:
                _monitor_parent(42, threading.Event(), 0.5)
        self.assertEqual(error.exception.code, 0)

    def test_guard_detects_parent_identity_loss(self):
        from second_brain_mcp.lifecycle import _monitor_parent
        from unittest.mock import Mock
        import threading
        parent = Mock(spec=psutil.Process)
        parent.is_running.return_value = False
        with patch('second_brain_mcp.lifecycle.os.getppid', return_value=42), patch(
                'second_brain_mcp.lifecycle.os._exit', side_effect=SystemExit(0)):
            with self.assertRaises(SystemExit):
                _monitor_parent(42, threading.Event(), 0.5, parent)

    def test_windows_uses_sdk_eof_without_parent_watchdog(self):
        from second_brain_mcp.lifecycle import parent_guard
        with patch('sys.platform', 'win32'), patch('second_brain_mcp.lifecycle.threading.Thread') as watcher:
            with parent_guard():
                pass
        watcher.assert_not_called()

    def test_guard_does_not_confuse_inspection_denial_with_parent_death(self):
        from second_brain_mcp.lifecycle import _monitor_parent
        from unittest.mock import Mock
        stopped = Mock()
        stopped.is_set.side_effect = [False, True]
        parent = Mock(spec=psutil.Process)
        parent.is_running.side_effect = psutil.AccessDenied(42)
        with patch('second_brain_mcp.lifecycle.os.getppid', return_value=42), patch(
                'second_brain_mcp.lifecycle.os._exit', side_effect=AssertionError('live parent was killed')) as exit_process:
            _monitor_parent(42, stopped, 0.5, parent)
        exit_process.assert_not_called()

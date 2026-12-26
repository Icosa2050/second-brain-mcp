import contextlib
import io
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import psutil

PROCESS_CLASS = psutil.Process


def process(pid=500, ppid=1, uid=None, command=None):
    uid = os.getuid() if uid is None else uid
    item = Mock(spec=PROCESS_CLASS)
    item.pid = pid
    item.ppid.return_value = ppid
    item.uids.return_value = SimpleNamespace(real=uid, effective=uid, saved=uid)
    item.cmdline.return_value = command or ['/venv/bin/python3.14', '/venv/bin/second-brain-mcp']
    item.is_running.return_value = True
    item.status.return_value = psutil.STATUS_SLEEPING
    return item


class ReaperTests(unittest.TestCase):
    def setUp(self):
        from second_brain_mcp import reaper
        self.init = Mock(spec=PROCESS_CLASS)
        self.init.name.return_value = 'systemd'
        self.init.exe.return_value = '/usr/lib/systemd/systemd'
        self.init.is_running.return_value = True
        init_patch = patch.object(reaper.psutil, 'Process', return_value=self.init)
        init_patch.start()
        self.addCleanup(init_patch.stop)

    def test_client_as_pid1_refuses_before_scan_or_signals(self):
        from second_brain_mcp import reaper
        self.init.name.return_value = 'python'
        self.init.exe.return_value = '/usr/bin/python3'
        for args in [[], ['--terminate']]:
            with self.subTest(args=args), patch.object(reaper.psutil, 'process_iter') as scan:
                output = io.StringIO()
                with contextlib.redirect_stderr(output), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        reaper.main(args)
                self.assertEqual(error.exception.code, 2)
                self.assertIn('PID 1', output.getvalue())
                self.assertIn('init', output.getvalue())
                scan.assert_not_called()

    def test_unverifiable_or_mismatched_init_refuses_before_scan(self):
        from second_brain_mcp import reaper
        for value in ['/usr/bin/python3', psutil.AccessDenied(1)]:
            with self.subTest(value=type(value).__name__):
                self.init.name.return_value = 'init'
                self.init.exe.side_effect = value if isinstance(value,Exception) else None
                self.init.exe.return_value = value if isinstance(value,str) else ''
                with patch.object(reaper.psutil, 'process_iter') as scan, contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        reaper.main([])
                    self.assertEqual(error.exception.code, 2)
                    scan.assert_not_called()

    def test_macos_denied_launchd_executable_refuses_before_scan(self):
        # macOS normally lets any user read launchd's path; if it ever does not,
        # the name alone is no proof of identity.
        from second_brain_mcp import reaper
        self.init.name.return_value = 'launchd'
        self.init.exe.side_effect = psutil.AccessDenied(1, name='launchd')
        output = io.StringIO()
        with patch.object(reaper.sys, 'platform', 'darwin'), patch.object(
                reaper.psutil, 'process_iter') as scan, contextlib.redirect_stderr(output):
            with self.assertRaises(SystemExit) as error:
                reaper.main([])
        self.assertEqual(error.exception.code, 2)
        self.assertIn('PID 1', output.getvalue())
        scan.assert_not_called()

    @unittest.skipUnless(sys.platform == 'darwin', 'requires the real macOS launchd')
    def test_real_launchd_is_verified_for_the_current_user(self):
        from second_brain_mcp import reaper
        with patch.object(reaper.psutil, 'Process', PROCESS_CLASS):
            self.assertTrue(reaper._verified_system_init())

    def test_init_is_verified_once_per_scan_and_before_each_signal(self):
        from second_brain_mcp import reaper
        items = [process(pid) for pid in (500, 501, 502)]
        for args, checks in [([], 1), (['--terminate'], 1+3+3)]:
            with self.subTest(args=args), patch.object(
                    reaper, '_verified_system_init', return_value=True) as verify, patch.object(
                    reaper.psutil, 'process_iter', return_value=items), patch.object(
                    reaper.psutil, 'wait_procs', side_effect=[([], items), (items, [])]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(reaper.main(args), 0)
            self.assertEqual(verify.call_count, checks)

    def test_init_lost_after_scan_stops_all_further_signals(self):
        from second_brain_mcp import reaper
        good, changed = '/usr/lib/systemd/systemd', '/usr/bin/python3'
        # PID 1 executables seen by successive checks -> signals sent before refusal.
        for executables, terminated, killed in [
                ([good, changed], [], []),
                ([good, good, changed], [500], []),
                ([good, good, good, changed], [500, 501], []),
                ([good, good, good, good, changed], [500, 501], [500])]:
            with self.subTest(checks=len(executables)):
                items = [process(500), process(501)]
                self.init.exe.side_effect = executables
                errors = io.StringIO()
                with patch.object(reaper.psutil, 'process_iter', return_value=items), patch.object(
                        reaper.psutil, 'wait_procs', return_value=([], items)), patch.object(
                        reaper.os, 'kill') as os_kill, contextlib.redirect_stdout(
                        io.StringIO()), contextlib.redirect_stderr(errors):
                    with self.assertRaises(SystemExit) as error:
                        reaper.main(['--terminate'])
                self.assertEqual(error.exception.code, 2)
                self.assertIn('PID 1 is not a verified system init', errors.getvalue())
                self.assertEqual([item.pid for item in items if item.terminate.called], terminated)
                self.assertEqual([item.pid for item in items if item.kill.called], killed)
                for item in items:
                    item.send_signal.assert_not_called()
                os_kill.assert_not_called()

    def test_recognized_init_identities_allow_safe_scan(self):
        from second_brain_mcp import reaper
        for name,path in [('systemd','/usr/lib/systemd/systemd'),('systemd','/sbin/init'),('init','/sbin/init'),
                          ('launchd','/sbin/launchd')]:
            with self.subTest(name=name):
                self.init.name.return_value = name
                self.init.exe.return_value = path
                with patch.object(reaper.psutil, 'process_iter', return_value=[]), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(reaper.main([]), 0)

    def test_module_default_dry_run_does_not_load_gateway_credentials(self):
        env = dict(os.environ, SECOND_BRAIN_TOKEN='invalid-\u201ctest-token')
        result = subprocess.run([sys.executable, '-m', 'second_brain_mcp.reaper'],
                                capture_output=True, text=True, env=env, timeout=8)
        # Loading the invalid token would exit 1 with a ValueError in either case.
        from second_brain_mcp import reaper
        with patch.object(reaper.psutil, 'Process', PROCESS_CLASS):
            real_init = reaper._verified_system_init()
        if real_init:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('dry-run', result.stdout)
        else:  # For example in a container, where PID 1 is an application.
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('PID 1', result.stderr)
        self.assertNotIn(env['SECOND_BRAIN_TOKEN'], result.stdout+result.stderr)

    def test_dry_run_lists_only_owned_orphan_servers_without_signals_or_argv(self):
        from second_brain_mcp import reaper
        eligible = process(command=['/venv/bin/python', '/venv/bin/second-brain-mcp', 'private-test-argument'])
        live_parent = process(501, ppid=123)
        other_user = process(502, uid=os.getuid()+1)
        unrelated = process(503, command=['python', 'other.py', 'second-brain-mcp'])
        denied = process(504)
        denied.uids.side_effect = psutil.AccessDenied(504)
        zombies = process(505)
        zombies.status.return_value = psutil.STATUS_ZOMBIE
        reused = process(506)
        reused.is_running.return_value = False
        output = io.StringIO()
        records = [eligible, live_parent, other_user, unrelated, denied, zombies, reused]
        with patch.object(reaper.psutil, 'process_iter', return_value=records), contextlib.redirect_stdout(output):
            self.assertEqual(reaper.main([]), 0)
        self.assertIn('500', output.getvalue())
        for pid in range(501, 507):
            self.assertNotIn(str(pid), output.getvalue())
        self.assertNotIn('private-test-argument', output.getvalue())
        for item in records:
            item.terminate.assert_not_called()
            item.kill.assert_not_called()

    def test_exact_server_command_matching(self):
        from second_brain_mcp import reaper
        for command in [['/venv/bin/python', '/venv/bin/second-brain-mcp'],
                        ['/opt/python3.14', '-m', 'second_brain_mcp.server'],
                        ['/venv/bin/second-brain-mcp']]:
            with self.subTest(command=command):
                self.assertTrue(reaper.is_server_command(command))
        for command in [[], ['python', '-c', 'second_brain_mcp.server'],
                        ['python', '-Xpycache_prefix=/tmp/second-brain-mcp', '-c', 'import time; time.sleep(3600)'],
                        ['bash', '/venv/bin/second-brain-mcp'],
                        ['python', 'test.py', '/venv/bin/second-brain-mcp'],
                        ['python', '-m', 'second_brain_mcp.reaper'],
                        ['python', '/venv/bin/second-brain-mcp-extra']]:
            with self.subTest(command=command):
                self.assertFalse(reaper.is_server_command(command))

    def test_terminate_then_kill_only_surviving_orphan(self):
        from second_brain_mcp import reaper
        graceful, stubborn = process(500), process(501)
        with patch.object(reaper.psutil, 'process_iter', return_value=[graceful, stubborn]), patch.object(
                reaper.psutil, 'wait_procs', side_effect=[([graceful], [stubborn]), ([stubborn], [])]) as wait, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(reaper.main(['--terminate', '--grace', '0.1']), 0)
        graceful.terminate.assert_called_once()
        graceful.kill.assert_not_called()
        stubborn.terminate.assert_called_once()
        stubborn.kill.assert_called_once()
        self.assertEqual(wait.call_args_list[0].kwargs['timeout'], 0.1)

    def test_revalidates_ownership_parent_and_identity_before_each_signal(self):
        from second_brain_mcp import reaper
        for field in ['ppid', 'uids', 'is_running', 'cmdline']:
            with self.subTest(field=field):
                item = process()
                method = getattr(item, field)
                safe = method.return_value
                changed = {'ppid': 42, 'uids': SimpleNamespace(real=os.getuid()+1, effective=os.getuid()+1),
                           'is_running': False, 'cmdline': ['python', 'other.py']}[field]
                method.side_effect = [safe, changed]
                with patch.object(reaper.psutil, 'process_iter', return_value=[item]), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(reaper.main(['--terminate']), 0)
                item.terminate.assert_not_called()
                item.kill.assert_not_called()

    def test_revalidates_again_before_sigkill(self):
        from second_brain_mcp import reaper
        item = process()
        item.is_running.side_effect = [True, True, False]
        with patch.object(reaper.psutil, 'process_iter', return_value=[item]), patch.object(
                reaper.psutil, 'wait_procs', return_value=([], [item])), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(reaper.main(['--terminate']), 0)
        item.terminate.assert_called_once()
        item.kill.assert_not_called()

    def test_signal_permission_failure_is_reported_without_raw_command(self):
        from second_brain_mcp import reaper
        item = process()
        item.terminate.side_effect = psutil.AccessDenied(item.pid, name='private-test-name')
        output = io.StringIO()
        with patch.object(reaper.psutil, 'process_iter', return_value=[item]), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(output):
            self.assertEqual(reaper.main(['--terminate']), 1)
        self.assertIn('AccessDenied', output.getvalue())
        self.assertNotIn('private-test-name', output.getvalue())

    def test_invalid_grace_cannot_send_signals(self):
        from second_brain_mcp import reaper
        for value in ['-1', 'nan', 'inf']:
            with self.subTest(value=value), patch.object(reaper.psutil, 'process_iter') as scan, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    reaper.main(['--terminate', '--grace', value])
                self.assertEqual(error.exception.code, 2)
                scan.assert_not_called()

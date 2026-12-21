"""Offline subprocess checks for unattended planning progress and cancellation."""
import contextlib
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

FACTORY = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, FACTORY)
from loop.parallel import run_parallel


class PlanningProgressTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.probe = self.root / 'pipe-probe'
        # A local Unix child exercises real pipes, exit codes and process groups.
        self.probe.write_text('''#!/usr/bin/env python3
import os, signal, sys, time
from pathlib import Path
text = sys.stdin.read()
if text in ('interrupt', 'timeout'):
    Path('child.pid').write_text(str(os.getpid()))
    signal.alarm(10)
    signal.pause()
if text == 'fail':
    print('private diagnostic', file=sys.stderr)
    sys.exit(9)
print(text[:100], end='', flush=True)
time.sleep(1.2)
print(text[100:], end='')
''')
        self.probe.chmod(0o700)

    def test_progress_does_not_expose_or_change_reports(self):
        report = 'private study report' * 8000
        (self.root / 'study').write_text(report)
        (self.root / 'bad').write_text('fail')
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            results = run_parallel(
                [{'name': 'spec', 'prompt': 'study'}, {'name': 'quality', 'prompt': 'bad'}],
                None, 'offline', 'probe', 5, cwd=self.root,
                harness_cmd=str(self.probe), heartbeat_s=0.05,
            )
        by_name = {result.name: result for result in results}
        self.assertEqual(by_name['spec'].stdout, report)
        self.assertEqual(by_name['quality'].exit_code, 9)
        self.assertIn('private diagnostic', by_name['quality'].stderr)
        self.assertIn('spec: started', log.getvalue())
        self.assertIn('waiting for: spec', log.getvalue())
        self.assertIn('quality: failed (exit 9)', log.getvalue())
        self.assertIn('spec: finished', log.getvalue())
        self.assertNotIn('private', log.getvalue())

    def test_heartbeat_does_not_extend_role_timeout(self):
        (self.root / 'study').write_text('timeout')
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            result, = run_parallel(
                [{'name': 'spec', 'prompt': 'study', 'timeout': 1}], None,
                'offline', 'probe', 20, cwd=self.root,
                harness_cmd=str(self.probe), heartbeat_s=0.1,
            )
        self.assertEqual(result.exit_code, 124)
        self.assertIn('timed out', log.getvalue())
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / 'child.pid').read_text()), 0)

    def test_interrupt_reaps_only_this_batch(self):
        # Signal a disposable controller, never the running test suite or host CLI.
        (self.root / 'study').write_text('interrupt')
        code = '''
import sys
sys.path.insert(0, sys.argv[1])
from loop.parallel import run_parallel
try:
    run_parallel([{'name': 'spec', 'prompt': 'study'}], None, 'offline', 'probe', 20,
                 harness_cmd=sys.argv[2], heartbeat_s=0.1)
except KeyboardInterrupt:
    sys.exit(130)
'''
        with subprocess.Popen([sys.executable, '-c', code, FACTORY, str(self.probe)],
                              cwd=self.root, stderr=subprocess.PIPE, text=True) as controller:
            try:
                for line in controller.stderr:
                    if 'waiting for:' in line and (self.root / 'child.pid').exists():
                        break
                pid = int((self.root / 'child.pid').read_text())
                controller.send_signal(signal.SIGINT)
                self.assertEqual(controller.wait(timeout=4), 130)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
            finally:
                if controller.poll() is None:
                    controller.kill()

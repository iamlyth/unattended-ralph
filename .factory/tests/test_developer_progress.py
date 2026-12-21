"""Exercise real subprocess pipes without a provider, Git writes or a live campaign."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop.parallel import invoke_subagent


class DeveloperProgress(unittest.TestCase):
    def run_probe(self, label, timeout, script):
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / 'probe'
            probe.write_text('#!/usr/bin/env python3\nimport sys, time\n' + script)
            probe.chmod(0o700)
            prompt = Path(tmp) / 'prompt.md'
            prompt.write_text('private input' * 12000)
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                result = invoke_subagent(str(prompt), '', 'offline', 'probe', timeout,
                                         cwd=tmp, harness_cmd=str(probe),
                                         progress_label=label, heartbeat_s=0.05)
            self.assertNotIn('private', log.getvalue())
            return result, log.getvalue()

    def test_waiting_reports_and_exact_output(self):
        result, log = self.run_probe('implementation: approach-a', 5,
            'time.sleep(0.2)\nprint(sys.stdin.read(), end="")\nprint("private diagnostic", file=sys.stderr)\n')
        self.assertEqual(result[1:], (0, 'private input' * 12000, 'private diagnostic\n'))
        self.assertIn('implementation: approach-a', log)
        self.assertIn('pid=', log)
        self.assertIn('waiting', log)
        self.assertIn('finished (exit 0)', log)

    def test_judge_failure_not_reported_as_success(self):
        result, log = self.run_probe('integration judge', 5, 'sys.exit(9)\n')
        self.assertEqual(result[1], 9)
        self.assertIn('integration judge', log)
        self.assertIn('failed (exit 9)', log)

    def test_invalid_utf8_is_a_process_failure_even_with_valid_stdout(self):
        for stream in ('stdout', 'stderr'):
            script = ('sys.stdin.read()\nprint(\'{}\')\n'
                      f'sys.{stream}.buffer.write(bytes([255]))\n')
            result, log = self.run_probe('integration judge', 5, script)
            self.assertEqual(result[1:], (125, '', 'invalid UTF-8 from harness'))
            self.assertNotIn('finished (exit 0)', log)

    def test_timeout_discards_partial_utf8_without_decoding(self):
        result, _ = self.run_probe('integration judge', 1,
            'sys.stdin.read()\nsys.stdout.buffer.write(bytes([226]))\nsys.stdout.flush()\ntime.sleep(4)\n')
        self.assertEqual(result[1:3], (124, ''))

    def test_heartbeat_does_not_restart_timeout(self):
        result, log = self.run_probe('repair: approach-b', 1, 'time.sleep(4)\n')
        self.assertEqual(result[1], 124)
        self.assertIn('waiting', log)
        self.assertIn('timed out', log)

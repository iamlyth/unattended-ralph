"""Offline failure records use only operator configuration and typed observations."""
from contextlib import nullcontext, redirect_stderr
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import audit_log, campaign, gitutil, parallel, protocol, submission
from loop.plan_parser import Task
from submission_fixture import transcript, turn
from test_replay_lifecycle import start, update, block, final


class AuditDiagnostics(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / '.git').mkdir()
        self.path = self.root / '.git' / audit_log.FILENAME
        self.revision = '5' * 40
        self.log = self.enterContext(redirect_stderr(io.StringIO()))
        self.args = campaign.build_parser().parse_args(['run', '--campaign-id', 'fixture'])
        self.task = Task(12, 'private task text', 'pending')
        self.roles = {'audit': {
            'auditors': [{'name': 'readability', 'provider': 'primary', 'model': 'fixture',
                          'prompt': '.factory/prompts/auditor-readability.md'}],
            'timeout_fallback': {'provider': 'secondary', 'model': 'other', 'timeout': 60}}}

    def run_processes(self, *responses, checks=None):
        def process(code, stream):
            proc = Mock(returncode=code)
            proc.communicate.return_value = (stream.encode(), b'private provider stderr')
            return proc
        with (patch.object(parallel, 'checkout', side_effect=lambda *_: nullcontext(campaign.ROOT)),
              patch.object(parallel, 'require_checkout', side_effect=checks),
              patch.object(gitutil, 'current_commit', return_value=self.revision),
              patch.object(gitutil, 'is_clean', return_value=True),
              patch.object(parallel.subprocess, 'Popen', side_effect=[process(*r) for r in responses]) as launch):
            self.launch = launch
            return campaign.run_audit_phase(self.roles, {}, self.args, self.task, self.root, self.revision)

    def records(self):
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        data = self.path.read_text()
        self.assertNotIn('private', data + self.log.getvalue())
        self.assertNotIn('lines=0', self.log.getvalue())
        return [json.loads(line) for line in data.splitlines()]

    def test_failed_correction_preserves_field_code_but_no_arguments(self):
        draft = {'complete': True, 'findings': [
            {'severity': 'BLOCKER', 'path': '../private.py', 'problem': 'private finding'}]}
        stream = transcript(turn(draft, error=True),
                            turn({'finding_1_path': '/private.py'}, ident='private-id', error=True))
        with self.assertRaisesRegex(campaign.AuditError, r'correction: path \(finding_1_path\)'):
            self.run_processes((0, stream))
        self.assertEqual(self.launch.call_count, 1)
        row, = self.records()
        self.assertEqual((row['revision'], row['task'], row['auditor']), (self.revision, 12, 'readability'))
        self.assertEqual((row['provider'], row['model']), ('primary', 'fixture'))
        self.assertEqual((row['issue'], row['field']), ('path', 'finding_1_path'))
        self.assertTrue(row['correction_attempted'])
        self.assertEqual(row['routing'], 'terminal_failure')
        self.assertGreaterEqual(row['elapsed_ms'], 0)

    def test_incomplete_missing_unsettled_and_truncated_are_distinct_and_terminal(self):
        for reason, stream in [('explicitly_incomplete', transcript(turn({'complete': False}, error=True))),
                               ('missing_submission', transcript()),
                               ('missing_settlement', json.dumps(turn({'complete': True, 'findings': []}))),
                               ('truncated_turn', transcript({'type': 'turn_end', 'toolResults': [], 'message': {
                                   'role': 'assistant', 'content': [], 'stopReason': 'length'}}))]:
            with self.subTest(reason=reason), self.assertRaisesRegex(campaign.AuditError, reason):
                self.run_processes((0, stream))
            self.assertEqual(self.records()[-1]['issue'], reason)
            self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(len(self.records()), 4)

    def test_only_confirmed_late_tool_call_earns_failover_and_logs_both_failures(self):
        call = block(ident='private-call')
        events = [start(ident=''), update('toolcall_end', toolCall=call), final(call)]
        def stream():
            return '\n'.join(map(json.dumps, events))
        with self.assertRaisesRegex(campaign.AuditError, 'delayed tool identity'):
            self.run_processes((124, stream()))
        self.assertEqual(self.launch.call_count, 1)
        events.append({**final(call), 'type': 'turn_end', 'toolResults': [
            {'role': 'toolResult', 'toolName': 'read', 'toolCallId': 'private-call'}]})
        with self.assertRaisesRegex(campaign.AuditError, 'recovery_spent'):
            self.run_processes((124, stream()), (1, ''))
        self.assertEqual(self.launch.call_count, 2)
        unresolved, switched, exhausted = self.records()
        self.assertEqual(unresolved['replay_state'], 'unresolved')
        self.assertIn('timeout', unresolved['reason'])
        self.assertEqual(switched['replay_state'], 'investigating')
        self.assertEqual(switched['routing'], 'provider_switch')
        self.assertEqual(switched['switch_trigger'], 'timeout')
        self.assertEqual(exhausted['provider'], 'secondary')
        self.assertTrue(exhausted['fallback'])
        self.assertEqual(exhausted['routing'], 'recovery_spent')

    def test_mixed_batch_records_terminal_peer_without_resampling(self):
        self.roles['audit']['auditors'].append({'name': 'efficiency'})
        results = [parallel.SubagentResult('readability', False, '', 'private', 125,
                                          audit_failure=parallel.AuditFailure.SUBMISSION),
                   parallel.SubagentResult('efficiency', False, '', 'private', 124,
                                          audit_failure=parallel.AuditFailure.TIMEOUT)]
        with (patch.object(campaign, 'run_parallel', return_value=results) as run,
              self.assertRaisesRegex(campaign.AuditError, 'terminal_peer')):
            campaign.run_audit_phase(self.roles, {}, self.args, self.task, self.root, self.revision)
        run.assert_called_once()
        self.assertEqual([row['routing'] for row in self.records()], ['terminal_failure', 'terminal_peer'])

    def test_checkout_failure_after_transport_retry_keeps_the_attempt_and_timing(self):
        error = json.dumps({'type': 'error', 'errorMessage': 'HTTP 503'})
        with self.assertRaisesRegex(campaign.AuditError, 'transport retry spent'):
            self.run_processes((1, error), (0, transcript()), checks=[None, ValueError('private failure')])
        self.assertEqual(self.launch.call_count, 2)
        row, = self.records()
        self.assertTrue(row['transport_retried'])
        self.assertEqual((row['failure'], row['routing']), ('worker', 'recovery_spent'))
        self.assertGreaterEqual(row['elapsed_ms'], 0)

    def test_refuses_unsafe_log_destination_without_changing_outcome(self):
        target = self.root / 'unrelated'
        target.write_text('unchanged')
        for link in (self.path.symlink_to, self.path.hardlink_to):
            link(target)
            with self.assertRaisesRegex(campaign.AuditError, 'missing_submission'):
                self.run_processes((0, transcript()))
            self.assertEqual(target.read_text(), 'unchanged')
            self.path.unlink()
        self.assertIn('unable to append', self.log.getvalue())

    def test_untrusted_field_can_never_be_a_diagnostic_label(self):
        trace = submission.AuditTrace()
        trace.rejected(protocol.ProtocolError('private', protocol.Issue.FIELD, 'private'))
        self.assertIsNone(trace.field)
        self.assertNotIn('private', trace.label)

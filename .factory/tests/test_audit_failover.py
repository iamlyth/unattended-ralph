"""Offline specialist retry policy and isolated pre-submission recovery."""
from contextlib import nullcontext, redirect_stderr
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import campaign, gitutil, parallel
from loop.plan_parser import Task
import campaign_fixture as fixture
from submission_fixture import HEADER, corrected, transcript, turn


CLEAN = '{"complete":true,"findings":[]}'
BLOCKER = ('{"complete":true,"findings":[{"severity":"BLOCKER","path":"src/check.py:5",'
           '"problem":"Preserved defect"}]}')


def reply(name, answer=CLEAN, code=0):
    return parallel.SubagentResult(name, code == 0, answer, 'private stderr', code)


class AuditFailover(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / 'review.md').write_text('Synthetic Readability Auditor')
        self.args = fixture.run_args()
        self.config = fixture.config()
        self.task = Task(4, 'Synthetic audit', 'pending')
        self.route = {'provider': 'secondary', 'model': 'secondary-model', 'timeout': 7}
        self.specialist = {'provider': 'primary', 'model': 'primary-model', 'timeout': 1,
                           'prompt': 'review.md', 'name': 'readability'}
        self.roles = {'audit': {'auditors': [self.specialist], 'timeout_fallback': self.route}}
        self.log = io.StringIO()
        self.enterContext(redirect_stderr(self.log))

    def run_batches(self, answers, *, revision='fixture'):
        self.batch = self.enterContext(patch.object(campaign, 'run_parallel', side_effect=answers))
        with (patch.object(gitutil, 'current_commit', return_value=revision),
              patch.object(gitutil, 'is_clean', return_value=True)):
            return campaign.run_audit_phase(self.roles, self.config, self.args, self.task,
                                            self.root, 'fixture')

    def test_timeout_and_format_retry_in_either_order_preserve_all_blockers(self):
        original = deepcopy(self.roles)
        self.roles['audit']['auditors'].append({'name': 'security'})
        timeout = reply('readability', '', 124)
        def review(name, description, correction):
            answer = json.loads(BLOCKER.replace('Preserved', description))
            if correction:
                return reply(name, corrected({'kind': 'audit'}, {'bad': 'private invalid answer'}, answer))
            return reply(name, json.dumps(answer))
        for primary_correction in (True, False):
            with self.subTest(primary_correction=primary_correction):
                report = self.run_batches([[review('security', 'Preserved', primary_correction), timeout],
                                           [review('readability', 'New', not primary_correction)]])
                self.assertFalse(report.incomplete)
                self.assertEqual([b.auditor for b in report.blockers], ['readability', 'security'])
                self.assertEqual(self.batch.call_count, 2)
                calls = self.batch.call_args_list
                for call in calls[1:]:
                    self.assertEqual(len(call.args[0]), 1)
                    self.assertEqual(call.kwargs['audit_revision'], 'fixture')
                fallback = {**self.specialist, **self.route}
                self.assertEqual(calls[1].args[0][0], fallback)
                self.assertEqual(self.specialist, original['audit']['auditors'][0])
                self.assertNotIn('private invalid answer', self.log.getvalue())

    def test_permanent_errors_or_explicit_incomplete_never_trigger_failover(self):
        self.roles['audit']['auditors'].append({'name': 'security'})
        for failure in [reply('security', '{"complete":false,"findings":[]}'),
                        *(reply('security', '', n) for n in (1, 125, 127, 130))]:
            with self.subTest(failure=failure), self.assertRaises(campaign.AuditError):
                self.run_batches([[reply('readability', '', 124), failure]])
            self.batch.assert_called_once()

    def test_no_implicit_failover_without_an_explicit_distinct_provider(self):
        del self.roles['audit']['timeout_fallback']
        for same_provider in (False, True):
            if same_provider:
                self.roles['audit']['timeout_fallback'] = {**self.route, 'provider': 'primary'}
            with self.subTest(same_provider=same_provider), self.assertRaisesRegex(campaign.AuditError, 'exit 124'):
                self.run_batches([[reply('readability', '', 124)]])
            self.batch.assert_called_once()

    def test_format_retry_cannot_reset_failover_or_vice_versa(self):
        timeout = [reply('readability', '', 124)]
        malformed = [reply('readability', 'not JSON')]
        for answers in ([timeout, malformed], [malformed], [timeout, timeout]):
            with self.subTest(answers=answers), self.assertRaises(campaign.AuditError):
                self.run_batches(answers)
            self.assertEqual(self.batch.call_count, len(answers))

    def test_drift_before_retry_stops_without_resampling(self):
        with self.assertRaisesRegex(campaign.AuditError, 'Source changed'):
            self.run_batches([[reply('readability', '', 124)]], revision='changed')
        self.batch.assert_called_once()

    def test_route_cannot_replace_scope_or_use_an_invalid_timeout(self):
        for route in ({}, 'other', {**self.route, 'prompt': 'untrusted'},
                      {**self.route, 'timeout': True}, {**self.route, 'timeout': 0},
                      {**self.route, 'provider': ''}, {**self.route, 'model': 'two words'}):
            self.roles['audit']['timeout_fallback'] = route
            with self.subTest(route=route), self.assertRaises(campaign.AuditError):
                self.run_batches([])
            self.batch.assert_not_called()

    def test_two_exit_ones_use_fresh_checkouts_and_preserve_six_reviews(self):
        revision = fixture.init_project(self.root)
        names = ['linting', 'efficiency', 'security', 'functional', 'spec-compliance',
                 'readability', 'simplifier', 'compatibility']
        self.roles['audit']['auditors'] = [{**self.specialist, 'name': n, 'description': f'fixture:{n}',
                                            'timeout': 30} for n in names]
        with campaign.checkout(self.root, revision) as root, tempfile.TemporaryDirectory() as tmp:
            harness = Path(tmp) / 'offline-harness'
            harness.write_text(HEADER + '''
import json, re, sys
from pathlib import Path
prompt = sys.stdin.read()
name = re.search(r'fixture:([a-z-]+)', prompt).group(1)
revision = re.search(r'Independently review revision ([a-f0-9]+)', prompt).group(1)
provider = sys.argv[sys.argv.index('--provider') + 1]
assert 'private' not in prompt and 'Preserved defect' not in prompt
with Path(__file__).with_name('seen').open('a') as f:
    print(name, provider, revision, Path.cwd(), file=f)
if provider == 'primary' and name in ('functional', 'spec-compliance'):
    if name == 'functional':
        print('private harness error', file=sys.stderr)
        sys.exit(1)
    print(json.dumps({'type': 'turn_end', 'toolResults': [], 'message': {'role':'assistant',
          'stopReason':'error', 'content':[], 'errorMessage':'private provider error'}}))
    print(json.dumps({'type':'agent_settled', 'aborted':False}))
else:
    findings = [{'severity':'BLOCKER', 'path':'src/test.py', 'problem':'Preserved defect'}] if name == 'security' else []
    submit({'complete':True, 'findings':findings})
''')
            harness.chmod(0o700)
            self.config['harness']['command'] = str(harness)
            report = campaign.run_audit_phase(self.roles, self.config, self.args, self.task, root, revision)
            calls = [line.split(' ', 3) for line in (Path(tmp) / 'seen').read_text().splitlines()]
            self.assertEqual(sorted(n for n, p, _, _ in calls if p == 'primary'), sorted(names))
            self.assertEqual(sorted(n for n, p, _, _ in calls if p == 'secondary'), ['functional', 'spec-compliance'])
            self.assertEqual({rev for _, _, rev, _ in calls}, {revision})
            self.assertEqual(len({path for _, _, _, path in calls}), 10)
            self.assertFalse(any(Path(path).exists() for _, _, _, path in calls))
            self.assertFalse(report.incomplete)
            self.assertEqual([f.auditor for f in report.blockers], ['security'])
            self.assertEqual(self.log.getvalue().count('exit 1 failover on secondary/secondary-model'), 2)
            self.assertNotIn('private', self.log.getvalue())

    def simulate(self, attempts, *, dirty=False, worker=False, drift=False):
        # Feed process results through both the Pi boundary and campaign routing.
        self.specialist['timeout'] = 30
        self.providers = []
        outputs = iter(attempts)
        def spawn(cmd, **kwargs):
            from unittest.mock import Mock
            self.providers.append(cmd[cmd.index('--provider') + 1])
            code, stream, error = next(outputs)
            proc = Mock(returncode=code)
            proc.communicate.return_value = stream.encode(), error.encode()
            return proc
        def sandbox(*args):
            if worker:
                raise RuntimeError('HTTP 503 private worker failure')
            return nullcontext(self.root)
        with (patch.object(parallel, 'checkout', side_effect=sandbox),
              patch.object(parallel, 'require_checkout'),
              patch.object(gitutil, 'current_commit', return_value='fixture'),
              patch.object(gitutil, 'is_clean', side_effect=[True, False] if drift else None, return_value=not dirty),
              patch.object(parallel.subprocess, 'Popen', side_effect=spawn)):
            return campaign.run_audit_phase(self.roles, self.config, self.args, self.task, self.root, 'fixture')

    def test_auth_quota_checkout_and_worker_errors_are_terminal_and_redacted(self):
        for code, diagnostic, category in [(1, 'HTTP 401', 'authentication'), (1, 'HTTP 403', 'authentication'),
                (1, 'HTTP 503 invalid API key', 'authentication'), (1, 'HTTP 429 quota exceeded', 'quota'),
                (1, 'HTTP 503 Your credit balance is too low', 'quota'),
                (1, 'No credentials found', 'authentication'), (1, 'OAuth token has expired', 'authentication'),
                (1, 'insufficient_balance', 'quota'), (124, 'billing', 'quota')]:
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(campaign.AuditError, category) as caught:
                    self.simulate([(code, '', f'{diagnostic} private token')])
                self.assertNotIn('private', str(caught.exception))
                self.assertEqual(self.providers, ['primary'])
        with self.assertRaisesRegex(campaign.AuditError, 'authentication'):
            self.simulate([(1, '{"type":"error","errorMessage":"HTTP 401"}', 'HTTP 503')])
        self.assertEqual(self.providers, ['primary'])
        for code in (0, 1):
            event = {'type':'turn_end', 'message':{'role':'assistant', 'stopReason':'error', 'content':[],
                     'errorMessage':'HTTP 429 quota exhausted private token'}, 'toolResults':[]}
            with self.assertRaisesRegex(campaign.AuditError, 'quota'):
                self.simulate([(code, transcript(event), 'HTTP 503')])
            self.assertEqual(self.providers, ['primary'])
        with self.assertRaisesRegex(campaign.AuditError, 'modified audit checkout'):
            self.simulate([(1, '', 'HTTP 503')], dirty=True)
        self.assertEqual(self.providers, ['primary'])
        with self.assertRaisesRegex(campaign.AuditError, 'worker or checkout'):
            self.simulate([], worker=True)
        self.assertEqual(self.providers, [])
        self.assertNotIn('private', self.log.getvalue())

    def test_source_change_blocks_transport_retry(self):
        with self.assertRaisesRegex(campaign.AuditError, 'worker or checkout'):
            self.simulate([(1, '', 'HTTP 503')], drift=True)
        self.assertEqual(self.providers, ['primary'])

    def test_retry_and_failover_never_stack(self):
        for initial, second, expected in [('HTTP 503', '', 'primary'), ('', 'HTTP 503', 'secondary'),
                                          ('', '', 'secondary')]:
            with self.subTest(initial=initial, second=second), self.assertRaises(campaign.AuditError):
                self.simulate([(1, '', initial), (1, '', second)])
            self.assertEqual(self.providers, ['primary', expected])
        self.assertIn('transient provider error', self.log.getvalue())

    def test_failed_partial_or_ambiguous_submissions_never_switch_provider(self):
        decision = turn({'complete': False}, error=True)['message']
        for data in [transcript(turn({'complete': False}, error=True)), '{', '{}',
                     json.dumps({'type':'agent_end', 'messages':[decision]}),
                     json.dumps({'type':'message_update', 'message':decision}),
                     json.dumps({'type':'unrecognized_event'}),
                     json.dumps({'type':'message_update', 'assistantMessageEvent':{
                         'type':'toolcall_start', 'toolName':'factory_submit'}}),
                     json.dumps({'type':'message_update', 'assistantMessageEvent':{'type':'toolcall_delta'}}),
                     json.dumps({'type':'turn_end', 'message':{'role':'assistant', 'stopReason':'error',
                         'content':[{'type':'text', 'text':'private decision'}]}, 'toolResults':[]})]:
            with self.subTest(data=data), self.assertRaisesRegex(campaign.AuditError, 'exit 125'):
                self.simulate([(1, data, 'HTTP 503')])
            self.assertEqual(self.providers, ['primary'])
        self.assertNotIn('private', self.log.getvalue())

    def test_corrections_unmatched_calls_and_unknown_tools_cannot_be_replayed(self):
        def reading(name):
            return {'role':'assistant', 'stopReason':'toolUse', 'content':[
                {'type':'toolCall', 'name':name, 'id':'read1', 'arguments':{}}]}
        marker = {'type':'custom_message', 'customType':'factory-submission-required'}
        text = {'type':'message_update', 'assistantMessageEvent':{
            'type':'text_delta', 'contentIndex':0, 'delta':'private draft'}}
        read = {'type':'message_end', 'message':reading('read')}
        for events in [
            [{'type':'turn_end', 'message':reading('read'), 'toolResults':[]}],
            [{'type':'turn_end', 'message':reading('read'),
              'toolResults':[{'toolName':'read', 'toolCallId':'wrong'}]}],
            [{'type':'entry_appended', 'entry':marker}],
            [{'type':'message_start', 'message':{'role':'custom', **marker}}],
            [text, read], [{'type':'tool_execution_start', 'toolName':'write'}],
            [{'type':'message_end', 'message':reading('extension')}],
            [{'type':'agent_end', 'messages':[reading('write')]}],
        ]:
            with self.subTest(events=events), self.assertRaisesRegex(campaign.AuditError, 'exit 125'):
                self.simulate([(124, '\n'.join(map(json.dumps, events)), 'HTTP 503')])
            self.assertEqual(self.providers, ['primary'])
        self.assertNotIn('private', self.log.getvalue())

    def test_exit_one_during_read_uses_only_one_fallback_and_preserves_blockers(self):
        update = {'type': 'toolcall_start', 'contentIndex': 0, 'id': 'read1', 'toolName': 'read'}
        stream = json.dumps({'type': 'message_update', 'assistantMessageEvent': update})
        report = self.simulate([(1, stream, 'private failure'), (0, transcript(turn(json.loads(BLOCKER))), '')])
        self.assertEqual(self.providers, ['primary', 'secondary'])
        self.assertEqual([f.problem for f in report.blockers], ['Preserved defect'])
        self.assertNotIn('private failure', self.log.getvalue())

    def test_timeout_diagnostics_are_specific_and_do_not_expose_stream_or_retry(self):
        def update(step, **params):
            return json.dumps({'type': 'message_update', 'assistantMessageEvent': {
                'type': step, 'contentIndex': 0, **params}})
        for data, label in [(update('toolcall_start', toolName='factory_submit', id='private'), 'factory_submit started'),
                            (update('toolcall_delta', delta='private'), 'inconsistent tool stream'),
                            (update('text_delta', delta='private'), 'unfinished assistant text'),
                            ('{"private":', 'truncated or invalid JSONL'),
                            (transcript(turn({'private': True}, error=True)), 'correction pending'),
                            (transcript(turn(json.loads(BLOCKER))), 'submission result without clean process exit')]:
            with self.subTest(label=label), self.assertRaisesRegex(campaign.AuditError, label) as error:
                self.simulate([(124, data, 'private HTTP 503')])
            self.assertIn('exit 125: timeout:', str(error.exception))
            self.assertEqual(self.providers, ['primary'])
            self.assertNotIn('private', str(error.exception))
        self.assertNotIn('private', self.log.getvalue())

    def test_mixed_timeout_and_exit_one_share_one_targeted_batch(self):
        self.roles['audit']['auditors'].append({'name':'security', 'provider':'primary'})
        failed = reply('security', '', 1)
        failed.audit_failure = parallel.AuditFailure.EXIT_ONE
        report = self.run_batches([[reply('readability', '', 124), failed],
                                   [reply('security'), reply('readability', BLOCKER)]])
        self.assertEqual([f.auditor for f in report.blockers], ['readability'])
        self.assertTrue(self.batch.call_args.kwargs['audit_fallback'])
        for invalid in [reply('readability', CLEAN, 124), reply('readability', '', 1)]:
            with self.assertRaises(campaign.AuditError):
                self.run_batches([[invalid, reply('security')]])
            self.batch.assert_called_once()

    def test_real_timeout_uses_new_checkout_and_same_revision(self):
        revision = fixture.init_project(self.root)
        with campaign.checkout(self.root, revision) as root, tempfile.TemporaryDirectory() as tmp:
            harness = Path(tmp) / 'offline-harness'
            harness.write_text(HEADER + '''
from pathlib import Path
import sys, time
prompt = sys.stdin.read()
assert '--approve' not in sys.argv
assert 'Format retry:' not in prompt
assert 'Synthetic Readability Auditor' in prompt
assert 'Independently review revision ' in prompt
provider = sys.argv[sys.argv.index('--provider') + 1]
model = sys.argv[sys.argv.index('--model') + 1]
assert model == provider + '-model'
seen = Path(__file__).with_name('seen')
with seen.open('a') as f:
    print(provider, Path.cwd(), file=f)
if provider == 'primary':
    import json
    for update in [dict(type='toolcall_start', contentIndex=0, id='read1', toolName='read'),
                   dict(type='toolcall_delta', contentIndex=0, delta='private partial output')]:
        print(json.dumps({'type':'message_update', 'assistantMessageEvent':update}), flush=True)
    time.sleep(10)
else:
    assert provider == 'secondary'
    submit({'complete': True, 'findings': []}, rejected={'not': 'valid'})
''')
            harness.chmod(0o700)
            self.config['harness']['command'] = str(harness)
            report = campaign.run_audit_phase(self.roles, self.config, self.args, self.task, root, revision)
            self.assertFalse(report.incomplete)
            self.assertFalse(report.has_blockers)
            calls = [line.split(' ', 1) for line in (Path(tmp) / 'seen').read_text().splitlines()]
            self.assertEqual([name for name, _ in calls], ['primary', 'secondary'])
            self.assertNotEqual(calls[0][1], calls[1][1])
            self.assertTrue(all(not Path(path).exists() for _, path in calls))
            self.assertEqual(gitutil.current_commit(root), revision)
            self.assertTrue(gitutil.is_clean(root))
            self.assertIn('timeout failover on secondary/secondary-model', self.log.getvalue())
            self.assertNotIn('private partial output', self.log.getvalue())

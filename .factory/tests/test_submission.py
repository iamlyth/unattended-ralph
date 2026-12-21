"""Acceptance boundary: only one validated final tool result on a settled Pi run."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import parallel, protocol, submission
from submission_fixture import corrected, transcript, turn


class SubmissionBoundary(unittest.TestCase):
    audit = {'kind': 'audit'}
    finding = {'severity': 'BLOCKER', 'problem': 'Lost writes', 'path': 'src/db.py:5'}
    good = {'complete': True, 'findings': [finding]}

    def test_semantic_check_runs_again_outside_the_session(self):
        for contract, invalid in [
            (self.audit, {'complete': True, 'findings': [{**self.finding, 'path': '../outside'}]}),
            ({'kind': 'ranking', 'available': ['a', 'b']}, {'ranking': ['a', 'a']}),
            ({'kind': 'assessment', 'limit': 4}, {'assessment': 'abcde'}),
            ({'kind': 'groups', 'strategies': ['ISOLATE'], 'count': 2},
             {'groups': [{'strategy': 'ISOLATE', 'objectives': [1]}]}),
        ]:
            with self.subTest(kind=contract['kind']), self.assertRaises(protocol.ProtocolError):
                submission.extract(transcript(turn(invalid)), contract)

    def test_prose_truncation_duplicates_ambiguous_or_unsettled_streams_are_not_approval(self):
        good = turn(self.good)
        stream = transcript(good)
        mismatch = copy.deepcopy(good)
        mismatch['toolResults'][0]['toolCallId'] = 'other'
        changed = copy.deepcopy(good)
        changed['toolResults'][0]['details']['answer'] = '{"complete":true,"findings":[]}'
        mixed = copy.deepcopy(good)
        mixed['toolResults'].append({'toolName': 'read'})
        for invalid in [json.dumps(self.good), stream[:-8], stream.split('{"type": "agent_settled"')[0],
                        stream.replace('"aborted": false', '"aborted": true'), stream + stream,
                        transcript(good, good), transcript(mismatch), transcript(changed), transcript(mixed),
                        transcript(turn({}, error=True), turn({}, error=True), good),
                        transcript({'type': 'message_end', 'message': {'role': 'assistant',
                                   'content': [{'type': 'text', 'text': stream}]}})]:
            with self.subTest(invalid=invalid[-65:]), self.assertRaises(protocol.ProtocolError):
                submission.extract(invalid, self.audit)

    def test_path_correction_cannot_discard_valid_fields_or_other_findings(self):
        bad = {'complete': True, 'findings': [self.finding, {**self.finding, 'path': '/tmp/a'}]}
        good = {'complete': True, 'findings': [self.finding, {**self.finding, 'path': 'src/check.py'}]}
        patch = {'finding_2_path': 'src/check.py'}
        self.assertEqual(json.loads(corrected(self.audit, bad, patch)), good)
        for invalid in [good, {}, {'finding_1_path': 'src/check.py'}, {'finding_2_path': '../outside'},
                        {**patch, 'finding_1_problem': 'Rewritten'}, {**patch, 'finding_2_severity': 'WARN'},
                        {**patch, 'complete': True}, {**patch, 'findings': []}]:
            with self.subTest(change=invalid), self.assertRaises(protocol.ProtocolError):
                corrected(self.audit, bad, invalid)
        with self.assertRaises(protocol.IncompleteReview):
            corrected(self.audit, bad, {'complete': False})
        for changed in ([], [self.finding], [self.finding, {**self.finding, 'severity': 'WARN'}],
                        [self.finding, {**self.finding, 'problem': 'other evidence'}],
                        [{**self.finding, 'path': 'src/other.py'}, self.finding]):
            with self.subTest(change=changed), self.assertRaises(protocol.ProtocolError):
                corrected(self.audit, bad, {'complete': True, 'findings': changed})
        with self.assertRaises(protocol.IncompleteReview):
            corrected(self.audit, {'complete': False, 'findings': []}, good)

    def test_multiple_finding_errors_require_one_exact_patch_and_independent_reconstruction(self):
        first = {**self.finding, 'problem': '  Récupération failed — exactly as submitted.  '}
        draft = {'complete': True, 'findings': [first, {'severity': 'BLOCKER', 'path': '/x'},
                                                {**self.finding, 'severity': 'wrong', 'problem': 'none'}]}
        changes = {'finding_3_severity': 'INFO', 'finding_2_path': 'src/test.py',
                   'finding_3_problem': 'Recheck', 'finding_2_problem': 'Missing protection'}
        expected = {'complete': True, 'findings': [first, {'severity': 'BLOCKER', 'path': 'src/test.py',
                    'problem': 'Missing protection'}, {**self.finding, 'severity': 'INFO', 'problem': 'Recheck'}]}
        self.assertEqual(json.loads(corrected(self.audit, draft, changes)), expected)
        for key in changes:
            with self.subTest(missing=key), self.assertRaises(protocol.ProtocolError):
                corrected(self.audit, draft, {k: v for k, v in changes.items() if k != key})
        for invalid in ({'finding_2_problem': 'none'}, {'finding_3_severity': 'warn'}, {'finding_2_path': 2}):
            with self.subTest(invalid=invalid), self.assertRaises(protocol.ProtocolError):
                corrected(self.audit, draft, {**changes, **invalid})
        with self.assertRaises(protocol.ProtocolError):
            submission.extract(transcript(turn(changes)), self.audit)
        forged = turn(changes, ident='second')
        forged['toolResults'][0]['details']['answer'] = json.dumps({**changes, 'finding_3_severity': 'WARN'})
        with self.assertRaisesRegex(protocol.ProtocolError, 'does not match'):
            submission.extract(transcript(turn(draft, error=True), forged), self.audit)

    def test_missing_completion_requires_only_explicit_flag_and_other_invalid_fields(self):
        draft = {'findings': [{**self.finding, 'path': ''}]}
        patch = {'complete': True, 'finding_1_path': self.finding['path']}
        self.assertEqual(json.loads(corrected(self.audit, draft, patch)), self.good)
        for invalid in ({'complete': True}, {**patch, 'complete': 'true'}, self.good):
            with self.assertRaises(protocol.ProtocolError):
                corrected(self.audit, draft, invalid)
        with self.assertRaises(protocol.IncompleteReview):
            corrected(self.audit, draft, {'complete': False})

    def test_provider_failure_is_not_format_recovery(self):
        event = {'type': 'turn_end', 'message': {'role': 'assistant', 'content': [], 'stopReason': 'error',
                 'errorMessage': 'HTTP 503'}, 'toolResults': []}
        with self.assertRaisesRegex(submission.ProviderError, 'HTTP 503'):
            submission.extract(transcript(event), self.audit)
        with self.assertRaises(protocol.ProtocolError):
            submission.extract(transcript(turn({}, error=True), event), self.audit)

    def test_extra_decimal_does_not_hide_incomplete_or_allow_dropping_blockers(self):
        with self.assertRaises(protocol.IncompleteReview):
            corrected(self.audit, {'complete': False, 'confidence': 0.5}, self.good)
        with self.assertRaisesRegex(protocol.ProtocolError, 'number of findings'):
            corrected(self.audit, {**self.good, 'confidence': 0.5}, {'complete': True, 'findings': []})
        with self.assertRaises(protocol.ProtocolError):
            protocol.findings(json.dumps({**self.good, 'confidence': 0.5}))

    def test_ambiguous_findings_cannot_be_replaced_by_a_clean_correction(self):
        clean = {'complete': True, 'findings': []}
        for draft in [self.finding, [self.finding], {'complete': True, 'issues': [self.finding]},
                      *({'complete': True, 'findings': value} for value in
                        (self.finding, None, 'BLOCKER', [None], [[self.finding]], [{'nested': self.finding}]))]:
            with self.subTest(draft=draft):
                with self.assertRaisesRegex(protocol.ProtocolError, 'ambiguous'):
                    corrected(self.audit, draft, clean)
                prose = {'type': 'turn_end', 'toolResults': [], 'message': {'role': 'assistant',
                         'stopReason': 'stop', 'content': [{'type': 'text', 'text': json.dumps(draft)}]}}
                with self.assertRaisesRegex(protocol.ProtocolError, 'ambiguous'):
                    submission.extract(transcript(prose, turn(clean)), self.audit)

    def test_unmatched_request_cannot_be_replaced_by_clean_verdict(self):
        event = turn({'complete': False, 'findings': []})
        for results in ([], [{'toolName': 'read'}]):
            event['toolResults'] = results
            with self.assertRaisesRegex(protocol.ProtocolError, 'unmatched'):
                submission.extract(transcript(event, turn({'complete': True, 'findings': []})), self.audit)

    def audit_probe(self, seconds):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'review.md').write_text('Review the fixture.')
            return parallel.invoke_subagent('review.md', 'test', 'fixture', 'fixture', seconds,
                approve=False, contract=self.audit, cwd=tmp, harness_cmd='./offline-probe')

    def test_transport_failure_after_rejection_never_replays_session(self):
        rejected = turn({**self.good, 'extra': True}, error=True)
        for status in (1, 124):
            with patch.object(parallel.subprocess, 'Popen') as launch:
                launch.return_value.returncode = status
                launch.return_value.communicate.return_value = transcript(rejected).encode(), b'HTTP 503'
                result = parallel.provider_call('test', 30, self.audit_probe)
                self.assertEqual(result[1:3], (125, ''))
                launch.assert_called_once()
        self.assertFalse(submission.replay_safe(b'{"type":"tool_execution_start","toolName":"factory_submit"}'))
        self.assertTrue(submission.replay_safe(b'{"type":"agent_start"}\n'))

    def test_plain_stdout_cannot_trigger_another_process_or_override_missing_tool(self):
        with patch.object(parallel.subprocess, 'Popen') as launch:
            launch.return_value.returncode = 0
            launch.return_value.communicate.return_value = json.dumps(self.good).encode(), b''
            result = parallel.provider_call('test', 30, self.audit_probe)
            self.assertEqual(result[1:3], (125, ''))
            launch.assert_called_once()
            cmd = launch.call_args.args[0]
            self.assertIn('--no-session', cmd)
            self.assertIn('--no-approve', cmd)
            self.assertNotIn('--approve', cmd)
            self.assertEqual(cmd[cmd.index('--extension') + 1], submission.EXTENSION)

    def test_tool_schema_uses_exact_scope_and_no_operational_tools_for_decisions(self):
        available = ['approach-a', 'approach-c']
        contract = {'kind': 'ranking', 'available': available}
        opts = submission.options(contract)
        self.assertEqual(opts[opts.index('--tools') + 1], submission.TOOL)
        self.assertIn('--no-builtin-tools', opts)
        self.assertIn('--no-mcp', opts)
        self.assertNotIn('--no-tools', opts)
        schema = json.loads(opts[opts.index('--factory-contract') + 1])['schema']
        self.assertEqual(schema['properties']['ranking']['items']['enum'], available)
        self.assertIs(schema['additionalProperties'], False)
        self.assertEqual(schema['required'], ['ranking'])
        self.assertNotIn('--tools', submission.options(self.audit))

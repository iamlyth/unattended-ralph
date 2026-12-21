"""Exercise a single judge's decisions with synthetic proposals in a disposable project."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import campaign, gitutil, parallel, protocol
from loop.plan_parser import FINAL_AUDIT_TITLE, Plan, Task, dump, parse
import campaign_fixture as fixture
from submission_fixture import corrected


class JudgeSelectionTests(unittest.TestCase):
    def test_explicit_json_order_keeps_all_fallbacks(self):
        answer = '{"ranking":["approach-a","approach-c","approach-b"]}'
        expected = ['approach-a', 'approach-c', 'approach-b']
        self.assertEqual(protocol.ranking(answer, set(expected)), expected)

    def test_single_and_noncontiguous_candidates(self):
        answer = '{"ranking":["approach-c","approach-a"]}'
        self.assertEqual(protocol.ranking(answer, {'approach-a', 'approach-c'}), ['approach-c', 'approach-a'])
        self.assertEqual(protocol.ranking('{"ranking":["approach-b"]}', {'approach-b'}), ['approach-b'])

    def test_no_guessing_from_missing_ambiguous_or_invalid_decisions(self):
        for answer in ('', 'Approach A is best.', 'FALLBACK: approach-a',
                       'SELECTED: approach-A\nFALLBACK: approach-B',
                       'Evaluation summary\n**Selected:** `Approach-B`\n**Fallback: approach-A**',
                       'SELECTED: approach-a\nSELECTED: approach-b',
                       'SELECTED: approach-ab', 'SELECTED: approach-x',
                       'SELECTED: approach-b\nFALLBACK: approach-z',
                       'SELECTED: approach-a\nFALLBACK: approach-b\nFALLBACK: approach-a',
                       '{"ranking":["approach-a"]}', '{"ranking":["approach-a","approach-a"]}',
                       '{"ranking":["approach-A","approach-b"]}', '{"ranking":["approach-a",{}]}',
                       '{"ranking":["approach-a","approach-z"]}', '{"ranking":null}',
                       '{"ranking":["approach-a","approach-b"],"selected":"approach-b"}',
                       '{"ranking":[],"ranking":["approach-a","approach-b"]}'):
            with self.subTest(answer=answer), self.assertRaises(protocol.ProtocolError):
                protocol.ranking(answer, {'approach-a', 'approach-b'})


class JudgeCampaignTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.output = io.StringIO()
        stack.enter_context(redirect_stdout(self.output))
        stack.enter_context(redirect_stderr(self.output))
        self.path = self.root / 'plan.md'
        self.path.write_text(dump(Plan(tasks=[
            Task(1, 'Fixture', 'pending', [], 'Check fixture', 'check'),
            Task(2, FINAL_AUDIT_TITLE, 'pending', [1], 'Audit fixture', 'check'),
        ])))
        self.original = self.path.read_bytes()
        self.args = fixture.run_args('--rounds', '1', '--attempts', '3', '--max-repairs', '2',
                                     '--escalation-threshold', '3', '--timeout', '60')
        self.roles = fixture.roles(self.root)
        self.base = fixture.init_project(self.root)
        self.calls = []
        self.answers = []
        self.applied = []
        self.exits = []

        def invoke(prompt, context, *args, **kwargs):
            self.calls.append((prompt, context, kwargs))
            if kwargs.get('no_tools'):
                contract = kwargs['contract']
                self.assertEqual(contract['kind'], 'ranking')
                self.assertCountEqual(contract['available'], ['approach-a', 'approach-c'])
                code, answer = self.answers.pop(0)
                if isinstance(answer, dict):
                    # Invalid first turn and correction belong to one judge process.
                    try:
                        answer = corrected(contract, {'ranking': []}, answer)
                    except protocol.ProtocolError as exc:
                        return 'judge', 125, '', str(exc)
                return 'judge', code, answer, ''
            name = next(d['name'] for d in self.roles['implementation']['developers'] if d['prompt'] == prompt)
            if name != 'approach-b':
                with (kwargs['cwd'] / 'proposal').open('a') as stream:
                    print(f'changes for {name}', file=stream)
            return 'developer', 0, '', ''

        def verify(task, runners, root, revision, *args, **kwargs):
            self.assertNotEqual(root, self.root)
            self.assertEqual(gitutil.current_commit(root), revision)
            self.assertTrue(gitutil.is_clean(root))
            self.applied.append((root / 'proposal').read_text().split()[-1])
            return campaign.VerificationResult(self.exits.pop(0), '', '', 'local', 'check')

        def replace(attr, *args, **kwargs):
            return stack.enter_context(patch.object(campaign, attr, *args, **kwargs))

        state = self.root / '.factory-state'
        for attr, value in {'ROOT': self.root, 'PLAN_PATH': self.path, 'METRICS_PATH': state/'metrics',
                            'FINDINGS_PATH': state/'findings', 'ISSUES_PATH': state/'issues'}.items():
            replace(attr, value)
        replace('load_roles', return_value=self.roles)
        replace('run_preflight').return_value.passed = True
        replace('_load_bound_plan', side_effect=lambda config: parse(self.path))
        replace('invoke_subagent', side_effect=invoke)
        self.checkpoint = replace('_checkpoint_plan', wraps=campaign._checkpoint_plan)
        self.verify = replace('run_task_verification', side_effect=verify)
        self.audit = replace('run_audit_phase', return_value=parallel.AuditReport())

    def run_round(self):
        return campaign.cmd_run(self.args, fixture.config(), {'runners': []})

    def test_retry_reuses_patches_then_verifies_in_ranked_order(self):
        self.answers = [(0, {'ranking': ['approach-c', 'approach-a']})]
        self.exits = [1, 0, 0]
        self.run_round()
        self.assertEqual(len(self.calls), 4)  # three developers, one judge session
        _, context, options = self.calls[-1]
        self.assertTrue(options['no_tools'])
        self.assertFalse(options['approve'])
        self.assertEqual(options['progress_label'], 'implementation: integration judge')
        self.assertIn('changes for approach-a', context)
        self.assertIn('changes for approach-c', context)
        self.assertNotIn('approach-b', context)
        # Both private candidates, then independent verification at promoted HEAD.
        self.assertEqual(self.applied, ['approach-c', 'approach-a', 'approach-a'])
        self.assertEqual(self.verify.call_count, 3)
        self.audit.assert_called_once()
        self.assertEqual((self.root / 'proposal').read_text(), 'changes for approach-a\n')
        self.checkpoint.assert_called_once()
        self.assertEqual(parse(self.path).tasks[0].status, 'completed')

    def test_no_failed_candidate_is_promoted(self):
        self.answers = [(0, {'ranking': ['approach-c', 'approach-a']})]
        self.exits = [1, 1]
        with patch.object(gitutil, 'commit_staged', wraps=gitutil.commit_staged) as commit:
            revision, _ = campaign.run_implementation_phase(
                self.roles, fixture.config(), self.args, parse(self.path).tasks[0], self.root)
        self.assertFalse(revision)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.applied, ['approach-c', 'approach-a'])
        self.assertEqual(self.verify.call_count, 2)
        self.assertFalse(any(c.args[0] == self.root for c in commit.call_args_list))
        self.assertEqual(gitutil.current_commit(self.root), self.base)
        self.assertTrue(gitutil.is_clean(self.root))

    def assert_no_decision(self):
        self.assertEqual(self.run_round(), campaign.TERMINAL_EXIT['infrastructure_failure'])
        self.assertIn('campaign outcome: infrastructure_failure', self.output.getvalue())
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(gitutil.current_commit(self.root), self.base)
        self.assertTrue(gitutil.is_clean(self.root))
        self.assertEqual(self.applied, [])
        self.verify.assert_not_called()
        self.audit.assert_not_called()
        self.checkpoint.assert_not_called()

    def test_invalid_twice_leaves_task_pending(self):
        self.answers = [(0, {'ranking': ['approach-b']})]
        self.assert_no_decision()
        self.assertIn('exit 125', self.output.getvalue())

    def test_bad_judge_output_stops_without_a_false_checkpoint(self):
        self.answers = [(0, 'No explicit selection')]
        self.assert_no_decision()

    def test_judge_process_failure_does_not_trigger_a_format_retry(self):
        self.answers = [(124, '')]
        self.assert_no_decision()
        self.assertIn('exit 124', self.output.getvalue())

    def test_repair_judge_failure_cannot_leave_task_completed(self):
        self.answers = [(0, json.dumps({'ranking': ['approach-a', 'approach-c']})), (0, '')]
        self.exits = [0, 0]
        blocker = parallel.AuditFinding('functional', 'BLOCKER', ['proposal'], 'Lost a row')
        self.audit.return_value = parallel.AuditReport(has_blockers=True, blockers=[blocker])
        self.assertEqual(self.run_round(), campaign.TERMINAL_EXIT['infrastructure_failure'])
        self.assertIn('campaign outcome: infrastructure_failure', self.output.getvalue())
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.applied, ['approach-a', 'approach-a'])
        self.assertEqual(self.verify.call_count, 2)
        self.assertEqual(len(self.calls), 8)
        self.assertEqual(self.calls[-1][2]['progress_label'], 'repair: integration judge')
        self.assertIn('Lost a row', self.calls[-1][1])
        self.checkpoint.assert_not_called()

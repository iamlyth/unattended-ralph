"""Exercise judge decisions without calling a provider or modifying a real checkout."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import campaign
from loop.plan_parser import FINAL_AUDIT_TITLE, Plan, Task, dump, parse


class JudgeSelectionTests(unittest.TestCase):
    def test_uppercase_decision_preserves_fallback_order(self):
        answer = 'SELECTED: approach-A\nFALLBACK: approach-B, approach-C\n'
        choices = ['approach-a', 'approach-b', 'approach-c']
        self.assertEqual(campaign._parse_judge_order(answer, set(choices)), choices)

    def test_markdown_and_noncontiguous_candidates(self):
        answer = 'Evaluation summary\n**Selected:** `Approach-C`\n**Fallback: approach-A**'
        self.assertEqual(campaign._parse_judge_order(answer, {'approach-a', 'approach-c'}),
                         ['approach-c', 'approach-a'])
        self.assertEqual(campaign._parse_judge_order('SELECTED: approach-b', {'approach-b'}),
                         ['approach-b'])

    def test_unknown_ambiguous_and_implicit_choices_are_not_decisions(self):
        for answer in ('', 'Approach A is best.', 'FALLBACK: approach-a',
                       'SELECTED: approach-a\nSELECTED: approach-b',
                       'SELECTED: approach-ab', 'SELECTED: approach-x',
                       'SELECTED: approach-b\nFALLBACK: approach-z',
                       'SELECTED: approach-a\nFALLBACK: approach-b\nFALLBACK: approach-a'):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                campaign._parse_judge_order(answer, {'approach-a', 'approach-b'})


class JudgeCampaignTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.output = io.StringIO()
        stack.enter_context(redirect_stdout(self.output))
        stack.enter_context(redirect_stderr(self.output))
        self.path = root / 'plan.md'
        self.path.write_text(dump(Plan(tasks=[
            Task(1, 'Fixture', 'pending', [], 'Check fixture', 'check'),
            Task(2, FINAL_AUDIT_TITLE, 'pending', [1], 'Audit fixture', 'check'),
        ])))
        self.original = self.path.read_bytes()
        self.args = campaign.build_parser().parse_args([
            'run', '--campaign-id', 'test', '--rounds', '1', '--attempts', '3',
            '--max-repairs', '2', '--escalation-threshold', '3', '--timeout', '60'])
        self.roles = {'implementation': {'developers': [
            {'name': f'approach-{letter}', 'prompt': f'{letter}.md'} for letter in 'abc']}}
        self.calls = []
        self.answers = []
        self.applied = []

        def invoke(prompt, context, *args, **kwargs):
            self.calls.append((prompt, context, kwargs))
            if kwargs.get('no_tools'):
                code, answer = self.answers.pop(0)
                return 'judge', code, answer, ''
            return 'developer', 0, '', ''

        def git_command(argv, **kwargs):
            if argv[:2] == ['git', 'apply']:
                self.applied.append(Path(argv[2]).stem)
            return campaign.subprocess.CompletedProcess(argv, 0)

        def replace(attr, *args, **kwargs):
            return stack.enter_context(patch.object(campaign, attr, *args, **kwargs))

        for attr, value in {'ROOT': root, 'PLAN_PATH': self.path, 'METRICS_PATH': root/'metrics',
                            'FINDINGS_PATH': root/'findings', 'ISSUES_PATH': root/'issues'}.items():
            replace(attr, value)
        # Isolate all Git operations, including the template's startup cleanup.
        self.git = replace('gitutil')
        self.git.current_commit.return_value = 'base'
        self.git.commit_all.return_value = 'revision'
        stack.enter_context(patch.object(campaign.subprocess, 'run', side_effect=git_command))
        replace('load_roles', return_value=self.roles)
        replace('run_preflight').return_value.passed = True
        replace('_create_worktree', side_effect=lambda root, name, sha: str(root/name))
        replace('_cleanup_worktrees')
        replace('_clean_untracked')
        replace('_clean_verification_dirs')
        replace('_collect_patch', side_effect=lambda path, sha, root, name:
                '' if name == 'approach-b' else f'changes for {name}')
        replace('invoke_subagent', side_effect=invoke)
        self.verify = replace('run_task_verification')
        self.verify.return_value = campaign.VerificationResult(0, '', '', 'local', 'check')
        self.audit = replace('run_audit_phase', return_value=campaign.AuditReport())

    def run_round(self):
        return campaign.cmd_run(self.args, {}, {'runners': []})

    def test_retry_reuses_patches_then_verifies_in_ranked_order(self):
        self.answers = [(0, 'Summary only'), (0, 'SELECTED: approach-C\nFALLBACK: approach-A')]
        self.verify.side_effect = [campaign.VerificationResult(code, '', '', 'local', 'check')
                                   for code in (1, 0, 0)]
        self.run_round()
        self.assertEqual(len(self.calls), 5)  # three developers, two judge calls
        for _, context, options in self.calls[-2:]:
            self.assertTrue(options['no_tools'])
            self.assertFalse(options['approve'])
            self.assertEqual(options['progress_label'], 'implementation: integration judge')
            self.assertIn('changes for approach-a', context)
            self.assertIn('changes for approach-c', context)
            self.assertNotIn('approach-b', context)
        self.assertEqual(self.applied, ['approach-c', 'approach-a'])
        self.assertEqual(self.verify.call_count, 3)
        self.audit.assert_called_once()
        self.assertEqual(parse(self.path).tasks[0].status, 'completed')

    def test_invalid_twice_leaves_task_pending(self):
        self.answers = [(0, 'Summary only'), (0, 'SELECTED: approach-b')]
        self.assertNotEqual(self.run_round(), 0)
        self.assertIn('campaign outcome: infrastructure_failure', self.output.getvalue())
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.applied, [])
        self.verify.assert_not_called()
        self.git.commit_all.assert_not_called()

    def test_judge_process_failure_does_not_trigger_a_format_retry(self):
        self.answers = [(124, '')]
        self.assertNotEqual(self.run_round(), 0)
        self.assertIn('campaign outcome: infrastructure_failure', self.output.getvalue())
        self.assertIn('exit 124', self.output.getvalue())
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.verify.assert_not_called()

    def test_repair_judge_failure_cannot_leave_task_completed(self):
        self.answers = [(0, 'SELECTED: approach-a'), (0, ''), (0, '')]
        self.audit.return_value = campaign.AuditReport(has_blockers=True, raw_report='BLOCKER')
        self.assertNotEqual(self.run_round(), 0)
        self.assertIn('campaign outcome: infrastructure_failure', self.output.getvalue())
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.applied, ['approach-a'])
        self.assertEqual(self.verify.call_count, 2)

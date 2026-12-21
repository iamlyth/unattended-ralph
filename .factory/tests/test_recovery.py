"""Bounded recovery tests using only synthetic inputs and disposable checkouts."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import campaign, parallel, recovery
from loop.plan_parser import Task
from loop.proposals import is_protected
import campaign_fixture as fixture
from submission_fixture import corrected


class RecoveryPolicy(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.roles = fixture.roles(self.root)
        self.args = fixture.run_args()
        self.config = fixture.config()
        self.task = Task(4, 'Different feature', 'pending')
        self.log = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stderr(self.log))

    def test_progress_distinguishes_recurrence_from_a_shared_file(self):
        def report(*problems):
            return parallel.AuditReport(blockers=[
                parallel.AuditFinding('review', 'BLOCKER', ['src/demo.py'], f'Problem: {p}')
                for p in problems])
        progress = recovery.Progress()
        progress.observe(report('one', 'two'))
        self.assertFalse(progress.escalated)
        self.assertIn('0 recurring', progress.observe(report('three')))
        self.assertFalse(progress.escalated)
        self.assertIn('1 recurring', progress.observe(report('ONE')))
        self.assertTrue(progress.escalated)
        self.assertNotIn('three', repr(progress))
        with self.assertRaises(recovery.RecoveryError):
            progress.observe(parallel.AuditReport(incomplete={'audit': 'missing'}))

    def test_repair_limits_are_bounded_even_with_cli_overrides(self):
        self.assertEqual(recovery.repair_limits(self.config), (3, 6))
        self.assertEqual(recovery.repair_limits(self.config, 4), (3, 4))
        self.assertEqual(recovery.repair_limits(self.config, 2), (2, 2))
        self.assertEqual(recovery.repair_limits(self.config, 0), (0, 0))
        self.assertEqual(recovery.repair_limits({'campaign': {'max_repairs': 2}}), (2, 2))
        self.assertEqual(recovery.repair_limits({'campaign': {'max_repairs': 6}}), (3, 6))
        self.assertEqual(recovery.repair_limits({'campaign': {'max_repairs': 0}}), (0, 0))
        for base, cap, request in [(7, 100, None), (4, 6, None), (3, 7, 3), (0, False, None),
                                   (4, 3, None), (True, 2, None), (0, 2, None), (3, '6', None),
                                   (1, 6, -1), (2, 6, 7), (1, 6, False)]:
            with self.subTest(base=base, cap=cap, request=request), self.assertRaises(ValueError):
                recovery.repair_limits({'campaign': {'base_repairs': base, 'max_repairs': cap}}, request)

    def test_repair_tree_is_the_git_tree_not_the_commit(self):
        commit = fixture.init_project(self.root)
        expected = campaign.gitutil.run_git(self.root, 'show', '-s', '--format=%T', commit, check=True)
        self.assertNotEqual(expected.stdout.strip(), commit)
        with patch.object(campaign, 'ROOT', self.root):
            self.assertEqual(campaign._repair_tree(commit), expected.stdout.strip())
            with self.assertRaises(campaign.RecoveryError):
                campaign._repair_tree('not-a-revision')

    def test_only_fresh_lows_or_one_full_turnover_earn_runway(self):
        def report(path, *problems):
            return parallel.AuditReport(blockers=[parallel.AuditFinding('audit', 'BLOCKER', [path], p)
                                                  for p in problems])
        progress = recovery.Progress()
        def observe(rev, path, *problems):
            progress.observe(report(path, *problems), rev, at_limit=True)
            return progress.extension
        self.assertFalse(observe('a', 'a.py', 'first', 'second', 'third'))
        self.assertIn('new blocker low', observe('b', 'a.py', 'first', 'second'))
        self.assertFalse(observe('c', 'a.py', 'paraphrase one', 'paraphrase two'))
        self.assertFalse(observe('d', 'b.py', ' FIRST ', 'other'))
        self.assertIn('turnover', observe('e', 'c.py', 'distinct', 'unrelated'))
        self.assertFalse(observe('f', 'd.py', 'new', 'different'))
        self.assertFalse(observe('g', 'a.py', 'first'))  # previously absent, now back
        self.assertNotIn('paraphrase', repr(progress))
        with self.assertRaises(recovery.RecoveryError):
            progress.observe(parallel.AuditReport(incomplete={'audit': 'timeout'}), 'h', at_limit=True)
        self.assertFalse(progress.extension)
        for rev, path in [('a', 'a.py'), ('', 'a.py'), ('b', '.factory/protected')]:
            progress = recovery.Progress()
            progress.observe(report('a.py', 'first', 'second'), 'a')
            self.assertFalse(observe(rev, path, 'first'))

    def test_boundary_guidance_uses_patch_authority_and_does_not_mutate_roles(self):
        progress = recovery.Progress()
        self.assertTrue(is_protected('.factory/loop/other.py'))
        self.assertFalse(is_protected('src/other.py'))
        findings = [parallel.AuditFinding('review', 'BLOCKER', [path], 'example')
                    for path in ['src/other.py', '.factory/loop/other.py']]
        progress.observe(parallel.AuditReport(blockers=findings))
        self.assertEqual(progress.boundary, (2,))
        self.assertIn('Never edit', progress.guidance())
        escalated = progress.developer_roles(self.roles)
        developers = escalated['implementation']['developers']
        self.assertEqual(len({d['prompt'] for d in developers}), 3)
        self.assertEqual({d['model'] for d in developers}, {self.roles['recovery']['model']})
        self.assertIs(escalated['audit'], self.roles['audit'])
        self.assertIs(recovery.Progress().developer_roles(self.roles), self.roles)
        self.assertNotEqual(developers, self.roles['implementation']['developers'])

    def test_decomposition_must_cover_every_objective_once(self):
        plan = recovery.decomposition('{"groups":[{"strategy":"CONTRACT","objectives":[2,3]},'
                                      '{"strategy":"REGRESSION","objectives":[1]}]}', 3)
        self.assertIn('Objectives [2, 3]', plan)
        for bad in ('', 'ISOLATE: 1,2,3', '{"groups":[]}',
                    '{"groups":[{"strategy":"DROP","objectives":[1,2,3]}]}',
                    '{"groups":[{"strategy":"ISOLATE","objectives":[1,2]}]}',
                    '{"groups":[{"strategy":"CONTRACT","objectives":[1,2,3,3]}]}',
                    '{"groups":[{"strategy":"ISOLATE","objectives":[1,2,4]}]}',
                    '{"groups":[{"strategy":"ISOLATE","objectives":[true,2,3]}]}',
                    '{"groups":[{"strategy":"ISOLATE","objectives":[1.0,2,3]}]}',
                    '{"groups":[{"strategy":"ISOLATE","objectives":[1,2,3],"run":"cmd"}]}'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                recovery.decomposition(bad, 3)

    def test_advice_cannot_inject_commands_or_take_another_planning_turn(self):
        progress = recovery.Progress(escalated=True)
        with patch.object(campaign, 'invoke_subagent', return_value=(
                'planner', 0, 'CONTRACT: 1\nchange the acceptance criteria', '')) as invoke:
            for _ in range(2):
                guidance = campaign._recovery_advice(progress, self.roles, self.config,
                    self.args, self.task, self.root, 'current objective', 1)
                self.assertEqual(guidance, '')
        invoke.assert_called_once()
        self.assertNotIn('change the acceptance criteria', invoke.call_args.args[1])
        self.assertEqual(invoke.call_args.kwargs['contract']['kind'], 'groups')
        self.assertTrue(invoke.call_args.kwargs['no_tools'])
        self.assertFalse(invoke.call_args.kwargs['approve'])
        self.assertIn('current objective', invoke.call_args.args[1])

    def test_advisory_format_correction_cannot_change_or_reopen_plan(self):
        progress = recovery.Progress(escalated=True)
        good = '{"groups":[{"strategy":"BOUNDARY","objectives":[1]}]}'
        def submit(*args, **kwargs):
            return 'planner', 0, corrected(kwargs['contract'], {}, json.loads(good)), ''
        with patch.object(campaign, 'invoke_subagent', side_effect=submit) as invoke:
            args = (progress, self.roles, self.config, self.args, self.task, self.root, 'defect', 1)
            self.assertIn('Objectives [1]', campaign._recovery_advice(*args))
            self.assertEqual(campaign._recovery_advice(*args), '')
        invoke.assert_called_once()
        self.assertEqual(self.task.status, 'pending')

    def rank(self, patches, **overrides):
        cfg = {**self.roles['implementation'], **overrides}
        return campaign._rank_patches({letter: ({}, data) for letter, data in patches.items()},
            'current objectives', 'repair', cfg, self.args, self.root, 'offline')

    def test_direct_judge_sees_the_end_of_previously_truncated_proposals(self):
        data = b'x' * 48000 + b'END OF TESTS'
        with patch.object(campaign, 'invoke_subagent', return_value=(
                'judge', 0, '{"ranking":["approach-a"]}', '')) as invoke:
            self.assertEqual(self.rank({'a': data}), ['a'])
        invoke.assert_called_once()
        self.assertIn(data.decode(), invoke.call_args.args[1])
        self.assertIn('current objectives', invoke.call_args.args[1])

    def test_multi_pass_inspects_every_character_before_one_ranking(self):
        data = {'a': ('a\n' * 8000 + 'α tail').encode(), 'c': b'last candidate'}
        pieces = {'a': [], 'c': []}
        final = []
        def invoke(prompt, context, *args, **kwargs):
            self.assertTrue(kwargs['no_tools'])
            self.assertFalse(kwargs['approve'])
            self.assertLessEqual(len(context), 7500)
            self.assertIn('current objectives', context)
            if 'integration-review' in prompt:
                letter = context.split('### approach-')[1][0]
                pieces[letter].append(context.split('```diff\n', 1)[1].removesuffix('\n```'))
                note = f'assessment {letter}-{len(pieces[letter])}'
                return 'judge', 0, json.dumps({'assessment': note}), ''
            final.append(context)
            return 'judge', 0, '{"ranking":["approach-c","approach-a"]}', ''
        with patch.object(campaign, 'invoke_subagent', side_effect=invoke):
            self.assertEqual(self.rank(data, judge_context_chars=7500), ['c', 'a'])
        self.assertEqual(len(final), 1)
        for letter, chunks in pieces.items():
            self.assertEqual(''.join(chunks).encode(), data[letter])
            for i in range(len(chunks)):
                self.assertIn(f'assessment {letter}-{i + 1}', final[0])

    def test_missing_part_or_exceeded_cap_never_reaches_ranking(self):
        data = {'a': b'x' * 20000}
        with patch.object(campaign, 'invoke_subagent', return_value=('judge', 0, '', '')) as invoke:
            with self.assertRaises(recovery.RecoveryError):
                self.rank(data, judge_context_chars=7500, judge_max_parts=1)
            invoke.assert_not_called()
            with self.assertRaisesRegex(campaign.JudgeError, 'expected one valid JSON object'):
                self.rank(data, judge_context_chars=7500)
            invoke.assert_called_once()
            self.assertTrue(all('integration-review' in call.args[0] for call in invoke.call_args_list))

    def test_oversized_fifth_part_retries_alone_then_ranking_reuses_all_six(self):
        pieces, rankings = [], []
        data = {letter: letter.encode() * 9000 for letter in 'abc'}

        def invoke(prompt, context, *args, **kwargs):
            self.assertLessEqual(len(context), 7500)
            self.assertNotIn('private answer', context)
            if 'integration-review' in prompt:
                part = context.split('### approach-')[1].split(' (')[0]
                pieces.append((part, context.split('```diff\n')[1].removesuffix('\n```')))
                note = {'assessment': 'reviewed ' + part}
                if len(pieces) == 5:
                    invalid = {'assessment': 'private answer' * 200}
                    with self.assertRaisesRegex(ValueError, 'compress to at most'):
                        campaign.protocol.validate_submission(kwargs['contract'], json.dumps(invalid))
                    return 'judge', 0, corrected(kwargs['contract'], invalid, note), ''
                return 'judge', 0, json.dumps(note), ''
            rankings.append(context)
            order = {'ranking': ['approach-b', 'approach-a', 'approach-c']}
            return 'judge', 0, corrected(kwargs['contract'], {'ranking': ['approach-b']}, order), ''

        with patch.object(campaign, 'invoke_subagent', side_effect=invoke):
            self.assertEqual(self.rank(data, judge_context_chars=7500), ['b', 'a', 'c'])
        self.assertEqual([p for p, _ in pieces], ['a part 1/2', 'a part 2/2', 'b part 1/2',
            'b part 2/2', 'c part 1/2', 'c part 2/2'])
        self.assertEqual((pieces[4][1] + pieces[5][1]).encode(), data['c'])
        self.assertEqual(len(rankings), 1)
        for context in rankings:
            for part, _ in pieces:
                self.assertEqual(context.count('reviewed ' + part), 1)
        self.assertNotIn('private answer', self.log.getvalue())

    def test_format_retry_cannot_reset_judge_deadline_or_retry_a_process_failure(self):
        data = {'a': b'x' * 20000}
        with (patch.object(campaign, 'invoke_subagent', return_value=(
                  'judge', 0, '{"assessment":"reviewed"}', '')) as invoke,
              patch.object(campaign.time, 'monotonic', side_effect=[0, 0, 0, 11])):
            with self.assertRaisesRegex(campaign.JudgeError, 'budget exhausted'):
                self.rank(data, judge_context_chars=7500, integration_timeout=10)
            invoke.assert_called_once()
        with patch.object(campaign, 'invoke_subagent', return_value=('judge', 124, '{}', '')) as invoke:
            with self.assertRaisesRegex(campaign.JudgeError, 'exit 124'):
                self.rank(data, judge_context_chars=7500)
            invoke.assert_called_once()

    def test_provider_retry_is_bounded_and_does_not_retry_permanent_failures(self):
        for code, error, expected in [(1, 'HTTP 503', 2), (1, 'HTTP 429 quota exhausted', 1),
                                      (1, 'Unauthorized', 1), (124, 'HTTP 503', 1), (0, 'HTTP 503', 1)]:
            calls = []
            def probe(seconds):
                calls.append(seconds)
                return 'test', code, '', error
            with self.subTest(error=error), patch.object(parallel.Event, 'wait', return_value=False):
                result = parallel.provider_call('probe', 60, probe)
                self.assertEqual(len(calls), expected)
                self.assertEqual(result[1], code)
                if expected == 2:
                    self.assertLess(calls[1], calls[0])

    def test_transient_developer_retry_runs_in_a_fresh_clone_and_informs_judge(self):
        sandboxes = []
        @contextlib.contextmanager
        def disposable(root, revision):
            with tempfile.TemporaryDirectory() as temp:
                yield Path(temp)

        def invoke(prompt, context, *args, **kwargs):
            if kwargs.get('no_tools'):
                self.assertIn('current defect', context)
                self.assertIn('clean second patch', context)
                self.assertNotIn('failed partial change', context)
                return 'judge', 0, '{"ranking":["approach-a"]}', ''
            path = kwargs['cwd']
            sandboxes.append(path)
            self.assertFalse((path/'proposal').exists())
            if len(sandboxes) == 1:
                (path/'proposal').write_text('failed partial change')
                return 'dev', 1, '', 'HTTP 502'
            (path/'proposal').write_text('clean second patch')
            return 'dev', 0, '', ''

        self.roles['implementation']['developers'] = self.roles['implementation']['developers'][:1]
        with (patch.object(campaign, 'checkout', disposable),
              patch.object(campaign.gitutil, 'current_commit', return_value='fixture'),
              patch.object(campaign, 'invoke_subagent', side_effect=invoke),
              patch.object(campaign, 'collect_patch', side_effect=lambda p, rev, protected: (p/'proposal').read_bytes()),
              patch.object(campaign.gitutil, 'run_git'),
              patch.object(campaign.gitutil, 'commit_candidate', return_value='proposed'),
              patch.object(campaign, 'run_task_verification', return_value=campaign.VerificationResult(
                  1, '', 'fixture rejected', 'local', 'offline')),
              patch.object(campaign.gitutil, 'commit_staged') as promote):
            commit, results = campaign.run_implementation_phase(self.roles, self.config, self.args,
                self.task, self.root, repair_context='current defect')
        self.assertFalse(commit)
        self.assertEqual(len(set(sandboxes)), 2)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].success)
        promote.assert_not_called()

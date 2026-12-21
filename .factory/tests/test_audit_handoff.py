"""Offline repair handoff, independent audit and campaign failure boundaries."""
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import campaign, gitutil, parallel
from loop.plan_parser import FINAL_AUDIT_TITLE, Plan, Task
import campaign_fixture as fixture
from submission_fixture import corrected


def report_json(*items):
    return json.dumps({'complete': True, 'findings': items})


def reply(name, body=report_json(), code=0):
    return parallel.SubagentResult(name, not code, body, 'private stderr', code)


def record(description, severity='BLOCKER', path='scripts/check.py:10'):
    return {'severity': severity, 'path': path, 'problem': description}


class Findings(unittest.TestCase):
    def test_archived_nested_heading_keeps_full_evidence_not_adjacent_sections(self):
        body = ('## BLOCKER\n\n### B1. `scripts/check.py:12-24` mixes concerns\n\n'
                + 'Evidence. ' * 220 + 'last detail')
        report = parallel.assemble_audit_findings([
            reply('readability', 'Scope\n' + body + '\n## WARN\nUnrelated warning'),
            reply('simplifier', '## BLOCKER\n\nNone. No such defect.\n## INFO\nNote'),
            reply('security', '### BLOCKER — scripts/check.py leaks data\n## INFO\nOther'),
        ], structured=False)
        self.assertFalse(report.incomplete)
        self.assertEqual([f.auditor for f in report.blockers], ['readability', 'security'])
        self.assertEqual(report.blockers[0].text, body)
        ctx = parallel.build_repair_context(report)
        self.assertIn('last detail', ctx)
        self.assertIn('leaks data', ctx)
        self.assertNotIn('Unrelated', ctx)
        self.assertNotIn('None.', ctx)

    def test_only_current_blockers_pass_to_repairs_even_on_same_file(self):
        report = parallel.assemble_audit_findings([
            reply('functional', report_json(record('Drops a row'), record('Fails on retry'),
                                            record('Style only', 'WARN'))),
            reply('security', report_json(record('Leaks synthetic data'))),
        ], structured=True)
        self.assertFalse(report.incomplete)
        self.assertEqual(len(report.blockers), 3)
        ctx = parallel.build_repair_context(report)
        for defect in ('Drops a row', 'Fails on retry', 'Leaks synthetic data'):
            self.assertIn(defect, ctx)
        self.assertNotIn('Style only', ctx)
        self.assertNotIn('private stderr', ctx)

    def test_former_clean_markdown_is_not_a_live_verdict(self):
        for body in ['No findings.\nEND AUDIT', '## Readability audit\n**No findings**',
                     'Review complete.\nNo issues found.', '**Verdict:** No issues were found.',
                     '# Code Readability Audit — Task 1\nNo findings.\nEND AUDIT',
                     '```md\nNo findings to report.\nEND AUDIT\n```']:
            with self.subTest(body=body):
                report = parallel.assemble_audit_findings([reply('readability', body)])
                self.assertIn('readability', report.incomplete)
                self.assertTrue(report.has_blockers)
                self.assertFalse(report.findings)

    def test_json_report_keeps_each_record_and_exact_problem(self):
        problem = 'check `x:y` loses **both** values.'
        body = report_json(record(problem), record('Stale docs', 'WARN', 'README.md:2'),
                           record('Repeated example', 'INFO', 'docs/guide.md'))
        report = parallel.assemble_audit_findings([reply('readability', body)])
        self.assertFalse(report.incomplete, report.incomplete)
        self.assertEqual([f.severity for f in report.findings], ['BLOCKER', 'WARN', 'INFO'])
        self.assertEqual(report.blockers[0].problem, problem)
        self.assertEqual(report.blockers[0].text, '## BLOCKER\nPath: scripts/check.py:10\nProblem: ' + problem)
        self.assertEqual(report.findings[1].file_refs, ['README.md'])
        self.assertNotIn('Stale docs', parallel.build_repair_context(report))

    def test_no_skipping_unknown_lines_or_partial_records(self):
        good = record('Valid warning', 'WARN')
        valid = report_json(good)
        for body in ['Incomplete audit\nNo findings.', 'No blockers.', 'Audit complete.',
                     'No issues.\n' + valid, 'Unreported blocker\n' + valid, valid + '\nNo findings.',
                     valid + report_json(), valid[:-1], '```json\n' + valid + '\n```',
                     report_json(good, {'severity': 'BLOCKER', 'path': 'x.py'}),
                     report_json(good, {'path': 'x.py', 'problem': 'no severity'}),
                     report_json(good, record('No issues.')), report_json(good, record('Oops', 'LOW'))]:
            with self.subTest(body=body):
                report = parallel.assemble_audit_findings([reply('readability', body)])
                self.assertIn('readability', report.incomplete)
                self.assertTrue(report.has_blockers)
                self.assertFalse(report.findings)

    def test_live_protocol_fails_closed_not_as_an_actionable_defect(self):
        good = report_json(record('Missing assertion'))
        for body in ['', 'Looks good', '## BLOCKER', 'No findings.\n' + good,
                     good + '\n## BLOCKER\nEND AUDIT', good + '\ntrailing text',
                     good.replace('scripts/', '../'), good.replace('scripts/', '/'),
                     good.replace('scripts/', 'scripts/../'), report_json(record('None.')),
                     report_json(record('x' * 2001)), report_json(record('invalid\nrecord')),
                     '{"complete":false,"findings":[]}', '{"complete":1,"findings":[]}',
                     '{"findings":[]}', '{"complete":true,"findings":null}',
                     '{"complete":true,"findings":[],"verdict":"repair"}',
                     '{"complete":true,"findings":[{}],"findings":[]}']:
            with self.subTest(body=body[:40]):
                report = parallel.assemble_audit_findings([reply('security', body)], structured=True)
                self.assertTrue(report.has_blockers)
                self.assertIn('security', report.incomplete)
                self.assertFalse(report.blockers)
                with self.assertRaises(ValueError):
                    parallel.build_repair_context(report)


class AuditFlow(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.stack = stack
        self.log = io.StringIO()
        stack.enter_context(redirect_stderr(self.log))
        stack.enter_context(redirect_stdout(self.log))
        self.args = fixture.run_args('--rounds', '1', '--attempts', '1', '--max-repairs', '2',
                                     '--timeout', '100', '--escalation-threshold', '3')
        self.config = fixture.config()
        self.roles = {'audit': {'auditors': [{'name': 'functional'}, {'name': 'security'}]}}
        self.task = Task(1, 'Synthetic', 'pending')
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.revision = 'fixture'

    def audit(self):
        return campaign.run_audit_phase(self.roles, self.config, self.args, self.task,
                                        self.root, self.revision)

    def test_absent_or_duplicate_specialists_never_start_an_audit(self):
        for names in ([], [''], ['security', 'security']):
            self.roles['audit']['auditors'] = [{'name': name} for name in names]
            with self.subTest(names=names), patch.object(campaign, 'run_parallel') as run:
                with self.assertRaises(campaign.AuditError):
                    self.audit()
                run.assert_not_called()

    def test_every_reviewer_gets_a_distinct_clean_clone(self):
        self.revision = fixture.init_project(self.root)
        prior = '.factory/artifacts/audit-findings.md'
        (self.root / prior).write_text('old review')
        seen = []

        def inspect(prompt, context, provider, model, timeout, cwd, approve, *args, **kwargs):
            self.assertFalse(approve)
            self.assertNotEqual(cwd, self.root)
            self.assertFalse((cwd / prior).exists())
            self.assertEqual(gitutil.current_commit(cwd), self.revision)
            self.assertNotIn('old review', context)
            seen.append(cwd)
            return 'review', 0, report_json(), ''

        with patch.object(parallel, 'invoke_subagent', side_effect=inspect):
            self.assertFalse(self.audit().has_blockers)
        self.assertEqual(len(set(seen)), 2)
        self.assertTrue(all(not path.exists() for path in seen))
        self.assertEqual((self.root / prior).read_text(), 'old review')

    def test_missing_or_redirected_audit_metadata_cannot_pass(self):
        self.revision = fixture.init_project(self.root)
        self.roles['audit']['auditors'] = [{'name': 'functional'}]
        for redirect in (False, True):
            def damage(prompt, context, provider, model, timeout, cwd, *args, **kwargs):
                metadata = cwd / '.git'
                metadata.rename(cwd / 'saved-metadata')
                if redirect:
                    metadata.symlink_to(self.root / '.git', target_is_directory=True)
                return 'functional', 0, report_json(), ''

            with self.subTest(redirect=redirect), patch.object(parallel, 'invoke_subagent', side_effect=damage) as run:
                with self.assertRaises(campaign.AuditError):
                    self.audit()
                run.assert_called_once()

    def test_malformed_retries_only_that_specialist_without_prior_answers(self):
        seen = []

        def batch(agents, context, *args, **kwargs):
            seen.append([a['name'] for a in agents])
            self.assertEqual(kwargs['audit_revision'], self.revision)
            prompt = context('security', agents[-1])
            self.assertIn('"complete":true,"findings":[]', prompt)
            self.assertNotIn('Format retry:', prompt)
            self.assertNotIn('previous secret', prompt)
            answer = corrected({'kind': 'audit'}, {'invalid': 'previous secret'}, json.loads(report_json()))
            return [reply('functional', report_json(record('Valid defect'))), reply('security', answer)]

        with (patch.object(campaign, 'run_parallel', side_effect=batch),
              patch.object(gitutil, 'current_commit', return_value=self.revision),
              patch.object(gitutil, 'is_clean', return_value=True)):
            report = self.audit()
        self.assertEqual(seen, [['functional', 'security']])
        self.assertEqual([b.auditor for b in report.blockers], ['functional'])
        self.assertIn('Valid defect', self.log.getvalue())
        self.assertNotIn('previous secret', self.log.getvalue())
        self.assertNotIn('private stderr', self.log.getvalue())

    def test_explicit_incomplete_review_never_resamples_even_with_another_format_error(self):
        for other in (reply('functional'), reply('functional', 'bad format')):
            incomplete = reply('security', '{"complete":false,"findings":[]}')
            with self.subTest(other=other.stdout), patch.object(campaign, 'run_parallel', side_effect=[
                    [other, incomplete], [reply('security')]]) as run:
                with self.assertRaisesRegex(campaign.AuditError, 'explicitly reported an incomplete review'):
                    self.audit()
                run.assert_called_once()

    def test_missing_duplicate_and_failed_reviews_stop_without_retry(self):
        for batch in ([], [reply('functional')], [reply('functional')] * 2,
                      [reply('functional'), reply('security', code=124)]):
            with self.subTest(batch=batch), patch.object(campaign, 'run_parallel', return_value=batch) as run:
                with self.assertRaises(campaign.AuditError):
                    self.audit()
                run.assert_called_once()
        self.assertNotIn('private stderr', self.log.getvalue())

    def test_revision_drift_rejects_feedback_and_checkpoint_before_writes(self):
        path = self.root / 'plan.md'
        path.write_text('original')
        self.task.evidence = 'historical audit claim'
        self.assertNotIn(self.task.evidence, campaign.task_excerpt(self.task))
        with (patch.object(campaign, 'ROOT', self.root),
              patch.object(campaign, 'PLAN_PATH', path),
              patch.object(gitutil, 'current_commit', return_value='different'),
              patch.object(gitutil, 'is_clean', return_value=True),
              patch.object(gitutil, 'commit_plan') as commit,
              patch.object(campaign, 'invoke_subagent') as invoke):
            with self.assertRaises(campaign.AuditError):
                campaign._checkpoint_plan(Plan(tasks=[self.task]), 'checkpoint', expected_revision='verified')
            with self.assertRaises(campaign.AuditError):
                campaign.run_implementation_phase(self.roles, self.config, self.args, self.task,
                    self.root, repair_context='old review', expected_base='verified')
            commit.assert_not_called()
            invoke.assert_not_called()
        self.assertEqual(path.read_text(), 'original')

    def test_no_change_repair_cannot_resample_a_blocking_audit(self):
        self.roles = fixture.roles(self.root)
        with (patch.object(campaign, 'checkout', side_effect=lambda *args: nullcontext(self.root)),
              patch.object(campaign, 'collect_patch', return_value=b''),
              patch.object(campaign, 'invoke_subagent', return_value=('dev', 0, '', '')),
              patch.object(gitutil, 'current_commit', return_value=self.revision)):
            commit, _ = campaign.run_implementation_phase(self.roles, self.config, self.args,
                self.task, self.root, repair_context='current review')
            self.assertFalse(commit)
            commit, _ = campaign.run_implementation_phase(self.roles, self.config, self.args,
                self.task, self.root)
            self.assertEqual(commit, self.revision)

    def run_round(self, responses, exits=(0, 0, 0), *, revisions=None, trees=None):
        def replace(key, **kwargs):
            return self.stack.enter_context(patch.object(campaign, key, **kwargs))

        for name, path in [('ROOT', self.root), ('PLAN_PATH', self.root/'plan.md'),
                           ('ISSUES_PATH', self.root/'issues.json'),
                           ('METRICS_PATH', self.root/'metrics.jsonl'),
                           ('FINDINGS_PATH', self.root/'report.md')]:
            replace(name, new=path)
        replace('run_preflight').return_value.passed = True
        replace('_repair_tree', side_effect=lambda commit: (trees or {}).get(commit, commit))
        replace('load_roles', return_value=self.roles)
        replace('_load_bound_plan', return_value=Plan(tasks=[
            self.task, Task(2, 'Next', 'pending'), Task(3, FINAL_AUDIT_TITLE, 'pending', [1, 2])]))
        self.impl = replace('run_implementation_phase', return_value=(self.revision, []))
        if revisions is not None:
            commits = iter(revisions)
            def implement(*args, expected_base, **kwargs):
                self.assertEqual(expected_base, self.revision)
                commit = next(commits)
                if commit:
                    self.revision = commit
                return commit, []
            self.impl.side_effect = implement
        replace('checkout', side_effect=lambda root, revision: nullcontext(root))
        self.verify = replace('run_task_verification', side_effect=[
            code if isinstance(code, Exception) else campaign.VerificationResult(
                code, '', 'verification diagnostic' if code else '', 'local', 'check') for code in exits])
        self.stack.enter_context(patch.object(gitutil, 'current_commit', side_effect=lambda root: self.revision))
        self.stack.enter_context(patch.object(gitutil, 'is_clean', return_value=True))
        self.reviews = replace('run_parallel', side_effect=responses)
        self.checkpoint = replace('_checkpoint_plan')
        status = campaign.cmd_run(self.args, self.config, {'runners': []})
        self.assertFalse(campaign.FINDINGS_PATH.exists())
        return status

    def enable_recovery(self):
        self.roles = fixture.roles(self.root)
        self.args.resume_task = 1

    def test_mixed_audit_failure_recovers_in_place_without_rerunning_six_specialists(self):
        self.args.resume_task = 1
        names = ['linting', 'efficiency', 'security', 'functional', 'spec-compliance',
                 'readability', 'simplifier', 'compatibility']
        originals = [{'name': name, 'provider': 'primary', 'model': 'probe', 'timeout': 15}
                     for name in names]
        fallback = {'provider': 'secondary', 'model': 'alternate', 'timeout': 23}
        self.roles = {'audit': {'auditors': originals, 'timeout': 31, 'timeout_fallback': fallback}}
        self.assertEqual(len(originals), 8)
        seen = []

        def batch(agents, context, provider, model, timeout, **kwargs):
            self.assertEqual(kwargs['audit_revision'], self.revision)
            self.assertFalse(kwargs['approve'])
            self.assertEqual(timeout, 31)
            seen.append([a['name'] for a in agents])
            answers = []
            for sa in agents:
                name = sa['name']
                prompt = context(name, sa)
                self.assertNotIn('private malformed', prompt)
                self.assertNotIn('private stderr', prompt)
                self.assertNotIn('Format retry:', prompt)
                original = next(item for item in originals if item['name'] == name)
                if len(seen) == 2 and name == 'readability':
                    self.assertEqual(sa, {**original, **fallback})
                else:
                    self.assertEqual(sa, original)
                    self.assertEqual((sa['provider'], sa['model']), ('primary', 'probe'))
                if len(seen) == 1 and name == 'readability':
                    answers.append(reply(name, '', code=124))
                elif len(seen) == 1 and name == 'linting':
                    answers.append(reply(name, corrected({'kind': 'audit'},
                        {'bad': 'private malformed'.ljust(5916)}, json.loads(report_json()))))
                else:
                    answers.append(reply(name))
            return answers[::-1]

        self.run_round(batch)
        self.assertEqual(seen, [[a['name'] for a in originals], ['readability']])
        self.assertEqual(self.task.status, 'completed')
        self.assertIn('readability: timeout failover on secondary/alternate', self.log.getvalue())
        self.assertNotIn('linting: timeout failover', self.log.getvalue())
        self.assertEqual(self.log.getvalue().count('timeout failover'), 1)
        self.assertNotIn('private malformed', self.log.getvalue())
        self.impl.assert_not_called()
        self.verify.assert_called_once()
        self.checkpoint.assert_called_once()

    def test_timeout_budget_exhaustion_stays_pending_without_any_repair(self):
        self.args.resume_task = 1
        self.roles['audit']['timeout_fallback'] = {'provider': 'alternate', 'model': 'other', 'timeout': 9}
        timeout = reply('security', '', code=124)
        status = self.run_round([[reply('functional'), timeout], [timeout]])
        self.assertEqual(status, campaign.TERMINAL_EXIT['infrastructure_failure'])
        self.assertEqual(self.task.status, 'pending')
        self.assertEqual(self.reviews.call_count, 2)
        self.impl.assert_not_called()
        self.verify.assert_called_once()
        self.checkpoint.assert_not_called()

    @staticmethod
    def blockers(count):
        return [reply('functional'), reply('security', report_json(
            *(record(f'Private objective {n}') for n in range(count))))]

    def test_progress_earns_extra_cycles_one_at_a_time_until_clean_audit(self):
        self.args.resume_task, self.args.max_repairs = 1, None
        commits = [f'fix{i}' for i in range(1, 7)]
        self.run_round([self.blockers(n) for n in range(6, -1, -1)], [0] * 7, revisions=commits)
        self.assertEqual(self.task.status, 'completed')
        self.assertEqual(self.impl.call_count, 6)
        self.assertEqual(self.verify.call_count, 7)
        self.assertEqual([c.kwargs['audit_revision'] for c in self.reviews.call_args_list], ['fixture', *commits])
        self.assertEqual(self.log.getvalue().count('earned repair'), 3)
        self.assertNotIn('Private objective 1', self.impl.call_args.kwargs['repair_context'])
        self.assertIn('Private objective 0', self.impl.call_args.kwargs['repair_context'])
        self.checkpoint.assert_called_once()
        self.assertEqual(self.checkpoint.call_args.kwargs['expected_revision'], commits[-1])
        self.assertEqual(json.loads(campaign.METRICS_PATH.read_text())['repair_cycles'], 6)

    def test_even_improving_repairs_stop_at_hard_cap(self):
        self.args.resume_task, self.args.max_repairs = 1, 4
        self.run_round([self.blockers(n) for n in range(5, 0, -1)], [0] * 5, revisions='abcd')
        self.assertEqual(self.task.status, 'blocked')
        self.assertIn('after 4 repair cycles (hard cap)', self.task.evidence)
        self.assertEqual(self.impl.call_count, 4)
        self.assertEqual(self.log.getvalue().count('earned repair'), 1)
        self.assertEqual(self.checkpoint.call_args.kwargs['expected_revision'], 'd')

    def test_equal_count_turnover_gets_only_one_chance(self):
        self.args.resume_task, self.args.max_repairs = 1, 6
        reports = [self.blockers(1)] * 3
        for name in ('alpha', 'beta'):
            reports.append([reply('functional', report_json(record(name, path=f'src/{name}.py'))), reply('security')])
        self.run_round(reports, [0] * 5, revisions='abcd')
        self.assertEqual(self.impl.call_count, 4)
        self.assertIn('one-time turnover', self.log.getvalue())
        self.assertIn('after 4 repair cycles (no qualifying progress)', self.task.evidence)
        self.assertEqual(json.loads(campaign.METRICS_PATH.read_text())['repair_cycles'], 4)
        self.assertNotIn('Private objective', self.impl.call_args.kwargs['repair_context'])

    def test_reverting_to_an_audited_tree_cannot_earn_a_cycle(self):
        self.args.resume_task, self.args.max_repairs = 1, None
        self.run_round([self.blockers(n) for n in (4, 3, 2, 1)], [0] * 4,
                       revisions='abc', trees={'c': 'fixture'})
        self.assertEqual(self.impl.call_count, 3)
        self.assertIn('after 3 repair cycles (no qualifying progress)', self.task.evidence)
        self.assertNotIn('earned repair', self.log.getvalue())

    def test_progress_is_not_banked_when_later_work_stalls(self):
        self.args.resume_task, self.args.max_repairs = 1, None
        self.run_round([self.blockers(n) for n in (4, 2, 3, 2)], [0] * 4, revisions='abc')
        self.assertEqual(self.impl.call_count, 3)
        self.assertIn('after 3 repair cycles (no qualifying progress)', self.task.evidence)
        self.assertNotIn('earned repair', self.log.getvalue())

    def test_failed_extension_verification_does_not_renew_budget(self):
        self.args.resume_task, self.args.max_repairs = 1, None
        self.run_round([self.blockers(n) for n in (4, 3, 2, 1)], [0, 0, 0, 0, 23], revisions='abcd')
        self.assertEqual(self.impl.call_count, 4)
        self.assertIn('exit 23', self.task.evidence)
        self.assertIn('audit not reached', self.task.evidence)
        self.assertFalse(campaign.ISSUES_PATH.exists())
        self.assertEqual(self.reviews.call_count, 4)

    def test_incomplete_extension_audit_cannot_checkpoint_or_buy_another_cycle(self):
        self.args.resume_task, self.args.max_repairs = 1, None
        responses = [self.blockers(n) for n in (4, 3, 2, 1)]
        responses.append([reply('functional'), reply('security', code=125)])
        status = self.run_round(responses, [0] * 5, revisions='abcd')
        self.assertEqual(status, campaign.TERMINAL_EXIT['infrastructure_failure'])
        self.assertEqual(self.impl.call_count, 4)
        self.assertEqual(self.task.status, 'pending')
        self.checkpoint.assert_not_called()

    def test_campaign_deadline_cannot_start_earned_cycle(self):
        self.args.resume_task, self.args.max_repairs = 1, None
        def responses(*args, audit_revision, **kwargs):
            if audit_revision == 'c':
                clock.time.return_value = 101
            return self.blockers({'fixture': 4, 'a': 3, 'b': 2, 'c': 1}[audit_revision])
        with patch.object(campaign, 'time') as clock:
            clock.time.return_value = 0
            status = self.run_round(responses, [0] * 4, revisions='abc')
        self.assertEqual(status, campaign.TERMINAL_EXIT['interrupted'])
        self.assertIn('campaign timeout before repair', self.log.getvalue())
        self.assertEqual(self.impl.call_count, 3)
        self.assertEqual(self.task.status, 'pending')
        self.checkpoint.assert_not_called()

    def test_explicit_zero_disables_even_the_base_cycles(self):
        self.args.resume_task, self.args.max_repairs = 1, 0
        self.run_round([self.blockers(1)], [0])
        self.impl.assert_not_called()
        self.assertEqual(self.task.status, 'blocked')
        self.assertIn('after 0 repair cycles (hard cap)', self.task.evidence)

    def test_no_patch_does_not_renew_budget(self):
        self.args.resume_task, self.args.max_repairs = 1, None
        self.run_round([self.blockers(n) for n in (4, 3, 2)], revisions=['a', 'b', ''])
        self.assertEqual(self.impl.call_count, 3)
        self.assertIn('after 3 repair cycles', self.task.evidence)
        self.assertEqual(self.reviews.call_count, 3)
        self.assertEqual(self.checkpoint.call_args.kwargs['expected_revision'], 'b')

    def test_stalled_repairs_escalate_once_and_only_with_current_objectives(self):
        self.enable_recovery()
        initial = reply('security', report_json(record('First failure')))
        current = reply('functional', report_json(record('Different failure')))
        advice = '{"groups":[{"strategy":"ISOLATE","objectives":[1]}]}'
        with patch.object(campaign, 'invoke_subagent', return_value=('planner', 0, advice, '')) as plan:
            self.run_round([[reply('functional'), initial], [current, reply('security')],
                            [reply('functional'), reply('security')]])
        plan.assert_called_once()
        self.assertIn('Different failure', plan.call_args.args[1])
        self.assertNotIn('First failure', plan.call_args.args[1])
        first, second = self.impl.call_args_list
        self.assertEqual(first.args[0]['implementation'], self.roles['implementation'])
        self.assertEqual({dev['model'] for dev in second.args[0]['implementation']['developers']},
                         {self.roles['recovery']['model']})
        self.assertIn('Objectives [1]', second.kwargs['repair_context'])
        self.assertEqual(self.verify.call_count, 3)
        self.assertEqual(self.reviews.call_count, 3)
        self.assertEqual(self.task.status, 'completed')

    def test_protected_location_cannot_authorize_edits_or_drop_blockers(self):
        self.enable_recovery()
        problem = record('Boundary symptom', path='.factory/example.py:10')
        batch = [reply('functional', report_json(problem)),
                 reply('security', report_json(record('Other issue')))]
        bad = '{"groups":[{"strategy":"DROP","objectives":[1,2]}]}'
        with patch.object(campaign, 'invoke_subagent', return_value=('planner', 0, bad, '')) as plan:
            self.run_round([batch] * 3)
        plan.assert_called_once()  # all correction stays in the original session
        self.assertEqual(self.impl.call_count, self.args.max_repairs)
        for call in self.impl.call_args_list:
            context = call.kwargs['repair_context']
            self.assertIn('Boundary symptom', context)
            self.assertIn('Other issue', context)
            self.assertIn('Never edit', context)
            self.assertNotIn('DROP', context)
        self.assertEqual(self.task.status, 'blocked')
        self.assertIn('protected references require operator review', self.task.evidence)
        self.checkpoint.assert_called_once()

    def test_resume_rechecks_head_and_all_auditors_once_then_normal_next_round(self):
        self.args.resume_task = 1
        self.args.rounds = 2
        clean = [reply('functional'), reply('security')]
        self.run_round([clean, clean])
        self.assertEqual(self.verify.call_count, 2)
        self.assertEqual(self.verify.call_args_list[0].args[3], self.revision)
        self.assertEqual(self.reviews.call_count, 2)
        self.assertEqual(len(self.reviews.call_args_list[0].args[0]), 2)
        self.assertEqual(self.reviews.call_args_list[0].kwargs['audit_revision'], self.revision)
        self.impl.assert_called_once()
        self.assertEqual(self.impl.call_args.args[3].id, 2)
        self.assertEqual(self.checkpoint.call_count, 2)

    def test_same_file_in_different_tasks_cannot_cross_escalate(self):
        tracker = campaign.IssueTracker(self.root / 'scoped.json', escalation_threshold=2)
        findings = parallel.assemble_audit_findings([
            reply('security', report_json(record('Example')))]).blockers
        self.assertFalse(tracker.add_findings(findings, 1, task_id=1))
        self.assertFalse(tracker.add_findings(findings, 2, task_id=2))
        self.assertEqual([issue.task_id for issue in tracker.open_issues], [1, 2])
        tracker.add_findings([], 3, task_id=2)
        self.assertEqual([issue.task_id for issue in tracker.open_issues], [1])
        self.assertEqual(len(tracker.add_findings(findings, 4, task_id=1)), 1)

    def test_resume_refuses_different_selection_without_any_work(self):
        self.args.resume_task = 2
        self.assertEqual(self.run_round([]), 2)
        self.impl.assert_not_called()
        self.verify.assert_not_called()
        self.reviews.assert_not_called()
        self.checkpoint.assert_not_called()
        self.assertEqual(self.task.status, 'pending')

    def test_resume_failed_verification_runs_normal_attempt_not_audit_of_failure(self):
        self.args.resume_task = 1
        self.run_round([[reply('functional'), reply('security')]], exits=(23, 0))
        self.impl.assert_called_once()
        self.assertIn('verification diagnostic', self.impl.call_args.kwargs['verification_output'])
        self.assertEqual(self.verify.call_count, 2)
        self.reviews.assert_called_once()
        self.assertEqual(self.task.status, 'completed')

    def test_resume_fresh_blocker_enters_repair_not_initial_implementation(self):
        self.args.resume_task = 1
        self.run_round([[reply('security', report_json(record('Fresh defect'))), reply('functional')],
                        [reply('security'), reply('functional')]])
        self.impl.assert_called_once()
        self.assertIn('Fresh defect', self.impl.call_args.kwargs['repair_context'])
        self.assertEqual(self.verify.call_count, 2)
        self.assertEqual(self.reviews.call_count, 2)
        self.assertEqual(self.task.status, 'completed')

    def test_resume_repeated_malformed_answer_stays_pending_without_repair(self):
        self.args.resume_task = 1
        bad = reply('functional', report_json({'severity': 'BLOCKER', 'problem': 'private conflict'}))
        self.run_round([[bad, reply('security')], [bad]])
        self.assertIn('infrastructure_failure', self.log.getvalue())
        self.assertIn('finding 1: expected exactly severity, path, problem', self.log.getvalue())
        self.assertNotIn('private conflict', self.log.getvalue())
        self.reviews.assert_called_once()
        self.impl.assert_not_called()
        self.verify.assert_called_once()
        self.checkpoint.assert_not_called()
        self.assertEqual(self.task.status, 'pending')

    def test_malformed_twice_does_not_consume_repair_budget_or_block(self):
        status = self.run_round([[reply('functional'), reply('security', '## BLOCKER')],
                                 [reply('security', '## BLOCKER')]])
        self.assertEqual(status, campaign.TERMINAL_EXIT['infrastructure_failure'])
        self.assertIn('campaign outcome: infrastructure_failure', self.log.getvalue())
        self.assertEqual(self.task.status, 'pending')
        self.impl.assert_called_once()
        self.reviews.assert_called_once()
        self.checkpoint.assert_not_called()

    def test_resume_infrastructure_error_stops_before_development(self):
        self.args.resume_task = 1
        self.run_round([], exits=[campaign.RecoveryError('verification unavailable')])
        self.assertIn('infrastructure_failure', self.log.getvalue())
        self.assertEqual(self.task.status, 'pending')
        self.impl.assert_not_called()
        self.reviews.assert_not_called()
        self.checkpoint.assert_not_called()

    def test_infrastructure_error_during_repair_does_not_consume_another_repair(self):
        self.args.resume_task = 1
        self.run_round([[reply('functional'), reply('security', report_json(record('Defect')))]],
                       exits=[0, campaign.RecoveryError('verification unavailable')])
        self.assertIn('infrastructure_failure', self.log.getvalue())
        self.assertEqual(self.task.status, 'pending')
        self.impl.assert_called_once()
        self.reviews.assert_called_once()
        self.checkpoint.assert_not_called()

    def test_failed_verification_supersedes_old_audit(self):
        self.run_round([[reply('functional'), reply('security', report_json(record('Old defect')))],
                        [reply('functional'), reply('security')]], exits=(0, 23, 0))
        self.assertIn('Old defect', self.impl.call_args_list[1].kwargs['repair_context'])
        second = self.impl.call_args_list[2].kwargs
        self.assertNotIn('Old defect', second['repair_context'])
        self.assertIn('Do not add unrelated features', second['repair_context'])
        self.assertIn('Do not add unrelated features', self.impl.call_args_list[1].kwargs['repair_context'])
        self.assertNotIn('verification diagnostic', second['repair_context'])
        self.assertIn('verification diagnostic', second['verification_output'])
        self.assertEqual(self.task.status, 'completed')
        self.assertEqual(self.checkpoint.call_args.kwargs['expected_revision'], self.revision)

    def test_exhausted_failed_verification_never_records_stale_blockers(self):
        self.run_round([[reply('functional'), reply('security', report_json(record('Old defect')))]],
                       exits=(0, 23, 24))
        self.assertEqual(self.task.status, 'blocked')
        self.assertIn('exit 24', self.task.evidence)
        self.assertIn('audit not reached', self.task.evidence)
        self.assertFalse(campaign.ISSUES_PATH.exists())

    def test_failed_reaudit_does_not_checkpoint_completion(self):
        status = self.run_round([[reply('functional'), reply('security', report_json(record('Bad result')))],
                                 [reply('functional', code=124), reply('security')]])
        self.assertEqual(status, campaign.TERMINAL_EXIT['infrastructure_failure'])
        self.assertIn('functional: exit 124', self.log.getvalue())
        self.assertEqual(self.task.status, 'pending')
        self.assertEqual(self.impl.call_count, 2)
        self.checkpoint.assert_not_called()

    def test_real_blockers_exhaust_budget_without_persisting_descriptions(self):
        answers = [reply('functional'), reply('security', report_json(
            record('Private defect A'), record('Private defect B'), record('Private defect C')))]
        self.run_round([answers] * 3)
        self.assertEqual(self.impl.call_count, 3)
        self.assertEqual(self.task.status, 'blocked')
        self.checkpoint.assert_called_once()
        self.assertIn('Private defect C', self.log.getvalue())
        tracker = campaign.IssueTracker(campaign.ISSUES_PATH)
        self.assertEqual([i.repeat_count for i in tracker.issues], [1])
        for path in [campaign.ISSUES_PATH, campaign.METRICS_PATH, self.root/'.factory/rounds/1.md']:
            self.assertNotIn('Private defect', path.read_text())

    def test_clean_reaudit_required_and_old_findings_not_replayed(self):
        self.run_round([[reply('functional'), reply('security', report_json(record('First defect')))],
                        [reply('functional', report_json(record('Second defect'))), reply('security')],
                        [reply('functional'), reply('security')]])
        self.assertEqual(self.task.status, 'completed')
        self.assertEqual(self.impl.call_count, 3)
        first, second = [call.kwargs['repair_context'] for call in self.impl.call_args_list[1:]]
        self.assertIn('First defect', first)
        self.assertNotIn('First defect', second)
        self.assertIn('Second defect', second)
        self.checkpoint.assert_called_once()

"""Real Git, shell verification and selection with synthetic model decisions only."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import campaign, gitutil, proposals, runner
from loop.plan_parser import FINAL_AUDIT_TITLE, Plan, Task, dump, parse
from loop.selector import select
from campaign_fixture import init_project, roles, run_args


class GenericProject(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.roles = roles(self.root)
        self.spec = self.root / 'requirements.txt'
        self.spec.write_text('The program must output a greeting.')
        self.verify = self.root / 'verify'
        self.verify.write_text('#!/bin/sh\nset -eu\ntest "$#" = 1\ntest "$1" = "all checks"\n'
                               'test "$(cat greeting)" = hello\ntest -z "$(git status --porcelain)"\n')
        self.verify.chmod(0o755)
        self.revision = init_project(self.root)
        self.ledger = self.root / '.factory/artifacts/implementation-plan.md'
        self.env = {'runners': []}
        self.config = {'project': {'spec': self.spec.name, 'plan': str(self.ledger.relative_to(self.root)),
                                   'development_branch': gitutil.current_branch(self.root)},
                       'verification': {'command': ['./verify', 'all checks']},
                       'harness': {'command': sys.executable}}
        self.args = run_args('--rounds', '2', '--attempts', '1', '--timeout', '120')
        self.args.escalation_threshold = 3
        self.enterContext(patch.multiple(campaign, ROOT=self.root, PLAN_PATH=self.ledger,
            FINDINGS_PATH=self.ledger.with_name('audit-findings.md'),
            METRICS_PATH=self.root / '.factory-state/metrics.jsonl', ISSUES_PATH=self.root / '.factory-state/issues.json'))
        self.enterContext(patch.object(campaign, 'load_roles', return_value=self.roles))
        self.output = StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(redirect_stderr(self.output))

    def plan(self):
        def generate(roles, config, args, sandbox, *unused):
            self.assertNotEqual(sandbox, self.root)
            (sandbox / 'scratch').write_text('not for promotion')
            task = Task(1, FINAL_AUDIT_TITLE, 'pending', acceptance='Output a greeting',
                        verification='`test "$(cat greeting)" = hello`')
            (sandbox / self.ledger.relative_to(self.root)).write_text(dump(Plan(tasks=[task])))
            return True
        with patch.object(campaign, 'run_planning_phase', side_effect=generate):
            self.assertEqual(campaign.cmd_plan(self.args, self.config, self.env), 0, self.output.getvalue())
        self.assertFalse((self.root / 'scratch').exists())
        self.assertEqual(campaign._load_bound_plan(self.config).spec_commit, self.revision)
        self.assertEqual(campaign.cmd_check(self.config, self.env), 0, self.output.getvalue())

    def test_plan_candidates_checkpoint_and_full_audit(self):
        self.plan()
        self.assertEqual(select(parse(self.ledger).tasks).task_id, 1)
        def propose(prompt, context, *args, cwd, **kwargs):
            if kwargs.get('no_tools'):
                self.assertIn('bad greeting', context)
                self.assertIn('hello', context)
                return 'judge', 0, '{"ranking":["approach-a","approach-b","approach-c"]}', ''
            self.assertNotEqual(cwd, self.root)
            (cwd / 'greeting').write_text('hello' if prompt == 'developer-b.md' else 'bad greeting')
            return 'developer', 0, '', ''
        audits = []
        def review(auditors, context, *args, audit_revision, **kwargs):
            self.assertEqual(audit_revision, gitutil.current_commit(self.root))
            audits.append(audit_revision)
            return [campaign.SubagentResult(name=a['name'], success=True, exit_code=0, stderr='',
                        stdout='{"complete":true,"findings":[]}') for a in auditors]
        with (patch.object(campaign, 'invoke_subagent', side_effect=propose),
              patch.object(campaign, 'run_parallel', side_effect=review)):
            self.assertEqual(campaign.cmd_run(self.args, self.config, self.env), 0, self.output.getvalue())
        self.assertIn('verification failed for approach-a', self.output.getvalue())
        self.assertEqual((self.root / 'greeting').read_text(), 'hello')
        self.assertEqual(len(set(audits)), 2)
        self.assertEqual(audits[-1], gitutil.current_commit(self.root))
        plan = campaign._load_bound_plan(self.config)
        self.assertEqual(plan.status, 'complete')
        self.assertIn(audits[0], plan.tasks[0].evidence)
        self.assertTrue(gitutil.is_clean(self.root))
        with patch.object(campaign, 'run_audit_phase') as audit:
            self.config['verification']['command'] = ['./verify', 'wrong argument']
            self.assertEqual(campaign._finalize_success(plan, self.config, self.env, self.args, self.roles), 'failed')
            audit.assert_not_called()

    def test_digest_and_mandatory_reviews(self):
        self.plan()
        plan = parse(self.ledger)
        plan.roles_override = {'skip_auditors': ['security']}
        with self.assertRaisesRegex(ValueError, 'required auditors'):
            campaign.validate_plan(plan, self.spec.name, self.spec.read_bytes())
        self.spec.write_text('different requirement')
        gitutil.commit_all(self.root, 'Synthetic spec change')
        with self.assertRaisesRegex(ValueError, 'not bound'):
            campaign._load_bound_plan(self.config)
        self.assertEqual(select([Task(1, 'blocked task', 'blocked')]).status, 'blocked')

    def test_replanning_cannot_award_an_unverified_completion(self):
        self.plan()
        before = self.ledger.read_bytes()
        def invent(roles, config, args, sandbox, *unused):
            path = sandbox / self.ledger.relative_to(self.root)
            plan = parse(path)
            plan.tasks[0].status = 'completed'
            plan.tasks[0].evidence = 'invented by planner'
            path.write_text(dump(plan))
            return True
        with patch.object(campaign, 'run_planning_phase', side_effect=invent):
            self.assertEqual(campaign.cmd_plan(self.args, self.config, self.env), 1)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_dirty_start_preserves_staged_unstaged_and_untracked(self):
        self.spec.write_text('staged')
        gitutil.run_git(self.root, 'add', self.spec.name, check=True)
        self.spec.write_text('unstaged')
        other = self.root / 'untracked'
        other.write_text('private')
        with patch.object(campaign, 'invoke_subagent') as launch:
            for command in (campaign.cmd_plan, campaign.cmd_run):
                self.assertEqual(command(self.args, self.config, self.env), 2)
            launch.assert_not_called()
        self.assertEqual(gitutil.current_commit(self.root), self.revision)
        self.assertEqual(gitutil.run_git(self.root, 'show', ':' + self.spec.name).stdout, 'staged')
        self.assertEqual(self.spec.read_text(), 'unstaged')
        self.assertEqual(other.read_text(), 'private')

    def test_custom_spec_and_verifier_are_protected(self):
        for path in (self.spec, self.verify):
            with proposals.checkout(self.root, self.revision) as other:
                (other / path.name).write_text('replacement')
                with self.assertRaisesRegex(ValueError, 'protected'):
                    proposals.collect_patch(other, self.revision, proposals.protected_paths(self.config))

    def test_failed_build_and_local_exit_codes_are_product_failures(self):
        local = runner.Runner('local', 'local', '', '')
        for code in (127, 255):
            result = runner.run_verification(local, f'exit {code}', self.root, self.revision)
            self.assertEqual(result.exit_code, code)
            self.assertFalse(result.infrastructure_failure)
        missing = runner.run_verification(local, 'absent-fixture-tool --check', self.root, self.revision)
        self.assertTrue(missing.infrastructure_failure)
        result = runner.run_verification(local, 'touch invalid', self.root, self.revision, 'exit 9')
        self.assertEqual(result.exit_code, 9)
        self.assertFalse((self.root / 'invalid').exists())
        changed = runner.run_verification(local, 'echo altered >> requirements.txt', self.root, self.revision)
        self.assertTrue(changed.infrastructure_failure)

    def test_unavailable_or_indeterminate_runner_is_not_a_local_pass(self):
        task = Task(1, 'device check', 'pending', verification='exit 0', runner='device')
        with self.assertRaises(campaign.RecoveryError):
            campaign.run_task_verification(task, [], self.root, self.revision)
        remote = runner.Runner('device', 'ssh', 'target', '/srv/test', ['device'])
        with (patch.object(runner, 'sync_to_runner', return_value=True) as sync,
              patch.object(runner.gitutil, 'current_commit', return_value=self.revision),
              patch.object(runner.gitutil, 'is_clean', return_value=True),
              patch.object(runner.subprocess, 'run', side_effect=[
                  subprocess.CompletedProcess([], code, '', '') for code in (0, 255, 0, 0, 0, 0)]) as ssh):
            result = runner.run_verification(remote, 'exit 0', self.root, self.revision)
            self.assertIn('SSH', result.infrastructure_failure)
            with self.assertRaises(campaign.RecoveryError):
                campaign._require_execution(result)
            again = runner.run_verification(remote, 'exit 0', self.root, self.revision)
            self.assertEqual(again.exit_code, 0)
            children = [c.args[0].working_directory for c in sync.call_args_list]
            self.assertEqual(len(set(children)), 2)
            for n, child in enumerate(children):
                self.assertRegex(child, r'^/srv/test/ralph-[0-9a-f]{32}$')
                self.assertEqual(ssh.call_args_list[n * 3 + 2].args[0][-1], 'rm -rf -- ' + child)

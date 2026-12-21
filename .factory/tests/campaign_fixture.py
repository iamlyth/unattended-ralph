"""Synthetic policy and disposable project inputs for offline campaign tests."""
from loop import campaign, gitutil


def run_args(*extra):
    return campaign.build_parser().parse_args([
        'run', '--campaign-id', 'fixture', '--provider', 'offline', '--model', 'probe', *extra])


def config():
    return {'campaign': {'base_repairs': 3, 'max_repairs': 6},
            'harness': {'command': './no-live-harness'}}


def roles(root):
    # Fixed prompt lengths keep multipart boundary tests independent of template wording.
    (root / 'integration.md').write_text('Submit the "ranking" of all approaches.'.ljust(1200, '.'))
    (root / 'integration-review.md').write_text('For large proposal inspection submit an "assessment".')
    (root / 'recovery.md').write_text('Group the objectives.')
    developers = []
    for letter in 'abc':
        prompt = f'developer-{letter}.md'
        (root / prompt).write_text(f'Propose solution {letter}.')
        developers.append({'name': f'approach-{letter}', 'prompt': prompt,
                           'provider': 'offline', 'model': 'developer'})
    return {
        'implementation': {'developers': developers, 'integration_prompt': 'integration.md',
                           'integration_review_prompt': 'integration-review.md',
                           'integration_provider': 'offline', 'integration_model': 'judge',
                           'integration_timeout': 30},
        'recovery': {'provider': 'offline', 'model': 'specialist', 'planner_prompt': 'recovery.md'},
        'audit': {'auditors': [{'name': 'functional'}, {'name': 'security'}]},
    }


def init_project(root):
    """Seed a new temporary repository; never clone or depend on the host project."""
    (root / '.factory/artifacts').mkdir(parents=True, exist_ok=True)
    (root / '.gitignore').write_text(
        '.factory-sandboxes/\n.factory-state/\n.factory/rounds/\n.factory/artifacts/audit-findings.md\n')
    gitutil.run_git(root, 'init', '--quiet', check=True)
    gitutil.run_git(root, 'config', '--local', 'user.name', 'Fixture', check=True)
    gitutil.run_git(root, 'config', '--local', 'user.email', 'fixture@example.invalid', check=True)
    gitutil.run_git(root, 'add', '-A', check=True)
    return gitutil.commit_staged(root, 'Synthetic project')

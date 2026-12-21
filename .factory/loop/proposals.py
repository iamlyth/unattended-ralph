"""Disposable developer checkouts, without linked worktrees or shared Git metadata."""
from contextlib import contextmanager
from pathlib import Path
import tempfile

from . import gitutil


# The same boundary governs patch rejection and recovery advice. A report
# pointing here may still describe a symptom of a defect in editable code.
PROTECTED = ('.factory/', 'docs/SPEC.md', 'AGENTS.md', 'scripts/verify.sh')


def protected_paths(config: dict) -> tuple[str, ...]:
    paths = list(PROTECTED)
    spec = config.get('project', {}).get('spec')
    verification = config.get('verification', {})
    command = verification.get('command') or verification.get('campaign_command')
    if spec:
        paths.append(str(Path(spec)))
    if command:
        import shlex
        executable = shlex.split(command)[0] if isinstance(command, str) else command[0]
        if not Path(executable).is_absolute():
            paths.append(str(Path(executable)))
    return tuple(dict.fromkeys(paths))


def is_protected(name: str, protected: tuple[str, ...] = PROTECTED) -> bool:
    return any(name == path.rstrip('/') or name.startswith(path.rstrip('/') + '/')
               or path.startswith(name + '/') for path in protected)


@contextmanager
def checkout(root: Path, revision: str):
    # Keep disposable fixtures under the project. A Pi2 jail can mount this
    # directory alone and still see a complete, independent .git directory.
    parent = root / '.factory-sandboxes'
    if parent.is_symlink():
        raise ValueError('Refusing a symlinked sandbox directory')
    parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        path = Path(directory)
        gitutil.run_git(root, 'clone', '--quiet', '--no-hardlinks', '--single-branch',
                        '--no-tags', str(root.resolve()), str(path.resolve()), check=True)
        gitutil.run_git(path, 'remote', 'remove', 'origin', check=True)
        if gitutil.current_commit(path) != revision:
            raise RuntimeError('Checkout changed during proposal creation')
        yield path


def require_checkout(path: Path, revision: str) -> None:
    """Only accept the disposable repository, never an enclosing or redirected one."""
    metadata = path / '.git'
    if path.is_symlink() or metadata.is_symlink() or not metadata.is_dir():
        raise ValueError('Missing or redirected proposal repository')
    top = gitutil.run_git(path, 'rev-parse', '--show-toplevel', check=True).stdout.strip()
    if Path(top).resolve() != path.resolve() or gitutil.current_commit(path) != revision:
        raise ValueError('Unexpected proposal checkout or revision')


def collect_patch(path: Path, revision: str, protected: tuple[str, ...] = PROTECTED) -> bytes:
    require_checkout(path, revision)
    gitutil.run_git(path, 'add', '-A', check=True)
    diff = ['diff', '--cached', '--no-renames', revision]
    changed = gitutil.run_git(path, *diff, '--name-only', '-z', binary=True, check=True).stdout.split(b'\0')
    if any(is_protected(name.decode('utf-8', 'surrogateescape'), protected) for name in changed):
        raise ValueError('Developer proposal modified protected factory inputs')
    return gitutil.run_git(path, *diff, '--binary', binary=True, check=True).stdout

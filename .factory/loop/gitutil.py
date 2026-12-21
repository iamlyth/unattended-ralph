"""Git utilities for the Ralph factory.

The orchestrator is the sole Git writer. Roles never run git commit.
Per spec §11.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path


def run_git(root: str | Path, *args: str, binary: bool = False,
            data: bytes | None = None, check: bool = False) -> subprocess.CompletedProcess:
    """Never follow inherited Git overrides or discover a parent checkout."""
    root = Path(root).resolve()
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_TERMINAL_PROMPT'] = '0'
    env['GIT_CEILING_DIRECTORIES'] = str(root.parent)
    return subprocess.run(['git', *args], cwd=root, capture_output=True,
                          text=not binary, input=data, env=env, check=check, timeout=120)


def _git(root: str | Path, *args: str) -> subprocess.CompletedProcess:
    return run_git(root, *args)


def current_branch(root: str | Path) -> str:
    """Get current branch name."""
    r = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if r.returncode != 0:
        raise RuntimeError(f"git rev-parse failed: {r.stderr}")
    return r.stdout.strip()


def current_commit(root: str | Path) -> str:
    """Get current HEAD sha1."""
    r = _git(root, "rev-parse", "HEAD")
    if r.returncode != 0:
        raise RuntimeError(f"git rev-parse HEAD failed: {r.stderr}")
    return r.stdout.strip()


def is_clean(root: str | Path) -> bool:
    """Check if working tree is clean."""
    r = _git(root, "status", "--porcelain")
    if r.returncode != 0:
        raise RuntimeError(f"git status failed: {r.stderr}")
    return len(r.stdout.strip()) == 0


def commit_staged(root: str | Path, message: str) -> str:
    """Commit the verified index. Hook and identity errors must stop the campaign."""
    result = _git(root, 'commit', '-m', message)
    if result.returncode:
        raise RuntimeError(f'git commit failed: {result.stderr or result.stdout}')
    return current_commit(root)


def commit_candidate(root: Path, candidate: Path, message: str) -> str:
    """The orchestrator alone commits the provisional index in a disposable clone."""
    if root.resolve() == candidate.resolve():
        raise ValueError('Candidate requires a separate checkout')
    # Cloning does not inherit a checkout-local desktop identity. Never copy
    # the rest of the operator's git config (credentials, remote URLs, etc.).
    for key in ('user.name', 'user.email'):
        value = _git(root, 'config', '--get', key)
        if value.returncode == 0:
            run_git(candidate, 'config', '--local', key, value.stdout.strip(), check=True)
    return commit_staged(candidate, message)


def commit_plan(root: Path, path: Path, message: str) -> str:
    relative = str(path.relative_to(root))
    others = _git(root, 'status', '--porcelain', '--', '.', f':(exclude){relative}')
    if others.returncode or others.stdout:
        raise RuntimeError('Unexpected changes outside the plan; inspect git status')
    added = _git(root, 'add', '--', relative)
    if added.returncode:
        raise RuntimeError(f'Cannot stage plan: {added.stderr}')
    if _git(root, 'diff', '--cached', '--quiet').returncode == 0:
        return current_commit(root)
    return commit_staged(root, message)


def commit_all(root: str | Path, message: str) -> str:
    """Stage all changes and commit. Returns the new commit sha,
    or empty string if there was nothing to commit."""
    run_git(root, 'add', '-A', check=True)
    if _git(root, 'diff', '--cached', '--quiet').returncode == 0:
        return ''
    return commit_staged(root, message)


def switch_branch(root: str | Path, branch_name: str) -> None:
    """Switch to branch, creating it if it doesn't exist."""
    # Try to switch; if it fails because branch doesn't exist, create it
    r = _git(root, "checkout", branch_name)
    if r.returncode != 0:
        r = _git(root, "checkout", "-b", branch_name)
        if r.returncode != 0:
            raise RuntimeError(f"git checkout failed: {r.stderr}")


def file_at_commit(root: str | Path, commit: str, path: str) -> str:
    """Get file content at a specific commit."""
    r = _git(root, "show", f"{commit}:{path}")
    if r.returncode != 0:
        raise RuntimeError(f"git show {commit}:{path} failed: {r.stderr}")
    return r.stdout
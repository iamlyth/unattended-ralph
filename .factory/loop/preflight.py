"""Preflight checks before a campaign (spec section 13.3).

Simple "is it ready to go?" checks. No readiness policy, no production
authority enrollment, no signed trust chain. Any failure is reported as
`infrastructure_failure` by the orchestrator.
"""

from __future__ import annotations

import os
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .gitutil import run_git as _git
from .runner import check_runner_available

PLACEHOLDER_MARKER = "SPEC_PENDING_HUMAN_SUPPLY"

@dataclass
class PreflightResult:
    passed: bool
    failures: list[str] = field(default_factory=list)


def _check_spec(root: Path, config: dict, failures: list[str]) -> None:
    spec_rel = config.get("project", {}).get("spec")
    if not spec_rel:
        failures.append("config.toml has no project.spec path")
        return
    spec = root / spec_rel
    if Path(spec_rel).is_absolute() or '..' in Path(spec_rel).parts or spec.resolve() != spec.absolute():
        failures.append('project.spec must be a repository-relative path without symlinks')
        return
    if not spec.is_file():
        failures.append(f"spec file does not exist: {spec_rel}")
        return
    try:
        text = spec.read_text(encoding="utf-8")
    except OSError as exc:
        failures.append(f"spec file is not readable: {spec_rel} ({exc})")
        return
    if PLACEHOLDER_MARKER in text:
        failures.append(f"spec file is still the placeholder (contains "
                        f"{PLACEHOLDER_MARKER!r}): {spec_rel}")


def _check_branch(root: Path, config: dict, failures: list[str]) -> None:
    branch = config.get("project", {}).get("development_branch")
    if branch:
        cur = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
        if cur.returncode == 0 and cur.stdout.strip() != branch:
            failures.append(f"development branch mismatch: on "
                            f"{cur.stdout.strip()!r}, expected {branch!r}")
    status = _git(root, "status", "--porcelain")
    if status.returncode != 0:
        failures.append("git status failed; is this a git repository?")
    elif status.stdout.strip():
        failures.append("development branch is not clean (uncommitted changes)")
    if _git(root, "log", "--oneline", "-1").returncode != 0:
        failures.append("development branch has no commits")
    for identity in ('GIT_AUTHOR_IDENT', 'GIT_COMMITTER_IDENT'):
        if _git(root, 'var', identity).returncode:
            failures.append('Git identity unavailable; configure user.name and user.email in the launch shell')
            break


def _check_runners(runners: list, failures: list[str]) -> None:
    for runner in runners:
        name = getattr(runner, "name", None) or repr(runner)
        if not check_runner_available(runner):
            failures.append(f"runner {name!r} is not reachable over SSH")


def _check_verification(root: Path, config: dict, failures: list[str]) -> None:
    cmd = config.get("verification", {}).get("command") or \
        config.get("verification", {}).get("campaign_command")
    if not cmd:
        failures.append("config.toml has no verification.command")
        return
    if isinstance(cmd, str):
        try:
            cmd = shlex.split(cmd)
        except ValueError:
            cmd = []
    if not isinstance(cmd, list) or not cmd or not all(isinstance(arg, str) for arg in cmd):
        failures.append('invalid verification.command')
        return
    path = Path(cmd[0])
    if not path.is_absolute():
        path = root / path
        if '..' in path.parts or path.resolve() != path.absolute():
            failures.append('verification executable cannot use traversal or symlinks')
            return
    if not path.is_file():
        failures.append(f"verification command does not exist: {cmd[0]}")
    elif not os.access(str(path), os.X_OK):
        failures.append(f"verification command is not executable: {cmd[0]}")


def _check_plan(root: Path, config: dict, failures: list[str]) -> None:
    plan_rel = config.get("project", {}).get("plan")
    if not plan_rel:
        failures.append("config.toml has no project.plan path")
        return
    if plan_rel != '.factory/artifacts/implementation-plan.md':
        failures.append('project.plan must point to .factory/artifacts/implementation-plan.md')
        return
    # OK if it does not exist yet; the first planning round creates it.
    path = root / plan_rel
    if path.is_symlink() or path.parent.resolve() != path.parent.absolute():
        failures.append(f"plan path must not use symlinks: {plan_rel}")
    elif path.exists() and not path.is_file():
        failures.append(f"plan path exists but is not a file: {plan_rel}")


def run_preflight(root: str | Path, config: dict, runners: list) -> PreflightResult:
    """Run all preflight checks. Returns a PreflightResult."""
    root = Path(root)
    failures: list[str] = []
    _check_spec(root, config, failures)
    _check_branch(root, config, failures)
    harness = config.get("harness", {}).get("command", "pi2")
    if not shutil.which(harness):
        failures.append(f"harness not executable: {harness}; launch from the desktop shell outside Pi2")
    _check_verification(root, config, failures)
    _check_plan(root, config, failures)
    if not failures:
        _check_runners(runners, failures)
    return PreflightResult(passed=not failures, failures=failures)

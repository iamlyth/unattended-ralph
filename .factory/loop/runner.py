"""SSH runner management with capability awareness (spec section 8).

Runners are declared in ``.factory/environment.toml``. Verification that needs
a runner capability runs on the runner: the repo is synced via rsync over SSH,
then the command runs there via SSH. Local verification runs via subprocess.
Unreachable runners are reported unavailable (blocked), never silently skipped
or faked as passing. Stdlib + ssh/rsync only.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import tomllib
from typing import Any

from . import gitutil

# Resolve SSH config: prefer .factory/ssh/ssh_config in the project,
# fall back to ~/.local/share/pi2-ssh-runner/ssh_config.
_REPO_ROOT = Path(__file__).resolve().parents[2]
FACTORY_SSH_CONFIG = str(
    _REPO_ROOT / ".factory" / "ssh" / "ssh_config"
    if (_REPO_ROOT / ".factory" / "ssh" / "ssh_config").is_file()
    else Path.home() / ".local/share/pi2-ssh-runner/ssh_config"
)
SSH_OPTIONS = (
    "-F", FACTORY_SSH_CONFIG,
    "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
)

# Never sync VCS metadata, mutable control state, local-only artifacts, or
# build directories (build artifacts contain local/sandbox paths invalid on
# the runner — the runner rebuilds from source after sync).
RSYNC_EXCLUDES = (".git", ".factory-state", ".factory-state/", "__pycache__", "build")


@dataclass
class Runner:
    name: str
    transport: str  # "ssh" or "local"
    ssh_config_alias: str  # SSH alias, used when transport == "ssh"
    working_directory: str  # path on the runner
    capabilities: list[str] = field(default_factory=list)
    verify_command: str = field(default="")  # command to run for verification


@dataclass
class VerificationResult:
    """Captured outcome of a verification run."""

    exit_code: int
    stdout: str
    stderr: str
    runner: str  # "local" or runner name
    command: str  # the actual command that was run
    infrastructure_failure: str = ''


def _runner_from_table(table: dict[str, Any]) -> Runner:
    """Build a Runner, normalizing ``verify_argv`` (list) to ``verify_command``."""
    verify_command = table.get("verify_command", "")
    if not verify_command and table.get("verify_argv"):
        verify_command = shlex.join(table["verify_argv"])
    return Runner(
        name=table["name"],
        transport=table.get("transport", "ssh"),
        ssh_config_alias=table.get("ssh_config_alias", ""),
        working_directory=table.get("working_directory", ""),
        capabilities=list(table.get("capabilities", [])),
        verify_command=verify_command,
    )


def load_environment(env_path: str | Path) -> dict[str, Any]:
    """Parse environment.toml -> ``{'runners': [...], 'tools': [...]}``."""
    path = Path(env_path)
    if not path.is_file():
        return {"runners": [], "tools": []}
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    runners = [_runner_from_table(table) for table in data.get("runners", [])]
    tools = list(data.get("tools", []))
    return {"runners": runners, "tools": tools}


def _ssh_argv(alias: str, remote_command: str) -> list[str]:
    return ["ssh", *SSH_OPTIONS, alias, remote_command]


def check_runner_available(runner: Runner, timeout: int = 5) -> bool:
    """Check local declarations or reachability via ``ssh {alias} true``."""
    if runner.transport == 'local':
        return True
    if runner.transport != "ssh" or not runner.ssh_config_alias:
        return False
    try:
        proc = subprocess.run(
            _ssh_argv(runner.ssh_config_alias, "true"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def get_available_capabilities(runners: list[Runner]) -> set[str]:
    """Set of capabilities from all reachable runners."""
    available: set[str] = set()
    for runner in runners:
        if check_runner_available(runner):
            available.update(runner.capabilities)
    return available


def sync_to_runner(runner: Runner, root: str | Path) -> bool:
    """Sync the repo to the runner's working dir via rsync over SSH."""
    if runner.transport != "ssh" or not runner.ssh_config_alias:
        return False
    directory = Path(runner.working_directory)
    if not directory.is_absolute() or directory == Path(directory.anchor) or '..' in directory.parts:
        return False
    source = f"{Path(root)}/"
    destination = f"{runner.ssh_config_alias}:{runner.working_directory}/"
    argv = ['rsync', '-az', '--protect-args',
            '-e', shlex.join(['ssh', *SSH_OPTIONS])]
    for exclude in RSYNC_EXCLUDES:
        argv.append(f"--exclude={exclude}")
    argv.extend([source, destination])
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return False
    return proc.returncode == 0


def _blocked(runner: Runner, reason: str, command: str) -> VerificationResult:
    """A blocked result: an unusable runner is never a silent pass."""
    return VerificationResult(
        exit_code=127,
        stdout="",
        stderr=f"runner-unavailable: {runner.name} ({reason})",
        runner=runner.name,
        command=command,
        infrastructure_failure=reason,
    )


def run_verification(
    runner: Runner, command: str, root: str | Path, commit: str,
    build_command: str = "",
) -> VerificationResult:
    """Run verification on a runner, capturing stdout/stderr/exit code.

    ``local`` runs ``command`` via subprocess in ``root``; ``ssh`` syncs the
    repo to the runner's working dir, rebuilds from source (so build artifacts
    contain correct runner-local paths), then runs ``cd {workdir} && {command}``
    on the runner. Sync sources from a clean commit; rsync is not a remote
    Git checkout or an independent attestation of its contents.
    """
    if not command.strip():
        return _blocked(runner, 'empty verification command', command)
    if gitutil.current_commit(root) != commit or not gitutil.is_clean(root):
        return _blocked(runner, 'not a clean checkout of the requested commit', command)
    if build_command.strip():
        command = f'({build_command}) && ({command})'
    if runner.transport == "local":
        result = _run_local(command, root, runner.name)
        if not result.exit_code and (gitutil.current_commit(root) != commit or not gitutil.is_clean(root)):
            return _blocked(runner, 'verification changed the tested revision', command)
        return result

    if runner.transport != "ssh" or not runner.ssh_config_alias:
        return _blocked(runner, f"transport {runner.transport!r}", command)

    # Never share a previous candidate's remote build or delete the operator's
    # workspace. Only clean the unpredictable child we actually created.
    parent = Path(runner.working_directory)
    if not parent.is_absolute() or parent == Path(parent.anchor) or '..' in parent.parts:
        return _blocked(runner, 'expected an absolute dedicated working directory', command)
    child = str(parent / ('ralph-' + secrets.token_hex(16)))
    quoted = shlex.quote(child)
    try:
        created = subprocess.run(_ssh_argv(runner.ssh_config_alias, f'mkdir -m 700 -- {quoted}'),
                                 capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return _blocked(runner, 'cannot create SSH workspace', command)
    if created.returncode:
        return _blocked(runner, 'cannot create SSH workspace', command)
    try:
        result = _run_remote(replace(runner, working_directory=child), command, root)
    finally:
        try:
            removed = subprocess.run(_ssh_argv(runner.ssh_config_alias, f'rm -rf -- {quoted}'),
                                     capture_output=True, timeout=60)
            cleaned = removed.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            cleaned = False
    if not cleaned:
        return _blocked(runner, f'check leftover SSH workspace: {child}', command)
    return result


def _run_remote(runner: Runner, command: str, root: str | Path) -> VerificationResult:
    if not sync_to_runner(runner, root):
        return _blocked(runner, 'rsync sync failed', command)

    # Rebuild on the runner so build artifacts contain runner-local paths.
    directory = shlex.quote(runner.working_directory)
    remote_command = f'cd {directory} && ({command})'
    # Wrap in nix-shell if the runner has shell.nix and nix-shell is
    # functional.  The check runs remotely; if nix-shell is not available
    # or the nix daemon is unresponsive, the command runs as-is with
    # system packages.
    nix_check = (
        f"test -f {directory}/shell.nix "
        f"&& command -v nix-shell >/dev/null 2>&1 "
        f"&& cd {directory} && "
        f"timeout 15 nix-shell --run 'true' >/dev/null 2>&1"
    )
    escaped = remote_command.replace("'", "'\\''")
    # nix-shell resolves its nix expression (./shell.nix) from the cwd at
    # launch, but an SSH session starts in the login directory — not the
    # runner's working_directory.  The `cd <wd> && ...` inside `--run` is too
    # late for that resolution, so cd into the working_directory before invoking
    # nix-shell (otherwise nix-shell errors: "no 'shell.nix' ... found in the
    # working directory").
    remote_command = (
        f"if {nix_check}; then cd {directory} && "
        f"nix-shell --run '{escaped}'; "
        f"else {remote_command}; fi"
    )
    try:
        proc = subprocess.run(
            _ssh_argv(runner.ssh_config_alias, remote_command),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError as exc:
        return _blocked(runner, f"ssh failed: {exc}", remote_command)

    return VerificationResult(
        exit_code=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
        runner=runner.name,
        command=remote_command,
        infrastructure_failure='indeterminate SSH exit 255' if proc.returncode == 255 else '',
    )


def _has_nix_shell(root: str | Path) -> bool:
    """Check if nix-shell and shell.nix are available."""
    root = Path(root)
    if not (root / "shell.nix").is_file():
        return False
    try:
        subprocess.run(
            ["nix-shell", "--version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return True


def _wrap_nix_shell(command: str, root: str | Path) -> str:
    """Wrap a command in nix-shell --run if shell.nix exists."""
    if _has_nix_shell(root):
        # Single-quote the inner command for nix-shell --run '...'
        escaped = command.replace("'", "'\\''")
        return f"nix-shell --run '{escaped}'"
    return command


def _run_local(command: str, root: str | Path, runner_name: str) -> VerificationResult:
    wrapped = _wrap_nix_shell(command, root)
    try:
        # For simple PATH invocations, distinguish an absent tool from a
        # verifier that actually ran and returned 127. Respect shell builtins.
        # Project-relative artifacts and compound build/shell commands are
        # product checks; never guess from their exit code or stderr.
        if wrapped == command and re.fullmatch(r'[A-Za-z0-9_][\w.+-]*(?: [\w./:=+-]+)*', command):
            tool = command.split()[0]
            probe = subprocess.run(['/bin/sh', '-c', 'command -v "$1"', 'sh', tool],
                                   cwd=root, capture_output=True, check=False)
            if probe.returncode:
                return _blocked(Runner(runner_name, 'local', '', ''),
                                f'verification tool not found: {tool}', command)
        proc = subprocess.run(
            wrapped,
            cwd=str(root),
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError as exc:
        return VerificationResult(
            exit_code=127,
            stdout="",
            stderr=f"local verification failed: {exc}",
            runner=runner_name,
            command=wrapped,
            infrastructure_failure='local verification failed to launch',
        )
    return VerificationResult(
        exit_code=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
        runner=runner_name,
        command=wrapped,
    )

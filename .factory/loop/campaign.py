#!/usr/bin/env python3
"""Parallel Ralph factory campaign orchestrator.

Ties together the control-plane modules (plan_parser, selector, state,
gitutil, lock, runner, preflight, parallel, metrics) into a finite
campaign that plans once, then loops implementation.

Campaign structure:
  0. PLANNING (once): parallel study subagents → planner synthesises
     the plan.  The plan is never revised during the campaign.
  1. LOOP (per round):
     a. SELECTION: deterministic task selection (model never chooses).
     b. IMPLEMENTATION: parallel developers → integration developer
        commits.  Each role may use a different model (model tiering).
     c. VERIFICATION: task verification on local or runner hardware.
     d. AUDIT: parallel specialist auditors → findings.
     e. REPAIR (if BLOCKERs): findings + verification output fed back
        to developer → re-verify → re-audit.  Capped at max_repairs.
     f. CHECKPOINT: commit, record metrics, advance to next round.
  2. FINALIZE: when all tasks complete → overall verification + audit
     → success or findings.

The orchestrator is the sole Git writer and the sole reader/writer of the
control-state file.  Model prose is never control protocol: outcomes are
derived from plan state, Git state, exit status, and verification results.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import shlex
import subprocess
import sys
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .plan_parser import parse, dump, Plan, Task
from .selector import select
from . import audit_log, gitutil, protocol
from .audit_log import Routing
from .lock import Lock
from .runner import (
    Runner,
    load_environment,
    get_available_capabilities,
    check_runner_available,
    run_verification,
    VerificationResult,
)
from .preflight import run_preflight
from .proposals import protected_paths, checkout, collect_patch
from .recovery import STRATEGIES, Progress, RecoveryError, decomposition, judge_material, repair_limits
from .parallel import (
    SubagentResult,
    AuditReport,
    run_parallel,
    assemble_reports,
    assemble_developer_outputs,
    assemble_audit_findings,
    REPAIR_SCOPE,
    build_repair_context,
    discover_subsystems,
    load_roles,
    invoke_subagent,
    provider_call,
    render_input,
    _resolve_model,
    _resolve_provider,
)
from .metrics import (
    MetricsLog,
    build_round_metrics,
)
from .issues import (
    IssueTracker,
    write_round_scratchpad,
    read_round_scratchpads,
)

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / ".factory" / "config.toml"
ENV_PATH = ROOT / ".factory" / "environment.toml"
METRICS_PATH = ROOT / ".factory-state" / "metrics.jsonl"
ISSUES_PATH = ROOT / ".factory-state" / "issues.json"
PLAN_PATH = ROOT / ".factory" / "artifacts" / "implementation-plan.md"
PROMPTS_DIR = ROOT / ".factory" / "prompts"
FINDINGS_PATH = ROOT / ".factory" / "artifacts" / "audit-findings.md"
ROLES_PATH = ROOT / ".factory" / "roles.toml"

ROLE_TIMEOUT = 900  # default seconds per role invocation (15 min)

TERMINAL_EXIT = {
    "success": 0,
    "findings": 1,
    "blocked": 1,
    "failed": 1,
    "interrupted": 1,
    "infrastructure_failure": 1,
    "stale": 1,
    "escalated": 1,
}


# ─── Config helpers ───────────────────────────────────────────────────

def load_config() -> dict:
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


def config_build_command(config: dict) -> str:
    return str(config.get("verification", {}).get("build_command", ""))


def config_verify_command(config: dict) -> str:
    verification = config.get('verification', {})
    cmd = verification.get('command') or verification.get('campaign_command') or []
    return shlex.join(cmd) if isinstance(cmd, list) else str(cmd)


def config_harness_command(config: dict) -> str:
    """Return the agent CLI command (pi2, pi, etc.) from config."""
    return config.get("harness", {}).get("command", "pi2")


def config_escalation_threshold(config: dict) -> int:
    return int(config.get("campaign", {}).get("escalation_threshold", 3))


def _checkpoint_plan(plan: Plan, message: str, *, expected_revision: str) -> None:
    """Checkpoint only the ledger on top of the intended source revision."""
    if gitutil.current_commit(ROOT) != expected_revision:
        raise AuditError('Source changed before checkpoint; refusing to record stale results')
    if not gitutil.is_clean(ROOT):
        raise RuntimeError('Unexpected changes before checkpoint; inspect git status')
    PLAN_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLAN_PATH.write_text(dump(plan), encoding='utf-8')
    gitutil.commit_plan(ROOT, PLAN_PATH, message)


# ─── Roles override ───────────────────────────────────────────────────

def apply_roles_override(roles: dict, override: dict) -> dict:
    """Apply a roles_override from the plan to the roles config.

    Supported override keys:
      ``skip_studies``: list of study subagent names to skip.
      ``add_auditors``: list of auditor dicts to add.
      ``add_studies``: list of study dicts to add.
      ``add_developers``: list of developer dicts to add/replace.
      ``auditor_models``: dict of auditor_name → model override.
      ``study_models``: dict of study_name → model override.
      ``developer_models``: dict of developer_name → model override.
      ``planner_model``: model override for the planner.
    """
    import copy
    roles = copy.deepcopy(roles)

    if not override:
        return roles

    # Skip studies
    skip_s = set(override.get("skip_studies", []))
    if skip_s:
        roles.setdefault("planning", {}).setdefault("studies", [])
        roles["planning"]["studies"] = [
            s for s in roles["planning"]["studies"]
            if s.get("name") not in skip_s
        ]

    # Add auditors
    add_a = override.get("add_auditors", [])
    if add_a:
        roles.setdefault("audit", {}).setdefault("auditors", [])
        roles["audit"]["auditors"].extend(add_a)

    # Add studies
    add_s = override.get("add_studies", [])
    if add_s:
        roles.setdefault("planning", {}).setdefault("studies", [])
        roles["planning"]["studies"].extend(add_s)

    # Add/replace developers
    add_d = override.get("add_developers", [])
    if add_d:
        roles.setdefault("implementation", {}).setdefault("developers", [])
        existing_names = {d.get("name") for d in roles["implementation"]["developers"]}
        for d in add_d:
            if d.get("name") in existing_names:
                # Replace existing
                roles["implementation"]["developers"] = [
                    d if existing_d.get("name") == d.get("name") else existing_d
                    for existing_d in roles["implementation"]["developers"]
                ]
            else:
                roles["implementation"]["developers"].append(d)

    # Model overrides per auditor
    a_models = override.get("auditor_models", {})
    if a_models:
        for a in roles.get("audit", {}).get("auditors", []):
            if a.get("name") in a_models:
                a["model"] = a_models[a["name"]]

    # Model overrides per study
    s_models = override.get("study_models", {})
    if s_models:
        for s in roles.get("planning", {}).get("studies", []):
            if s.get("name") in s_models:
                s["model"] = s_models[s["name"]]

    # Model overrides per developer
    d_models = override.get("developer_models", {})
    if d_models:
        for d in roles.get("implementation", {}).get("developers", []):
            if d.get("name") in d_models:
                d["model"] = d_models[d["name"]]

    # Planner model
    p_model = override.get("planner_model")
    if p_model:
        roles.setdefault("planning", {})["planner_model"] = p_model

    return roles


# ─── Task helpers ─────────────────────────────────────────────────────

def task_excerpt(task: Task) -> str:
    deps = ", ".join(str(d) for d in task.dependencies) if task.dependencies else "none"
    return "\n".join([
        f"## Task {task.id}: {task.title}",
        f"Title: {task.title}",
        f"Status: {task.status}",
        f"Dependencies: {deps}",
        f"Acceptance: {task.acceptance}",
        f"Verification: {task.verification}",
        f"Runner: {task.runner or 'none'}",
    ])


def find_runner_for_capability(runners: list, cap: str) -> Runner | None:
    for r in runners:
        if cap in r.capabilities and check_runner_available(r):
            return r
    return None


def _format_verification_output(vresult: VerificationResult) -> str:
    """Format verification result as context for the developer."""
    parts = [
        f"Verification command: {vresult.command}",
        f"Exit code: {vresult.exit_code}",
        f"Runner: {vresult.runner}",
    ]
    if vresult.stdout:
        parts.append(f"stdout:\n{vresult.stdout[:4000]}")
    if vresult.stderr:
        parts.append(f"stderr:\n{vresult.stderr[:4000]}")
    return "\n\n".join(parts)


# ─── Verification ─────────────────────────────────────────────────────

def _task_command(task: Task) -> str:
    command = task.verification.strip()
    if command.startswith('`') and command.endswith('`'):
        command = command[1:-1].strip()
    if not command or command.startswith('#'):
        raise ValueError(f'Task {task.id}: missing verification command')
    return command


def _require_execution(result: VerificationResult) -> None:
    if result.infrastructure_failure:
        raise RecoveryError(f'verification unavailable on {result.runner}: '
                            f'{result.infrastructure_failure}')


def run_task_verification(task: Task, runners: list, root: Path,
                          commit: str, build_command: str = "") -> VerificationResult:
    command = _task_command(task)
    runner = Runner('local', 'local', '', '')
    if task.runner:
        runner = find_runner_for_capability(runners, task.runner)
        if runner is None:
            raise RecoveryError(f'no reachable verification runner for {task.runner}')
    print(f'  checking {runner.name}: {command}', file=sys.stderr, flush=True)
    result = run_verification(runner, command, root, commit, build_command=build_command)
    _require_execution(result)
    return result


# ─── Parallel phases ─────────────────────────────────────────────────

def run_planning_phase(roles: dict, config: dict, args, root: Path,
                       metrics_log: MetricsLog | None = None,
                       issue_tracker: IssueTracker | None = None) -> bool:
    """Run the planning phase: parallel study subagents → planner.

    Returns True if planning succeeded (plan file was written/parsed).
    """
    plan_cfg = roles.get("planning", {})
    timeout = plan_cfg.get("timeout", ROLE_TIMEOUT)
    studies = list(plan_cfg.get("studies", []))

    # Auto-discover subsystems if no explicit subsystem studies are defined.
    has_subsystem_studies = any(s.get("path") for s in studies)
    if not has_subsystem_studies:
        subsystems = discover_subsystems(root)
        studies.extend(subsystems)

    print(f"  planning: {len(studies)} study subagents (status every 30s while waiting)",
          file=sys.stderr, flush=True)

    # Launch study subagents in parallel (read-only, approve=False).
    def study_context(name: str, sa: dict) -> str:
        ctx = f"Project root: current working directory. Read {config.get('project', {}).get('spec', 'docs/SPEC.md')}.\n"
        if sa.get("path"):
            ctx += f"Focus on the `{sa['path']}` directory.\n"
        if sa.get("description"):
            ctx += f"Task: {sa['description']}\n"
        return ctx

    harness_cmd = config_harness_command(config)
    study_results = run_parallel(
        studies, study_context, args.provider, args.model,
        timeout, cwd=root, approve=False,
        harness_cmd=harness_cmd,
    )

    failed = [r.name for r in study_results if not r.success or not r.stdout.strip()]
    if failed:
        print(f"planning: missing study reports: {', '.join(failed)}", file=sys.stderr)
        return False
    study_report = assemble_reports(study_results)

    # Build planner context with study reports + historical metrics +
    # round scratchpads + issue tracker.
    planner_context = f"## Study Reports\n\n{study_report}\n\n"
    if metrics_log:
        metrics_summary = metrics_log.summary()
        if metrics_summary and "No historical" not in metrics_summary:
            planner_context += (
                f"## Historical Campaign Metrics\n\n"
                f"{metrics_summary}\n\n"
            )
    # Include prior round scratchpads for iteration continuity.
    scratchpads = read_round_scratchpads(root, last_n=3)
    if scratchpads:
        planner_context += (
            f"## Prior Round Summaries\n\n"
            f"These are structured summaries from previous rounds. "
            f"Use them to understand what was already tried and avoid "
            f"repeating the same mistakes.\n\n"
            f"{scratchpads}\n\n"
        )
    # Include issue tracker for cross-round finding deduplication.
    if issue_tracker:
        issues_summary = issue_tracker.summary()
        if issues_summary:
            planner_context += (
                f"## Issue Tracker (Cross-Round)\n\n"
                f"These are issues flagged by auditors in previous rounds. "
                f"Recurring issues indicate the repair mechanism is not "
                f"working. Escalated issues need a different approach.\n\n"
                f"{issues_summary}\n\n"
            )
    planner_context += (
        "Review discrepancies against the spec and devise an "
        "implementation plan at .factory/artifacts/implementation-plan.md\n\n"
        "If the metrics show low-precision auditors or high-rejection "
        "developers, you MAY add a `roles_override` field to the plan's "
        "YAML front matter (as a JSON string) to adjust roles for the "
        "next round. Never skip required auditors. Supported keys: skip_studies, "
        "add_auditors, add_studies, add_developers, auditor_models, "
        "study_models, developer_models, planner_model.\n"
        "Only add `roles_override` when the metrics clearly warrant it. "
        "Do not add it on the first round or when metrics are clean.\n"
    )

    planner_prompt = plan_cfg.get("planner_prompt", ".factory/prompts/planner.md")
    planner_model = plan_cfg.get("planner_model") or args.model
    print('  planning: studies complete; generating the plan', file=sys.stderr, flush=True)
    planner_result = run_parallel(
        [{"name": "planner", "prompt": planner_prompt, "model": planner_model}],
        lambda name, sa: planner_context,
        args.provider, args.model,
        timeout, cwd=root, approve=True, harness_cmd=harness_cmd,
    )

    if not planner_result or not planner_result[0].success:
        stderr = planner_result[0].stderr if planner_result else "no result"
        print(f"  planning: planner failed: {stderr}", file=sys.stderr)
        return False

    return True


class AuditError(RuntimeError):
    """A required independent review did not complete reliably."""


class JudgeError(RuntimeError):
    """No usable ranking was returned; no candidate has failed verification."""


def _recovery_advice(progress, roles, config, args, task, root, objectives, count):
    """At most one advisory decomposition per task round; no ledger access."""
    policy = roles.get('recovery', {})
    prompt = policy.get('planner_prompt')
    if not progress.escalated or progress.planner_used or not prompt:
        return ''
    progress.planner_used = True
    provider = _resolve_provider(policy, args.provider)
    model = _resolve_model(policy, args.model)
    context = (f'{task_excerpt(task)}\n\n{objectives}\n\n'
               f'Group objectives 1 through {count}, covering every number exactly once.')
    try:
        _, code, answer, _ = provider_call(
            'recovery planner', int(policy.get('planner_timeout', 300)),
            lambda seconds: invoke_subagent(
                prompt, context + '\n' + protocol.JSON_ONLY, provider, model, seconds,
                cwd=root, approve=False, harness_cmd=config_harness_command(config),
                no_tools=True, progress_label='recovery planner',
                contract={'kind': 'groups', 'count': count, 'strategies': list(STRATEGIES)},
            ),
        )
        if code:
            raise RecoveryError(f'recovery planner failed (exit {code})')
        return decomposition(answer, count)
    except (protocol.ProtocolError, RecoveryError) as exc:
        # Advisory only: no missing response can remove an objective or change the ledger.
        print(f'  recovery: {exc}; using all objectives in order', file=sys.stderr)
        return ''


def _rank_patches(patch_map, objectives, label, impl_cfg, args, root, harness_cmd):
    """A single submission-only integration judge, with a shared wall-clock budget."""
    provider = impl_cfg.get('integration_provider') or args.provider
    model = impl_cfg.get('integration_model') or args.model
    deadline = time.monotonic() + int(impl_cfg.get('integration_timeout', ROLE_TIMEOUT))
    limit = int(impl_cfg.get('judge_context_chars', 96000))
    max_parts = int(impl_cfg.get('judge_max_parts', 12))
    prompt = impl_cfg.get('integration_prompt', '.factory/prompts/integration-developer.md')
    part_prompt = impl_cfg.get('integration_review_prompt', '.factory/prompts/integration-review.md')
    try:
        overhead = max(len(render_input(path, protocol.JSON_ONLY + '\n', root))
                       for path in (prompt, part_prompt))
    except (OSError, UnicodeError) as exc:
        raise JudgeError(f'{label}: cannot load integration judge prompts') from exc
    # Reserve room for the retry diagnostic and candidate list, in addition to
    # the actual role prompts and CLI framing. Check the final stdin again at launch.
    material_budget = limit - overhead - len(objectives) - 768

    def ask(prompt, context, stage, contract):
        context = protocol.JSON_ONLY + '\n' + context
        remaining = int(deadline - time.monotonic())
        if remaining < 1 or len(context) > limit:
            raise JudgeError(f'{label}: integration judge budget exhausted before {stage}')
        _, code, answer, _ = provider_call(
            stage, remaining, lambda seconds: invoke_subagent(
                prompt, context, provider, model, seconds, cwd=root, approve=False,
                harness_cmd=harness_cmd, no_tools=True, progress_label=f'{label}: {stage}',
                input_limit=limit, contract=contract,
            ),
        )
        if code:
            raise JudgeError(f'{label}: {stage} {provider}/{model} failed (exit {code})')
        return answer

    def inspect(part, piece, note_limit):
        context = (f'{objectives}\n\n### {part} (assessment limit: {note_limit} characters; '
                   f'aim for {note_limit // 2})\n```diff\n{piece}\n```')
        stage = f'integration judge: {part}'
        contract = {'kind': 'assessment', 'limit': note_limit}
        return protocol.assessment(ask(part_prompt, context, stage, contract), note_limit)

    try:
        patches = {f'approach-{letter}': patch.decode('utf-8')
                   for letter, (_, patch) in patch_map.items()}
    except UnicodeDecodeError as exc:
        raise JudgeError('Cannot present a non-UTF-8 patch losslessly to the judge') from exc
    try:
        material = judge_material(patches, material_budget, max_parts, inspect)
        context = (f'{objectives}\n\n## Developer Patches\n{material}\n\n'
                   f'Available candidates: {", ".join(patches)}. '
                   'List every exact ID once in the ranking array, best first.')
        contract = {'kind': 'ranking', 'available': list(patches)}
        order = protocol.ranking(ask(prompt, context, 'integration judge', contract), patches)
        return [name.removeprefix('approach-') for name in order]
    except protocol.ProtocolError as exc:
        raise JudgeError(f'{label}: {exc}') from exc


def run_implementation_phase(
    roles: dict, config: dict, args,
    task: Task, root: Path,
    runners: list = None,
    repair_context: str = "",
    verification_output: str = "",
    expected_base: str | None = None,
) -> tuple[str, list[SubagentResult]]:
    """Run the implementation phase for a single task.

    Parallel developers propose changes → integration developer applies
    and commits.  Returns ``(commit_sha, dev_results)`` (or
    ``("", dev_results)`` on failure).

    If ``repair_context`` is provided, it is appended to the developer's
    context — this is used during repair cycles to feed audit findings
    back to the developer.  If ``verification_output`` is provided, it is
    also included so the developer can diagnose test failures.
    """
    impl_cfg = roles.get("implementation", {})
    timeout = impl_cfg.get("timeout", ROLE_TIMEOUT)
    developers = list(impl_cfg.get("developers", []))
    harness_cmd = config_harness_command(config)

    if not developers:
        developers = [{"name": "default", "prompt": ".factory/prompts/developer.md"}]

    excerpt = task_excerpt(task)

    protected = protected_paths(config)
    extra_context = (
        '\nRead the configured specification and follow AGENTS.md. '
        'Cover required behavior with assertions and run applicable checks. '
        'Do not modify protected inputs: ' + ', '.join(protected) + '.'
    )
    if repair_context:
        extra_context += "\n\n" + repair_context
    if verification_output:
        extra_context += (
            "\n\n## Previous Verification Output\n\n"
            "The verification command was run after the previous "
            "implementation attempt and produced this output. Use it to "
            "diagnose and fix the failure.\n\n"
            f"```\n{verification_output[:6000]}\n```"
        )

    all_dev_results: list[SubagentResult] = []

    label = "repair" if repair_context else "implementation"
    base_commit = gitutil.current_commit(root)
    if expected_base is not None and base_commit != expected_base:
        raise AuditError('Source changed before implementation; refusing stale feedback')
    patches: dict[str, bytes] = {}
    print(f"  {label}: {len(developers)} developers (isolated clones)", file=sys.stderr)

    def dev_task(dev: dict) -> tuple[SubagentResult, bytes]:
        dev_name = dev.get("name", "unnamed")
        dev_model = _resolve_model(dev, args.model)
        dev_provider = _resolve_provider(dev, args.provider)
        dev_timeout = int(dev.get("timeout", timeout))
        ctx = excerpt + extra_context
        ctx += (
            "\n\nYou are working in an isolated local clone. "
            "Implement the task, build, and test your changes. "
            "Do NOT commit \u2014 your changes will be collected as a patch "
            "and evaluated by the integration developer.\n"
        )
        patch = b''

        def propose(seconds):
            nonlocal patch
            with checkout(root, base_commit) as sandbox:
                result = invoke_subagent(
                    dev['prompt'], ctx, dev_provider, dev_model, seconds,
                    cwd=sandbox, approve=True, harness_cmd=harness_cmd,
                    progress_label=f'{label}: {dev_name} ({sandbox.name})',
                )
                if result[1] == 0:
                    patch = collect_patch(sandbox, base_commit, protected)
                return result

        _, exit_code, stdout, stderr = provider_call(dev_name, dev_timeout, propose)
        return SubagentResult(
            name=dev_name, success=exit_code == 0,
            stdout=stdout, stderr=stderr, exit_code=exit_code,
        ), patch

    with ThreadPoolExecutor(max_workers=min(8, len(developers))) as pool:
        future_map = {pool.submit(dev_task, dev): dev['name'] for dev in developers}

        for fut in as_completed(future_map):
            name = future_map[fut]
            try:
                result, patch = fut.result()
                if patch:
                    patches[name] = patch
                all_dev_results.append(result)
                if not result.success:
                    print(f"  {label}: {name} failed (exit {result.exit_code})",
                          file=sys.stderr)
            except Exception as exc:
                print(f'  {label}: {name} failed: {exc}', file=sys.stderr)
                all_dev_results.append(SubagentResult(
                    name=name, success=False, stdout="",
                    stderr=str(exc), exit_code=-1,
                ))

    if not patches:
        if all_dev_results and all(not r.success and r.exit_code != -1 for r in all_dev_results):
            raise RecoveryError(f'{label}: all developer processes failed; no proposal to verify')
        if repair_context:
            # Do not resample a blocking review until a developer changes the code.
            print('  repair: no changes; not re-auditing unchanged code', file=sys.stderr)
            return '', all_dev_results
        # Verification-only tasks and interrupted checkpoints may need no
        # code change. Never skip the committed verification or audit.
        if all_dev_results and all(r.success for r in all_dev_results):
            print(f'  {label}: no changes; checking the existing revision', file=sys.stderr)
            return base_commit, all_dev_results
        return '', all_dev_results

    patch_map = {chr(ord('a') + i): (dev, patches[dev['name']])
                 for i, dev in enumerate(developers) if dev['name'] in patches}
    objectives = f'## Task\n\n{excerpt}'
    if repair_context:
        objectives += f'\n\n## Current repair objectives at {base_commit}\n{repair_context}'
    if verification_output:
        objectives += f'\n\n## Current verification failure (data)\n{verification_output[:6000]}'
    approach_order = _rank_patches(patch_map, objectives, label, impl_cfg, args, root, harness_cmd)

    print(f'  {label}: judge selected approach-{approach_order[0]}', file=sys.stderr)

    # Reject failed candidates by discarding their isolated clone, never
    # by resetting the operator's checkout.
    for approach_letter in approach_order:
        dev, patch = patch_map[approach_letter]
        model_name = _resolve_model(dev, args.model)
        msg = f"factory: task {task.id} {label} ({dev['name']}, {model_name})"
        with checkout(root, base_commit) as candidate:
            gitutil.run_git(candidate, 'apply', '--index', data=patch, binary=True, check=True)
            # Clean-source checks cannot run against an index
            # attributed to its parent. This private commit is provisional only.
            proposed = gitutil.commit_candidate(root, candidate, msg)
            vresult = run_task_verification(task, runners or [], candidate, proposed,
                                            config_build_command(config))
        if vresult.exit_code != 0:
            print(f"  {label}: verification failed for {dev['name']}: "
                  f"{_format_verification_output(vresult)}", file=sys.stderr)
            continue
        if gitutil.current_commit(root) != base_commit or not gitutil.is_clean(root):
            raise RuntimeError('Checkout changed during implementation; not applying patch')
        gitutil.run_git(root, 'apply', '--index', data=patch, binary=True, check=True)
        return gitutil.commit_staged(root, msg), all_dev_results

    # All approaches failed verification
    print(f"  {label}: all approaches failed verification",
          file=sys.stderr)
    return "", all_dev_results


def _audit_timeout_fallback(audit_cfg: dict) -> dict | None:
    """Only the operator's audit policy can change routing, never the role itself."""
    if 'timeout_fallback' not in audit_cfg:
        return None
    route = audit_cfg['timeout_fallback']
    if (not isinstance(route, dict) or set(route) != {'provider', 'model', 'timeout'}
            or not all(isinstance(route[k], str) and route[k] and route[k].isprintable() and ' ' not in route[k]
                       for k in ('provider', 'model'))
            or type(route['timeout']) is not int or route['timeout'] < 1):
        raise AuditError('audit.timeout_fallback requires only provider, model and positive integer timeout')
    return route


def run_audit_phase(roles: dict, config: dict, args,
                     task: Task, root: Path, revision: str) -> AuditReport:
    """Run the audit phase: parallel specialist auditors.

    Returns an ``AuditReport`` with structured findings, conflict
    resolution, and repair instructions.
    """
    audit_cfg = roles.get("audit", {})
    timeout = audit_cfg.get("timeout", 600)
    fallback = _audit_timeout_fallback(audit_cfg)
    harness_cmd = config_harness_command(config)
    auditors = list(audit_cfg.get("auditors", []))

    names = [a.get('name') for a in auditors]
    if not names or not all(names) or len(set(names)) != len(names):
        raise AuditError('Expected a nonempty list of distinct specialist auditors')

    print(f"  audit: {len(auditors)} specialist auditors (parallel)",
          file=sys.stderr)

    excerpt = task_excerpt(task)

    def audit_context(name: str, sa: dict) -> str:
        ctx = f"You are auditing task {task.id}: {task.title}\n\n"
        ctx += f"## Task Details\n\n{excerpt}\n\n"
        if sa.get("description"):
            ctx += f"## Your Focus\n\n{sa['description']}\n"
        ctx += (
            f'\nIndependently review revision {revision}. Do not edit tracked files, write a report '
            'to disk, read prior reviews or rely on another agent’s claims. Follow the frozen '
            'specification and this task. Tie each blocker to concrete impact on the task, a required '
            'constraint or a regression. Distinguish required fixes from optional improvements. '
            'Do not include secrets, transcript or proposed patches.\n'
            f'{protocol.AUDIT_CONTRACT}\n'
        )
        return ctx

    # Only a replay-safe pre-submission failure with an unused recovery slot
    # can commission another review, never a malformed or incomplete verdict.
    results = {}
    pending = auditors
    for attempt in range(2):
        batch = run_parallel(
            pending, audit_context, args.provider, args.model, timeout, cwd=root,
            approve=False, harness_cmd=harness_cmd, audit_revision=revision, audit_fallback=bool(attempt),
        )
        if sorted(r.name for r in batch) != sorted(a['name'] for a in pending):
            raise AuditError('Incomplete audit: missing, duplicate or unexpected specialist')
        results.update((r.name, r) for r in batch)
        report = assemble_audit_findings([results[name] for name in names], structured=True)
        errors = report.incomplete
        if not errors:
            break
        # Decide the whole batch before logging. A terminal peer makes another
        # paid review pointless. No prior decisions cross the invocation boundary.
        failed = [a for a in pending if a['name'] in errors]
        routing = {}
        for specialist in failed:
            name = specialist['name']
            result = results[name]
            if attempt or result.transport_retried:
                routing[name] = Routing.EXHAUSTED
            elif not result.failover_reason:
                routing[name] = Routing.TERMINAL
            elif not fallback:
                routing[name] = Routing.UNCONFIGURED
            elif _resolve_provider(specialist, args.provider) == fallback['provider']:
                routing[name] = Routing.SAME
            else:
                routing[name] = Routing.SWITCH
        if any(action != Routing.SWITCH for action in routing.values()):
            routing = {n: Routing.PEER if a == Routing.SWITCH else a for n, a in routing.items()}
        elif gitutil.current_commit(root) != revision or not gitutil.is_clean(root):
            routing = dict.fromkeys(routing, Routing.DRIFT)
        for specialist in failed:
            name = specialist['name']
            audit_log.record_failure(root, revision, task.id, results[name],
                                     _resolve_provider(specialist, args.provider),
                                     _resolve_model(specialist, args.model), bool(attempt), routing[name])
        # stdout is deliberately cleared for failed processes; its length is
        # not evidence about how much of the review took place.
        detail = '; '.join(f'{name}: {reason} [{routing[name].value}]' for name, reason in errors.items())
        if Routing.DRIFT in routing.values():
            raise AuditError('Source changed during audit')
        if Routing.SWITCH not in routing.values():
            raise AuditError(f'incomplete audit of {revision[:12]}: {detail}')
        pending = [{**a, **fallback} for a in failed]
        print(f'  audit: {detail}', file=sys.stderr)
        for specialist in pending:
            name = specialist['name']
            print(f"  audit: {name}: {results[name].failover_reason} failover on "
                  f"{fallback['provider']}/{fallback['model']}", file=sys.stderr, flush=True)

    if gitutil.current_commit(root) != revision or not gitutil.is_clean(root):
        raise AuditError('Source changed during audit')
    # Terminal only: no repair history, raw provider output or control characters.
    for finding in report.blockers:
        summary = ' '.join(finding.text.splitlines()[1:])
        print(f'  audit {revision[:12]}: {finding.auditor} BLOCKER {ascii(summary)}',
              file=sys.stderr, flush=True)
    return report


# ─── Terminal success ────────────────────────────────────────────────

def _finalize_success(plan: Plan, config: dict, env: dict, args,
                      roles: dict) -> str:
    """work_exhausted: run overall verification + audit, then decide."""
    commit = gitutil.current_commit(ROOT)
    vcmd = config_verify_command(config)
    if (not vcmd.strip() or not gitutil.is_clean(ROOT) or not plan.tasks
            or plan.status != 'complete' or any(t.status != 'completed' for t in plan.tasks)):
        return 'blocked'
    with checkout(ROOT, commit) as tested:
        result = run_verification(Runner('local', 'local', '', ''), vcmd, tested, commit,
                                  build_command=config_build_command(config))
        _require_execution(result)
        if result.exit_code:
            print(_format_verification_output(result), file=sys.stderr)
            return 'failed'
    final = Task(id=0, title='Final audit', status='completed', verification=vcmd,
                 acceptance='Review the entire implementation against the frozen specification and all tasks.')
    report = run_audit_phase(roles, config, args, final, ROOT, commit)
    FINDINGS_PATH.write_text(f'# Final Audit Findings ({commit})\n\n{report.raw_report}\n',
                             encoding='utf-8')
    return 'findings' if report.has_blockers else 'success'


def validate_plan(plan: Plan, spec_path: str, spec: bytes) -> None:
    if (plan.spec_path != spec_path or plan.spec_sha256 != hashlib.sha256(spec).hexdigest()
            or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', plan.spec_commit)):
        raise ValueError('Plan is not bound to the current specification; review and replan')
    if not isinstance(plan.roles_override, dict) or 'skip_auditors' in plan.roles_override:
        raise ValueError('Invalid role overrides: required auditors cannot be skipped')
    for task in plan.tasks:
        _task_command(task)


def _load_bound_plan(config: dict) -> Plan:
    plan = parse(PLAN_PATH)
    spec_path = config['project']['spec']
    spec = (ROOT / spec_path).read_bytes()
    validate_plan(plan, spec_path, spec)
    frozen = gitutil.run_git(ROOT, 'show', f'{plan.spec_commit}:{spec_path}', binary=True)
    if frozen.returncode or frozen.stdout != spec:
        raise ValueError('Specification differs from the frozen revision')
    return plan


def cmd_check(config: dict, env: dict) -> int:
    """Check readiness without creating a plan, launching models or changing Git."""
    result = run_preflight(ROOT, config, env['runners'])
    try:
        _audit_timeout_fallback(load_roles(ROOT).get('audit', {}))
        base, ceiling = repair_limits(config)
        print(f'Repairs per task: {base} base, {ceiling} hard cap')
        spec = (ROOT / config['project']['spec']).read_bytes()
        print(f'Specification SHA-256: {hashlib.sha256(spec).hexdigest()}')
        if PLAN_PATH.exists():
            plan = _load_bound_plan(config)
            # Preflight already checked every declared runner. Never connect
            # during a failed local preflight just to print a preview.
            caps = {cap for r in env['runners'] for cap in r.capabilities} if result.passed else set()
            choice = select(plan.tasks, caps)
            print(f'Plan: {len(plan.tasks)} tasks; {choice.status}: {choice.task_id or choice.reason}')
            if choice.status == 'blocked':
                result.failures.append(choice.reason)
        else:
            print('No plan yet; plan before running implementation.')
    except (OSError, ValueError, AuditError) as exc:
        result.failures.append(str(exc))
    for failure in result.failures:
        print(f'preflight failure: {failure}', file=sys.stderr)
    return 2 if result.failures else 0


# ─── Plan command ────────────────────────────────────────────────────

def cmd_plan(args, config: dict, env: dict) -> int:
    """Run the planning phase: study subagents → planner → plan file.

    This is a standalone command.  Run it manually when you want to
    create or refresh the plan.  The campaign ``run`` command does NOT
    call this — it expects the plan to already exist.
    """
    base_roles = load_roles(ROOT)
    metrics_log = MetricsLog(METRICS_PATH)
    issue_tracker = IssueTracker(
        ISSUES_PATH, escalation_threshold=args.escalation_threshold)

    with Lock(ROOT):
        preflight = run_preflight(ROOT, config, env['runners'])
        if not preflight.passed:
            for failure in preflight.failures:
                print(f'preflight failure: {failure}', file=sys.stderr)
            return 2
        revision = gitutil.current_commit(ROOT)
        spec_path = config['project']['spec']
        spec = (ROOT / spec_path).read_bytes()
        print('\n=== Planning ===', file=sys.stderr)
        try:
            # Only a valid new ledger crosses back from the isolated planner.
            with checkout(ROOT, revision) as sandbox:
                output = sandbox / PLAN_PATH.relative_to(ROOT)
                output.parent.mkdir(parents=True, exist_ok=True)
                previous = output.read_bytes() if output.exists() else None
                if not run_planning_phase(base_roles, config, args, sandbox, metrics_log, issue_tracker):
                    return 1
                if (output.is_symlink() or output.parent.resolve() != output.parent.absolute()
                        or not output.is_file() or output.read_bytes() == previous):
                    raise ValueError('Planner did not produce a new regular plan file')
                print('  planning: validating generated plan', file=sys.stderr, flush=True)
                plan = parse(output)
                completed = [t for t in plan.tasks if t.status == 'completed']
                if completed:
                    # Never inherit approval from an example or unbound ledger,
                    # or for rewritten tasks, dependencies or verification.
                    if previous is None:
                        raise ValueError('Initial plan cannot contain pre-completed tasks')
                    old = _load_bound_plan(config)
                    if any(t not in old.tasks for t in completed):
                        raise ValueError('Planner cannot introduce or change completed tasks')
            if gitutil.current_commit(ROOT) != revision or (ROOT / spec_path).read_bytes() != spec:
                raise ValueError('Source revision or specification changed while planning')
            plan.spec_path = spec_path
            plan.base_commit = plan.spec_commit = revision
            plan.spec_sha256 = hashlib.sha256(spec).hexdigest()
            validate_plan(plan, spec_path, spec)
            _checkpoint_plan(plan, 'factory: freeze plan and specification digest',
                             expected_revision=revision)
        except (ValueError, OSError, AuditError) as exc:
            print(f"planning: plan validation failed: {exc}", file=sys.stderr)
            return 1

        pending = [t for t in plan.tasks if t.status == "pending"]
        completed = [t for t in plan.tasks if t.status == "completed"]
        print(f"planning: {len(plan.tasks)} tasks "
              f"({len(completed)} completed, {len(pending)} pending)",
              file=sys.stderr)
        return 0


# ─── Run command (stateless implementation loop) ─────────────────────

def _repair_tree(commit: str) -> str:
    """Commit metadata alone must not earn more repairs for an old source tree."""
    try:
        result = gitutil.run_git(ROOT, 'rev-parse', '--verify', f'{commit}^{{tree}}')
    except (OSError, subprocess.SubprocessError) as exc:
        raise RecoveryError('Cannot identify audited source tree') from exc
    if result.returncode or not result.stdout.strip():
        raise RecoveryError('Cannot identify audited source tree')
    return result.stdout.strip()


def cmd_run(args, config: dict, env: dict) -> int:
    """Run the implementation loop.

    Reads the plan, picks the next pending task, implements/verifies/
    audits/checkpoints.  Repeats for ``--rounds`` iterations or until
    work is exhausted.  No state file — the plan IS the state.  If
    interrupted, just run again: it picks up from the plan.
    """
    base_roles = load_roles(ROOT)
    metrics_log = MetricsLog(METRICS_PATH)
    issue_tracker = IssueTracker(
        ISSUES_PATH, escalation_threshold=args.escalation_threshold)
    try:
        base_repairs, max_repairs = repair_limits(config, args.max_repairs)
    except ValueError as exc:
        print(f'preflight failure: {exc}', file=sys.stderr)
        return 2

    with Lock(ROOT):
        preflight = run_preflight(ROOT, config, env['runners'])
        if not preflight.passed:
            for failure in preflight.failures:
                print(f'preflight failure: {failure}', file=sys.stderr)
            return 2
        try:
            plan = _load_bound_plan(config)
        except (ValueError, OSError) as exc:
            print(f'run: {exc}; run factory-campaign plan first', file=sys.stderr)
            return 2
        roles = apply_roles_override(base_roles, plan.roles_override)

        start = time.time()
        outcome: str | None = None
        reason: str | None = None

        try:
            _audit_timeout_fallback(roles.get('audit', {}))
            for round_num in range(1, args.rounds + 1):
                if time.time() - start > args.timeout:
                    outcome, reason = "interrupted", "campaign timeout"
                    break

                print(f"\n=== Round {round_num} ===", file=sys.stderr)

                # Re-read the plan each round — it may have been
                # updated by the previous round's checkpoint.
                try:
                    plan = _load_bound_plan(config)
                except (ValueError, OSError) as exc:
                    outcome = "failed"
                    reason = f"plan parse failed: {exc}"
                    break

                # ── 1. SELECTION ──
                caps = get_available_capabilities(env["runners"])
                sel = select(plan.tasks, caps)
                resume = round_num == 1 and args.resume_task is not None
                if resume and (sel.status != 'selected' or sel.task_id != args.resume_task):
                    print(f'Cannot resume task {args.resume_task}: the selector chose '
                          f'{sel.task_id or sel.status}. Check the plan first.', file=sys.stderr)
                    return 2

                if sel.status == "work_exhausted":
                    outcome = _finalize_success(
                        plan, config, env, args, roles)
                    reason = "all tasks complete"
                    break

                if sel.status == "blocked":
                    outcome = "blocked"
                    reason = sel.reason
                    break

                task = plan.get_task(sel.task_id)
                print(f"  selected: task {task.id}: {task.title}",
                      file=sys.stderr)

                round_start = time.time()
                round_dev_results = []
                round_audit_report = None
                round_v_attempts = 0
                round_v_passed = False
                round_repair_cycles = 0
                round_repair_resolved = False

                # ── 2. IMPLEMENTATION + VERIFICATION ──
                verified = False
                source_revision = gitutil.current_commit(ROOT)
                vresult: VerificationResult | None = None
                last_voutput = ""
                impl_time_total = 0.0
                verify_time_total = 0.0

                # Attempt zero is an explicit, one-shot check of current HEAD.
                # Never reuse a receipt, auditor result or earlier task status.
                progress = Progress(protected=protected_paths(config))
                developer_attempts = 0
                for attempt in range(0 if resume else 1, args.attempts + 1):
                    if attempt == 0:
                        commit = source_revision
                        print(f'  resume: verifying task {task.id} at {commit} before development',
                              file=sys.stderr, flush=True)
                    else:
                        developer_attempts += 1
                        if developer_attempts > 1:
                            progress.escalated = True
                            print('  recovery: escalating repeated implementation attempts', file=sys.stderr)
                        impl_start = time.time()
                        commit, dev_results = run_implementation_phase(
                            progress.developer_roles(roles), config, args, task, ROOT,
                            runners=env["runners"],
                            expected_base=source_revision, verification_output=last_voutput,
                        )
                        impl_time_total += time.time() - impl_start
                        round_dev_results.extend(dev_results)
                        if not commit:
                            continue

                    source_revision = commit
                    round_v_attempts += 1
                    verify_start = time.time()
                    with checkout(ROOT, commit) as tested:
                        vresult = run_task_verification(
                            task, env['runners'], tested, commit, config_build_command(config))
                    verify_time_total += time.time() - verify_start

                    if vresult.exit_code == 0:
                        verified = True
                        round_v_passed = True
                        break

                    last_voutput = _format_verification_output(vresult)
                    label = 'resume check' if attempt == 0 else f'attempt {attempt}'
                    print(f'  verification: {label} failed (exit {vresult.exit_code})', file=sys.stderr)

                implementation_summary = (('checked HEAD first; ' if resume else '') +
                                          f'{developer_attempts} developer attempt(s)')
                if not verified:
                    # Mark task as blocked and continue to the next task.
                    # A single task failing should not terminate the entire
                    # campaign — the selector will skip blocked tasks and
                    # pick the next pending one. The campaign only ends if ALL
                    # remaining tasks are blocked (selector returns "blocked").
                    task.status = "blocked"
                    task.evidence = (f'verification failed after {round_v_attempts} check(s); '
                                     f'last exit {vresult.exit_code}' if vresult else
                                     'No implementation reached committed verification')
                    _checkpoint_plan(plan, f'factory: task {task.id} blocked at verification',
                                     expected_revision=source_revision)

                    write_round_scratchpad(
                        ROOT, round_num, args.campaign_id, task,
                        plan_summary=f"Task {task.id}: {task.title}",
                        implementation_summary=implementation_summary,
                        verification_summary=task.evidence,
                        audit_summary="not reached",
                        repair_summary="",
                        outcome="blocked",
                        issues_summary=issue_tracker.summary(),
                    )

                    rm = build_round_metrics(
                        round_num, args.campaign_id, task, round_start,
                        dev_results=round_dev_results,
                        verification_attempts=round_v_attempts,
                        verification_passed=False,
                        outcome="blocked",
                    )
                    metrics_log.append(rm)
                    print(f"  checkpoint: task {task.id} blocked "
                          f"(verification failed)", file=sys.stderr)
                    continue  # next round, next task

                # Do not present a completion claim to reviewers or repair developers.
                last_voutput = ''

                # ── 3. AUDIT ──
                print(f"  audit: running specialist auditors...",
                      file=sys.stderr)
                audit_start = time.time()
                report = run_audit_phase(roles, config, args, task, ROOT, commit)
                audit_time = time.time() - audit_start
                round_audit_report = report

                initial_blockers = len(report.blockers)

                # ── 4. REPAIR CYCLE (if BLOCKERs) ──
                if report.has_blockers:
                    print(f"  audit: {len(report.blockers)} BLOCKER(s) "
                          f"— entering repair cycle",
                          file=sys.stderr)

                    print(f'  recovery: {progress.observe(report, _repair_tree(source_revision))}', file=sys.stderr)
                    repair_resolved = False
                    repair_time_total = 0.0
                    allowed = base_repairs
                    while round_repair_cycles < allowed:
                        if time.time() - start > args.timeout:
                            outcome, reason = 'interrupted', 'campaign timeout before repair'
                            break
                        round_repair_cycles += 1
                        repair_num = round_repair_cycles
                        print(f'  repair {repair_num}/{allowed} (hard cap {max_repairs})', file=sys.stderr)

                        # A failed committed verification supersedes the older
                        # revision's audit. Send only the current failure until
                        # the replacement passes verification and is audited.
                        repair_impl_start = time.time()
                        if last_voutput:
                            repair_ctx = (f'## Repair Cycle {repair_num}\nObjective 1: Fix verification of '
                                          f'{source_revision} without weakening the gate.\n{REPAIR_SCOPE}')
                        else:
                            repair_ctx = build_repair_context(report, repair_attempt=repair_num)
                        if progress.escalated:
                            print('  recovery: escalated strategy within repair budget', file=sys.stderr)
                            repair_ctx += progress.guidance()
                            repair_ctx += _recovery_advice(
                                progress, roles, config, args, task, ROOT,
                                repair_ctx + '\n' + last_voutput[:6000],
                                1 if last_voutput else len(report.blockers))
                        commit, dev_results = run_implementation_phase(
                            progress.developer_roles(roles), config, args, task, ROOT,
                            runners=env['runners'], expected_base=source_revision,
                            repair_context=repair_ctx,
                            verification_output=last_voutput,
                        )
                        repair_time_total += time.time() - repair_impl_start
                        round_dev_results.extend(dev_results)

                        if not commit:
                            progress.escalated = True
                            print(f"  repair: developer failed",
                                  file=sys.stderr)
                            continue

                        source_revision = commit
                        with checkout(ROOT, commit) as tested:
                            vresult = run_task_verification(
                                task, env['runners'], tested, commit, config_build_command(config))

                        if vresult.exit_code != 0:
                            progress.escalated = True
                            progress.boundary = ()
                            last_voutput = _format_verification_output(vresult)
                            print(f"  repair: verification failed "
                                  f"(exit {vresult.exit_code})",
                                  file=sys.stderr)
                            continue

                        last_voutput = ''
                        report = run_audit_phase(
                            roles, config, args, task, ROOT, commit)
                        round_audit_report = report

                        if not report.has_blockers:
                            repair_resolved = True
                            round_repair_resolved = True
                            print(f"  repair: all BLOCKERs resolved",
                                  file=sys.stderr)
                            break

                        at_limit = repair_num == allowed < max_repairs
                        summary = progress.observe(report, _repair_tree(commit), at_limit=at_limit)
                        print(f'  recovery: {summary}', file=sys.stderr)
                        print(f'  repair: {len(report.blockers)} BLOCKER(s) remain', file=sys.stderr)
                        if progress.extension:
                            allowed += 1
                            print(f'  recovery: {progress.extension}; earned repair {allowed}/{max_repairs}',
                                  file=sys.stderr)

                    if outcome == 'interrupted':
                        break

                    if not repair_resolved:
                        round_v_passed = vresult.exit_code == 0
                        if round_v_passed:
                            verification = f'passed on {vresult.runner}'
                            audit_status = f'{len(report.blockers)} BLOCKERs unresolved'
                            if progress.boundary:
                                audit_status += '; protected references require operator review'
                                print(f'  recovery: {audit_status}', file=sys.stderr)
                        else:
                            verification = f'failed on {vresult.runner} (exit {vresult.exit_code})'
                            audit_status = 'not reached on latest repair'
                            round_audit_report = None
                        stop = 'hard cap' if round_repair_cycles == max_repairs else 'no qualifying progress'
                        print(f'  repair: stopped after {round_repair_cycles} cycles ({stop})', file=sys.stderr)
                        task.status = 'blocked'
                        task.evidence = (f'verification {verification}; audit {audit_status} '
                                         f'after {round_repair_cycles} repair cycles ({stop})')
                        _checkpoint_plan(plan, f'factory: task {task.id} blocked during repair',
                                         expected_revision=source_revision)
                        escalated = []
                        if round_v_passed:
                            escalated = issue_tracker.add_findings(report.blockers, round_num,
                                                                   task_id=task.id)

                        write_round_scratchpad(
                            ROOT, round_num, args.campaign_id, task,
                            plan_summary=f"Task {task.id}",
                            implementation_summary=implementation_summary,
                            verification_summary=verification,
                            audit_summary=audit_status,
                            repair_summary=f'{round_repair_cycles} cycles, unresolved ({stop})',
                            outcome="blocked",
                            issues_summary=issue_tracker.summary(),
                        )

                        if escalated:
                            outcome = "escalated"
                            reason = (f"issue(s) escalated after "
                                      f"{args.escalation_threshold} "
                                      f"recurrences")
                            break

                        rm = build_round_metrics(
                            round_num, args.campaign_id, task, round_start,
                            dev_results=round_dev_results,
                            audit_report=round_audit_report,
                            verification_attempts=round_v_attempts,
                            verification_passed=round_v_passed,
                            repair_cycles=round_repair_cycles,
                            repair_resolved=False,
                            outcome="blocked",
                            implementation_time_s=impl_time_total,
                            verification_time_s=verify_time_total,
                            audit_time_s=audit_time,
                            repair_time_s=repair_time_total,
                            escalated_issues=len(issue_tracker.escalated_issues),
                        )
                        metrics_log.append(rm)
                        continue  # next round, next task

                # ── 5. CHECKPOINT ──
                task.status = 'completed'
                task.evidence = f'provisional verification exit 0 on {vresult.runner} at {commit}'

                # Freeze the completed ledger before final release verification;
                # no commit may follow the independent review of this revision.
                if all(t.status == 'completed' for t in plan.tasks):
                    plan.status = 'complete'
                _checkpoint_plan(plan, f'factory: task {task.id} round {round_num}',
                                 expected_revision=commit)

                if any(issue.task_id == task.id for issue in issue_tracker.open_issues):
                    issue_tracker.add_findings([], round_num, task_id=task.id)
                audit_summary = ("No BLOCKERs" if not initial_blockers
                                 else f"{initial_blockers} initial BLOCKER(s) "
                                      f"resolved in {round_repair_cycles} "
                                      f"repair cycle(s)")
                write_round_scratchpad(
                    ROOT, round_num, args.campaign_id, task,
                    plan_summary=f"Task {task.id}: {task.title}",
                    implementation_summary=implementation_summary,
                    verification_summary=f"exit {vresult.exit_code}, passed",
                    audit_summary=audit_summary,
                    repair_summary=(f"{round_repair_cycles} cycle(s)"
                                    if round_repair_cycles > 0 else ""),
                    outcome=("completed" if round_repair_cycles == 0
                             else "completed_with_repairs"),
                    issues_summary=issue_tracker.summary(),
                )

                round_outcome = ("completed" if round_repair_cycles == 0
                                 else "completed_with_repairs")
                rm = build_round_metrics(
                    round_num, args.campaign_id, task, round_start,
                    dev_results=round_dev_results,
                    audit_report=round_audit_report,
                    verification_attempts=round_v_attempts,
                    verification_passed=round_v_passed,
                    repair_cycles=round_repair_cycles,
                    repair_resolved=round_repair_resolved,
                    outcome=round_outcome,
                    implementation_time_s=impl_time_total,
                    verification_time_s=verify_time_total,
                    audit_time_s=audit_time,
                    repair_time_s=(repair_time_total if round_repair_cycles > 0
                                   else 0.0),
                    escalated_issues=len(issue_tracker.escalated_issues),
                )
                metrics_log.append(rm)

                print(f"  checkpoint: task {task.id} {round_outcome}",
                      file=sys.stderr)

                # After checkpoint, check if all tasks are now done.
                # If so, finalize immediately rather than waiting for
                # the next round's selection.
                try:
                    post_plan = _load_bound_plan(config)
                    post_sel = select(post_plan.tasks, caps)
                    if post_sel.status == "work_exhausted":
                        outcome = _finalize_success(
                            post_plan, config, env, args, roles)
                        reason = "all tasks complete after checkpoint"
                        break
                except ValueError as exc:
                    raise RecoveryError(f'Cannot validate checkpoint: {exc}') from exc

        except (JudgeError, AuditError, RecoveryError, OSError, subprocess.SubprocessError, RuntimeError) as exc:
            # An incomplete decision is not evidence about the submitted code. Leave
            # the ledger unchanged so the next run can select this task again.
            outcome, reason = 'infrastructure_failure', str(exc)
        except KeyboardInterrupt:
            outcome, reason = "interrupted", "process interrupted"

        if outcome is None:
            outcome = "findings"
            reason = "rounds exhausted before completion"

    print(f"campaign outcome: {outcome}"
          + (f" ({reason})" if reason else ""))
    return TERMINAL_EXIT.get(outcome, 1)


# ─── CLI ──────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="factory-campaign",
        description="Ralph factory campaign (plan once, loop implementation)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # Common args
    def add_common(p):
        p.add_argument("--branch", default=None)
        p.add_argument("--provider", default="ollama")
        p.add_argument("--model", default="deepseek-v4-flash")
        p.add_argument("--timeout", type=int, default=None)
        p.add_argument("--escalation-threshold", type=int, default=None)

    sub.add_parser('check', help='check launch prerequisites without starting a campaign')

    # plan subcommand
    plan_p = sub.add_parser("plan", help="create or refresh the plan")
    plan_p.add_argument("--campaign-id", default="plan")
    add_common(plan_p)

    # run subcommand
    run_p = sub.add_parser("run", help="run the implementation loop")
    run_p.add_argument("--campaign-id", required=True)
    run_p.add_argument("--rounds", type=int, default=None)
    run_p.add_argument("--attempts", type=int, default=None)
    run_p.add_argument('--max-repairs', type=int, default=None,
                       help='Lower the per-task hard cap (including progress extensions); 0 disables repairs')
    run_p.add_argument('--resume-task', type=int, metavar='ID',
                       help='If ID is selected first, reverify current HEAD before development; '
                            'always audit afresh on success. Refuse a different selection.')
    add_common(run_p)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()
    env = load_environment(ENV_PATH)

    if args.command == 'check':
        return cmd_check(config, env)

    camp = config.get("campaign", {})
    if args.timeout is None:
        args.timeout = camp.get("default_timeout", 21600)
    if args.escalation_threshold is None:
        args.escalation_threshold = config_escalation_threshold(config)

    if args.branch and args.branch != config['project']['development_branch']:
        print('preflight failure: --branch must match the configured development branch', file=sys.stderr)
        return 2

    if args.command == "plan":
        try:
            return cmd_plan(args, config, env)
        except KeyboardInterrupt:
            print('\nPlanning interrupted. Run factory-campaign check before retrying.',
                  file=sys.stderr)
            return 130

    if args.command == "run":
        if args.rounds is None:
            args.rounds = camp.get("default_rounds", 20)
        if args.attempts is None:
            args.attempts = camp.get("default_attempts", 3)
        return cmd_run(args, config, env)

    return 1


if __name__ == "__main__":
    sys.exit(main())
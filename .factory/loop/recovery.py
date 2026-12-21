"""Bounded, per-round recovery. Never writes the ledger or accepts a task."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib

from . import protocol
from .proposals import PROTECTED, is_protected


class RecoveryError(RuntimeError):
    """Recovery infrastructure failed, not a product verification result."""


def repair_limits(config: dict, requested: int | None = None) -> tuple[int, int]:
    """The CLI may lower, never expand, the configured per-task ceiling."""
    policy = config.get('campaign', {})
    ceiling = policy.get('max_repairs', 3)
    if type(ceiling) is not int or not 0 <= ceiling <= 6:
        raise ValueError('max_repairs must be an integer between 0 and 6')
    base = policy.get('base_repairs', min(3, ceiling))
    if type(base) is not int or not 0 <= base <= min(3, ceiling) or (base == 0 and ceiling > 0):
        raise ValueError('base_repairs must be 1 through min(3, max_repairs), or zero if disabled')
    if requested is not None:
        if type(requested) is not int or not 0 <= requested <= ceiling:
            raise ValueError(f'--max-repairs must be between 0 and {ceiling}')
        ceiling = requested
    return min(base, ceiling), ceiling


@dataclass
class Progress:
    """Compare only complete audits of verified revisions in the current task."""
    previous: set[bytes] = field(default_factory=set)
    seen: set[bytes] = field(default_factory=set)
    boundary: tuple[int, ...] = ()
    escalated: bool = False
    planner_used: bool = False

    best_count: int | None = None
    trees: set[str] = field(default_factory=set)
    areas: set[bytes] = field(default_factory=set)
    problems: set[bytes] = field(default_factory=set)
    turnover_used: bool = False
    extension: str = ''
    protected: tuple[str, ...] = PROTECTED

    def observe(self, report, tree: str = '', *, at_limit: bool = False) -> str:
        self.extension = ''
        if report.incomplete:
            raise RecoveryError('Cannot measure an incomplete audit')
        # A file alone does not identify a defect. Ignore line shifts, but not
        # distinct descriptions. Approximate matches never clear a blocker.
        current, areas, problems = set(), set(), set()
        boundary = []
        for index, finding in enumerate(report.blockers, 1):
            problem = ' '.join((finding.problem or finding.text).casefold().split())
            area = (finding.auditor, tuple(finding.file_refs))
            areas.add(hashlib.sha256(repr(area).encode()).digest())
            problems.add(hashlib.sha256(problem.encode()).digest())
            current.add(hashlib.sha256(repr((area, problem)).encode()).digest())
            if any(is_protected(path, self.protected) for path in finding.file_refs):
                boundary.append(index)
        self.boundary = tuple(boundary)
        repeated = len(current & self.seen)
        if boundary or repeated or (self.previous and len(current) >= len(self.previous)):
            self.escalated = True
        # A disappearing fingerprint is not proof of a fix. Count all blockers,
        # not just unique fingerprints. Never bank credit or reward oscillation.
        count = len(report.blockers)
        fresh = bool(self.trees and tree and tree not in self.trees)
        returned = (current & self.seen) - self.previous
        if (at_limit and fresh and count and self.best_count is not None
                and not boundary and not returned):
            if count < self.best_count:
                self.extension = f'new blocker low {self.best_count} -> {count}'
            elif (count == self.best_count and not self.turnover_used and not repeated
                  and areas.isdisjoint(self.areas) and problems.isdisjoint(self.problems)):
                self.turnover_used = True
                self.extension = 'one-time turnover to new specialist/file areas at best count'
        if self.extension:
            self.escalated = True
        self.best_count = count if self.best_count is None else min(count, self.best_count)
        if tree:
            self.trees.add(tree)
        self.areas.update(areas)
        self.problems.update(problems)
        summary = (f'{count} current, {repeated} recurring, '
                   f'{len(current - self.seen)} new fingerprints, {len(boundary)} protected references')
        self.seen.update(current)
        self.previous = current
        return summary

    def developer_roles(self, roles: dict) -> dict:
        """Escalation is sticky for this task, not for subsequent rounds."""
        policy = roles.get('recovery', {})
        if not self.escalated or not policy.get('model'):
            return roles
        implementation = roles['implementation']
        overrides = {key: policy[key] for key in ('provider', 'model') if policy.get(key)}
        developers = [{**dev, **overrides} for dev in implementation['developers']]
        return {**roles, 'implementation': {**implementation, 'developers': developers}}

    def guidance(self) -> str:
        if not self.escalated:
            return ''
        text = ('\nRecovery: reproduce the current defects, trace shared causes, and change strategy. '
                'Cover each objective with a regression check. Do not weaken existing checks.\n')
        if self.boundary:
            text += (f'Protected references in objectives {list(self.boundary)}. The location may be '
                     'a symptom. Trace callers, inputs and editable dependencies. Never edit or '
                     'bypass protected inputs. If no legitimate change exists, do not fabricate one.\n')
        return text


# Only these strategies and indices cross the planner boundary. No generated
# instructions, executable commands, acceptance changes or new tasks.
STRATEGIES = {
    'CONTRACT': 'Trace the shared contract and align all consumers.',
    'ISOLATE': 'Isolate the smallest failing case, then fix the underlying behavior.',
    'BOUNDARY': 'Trace the failure across interfaces; fix the editable root cause.',
    'SIMPLIFY': 'Remove duplication while retaining independently tested behavior.',
    'REGRESSION': 'Capture the failure in a regression test before changing the implementation.',
}


def decomposition(answer: str, count: int) -> str:
    """A decomposition must be a partition of the current objectives."""
    groups = protocol.groups(answer, count, STRATEGIES)
    steps = [f"Objectives {g['objectives']}: {STRATEGIES[g['strategy']]}" for g in groups]
    return '\nSuggested order within this one task; all objectives remain mandatory:\n' + '\n'.join(steps)


def judge_material(patches: dict[str, str], budget: int, max_parts: int, review) -> str:
    """Use the whole diff directly, or have the same judge inspect every part.

    `budget` is the material allowance after reserving the task, objectives and
    instructions. No prefix-only ranking, even when a provider limit is hit.
    """
    if budget < 4096 or not 1 <= max_parts <= 64:
        raise RecoveryError('Invalid or insufficient judge input budget')
    direct = ''.join(f'\n### {name}\n```diff\n{patch}\n```\n' for name, patch in patches.items())
    if len(direct) <= budget:
        return direct

    size = budget - 256  # part identifier and framing
    total = sum((len(patch) + size - 1) // size for patch in patches.values())
    if total > max_parts:
        raise RecoveryError(f'judge requires {total} parts (limit {max_parts}); split the task')
    note_limit = min(2000, (budget - 128) // total - 128)
    if note_limit < 256:
        raise RecoveryError('Insufficient judge budget for all part reviews')
    notes = ['Independent part reviews by the same judge, not raw patches:']
    for name, patch in patches.items():
        count = (len(patch) + size - 1) // size
        for index in range(count):
            label = f'{name} part {index + 1}/{count}'
            piece = patch[index * size:(index + 1) * size]
            # The callback returns validated assessment text, never raw provider output.
            note = review(label, piece, note_limit)
            notes.append(f'### {label}\n{note}')
    material = '\n'.join(notes)
    if len(material) > budget:
        raise RecoveryError('Judge review material exceeds the configured input budget')
    return material

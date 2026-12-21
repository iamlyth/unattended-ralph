# Progress-aware repair budgets

Ralph earns additional repair attempts through measurable progress. Python decides whether another attempt is allowed. No developer, judge, planner or auditor can award extra attempts or change acceptance criteria.

## Starting budget

Example configuration in `.factory/config.toml`:

```toml
[campaign]
base_repairs = 3
max_repairs = 6
```

Each task round starts with up to three repair cycles. The initial implementation and its audit do not consume a repair cycle. A clean audit after verification ends the repair loop immediately. Six is the absolute ceiling, **not** the initial allowance.

A normal repair cycle consists of three competing developers, a single integration judge, automated verification of the selected change and a fresh independent audit by every required specialist. A failed proposal or failed verification consumes a cycle without earning an extension. Do not re-audit unchanged code or pass an earlier audit to developers as if it described a replacement that failed verification.

## How a cycle is earned

At the **current limit** (initially repair 3), compare the latest complete audit against all earlier complete audits of verified code in this task round, including the initial audit. Count all blockers, not just unique fingerprints. Warnings and informational observations do not count. Earlier progress is not saved as credit.

If blockers remain and the safeguards below pass, either rule can earn **one** additional cycle. Check again at the new limit. Never grant the entire remaining budget at once.

### Rule A: A new lowest blocker count

The latest count must be strictly lower than the previous best, not just lower than the immediately preceding count.

| Stage | Blockers | Decision |
|---|---:|---|
| Initial audit | 9 | Start repairs |
| Repair 1 | 7 | Continue within base allowance |
| Repair 2 | 5 | Continue within base allowance |
| Repair 3 | 3 | Earn repair 4 |
| Repair 4 | 2 | Earn repair 5 |
| Repair 5 | 1 | Earn repair 6 |
| Repair 6 | 0 | Complete the repair loop |

A blocker that persists continuously does not by itself prevent a new low. A previously absent blocker returning is different; see the safeguards below.

### Rule B: A one-time change of findings

Once per task round, a tie at the best count can earn one more cycle if **all** of the following hold:

- No current blocker fingerprint has appeared earlier in the round.
- Every normalized problem description is new to the round.
- Every specialist/file combination is new to the round.

| Stage | Blockers | Specialist areas | Decision |
|---|---:|---|---|
| Initial audit | 5 | Security, functional | Start repairs |
| Repair 1 | 3 | Security, functional | Continue |
| Repair 2 | 2 | Security | Continue |
| Repair 3 | 2 | Efficiency, compatibility | Earn repair 4 if all descriptions and areas are new |
| Repair 4 | 0 | None | Complete the repair loop |

The comparison uses in-memory hashes of the specialist, file references without line numbers and problem text normalized for case and whitespace. Rewording an issue from the same specialist on the same file cannot earn this exception. Merely changing a line number does not make an area new. A second complete change of findings at the same count earns nothing.

### Example: Progress stalls

| Stage | Blockers | Decision |
|---|---:|---|
| Initial audit | 5 | Start repairs |
| Repair 1 | 2 | Continue |
| Repair 2 | 4 | Continue |
| Repair 3 | 3 | Stop and mark blocked |

Three is better than four, but worse than the previous best of two. Neither rule applies. Improvement during repair 1 did not buy a future attempt.

## Safeguards

| Condition | Effect |
|---|---|
| No changed proposal or failed verification | Consume a cycle; no extension |
| Git tree already audited during this round | No extension, even under a new commit ID |
| A fingerprint seen earlier but absent from the immediately preceding audit returns | No extension |
| Current blockers reference protected files | No extension; protected inputs remain off-limits |
| Mandatory review is incomplete | Infrastructure failure, never approval |
| Campaign deadline has passed before another repair | Interrupt rather than launch another cycle |
| Current allowance ends without an extension, or the hard cap is reached, with unresolved defects | Record actual cycles and stop reason; task remains blocked |

The policy compares Git tree IDs, not just commit IDs. A revert or a change to commit metadata alone cannot earn another attempt for a previously audited source tree. The comparison is local to this task round; it is not a persistent cross-campaign budget. Restarting does not automatically reopen a blocked task. Reopening requires a reviewed plan revision.

## Scope and escalation

Escalation changes the reasoning strategy or configured model tier for the same developers. It does not add voters, skip reviewers or grant permission to edit protected files. Earned cycles use the escalated tier when configured. An advisory planner may group the current objectives once per task round, but cannot invent requirements, add tasks or authorize more attempts.

Developers and the judge receive only current actionable blockers or the latest verification failure. Limit changes to the task, necessary dependencies and regression tests. Do not add speculative features, optional refactors or unrelated improvements. Fresh auditors do not receive previous findings or earlier reviewers' reasoning.

## Operator controls and output

Omit `--max-repairs` to use the configured policy. The CLI may lower the ceiling but not raise it. With the example configuration, `--max-repairs 3` disables extensions, `--max-repairs 4` permits at most one, and `--max-repairs 0` disables repairs. The base is clamped to a lower CLI ceiling. Configuration cannot exceed three base or six total cycles. An omitted base defaults to the smaller of three and the configured maximum.

Illustrative output for a qualifying repair:

```text
repair 3/3 (hard cap 6)
recovery: 2 current, 1 recurring, 1 new fingerprints, 0 protected references
repair: 2 BLOCKER(s) remain
recovery: new blocker low 4 -> 2; earned repair 4/6
repair 4/4 (hard cap 6)
```

For a stall:

```text
repair: stopped after 3 cycles (no qualifying progress)
```

**Progress is a scheduling heuristic, not acceptance evidence.** Reviewers may overlook a defect or describe it differently. Only required verification and a complete independent audit with no blockers can clear the repair loop. All other checkpoint and release requirements still apply.

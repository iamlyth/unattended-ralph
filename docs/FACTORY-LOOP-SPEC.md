# Minimal Ralph Factory Specification

This is the contract for the factory boilerplate. The adopting project's
product requirements belong in `docs/SPEC.md`. See the [README](../README.md)
for setup and a walkthrough.

## 1. Purpose

Run a finite, fresh-context implementation loop against a committed
specification. Models study, plan, propose and review. The Python orchestrator
selects one task at a time, verifies the actual changes and records the result.
Neither generated prose nor an exhausted budget can authorize success.

## 2. Operating boundary

Use a trusted project checkout with one orchestrator, on the development branch
configured in `.factory/config.toml`. `plan` and `run` use a campaign lock.
Neither command is a cleanup operation: do not switch branches, reset files,
remove untracked work or commit a dirty checkout to get past preflight.

Planning, development, verification and audits use disposable local clones of
the intended commit. These are independent repositories, not linked worktrees:
no shared Git metadata, hard-linked objects or retained origin. Discard failed
candidates by disposing of their clones. Isolation protects the operator's
working files from ordinary edits; it is **not** an OS security boundary.
Review the prompts, model access, plan commands and runner configuration
before authorizing execution. The factory does not deploy, push, tag or promote.

## 3. Sources of truth

- The specification at `[project].spec` is immutable during implementation.
- `.factory/artifacts/implementation-plan.md` is the sole task ledger. Only a
  deliberate `plan` revision creates, splits, removes or reorders tasks.
  `run` updates status and evidence, not scope.
- Git provides the committed source, tests, specification and ledger. There is
  no second task cursor to restore or agent session to resume.
- Roles start fresh with their prompt, applicable project instructions and the
  current assignment. Explicit handoffs include study reports to the planner,
  candidate patches to the judge, and current verification failures or repair
  objectives to developers. They are data, not authority to change requirements.
- Operator diagnostics and control files are not role inputs. Do not persist raw
  review transcripts as a task queue or supply prior verdicts to new reviewers.
  Keep operator logs outside agent-visible directories.

## 4. Roles and configuration

`.factory/roles.toml` defines the role set and `.factory/prompts/` holds the
prompts. Each invocation starts without a resumed session. A format correction
within that invocation is not a new assignment.

### 4.1 Studies and planner

`plan` captures the clean starting revision and spec bytes. In a disposable
planning clone, read-only studies run in parallel: specification, architecture,
bugs and code quality. If no study declares an explicit `path`, source
subsystems are discovered for additional focused studies. A missing or failed
study is not an empty report.

The planner synthesizes the reports and writes a new ledger, not product code.
It translates discrepancies into bounded tasks, including tests and required
runner capabilities. Only the validated plan crosses back from the clone.
Planning does not start implementation. Waiting messages indicate that the
orchestrator is waiting, not that a provider has made progress.

### 4.2 Competing developers

Each `[[implementation.developers]]` entry independently attempts the **same**
selected task in its own clone. The supplied approaches favor a minimal change,
defensive handling, and refactoring/reuse respectively. Developers can edit,
build and test but cannot commit. The orchestrator collects successful patches,
including new files. Reject redirected checkouts, unexpected revisions and
proposals modifying protected inputs such as the factory, spec or verifier.

### 4.3 Integration judge

The judge is submission-only. It receives the task, current objectives and
available patches. It ranks every available case-sensitive ID exactly once,
best first. It neither combines patches nor edits code. The remaining IDs are
ordered alternatives if verification fails.

`implementation.judge_context_chars` bounds the input, including instructions
and objectives. If the patches do not fit together, the same judge configuration
must assess **every** part before ranking from those assessments. Respect
`judge_max_parts` and one shared `integration_timeout` across part reviews,
ranking, retries and corrections. Never truncate a patch or assessment to
manufacture a decision. A missing required assessment, invalid final ranking or
exceeded review budget is an infrastructure failure, not a rejected patch.

### 4.4 Independent verification

The orchestrator, not a tester model, executes the task's `Verification:`
command and checks the exit code. A developer's report or an auditor's opinion
cannot substitute for this check. A project supplies its own shell commands;
there is no product-specific command vocabulary. See §8 for runner routing and
§9 for when commands run.

### 4.5 Specialist auditors

Run a nonempty set of distinctly named specialists in parallel, each with a
fresh clone of the verified commit. Each reviews independently, read-only,
without another reviewer's findings. Every required specialist must return a
valid, complete result. Reject missing, duplicate or unexpected reviewers,
checkout violations and interrupted decisions. Never interpret an absent
verdict as an empty list of findings.

Report `BLOCKER` for required fixes, `WARN` for nonblocking improvements and
`INFO` for observations. Check for regressions, missing requirements, removed
or weakened tests, unjustified skips, tautologies and checks unrelated to the
implementation. A blocker must identify a concrete defect and its impact.

Default priority for **exact duplicate blockers** is:

```text
security > functional > spec-compliance > compatibility > efficiency
         > readability > simplifier > linting
```

The highest priority copy stays blocking; duplicate copies become warnings.
Two different problems in one file are not duplicates. No priority rule
waives a required review or clears a distinct blocker.

### 4.6 Model selection and plan overrides

`--provider` and `--model` supply defaults for `plan` and `run`. Study,
developer and auditor entries can override `provider`, `model` and `timeout`.
`planning.planner_model` sets the planner model. The judge uses
`implementation.integration_provider`, `integration_model` and
`integration_timeout`. Optional `[recovery]` and `[audit].timeout_fallback`
serve different purposes: task strategy (§10) versus process recovery (§7).

Where present, `roles_override` is a JSON object on a single front-matter line.
Implementation overrides can add auditors, add or replace developer approaches,
or adjust role models. They do not rerun planning or change the required
specialists into optional reviewers. The plan cannot disable configured audits.

## 5. Plan contract

A checkpointed ledger has a simple `key: value` header and numbered Markdown
task blocks. The following illustrates the shape; revision and digest values
are filled by the orchestrator, and example commands assume project tests.

```markdown
---
spec_path: docs/SPEC.md
spec_commit: <planning revision>
spec_sha256: <SHA-256 of specification bytes>
base_commit: <planning revision>
status: active
---

## Task 1: Reject malformed input
Title: Reject malformed input
Status: pending
Dependencies: none
Acceptance: Invalid input returns an error without changing the output file.
Verification: python3 -B -m unittest tests.test_input
Runner: none
Evidence: none

## Task 2: Final documentation and specification audit
Title: Final documentation and specification audit
Status: pending
Dependencies: 1
Acceptance: All documented examples match the implementation and requirements.
Verification: python3 -B -m unittest tests.test_examples
```

- Use unique, increasing, contiguous task numbers starting at 1. Include
  `Title:`, `Status:`, `Acceptance:` and `Verification:` as nonempty single-line
  fields. `Dependencies:` is a comma-separated list of task numbers; no
  unknown or self-dependencies. `Runner:` names a capability, not a host.
  `Evidence:` summarizes the actual result. The last numbered task must be
  **Final documentation and specification audit** and depend on all others.
- Task statuses are `pending`, `in_progress`, `completed` and `blocked`. An
  initial plan cannot award completion. Keep completed tasks in the ledger.
  The plan becomes `complete` only after all its tasks are completed.
- Require a new regular plan file. Check the source revision and spec again
  before checkpointing. The orchestrator sets the path, revision and digest
  from the original trusted source, validates the result and commits only the
  plan. Planner-supplied bindings are not proof.
- On `check` with a plan and on `run`, validate the plan against the configured
  spec path, the current SHA-256 and the bytes at `spec_commit`. Reread the
  bound ledger when selecting work. Reject missing or stale bindings. A spec
  change requires a deliberate plan revision, not a digest edit.

## 6. Deterministic selection

From the current ledger, choose the lowest-numbered `pending` or `in_progress`
task whose dependencies are all `completed` and whose required capability is
available. The model and CLI cannot nominate an arbitrary task. Do not reopen
`blocked` tasks implicitly. If no task can proceed, incomplete work blocks
success. Exhaustion of selectable work is not proof that all tasks completed.

## 7. Pi submissions and recovery

### 7.1 Decision protocol

Use a Pi 1.8-compatible harness in fresh, non-session mode. For structured
decisions the orchestrator loads `.factory/loop/factory-submit.mjs` explicitly
and reads Pi JSONL. The extension exposes `factory_submit` with a role-specific
schema. Only auditors need investigation tools; the judge and advisory planner
receive submission access only. Examples below are **tool arguments**, never
text answers:

| Decision | Example JSON |
| --- | --- |
| Part assessment | `{"assessment":"Includes a malformed-input test but no assertion about the output file."}` |
| Ranking of two proposals | `{"ranking":["approach-b","approach-a"]}` |
| Completed audit | `{"complete":true,"findings":[]}` |
| Audit with a defect | `{"complete":true,"findings":[{"severity":"BLOCKER","path":"src/input.py:42","problem":"Opening the output before validation truncates the previous file on invalid input."}]}` |
| Advisory grouping | `{"groups":[{"strategy":"ISOLATE","objectives":[2,1]}]}` |

Validate arguments before the tool executes and independently in the parent.
Require a matching final call and successful tool result, non-aborted session
settlement and clean process exit. Reject duplicate or extra keys, incorrect
types, wrappers or trailing text. `complete: false` reports an incomplete
review; it is not a request for another verdict.

### 7.2 One correction, not another review

For a correctable rejection, allow **one** correction turn in the same Pi
process, checkout and deadline, with only the submission tool active. A
text-only reply gets a reminder to call the tool. An oversized assessment gets
a compression request. A second invalid response fails the required decision.

For a structured audit, retain valid fields and all existing findings in
memory. The initial and correction schemas share field descriptions, length
limits, severity enumeration and path/problem patterns. Provider constraints
help prevent malformed responses; the Python validator remains authoritative
for Unicode, semantic checks and the reconstructed report. Bound error hints
without dropping required slots. Request only the missing or invalid fields
using a narrowed schema,
e.g. `{"finding_2_path":"src/input.py:42"}`. Apply the requested corrections
together and revalidate the whole report. Do not permit the agent to drop a
finding or change a valid field. Ambiguous findings containers stop the audit
rather than requesting a replacement report. Invalid **advisory** grouping
alone falls back to the original objectives.

### 7.3 Pre-submission retry and auditor failover

A recognized transient transport error on a replay-safe call can receive one
same-provider retry after two seconds within the original timeout, if enough
time remains. Developer and auditor retries use new clones. A nonzero test
result is never inferred to be a provider outage.

Each specialist has **one recovery process per audit**. The transport retry
and a provider switch spend the same allowance. To enable switching, configure
`timeout_fallback` under the existing `[audit]` table in `.factory/roles.toml`:

```toml
[audit]
timeout = 3600
# timeout_fallback = { provider = "alternate-provider", model = "alternate-model", timeout = 3600 }
```

- Omit the route to disable switching. It must specify a different provider
  from the affected specialist, a model and a positive integer timeout.
- A timeout (124) or unexplained process exit 1 **before submission** can
  switch that specialist to the alternate provider with a fresh deadline.
  Exit 1 alone does not diagnose an outage. A recognized transient error uses
  the same-provider retry instead. No recovery process can retry or switch again.
- Use a new clean clone of the same verified revision with the same assignment
  and no prior answers. Keep completed peer results, including blockers, in
  memory only for this audit. Do not resample a completed verdict.
- Authentication, permission, quota or billing errors, checkout violations,
  worker exceptions and explicit incomplete reviews are not replayable.
  Neither are ambiguous, aborted or partially submitted decisions.
- Determine replay safety from Pi events, not argument text. A timeout while
  streaming arguments tied to a known investigation call (`read`, `grep`,
  `find`, `ls`, `bash`) can still qualify. If the starting name or ID is blank
  or absent, correlate later metadata by message-local content index. Only
  fill blanks; never guess from arguments or replace a conflicting identity.
  Require a complete allowlisted call, matching assistant message and matching
  tool results at turn end before permitting replay of that investigation.
  An unidentified tool, broken event
  stream, unfinished assistant text, started submission, pending correction or
  unsettled result cannot. Exit 125 indicates an unsafe or invalid decision,
  not product failure.

If any required review remains incomplete, stop with `infrastructure_failure`.
A new campaign must verify and review again.

### 7.4 Operator diagnostics

Append one structural record per failed specialist batch result to
`.git/factory-audit-failures.jsonl` in the operator checkout, including a
failure routed to an alternate provider. Include task, revision, configured
role and model, elapsed time, exit, issue, field slot, observed correction,
replay classification and routing decision where available. Never include
response values, findings, transcripts, argument text or raw errors. Keep the
file private and out of agent checkouts. Do not consult it for prompts, retry
eligibility or acceptance. Warn on write failure without changing the outcome.

## 8. Verification and runners

Configure the executable full-project command in `.factory/config.toml`.
Replace the boilerplate `scripts/verify.sh` before using it for acceptance;
preflight checks executability, not the strength of the check. Review each
plan command before running it. Task commands and the overall command are
separate obligations.

Tasks without `Runner:` use local verification in a disposable clone. For
external verification, declare a runner in `.factory/environment.toml`:

```toml
schema_version = 1

[[runners]]
name = "device-lab"
transport = "ssh"
ssh_config_alias = "test-device"
working_directory = "/srv/factory-work/my-project"
capabilities = ["physical-controller"]
```

Use `Runner: physical-controller` in the plan. An empty runner list supports
local-only projects. Capability names are explicit. Provide noninteractive SSH
access and `rsync` on the participating machines. SSH configuration is taken
from `.factory/ssh/ssh_config` if present, otherwise from
`~/.local/share/pi2-ssh-runner/ssh_config`. Never commit private keys.

Preflight checks all declared runners. Selection checks available capabilities.
For remote execution, provide a dedicated writable absolute directory. Create a
fresh, private child for each check. Synchronize the verification source into
it via `rsync`, excluding Git metadata, control state and local build output.
Remove only that child after the check. Configure `verification.build_command`
for any required build before verification, both locally and remotely. Local
checks must leave Git clean; ignore generated artifacts in the project.
The runner supports `shell.nix` when a usable `nix-shell` is available.

Capture the real stdout, stderr and exit status. A missing capability prevents
selection; a lost runner or inability to launch verification is not a failed
product assertion. Never silently skip work, substitute another environment or
use SSH reachability as evidence of acceptance.

## 9. Implementation and finalization

Each round starts from a clean bound revision and selects one task:

1. Propose patches and rank available candidates (§4). Try each candidate in
   order in an independent clone. If task verification fails, discard the
   candidate and try the next. Never apply unverified changes to the operator's
   checkout.
2. Check that the source is still clean and at the expected revision. Apply a
   passing patch and commit it. Verify the actual committed result in a fresh
   clone before audit. A task that needs no code change must still pass
   verification and review. Exhausted implementation attempts block the task.
3. Run the complete specialist audit at the verified revision. No blockers
   means no repair. Otherwise use §10. An infrastructure error during a
   required decision is not evidence of completion or a product defect.
4. Checkpoint the ledger separately against the expected clean source
   revision. Record `completed` only after successful verification and a
   complete audit without blockers. Record `blocked` when the task cannot be
   resolved within its budget. Other eligible work can still proceed.

**Finalization is separate from the final numbered task.** Require the
completed ledger and a clean commit. Run the configured overall verification
in a disposable clone, then a fresh independent full-project audit of the same
commit by all required specialists. Do not reuse a per-task audit. Require the
source to remain clean and unchanged. Final blockers yield `findings`; a
failed overall check or incomplete review cannot yield success.

## 10. Bounded repair policy

The normal `[campaign]` policy is `base_repairs = 3`, `max_repairs = 6`.
The base is a positive integer no greater than three or the configured
ceiling. The ceiling cannot exceed six. Set both to zero to disable repairs.
`run --max-repairs N` can lower the hard ceiling, including to zero to disable
repairs, never raise it. Omitting the flag allows the configured policy.

Feed only the current blockers and relevant verification failures into the
repair attempt. Limit changes to those objectives, necessary dependencies and
regression tests. Rank and verify repairs as above, then audit the verified
revision again. An unchanged proposal cannot trigger another draw of the
same review. Failed verification cannot earn progress.

At the current limit, a complete audit on a newly verified source tree may
justify **one** additional cycle. Require a new low in blocker count, or once
per task round a tie at the best count with entirely new problems and
specialist/file areas. Protected references and returning defects disqualify
extensions. A new commit with a previously seen tree is not new progress.
Never bank credit or treat a changed fingerprint as proof of a fix. Unresolved
blockers at the limit leave the task blocked. See
[progress-aware repairs](PROGRESS-AWARE-REPAIRS.md) for details.

Repeated implementation attempts, failed repairs, recurring or non-decreasing
blockers and protected references can escalate strategy within the current
task. Optional `[recovery]` in `.factory/roles.toml` can override `model` and
`provider` for the existing developer approaches. Without a model override,
keep their normal routing. If `planner_prompt` is supplied, an advisory planner
may group the objectives once, subject to `planner_timeout`. It must use known
strategies and cover each objective ID exactly once. If the advice is invalid,
keep all objectives in their original order. This is not a planning revision.
Budgets, requirements, protected paths, dependencies and reviewers stay the
same. A new task starts at the normal tier.

## 11. Restart and Git boundaries

Only the orchestrator stages and commits. Respect hooks. Never run broad
cleanup to recover. If interrupted, inspect the checkout and resolve any
unexpected changes before running `check` and `run` again. The committed plan,
not a prior conversation, determines selection.

`run --resume-task ID` adds one verification-first attempt at the current clean
HEAD. Require an exact match to the **first** selected task or refuse. Do not
switch revisions, reopen blocked tasks or reuse any result. On success, audit
again and repair new blockers normally. On verification failure, pass the
failure to normal development without consuming a developer attempt. Later
rounds always begin with normal implementation.

## 12. Bounds and outcomes

`--rounds` limits task rounds, `--attempts` limits implementation attempts per
task and `--timeout` sets the campaign time budget in seconds. Role deadlines
and repair limits are separate. A budget is a bound, not a target or a pass.

| Campaign result | Meaning |
| --- | --- |
| `success` | All tasks completed, overall command passed and full audit clean on the same clean commit. |
| `findings` | Final blockers or rounds exhausted before completion. |
| `blocked` | Unfinished work cannot proceed or final prerequisites are not met. |
| `failed` | A campaign check such as overall verification failed. |
| `interrupted` | Interruption or campaign timeout. |
| `infrastructure_failure` | A required decision or verification could not be obtained reliably. |

Only a successful `run` exits zero for campaign acceptance. Preflight and
argument errors prevent launch; successful `check` or `plan` is not product
acceptance.

## 13. Operator reference

### 13.1 Commands

From the clean repository root, using the configured branch (example:
`develop`):

```bash
python3 .factory/bin/factory-campaign check
python3 .factory/bin/factory-campaign plan --campaign-id my-project-v1 --branch develop
# Inspect the committed ledger, commands, runner requirements and role choices.
python3 .factory/bin/factory-campaign check
python3 .factory/bin/factory-campaign run --campaign-id my-project-v1 --branch develop --rounds 20
```

`check` starts no models and changes no Git files. It checks prerequisites,
reports the repair policy and previews selection for an existing plan. `plan`
is explicit and separate. `run` requires a valid checkpointed plan. If given,
`--branch` must match the configured branch; it is not a checkout command.

### 13.2 Configuration files

| File | Operator responsibility |
| --- | --- |
| `.factory/config.toml` | Spec, plan, branches, verification and optional build command, Pi-compatible harness and campaign bounds. |
| `.factory/environment.toml` | Remove the sample runner or declare provisioned SSH workspaces and capabilities. |
| `.factory/roles.toml` | Role prompts, model routing, timeouts, judge limits and optional recovery policies. |
| `AGENTS.md` | Project build, testing conventions and operational boundaries. |

### 13.3 Preflight

Require a readable non-placeholder spec, a clean checkout with a commit on
the configured development branch, a usable plan path, reachable declared
runners and an executable configured verification command. A missing plan is
allowed before planning. A mismatched branch or dirty checkout stops launch;
there is no implicit repair of operator files.

### 13.4 Factory validation

```bash
python3 -B -m unittest discover -s .factory/tests
# Optional integration smoke test with Node.js, installed Pi and synthetic loopback SSE
python3 -B .factory/tests/pi_submission_smoke.py /path/to/pi/dist/cli.js
```

The Python control plane uses the 3.11+ standard library. These tests exercise
the factory, not the adopting project's build or acceptance criteria.

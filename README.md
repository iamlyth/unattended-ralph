# Ralph Software Factory — Minimal

Ralph turns a committed product specification into a reviewable plan, then
implements one eligible task at a time. Fresh agents propose competing patches;
the Python orchestrator selects tasks, runs real checks and owns every Git
write. A verified implementation commit is **not** a completed task: independent
review still has to pass.

## Set up an adopting project

You'll need Git, Python 3.11+ (stdlib only), a Pi 1.8-compatible CLI and access
to the models you configure. Use a trusted environment for running project
commands. Disposable clones isolate changes, not arbitrary processes.

1. Write `docs/SPEC.md`, replacing the placeholder. Adapt `AGENTS.md` with your
   build, test and coding conventions.
2. **Replace `scripts/verify.sh`.** The shipped script is a product placeholder
   that exits zero. Configure a meaningful, executable full-project check under
   `[verification].command` in `.factory/config.toml`. Review `build_command`
   for both local and remote builds. Give each task a real `Verification:` command.
3. Set `project.development_branch` and `harness.command` in that file. The
   default harness is `pi2`; a wrapper must support Pi JSON events and load the
   supplied extension. Review the provider/model choices in `.factory/roles.toml`
   and the prompts in `.factory/prompts/`.
4. Replace the example runner in `.factory/environment.toml` or remove **all**
   `[[runners]]` entries for local-only verification. Every declared runner is
   checked at preflight.
5. Remove the example `.factory/artifacts/implementation-plan.md` when starting
   a new project. It is not a bound plan for your specification. Commit the
   setup on your configured development branch (`develop` below).
   Start at the repository root with a clean checkout. Ralph won't switch
   branches, commit unrelated work, reset files or remove untracked changes.

## Check, plan, review, run

```bash
# No agent calls. A missing plan is OK before the first planning pass.
python3 .factory/bin/factory-campaign check

# Create or deliberately refresh the plan. This checkpoints the plan in Git.
python3 .factory/bin/factory-campaign plan --campaign-id my-project-v1 --branch develop

# Review .factory/artifacts/implementation-plan.md, especially executable commands.
python3 .factory/bin/factory-campaign check

# Start implementation separately; run never invokes plan.
python3 .factory/bin/factory-campaign run --campaign-id my-project-v1 \
  --branch develop --rounds 20 --attempts 3
```

`check` runs preflight and previews selection if a plan exists. It doesn't
change Git, run product tests or certify model access. `plan` runs studies and
the planner in an isolated clone. Only a validated ledger comes back. The
orchestrator binds it to the specification path, Git revision and SHA-256 of
the file bytes. If the spec changes, review the change and deliberately replan;
don't patch the digest. `run` requires an existing, matching plan.

## Workflow

```text
plan   preflight -> parallel studies -> planner -> validate, bind, commit plan
check  preflight -> validate existing plan and preview selection (no models)
run    preflight -> load bound plan
                        |
                 select eligible task
                        |
                 parallel proposals <-----------------------------+
                        |                                         |
                 judge ranks patches -> verify in order           |
                        |                                         |
                 commit passing patch -> reverify commit          |
                        |                                         |
                 independent audits -- blockers, repair allowed --+
                        |
                   no blockers -> checkpoint completed -> select again

       exhausted attempts or repairs -> checkpoint blocked -> select again
       no eligible task, unfinished work -> blocked
       all completed -> configured full check -> fresh full audit -> outcome
```

Ralph uses disposable independent clones for planning, each developer proposal,
candidate checks, committed verification and each audit. No linked worktrees.
Rejected proposals never need to be undone in the operator's checkout.
The final check and full-project review must pass on the same clean commit.
An incomplete required review is an infrastructure failure, not a clean audit.
Only `success` means the campaign passed. Budget exhaustion is not success.
Release, tagging and promotion to `main` remain manual.

## Roles and model selection

| Role | Shipped responsibilities |
| --- | --- |
| Studies | Review the spec, architecture, bugs and quality in parallel, plus discovered subsystems unless paths are explicitly configured. |
| Planner | Turn study reports into bounded, ordered tasks with dependencies and acceptance criteria. |
| Developers | Independently solve the **same** task: `approach-a` minimal and direct, `approach-b` defensive, `approach-c` refactor and reuse. Build and test; never commit. |
| Integration judge | Rank all available patch IDs, best first. If the set is too large, assess every part before ranking; never rank truncated patches. |
| Auditors | Independently inspect the verified revision. Only exact duplicate blockers are combined by priority. Distinct defects on one file still count. |

Default specialist priority, highest first: security, functional,
spec-compliance, compatibility, efficiency, readability, simplifier, linting.
Every configured specialist must complete. Repair prompts carry the current
objectives, not raw review history. Keep operator logs outside agent checkouts.

Set `model`, `provider` and `timeout` per study, developer or auditor in
`.factory/roles.toml`. `planning.planner_model` selects the planner;
`implementation.integration_model`, `integration_provider` and
`integration_timeout` configure the judge. `plan` and `run` accept `--provider`
and `--model` as defaults, not forced replacements for role overrides.

The judge, auditors and optional recovery planner submit decisions through
Pi's `factory_submit` tool with role-specific JSON arguments. Printed answers
don't count. A correctable format error gets one correction turn in the same
process and timeout. Initial findings and corrections use the same path,
severity and single-line problem constraints. Python independently validates
the whole report even if the provider ignores the schema. Only invalid fields
are requested again when they can be identified safely.

This is separate from process recovery:

- An eligible transient transport error can get one same-provider retry after
  two seconds within the original deadline.
- For auditors only, optional `[audit].timeout_fallback` can instead route a
  pre-submission timeout or unexplained exit 1 to a different provider with its
  own timeout. Leave the example commented to disable switching. A specialist
  gets **one** recovery process per audit, never a retry then a switch.
- No replay of partial or ambiguous decisions, incomplete reviews, or access,
  authentication or billing failures. See the [protocol and failure rules](docs/FACTORY-LOOP-SPEC.md#7-pi-submissions-and-recovery).

If a tool name or ID arrives late, Ralph waits for the completed call, assistant
message and turn results to agree before treating it as investigation. A timeout
before that confirmation still stops recovery.

### Investigating a stopped audit

From the operator checkout, inspect recent failed specialist results:

```bash
tail -n 8 .git/factory-audit-failures.jsonl
```

Match `task` and `revision` to your run. For example, `issue: path`,
`field: finding_2_path` and `correction_attempted: true` mean the second
finding's location still failed validation. `null` means unavailable or
inapplicable. `terminal_peer` means another required specialist could not
recover. `provider_switch` records the decision to switch, not a successful
fallback. Elapsed time includes any same-provider retry.

The private file is created on the first failed specialist batch result. It
contains no findings, tool arguments, transcripts or provider error text.
It is not copied into disposable clones, consulted by Ralph, or used as
acceptance evidence. Keep it out of prompts and version control. Rotate or
remove it while idle if needed. A logging warning doesn't change the verdict.

## Repairs and interrupted runs

The repair policy allows three base repairs and at most six total per task round. A complete audit
of a newly verified tree at the current limit can earn **one** more cycle for
qualifying progress, not a fresh budget. Omit `--max-repairs` to use the
configured policy; `--max-repairs 3` caps it at three and `0` disables repairs.
Optional `[recovery]` in `.factory/roles.toml` can switch the existing developers
to a recovery model and request advisory grouping of the current objectives.
It cannot change the plan or relax checks. See [progress-aware repairs](docs/PROGRESS-AWARE-REPAIRS.md).

After interruption, inspect the checkout, resolve unexpected changes yourself,
then run `check` and `run` again. Git and the plan determine what remains.
Don't regenerate the plan on every restart. If a patch was already committed
but its audit was interrupted, try that clean HEAD first:

```bash
# Example: check reports task 4 as the next eligible task.
python3 .factory/bin/factory-campaign run --campaign-id my-project-v1 \
  --branch develop --resume-task 4
```

The ID must match the first selection. This neither reopens blocked tasks nor
checks out an old commit. Passing fresh verification leads to fresh audits;
failing verification leaves the full developer attempt budget. Later rounds
start normally.

## Optional SSH runners

Declare capabilities in `.factory/environment.toml`, for example:

```toml
schema_version = 1

[[runners]]
name = "device-lab"
transport = "ssh"
ssh_config_alias = "test-device"
working_directory = "/srv/factory-work/my-project"
capabilities = ["physical-controller"]
```

Use `Runner: physical-controller` on tasks that require that capability.
Configure noninteractive SSH and `rsync`; keep keys out of Git. The harness
looks for `.factory/ssh/ssh_config` then `~/.local/share/pi2-ssh-runner/ssh_config`.
Provide a dedicated writable absolute directory. Each check uses a new child
workspace for `rsync`, build and verification, then removes only that child.
Missing capabilities never become a local pass. SSH reachability alone does
not verify a task.

## Test the factory

```bash
python3 -B -m unittest discover -s .factory/tests
# Optional: Node.js, installed Pi 1.8 CLI and synthetic loopback provider
python3 -B .factory/tests/pi_submission_smoke.py /path/to/pi/dist/cli.js
```

These check the control plane, not your product. See the
[factory loop specification](docs/FACTORY-LOOP-SPEC.md) for plan syntax,
verification rules, failure handling and configuration.

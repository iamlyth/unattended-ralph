# Factory Operational Guide

## Authority and scope

- `docs/SPEC.md` (`project.spec` in `.factory/config.toml`) is the product
  specification. Never edit it during implementation.
- `.factory/artifacts/implementation-plan.md` is the only task ledger. The
  planner creates or revises tasks during `plan`. Implement only the selected
  task; report unrelated work for a future revision, not a second task queue.
- Use the current role prompt, task, code and tests. Do not read control state,
  prior sessions, operator logs or raw audit history. Keep diagnostics outside
  agent checkouts. Never rely on another role's claim that tests passed.
- Follow [the loop specification](docs/FACTORY-LOOP-SPEC.md). Adapt this guide
  with project build instructions and code conventions before adoption.

## Build and test

The control plane is Python 3.11+ stdlib under `.factory/loop/`. Search for
existing behavior and reuse the relevant implementation before adding code.

```bash
python3 -B -m unittest discover -s .factory/tests
# Optional: installed Pi 1.8, Node.js and a synthetic loopback provider
python3 -B .factory/tests/pi_submission_smoke.py /path/to/pi/dist/cli.js
```

These are factory tests, not product acceptance. `scripts/verify.sh` is a
placeholder. The adopting project must supply real checks and configure
`[verification].command` before a product campaign. Run the selected task's
`Verification:` command. A required `Runner:` capability means verification on
that runner, not a local substitute. Report unavailable checks and failures
honestly. Never weaken assertions, remove tests, hide failures or add bypasses.

## Operator commands

From a clean, committed checkout on the configured development branch:

```bash
python3 .factory/bin/factory-campaign check
python3 .factory/bin/factory-campaign plan --campaign-id my-project-v1 --branch develop
# Review the checkpointed plan and its verification commands before running.
python3 .factory/bin/factory-campaign check
python3 .factory/bin/factory-campaign run --campaign-id my-project-v1 --branch develop --rounds 20
```

`check` starts no models. `plan` binds the ledger to the spec revision and
SHA-256; `run` requires that binding. After interruption, inspect the checkout
and rerun `check`, not automatic replanning. If an implementation was committed
before review stopped, `run --resume-task ID` with the usual campaign arguments
can verify HEAD first. The ID must match the first selection. Verification and
review always run afresh.

## Role and Git boundaries

- The orchestrator alone writes Git. Roles must not stage, commit, change
  branches, clean, reset, create worktrees or bypass hooks. Promotion is manual.
- Planning, proposals, verification and independent reviews use disposable
  clones. Stay in the assigned checkout. Developers edit and test there;
  never change protected factory inputs. Only the orchestrator applies a
  verified patch and checkpoints ledger status separately.
- Studies and auditors are read-only. Auditors check actual behavior, coverage,
  skipped tests and misleading verification. Submit all findings; report an
  incomplete review as incomplete. Don't write reports to the checkout.
- Where required, call `factory_submit` with the role's JSON arguments, not
  printed prose. Correct only requested fields in the single correction turn.
  The harness controls retries and optional auditor failover.
- Repairs address current blockers, necessary dependencies and regressions.
  Optional `[recovery]` in `.factory/roles.toml` does not change acceptance.
  [Progress-aware repairs](docs/PROGRESS-AWARE-REPAIRS.md) allow three base
  cycles and at most six total, subject to tighter configured or CLI limits.
- Passing task checks is not campaign success. All tasks must complete, then
  the configured overall verification and an independent full audit must pass
  on the same clean commit. No budget ceiling counts as success.

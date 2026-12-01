# Automatic Run Dispatch Local Acceptance

Date: 2026-09-03

## Accepted scope

- `POST /api/orchestration/v1/work-runs/{run_id}/dispatch` lets an operator ask the
  Server to dispatch a bounded batch of ready Steps without supplying Agent Profile,
  Worker, Session, Runtime, generation, Attempt, or Lease identities.
- Dispatch is permitted only for an active Work Run with a persisted `running` Run
  Control. The request CASes both Run and control versions; paused, cancelled, stale,
  foreign-Space, and feature-disabled requests fail closed.
- Ready Steps come from the deterministic DAG projection and preserve
  `sequence_hint + step_id` ordering. `max_steps` bounds each evaluation while the
  response separately reports total ready, evaluated, and dispatched counts.
- Step kind deterministically supplies the default role chain: plan/research to
  Planner, implement/release/custom to Implementer, test to Verifier, and review to
  Reviewer.
- Agent Profile selection reuses the existing authorization, capability, cost, load,
  capacity, Worker reachability, and stable tie-break explanation. Dispatch then
  resolves an exact active Workspace binding, provider-compatible Session, Runtime,
  and current generation. A higher-scored profile without a usable Runtime is skipped
  in favor of the next complete candidate.
- The selected identity is passed through the existing fenced Lease acquisition path,
  which atomically creates the Job, `AgentTaskExecution`, and immutable
  `WorkExecutionLink`. The link records `automatic_dispatch`; no client-generated
  handoff prompt or copied Session ID is involved.
- Ineligible Steps remain unchanged and return bounded reason codes suitable for
  Needs Attention. A dispatch can therefore report `idle`, `blocked`, `partial`, or
  `dispatched` without inventing an execution.
- Exact mutation replay returns the original allocation result. Two concurrent copies
  of the same dispatch mutation converge to one Lease, Job, Execution, and Attempt.
  Receipt recovery occurs after rollback for service and database contention.
- Automatic replacement Attempts are intentionally not fabricated: a ready Step with
  prior Attempt history reports `retry_requires_handoff`. Retry policy and exact
  Handoff selection remain the next orchestration slice.
- Matching Python and TypeScript `orchestration.run-dispatch.v1` models expose the
  chosen Agent/Worker/Runtime generation and Lease identity, while omitting local
  paths, credentials, prompts, checkpoint bodies, and Handoff bodies.

## Verification

- Dispatch, Run Control, Lease, Agent Pool, Work Graph Run/projection, API, and shared
  protocol selection: `70 passed`.
- Full API regression: `1165 passed, 13 skipped`.
- Web TypeScript and production build passed after the additive protocol change.
- `git diff --check` passed apart from Windows line-ending notices.

## Explicitly not accepted yet

- Automatic retry/Handoff selection, timeout materialization, budget enforcement, and
  recurring coordinator wakeups remain separate slices.
- Fresh PostgreSQL dispatch contention was not run because no disposable
  `AGENTHUB_TEST_POSTGRES_URL` is configured in this worktree. SQLite same-mutation
  contention is covered locally.
- This is local engineering evidence, not production migration, canary, restored
  snapshot, signed artifact, or real-device acceptance evidence.

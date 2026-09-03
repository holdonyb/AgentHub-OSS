# Run Control Local Acceptance

Date: 2026-09-03

## Accepted scope

- Scheduling state is persisted in a dedicated tenant-scoped `WorkRunControl`
  instead of overloading the immutable Work Graph lifecycle. Its states are
  `running`, `paused`, and `cancelled`, with an independent monotonic version and
  audited transition reason.
- Starting, pausing, resuming, and cancelling a Run use versioned mutation
  envelopes and durable receipts. Exact retries return the original result;
  mutation reuse, stale Run/control versions, duplicate start, and illegal state
  transitions fail closed.
- Concurrent receipt recovery is checked both before and after the relevant row
  lock. Integrity failures during insert, receipt creation, audit creation, or
  commit roll back before exact receipt replay is attempted.
- Pause is non-destructive: an already issued Lease and its queued/running
  Job/Execution continue, while any new Attempt is rejected with
  `ORCHESTRATION_RUN_PAUSED`. Resume re-enables acquisition without changing Work
  or Attempt identity.
- Cancel atomically terminates the active Work Run, all unfinished Steps, active
  Leases, queued/running Jobs, linked Executions, the Work task-head projection,
  and the compatible legacy `AgentTask` projection. Replaying the cancel mutation
  does not increment any version a second time.
- Viewer reads and operator mutations are exposed under
  `/api/orchestration/v1/work-runs/{run_id}`. Every lookup and downstream update is
  scoped by Space; a user who belongs to another Space receives a not-found result
  without the foreign control identity.
- Matching Python and TypeScript `orchestration.run-control.v1` response models are
  additive. The API exposes scheduling state and timestamps without Lease tokens,
  local paths, credentials, prompts, checkpoint bodies, or Handoff bodies.
- Alembic revision `0016_work_run_controls_v1` supports fresh creation, exact ORM
  bootstrap adoption, incompatible-shape refusal, empty rollback, and refusal to
  destroy populated scheduling history.

## Verification

- Run Control service, API, and protocol regression: `42 passed`.
- Full API regression: `1153 passed, 13 skipped`.
- Run Control, Lease, Agent Pool, Runtime Fabric, Work Graph, Workspace Graph,
  Workspace Snapshot, and bootstrap migration selection passed after excluding the
  two orchestration-owned `work_*` tables from the frozen Work Graph table set:
  `80 passed, 2 skipped` (the skipped cases require PostgreSQL).
- Web TypeScript and production build passed after the additive protocol change.
- `git diff --check` passed apart from Windows line-ending notices.

## Explicitly not accepted yet

- Automatic ready-Step assignment/dispatch, retry policy, budgets, and timeout
  enforcement remain separate orchestration slices.
- Pause does not interrupt a running provider process by design. Cancel records and
  fences Server-side execution truth; provider-specific termination confirmation
  remains Runtime Fabric responsibility.
- Fresh PostgreSQL Run Control contention was not run because no disposable
  `AGENTHUB_TEST_POSTGRES_URL` is configured in this worktree.
- This is local engineering evidence, not production migration, canary, restored
  snapshot, signed artifact, or real-device acceptance evidence.

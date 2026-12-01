# Run Readiness Local Acceptance

Date: 2026-09-03

## Accepted scope

- A pure deterministic evaluator projects every frozen Run Step as `ready`,
  `waiting`, `in_progress`, `terminal`, or `blocked`. Step ordering is stable by
  `sequence_hint` and Step identity.
- A Step is ready only when its Run is active and every prerequisite Step has
  succeeded. Incomplete prerequisites remain visible as waiting; a failed or
  cancelled prerequisite blocks the dependent Step with the exact blocking Step
  identities.
- Lease acquisition now evaluates the complete Run DAG in the same transaction and
  rejects dependency violations with `STEP_LEASE_DEPENDENCIES_NOT_READY`. The
  existing Step version, Attempt, authorization, capability, Worker, Runtime,
  Workspace, capacity, and Handoff fences remain in force.
- A queued Step is considered in progress while it has either an unexpired active
  Lease or a linked queued/running Job. It becomes recovery-ready only when neither
  exists; the read model marks this case as `orphaned_queue_recovery`.
- Manual reassignment remains atomic: after the source Lease and Job are revoked,
  the queued Step is recovery-ready for the successor Attempt without weakening DAG
  dependency checks.
- `GET /api/orchestration/v1/work-runs/{run_id}/readiness` returns the Server-owned
  projection with Run/Step versions, ready Step identities, stable reason codes, and
  blocking Step identities. Tenant filtering occurs before graph evaluation.
- Matching Python and TypeScript protocol models are additive. The response exposes
  no local Workspace path, credential, prompt, Handoff body, or checkpoint body.

## Verification

- Pure readiness, Lease service, protocol, Agent Pool/API, Work Graph Run/projection,
  and legacy control-plane regression: `127 passed`.
- Web TypeScript and production build passed after the additive TypeScript protocol.
- `git diff --check` passed apart from Windows line-ending notices.

## Explicitly not accepted yet

- Run start/pause/resume/cancel commands, automatic assignment/dispatch, retry
  policy, budgets, and timeouts remain separate orchestration slices.
- Fresh PostgreSQL scheduling contention was not run because no disposable
  `AGENTHUB_TEST_POSTGRES_URL` is configured in this worktree.
- This is local engineering evidence, not production migration, canary, restored
  snapshot, signed artifact, or real-device acceptance evidence.

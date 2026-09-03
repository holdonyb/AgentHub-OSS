# Work Step Dispatch Local Acceptance

Date: 2026-09-03

## Accepted scope

- Work Step lease acquisition now creates the existing `session_input` Job,
  `AgentTaskExecution`, and immutable `WorkExecutionLink` in the same database
  transaction. A missing or ambiguous Workspace binding, missing compatible Session,
  or any downstream insert failure rolls the whole acquisition back.
- The private Job payload carries a versioned `orchestration.work-execution.v1`
  envelope that binds the Work Run, Step Attempt, lease epoch, Agent Profile,
  Runtime generation, and optional Handoff digest. It carries no credential or secret.
- The generated Work Contract prompt contains the frozen Work goal, current Step and
  role, acceptance criteria, continuity reference, and checkpoint/Evidence obligation.
- Worker claim and terminal callbacks validate the Job envelope against the Lease,
  Execution Link, AgentTaskExecution, Session, Profile authorization, Worker, active
  Runtime generation, and accepted Handoff identity. Legacy Jobs without a Work
  envelope keep their existing behavior.
- Runtime replacement, revoked personal Agent grants, malformed/cross-boundary
  identity, expired or revoked leases, and stale generations fail closed. The Job and
  Execution become failed, the Lease is revoked, the current Step is blocked, the
  Session exposes failure, and an audit event records the stable reason code.
- Successful and failed Worker callbacks release the Lease exactly once. Work Jobs do
  not enter the Workspace Snapshot retry path, and duplicate terminal callbacks cannot
  create a second effective transition.
- Atomic manual reassignment cancels the superseded Job and AgentTaskExecution before
  queuing the replacement Attempt. A late completion from the old Attempt is rejected,
  while the replacement can be claimed immediately from the same Session.
- Acquisition contention has stable mutation replay and duplicate-Attempt mappings,
  with database unique constraints remaining the final split-brain fence.
- Python and TypeScript lease protocols expose nullable Job, Execution, Execution Link,
  and Session identities. Receipts written before these additive fields remain
  replayable.

## Verification

- Lease, Agent Pool/API, protocol, and legacy control-plane selection:
  `104 passed`.
- Full API suite: `1134 passed, 13 skipped`.
- Python compile check passed for API and shared protocol packages.
- Web TypeScript and production build passed after the additive protocol change.
- `git diff --check` passed apart from existing Windows line-ending notices.

## Explicitly not accepted yet

- Fresh PostgreSQL lease contention was not run because no disposable
  `AGENTHUB_TEST_POSTGRES_URL` is configured in this worktree.
- Ready-Step DAG evaluation, automated scheduling, budgets, timeouts, Run controls,
  and retry policy remain separate orchestration slices.
- Canvas assignment explanation, impact preview, and manual reassignment UI remain.
- This is local engineering evidence, not production migration, canary, restored
  snapshot, signed artifact, or real-device acceptance evidence.

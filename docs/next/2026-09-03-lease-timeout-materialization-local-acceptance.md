# Lease Timeout Materialization Local Acceptance

Date: 2026-09-03

## Accepted scope

- An expired active Work Step Lease is materialized under the Step and Lease row
  locks before Run readiness, automatic dispatch, direct acquisition, reassignment,
  revocation, lease listing, Worker claim, or Worker completion can treat it as live.
- Materialization atomically marks the Lease `expired`, fails only its unfinished
  Job and Execution, blocks the non-terminal Step with `lease_expired`, and updates
  the current Work head, attention state, legacy task projection, and diagnostic
  Session state.
- One bounded `orchestration.step_lease.expired` audit event records Run, Step,
  Attempt, and Job identities. Repeated reads do not increment versions, rewrite
  timestamps, or duplicate the event.
- Run-wide materialization processes affected Step identities in deterministic order.
  A readiness read commits the recovered canonical state before returning it.
- Automatic dispatch first materializes expired Attempts, then reports
  `retry_requires_handoff`; it does not fabricate a replacement Attempt or reuse a
  stale Runtime generation.
- A Worker completion received after Lease expiry fails closed with
  `STEP_LEASE_INACTIVE`. Its result cannot overwrite the blocked Step or the expired
  Lease, while the immutable execution link remains available for diagnosis.
- Terminal Jobs and Executions are not overwritten merely because an inconsistent
  active Lease later reaches its expiry time.

## Verification

- Work Step Lease and Agent Pool API regression: `51 passed`.
- Full API regression: `1168 passed, 13 skipped`.
- Dedicated timeout tests cover readiness materialization, repeated reads, dispatch
  ordering, Work/legacy projection, audit, and late Worker completion.
- Python compile check and `git diff --check` passed apart from Windows line-ending
  notices.

## Explicitly not accepted yet

- Automatic acknowledged-Handoff retry and budget enforcement remain separate
  orchestration slices.
- Fresh PostgreSQL lock-contention verification was not run because no disposable
  `AGENTHUB_TEST_POSTGRES_URL` is configured in this worktree.
- This is local engineering evidence, not production migration, restored-snapshot,
  canary, or Worker fault-injection acceptance evidence.

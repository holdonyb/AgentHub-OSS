# Acknowledged Handoff Retry Local Acceptance

Date: 2026-09-03

## Accepted scope

- Automatic Run dispatch may create Attempt N+1 only from the latest terminal
  Attempt and an immutable Handoff bound to that Attempt's Execution Link and
  resulting Step version.
- The receiver must have accepted the exact Handoff envelope digest using the same
  Worker, provider, Runtime identity, and current Runtime generation selected by the
  deterministic Agent assignment.
- A timeout- or fencing-induced blocked revision is recoverable only when the source
  Lease is `expired` or `revoked`, the Step carries the same terminal reason, and the
  current Step version is exactly one revision after the source Lease's resulting
  version. Unrelated Step edits cannot reuse an older Handoff.
- The replacement Lease increments Attempt number and Lease epoch, records the
  acknowledged Handoff identity and digest, and creates an immutable Execution Link
  with `automatic_retry` and the prior Execution Link as its predecessor.
- An absent, rejected, digest-mismatched, wrong-receiver, or stale-generation ACK
  leaves the Step blocked with `retry_requires_handoff`; no replacement Lease, Job,
  Execution, or Attempt is created.
- Exact dispatch mutation replay returns the original replacement allocation and
  does not create a second replacement Attempt.
- Manual reassignment retains its existing version contract. The bounded recovery
  exception applies only to a terminal Attempt whose materialized blocked revision
  exactly matches its Lease terminal reason.

## Verification

- Dispatch, Handoff retry, Work Step Lease, Agent Pool API, and protocol regression:
  `58 passed`.
- Full API regression: `1170 passed, 13 skipped`.
- Dedicated tests cover successful timeout recovery, exact mutation replay, immutable
  predecessor linkage, and stale Runtime generation rejection.
- Python compile check and `git diff --check` passed apart from Windows line-ending
  notices.

## Explicitly not accepted yet

- Budget modeling and fail-closed budget enforcement remain the next orchestration
  slice.
- Fresh PostgreSQL contention verification was not run because no disposable
  `AGENTHUB_TEST_POSTGRES_URL` is configured in this worktree.
- This is local engineering evidence, not production migration, restored-snapshot,
  canary, or Worker fault-injection acceptance evidence.

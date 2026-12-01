# Work Step Lease Local Acceptance

Date: 2026-09-03

## Accepted scope

- Added tenant-scoped `WorkStepLease` rows above Runtime Fabric writer leases. A
  lease immutably binds one Work Step Attempt to an Agent Profile, Worker, active
  Runtime generation, role, lease epoch, and optional acknowledged Handoff.
- Added additive migration `0015_work_step_leases_v1` with exact schema adoption,
  SQLite exclusive and PostgreSQL access-exclusive downgrade fencing, safe empty
  downgrade, and refusal to destroy populated lease history.
- Added idempotent, versioned acquire, list, revoke, and atomic manual reassign
  APIs under the default-off orchestration flags.
- Acquisition fails closed for stale Step versions, duplicate attempts, unavailable
  profiles or Workers, capability or role mismatch, Profile capacity, revoked or
  expired personal grants, wrong Worker, stale Runtime generation, invalid TTL, and
  foreign-Space identities.
- Successor Attempts require a Handoff whose digest, source Attempt, Step version,
  role, capability set, authority policy, and exact receiver provider/Worker/Runtime
  acknowledgement all match.
- Public Python and TypeScript protocols expose lease state and fencing identity but
  no Runtime Fabric writer token, provider credential, local secret, Handoff body, or
  checkpoint body.

## Verification

- Dedicated lease service: `10 passed`.
- Orchestration API and Agent Pool regression: `18 passed`.
- Lease migration plus bootstrap: `7 passed`.
- Complete migration selection: `78 passed, 2 skipped`.
- Shared Python protocol: `4 passed` with existing Work Graph protocol coverage.
- Full API: `1125 passed, 13 skipped`.
- Web TypeScript and production build passed after the additive TypeScript protocol.
- `git diff --check` passed.

## Explicitly not accepted yet

- Lease acquisition does not yet create the existing Job, AgentTaskExecution, and
  immutable WorkExecutionLink in the same transaction.
- Worker claim/completion does not yet require and validate the Work Step lease
  epoch in addition to the existing Runtime Fabric fencing.
- Ready-step dependency evaluation, budgets, timeouts, pause/resume/cancel Run
  commands, and automated retry remain.
- Canvas assignment explanation and manual reassign UI remain; the current Web
  Canvas is still a read-only Work Graph surface.
- Fresh PostgreSQL lease contention has not been run in this worktree because no
  disposable PostgreSQL DSN is configured.

# Run Budget Local Acceptance

Date: 2026-09-03

## Accepted scope

- Every newly started Run Control freezes a bounded Attempt limit and normalized
  cost-unit limit. When the caller omits limits, the Server derives a conservative
  Attempt allowance from frozen Run topology and caps each possible Attempt at the
  maximum AgentProfile cost priority.
- Cost units are deterministic scheduling units based on the selected AgentProfile's
  `cost_priority`; they are not presented as measured provider currency or token
  usage. Each Lease stores its reserved units immutably so later profile edits cannot
  rewrite history.
- Lease acquisition atomically reserves one Attempt and the selected Agent's cost
  units before creating the Job, Execution, or immutable Execution Link. PostgreSQL
  row locking and a conditional SQL update share the same fail-closed boundary;
  SQLite concurrent writers cannot oversubscribe the last available Attempt.
- Budget reservations are not refunded after timeout, cancellation, failure, or
  reassignment. This prevents retry storms from recycling the same allowance.
- Automatic dispatch evaluates the remaining budget before assignment. An exhausted
  Run returns `budget_exhausted` as an explainable unassigned decision and creates no
  Lease, Job, Execution, or Attempt.
- Direct and manual Lease acquisition revalidate the same persisted counters and fail
  with `STEP_LEASE_BUDGET_EXCEEDED`; the API transaction rolls back any partial state.
- An authorized user can change limits only through a versioned, idempotent budget
  mutation. New limits cannot fall below reserved use. The mutation records bounded
  policy, counters, reason, actor, control version, and budget revision in audit.
- Migration `0017_run_budget_v1` adds the ledger fields, backfills existing Lease cost
  units from their Agent Profiles, reconstructs Run counters, recognizes an exact
  create-all bootstrap schema, rejects partial drift, and refuses destructive
  downgrade once budget data is materialized.
- Mission Control shows Attempts and cost-unit consumption, highlights exhausted
  budgets, explains the gate in product language, and requires an explicit modal
  preview before applying new limits. The responsive control bar wraps metrics and
  keeps 44px mobile actions.

## Verification

- Budget/Lease/Agent Pool API/protocol selection: `61 passed`.
- Complete SQLite migration selection: `84 passed, 2 skipped`.
- Full API regression: `1178 passed, 13 skipped`.
- Full Web regression: `258 passed`.
- Web TypeScript and production build passed with the existing chunk-size warning.
- Python compile check and `git diff --check` passed apart from Windows line-ending
  notices.

## Explicitly not accepted yet

- Provider-reported actual token, currency, or wall-clock consumption is not yet a
  structured Runtime event. This slice budgets dispatch reservations, not invoices.
- Fresh PostgreSQL migration and contention verification was not run because no
  disposable `AGENTHUB_TEST_POSTGRES_URL` is configured in this worktree.
- Recurring coordinator wakeups and the three-provider golden path remain later
  orchestration/runtime slices.
- This is local engineering evidence, not production migration, restored-snapshot,
  canary, signed-artifact, or real-device acceptance evidence.

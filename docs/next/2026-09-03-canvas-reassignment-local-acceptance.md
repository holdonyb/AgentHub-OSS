# Canvas Reassignment Local Acceptance

Date: 2026-09-03

## Accepted scope

- The Work Canvas Inspector now shows the active Step lease as an operational
  identity rather than a generic Agent label: Agent Profile, Worker, Runtime
  generation, Attempt, and lease epoch are visible together.
- A tenant-scoped read endpoint computes a versioned reassignment preview on the
  Server. The Web client does not invent a Worker, Runtime, generation, Handoff, or
  score from browser state.
- Candidate explanations use the deterministic Agent Pool policy and include
  authorization scope, role/capability checks, live capacity, Worker reachability,
  Workspace binding, compatible active Runtime, and exact accepted Handoff receipt.
  Active capacity excludes the source lease that the reassignment will replace.
- Accepted Handoff receipts are loaded in one bounded query. The public preview
  includes only identifiers, digest, score, and reason codes; it does not expose a
  local Workspace path, checkpoint body, Handoff body, credential, or secret.
- The impact preview explicitly states that reassignment cancels the current
  Attempt, creates a successor Attempt, preserves Work/Step identity and history,
  and uses the Handoff acknowledged by the target Runtime.
- Confirmation submits the exact source lease and Step versions plus the Profile,
  Worker, Runtime generation, Handoff, and digest frozen by the preview. Existing
  server-side CAS, generation, authorization, and Handoff validation remains the
  final fail-closed authority.
- Feature negotiation has distinct read and write behavior. With orchestration
  disabled, Assignment is absent; with read-only orchestration, identities and
  explanations remain visible while all reassignment controls are disabled.
- Cross-Space preview attempts return the same `STEP_LEASE_NOT_FOUND` response as a
  missing lease and disclose no source Worker identity.
- Settings reads now use the current FastAPI application's immutable Settings
  instance. Separate test/application instances cannot leak a cached feature-flag
  view into each other.

## Verification

- Lease, Agent Pool/API, orchestration protocol, and legacy control-plane selection:
  `108 passed`.
- Full API suite: `1136 passed, 13 skipped`.
- Focused Work OS hook and shell tests after the final fail-closed client guard:
  `11 passed`.
- Full Web suite: `249 passed`.
- Web TypeScript and production build passed.
- `git diff --check` passed apart from Windows line-ending notices.

## Explicitly not accepted yet

- Fresh PostgreSQL orchestration contention was not run because no disposable
  `AGENTHUB_TEST_POSTGRES_URL` is configured in this worktree.
- Ready-Step DAG evaluation, automatic dispatch, Run pause/resume/cancel, budgets,
  timeouts, and retry policy remain separate orchestration slices.
- Browser screenshot automation was unavailable in the current local runtime, so
  desktop and narrow-width visual acceptance still requires an interactive browser
  pass. Component accessibility queries, responsive tests, the full Web suite, and
  the production build are green.
- This is local engineering evidence, not production migration, canary, restored
  snapshot, signed artifact, or real-device acceptance evidence.

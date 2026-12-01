# Agent Pool Control Plane Local Acceptance

Date: 2026-09-01

## Accepted scope

- Added default-off `orchestration_v1_api_enabled` and independently gated write flag.
- Added tenant-scoped `AgentProfile`, `AgentGrant`, and `ProjectGrant` models and
  additive Alembic revision `0014_agent_pool_v1`.
- Added versioned admin/read APIs with `mutation_id`, `expected_version`, shared
  durable mutation receipts, stable conflict codes, and audit events.
- Added deterministic assignment explanations for authorization scope, role,
  capabilities, Worker reachability, capacity, provider preference, cost priority,
  and stable tie-breaking.
- Personal profiles are visible and mutable only by their owner until explicitly
  granted. A same-Space operator cannot discover or grant another user's private
  profile.
- Orchestration request validation never echoes rejected plaintext fields. No
  credential or secret field exists in Agent Pool persistence or response models.
- Existing users can accept an invitation to a second Space. Space selection is
  persisted, Space list/switch APIs are available, and `X-AgentHub-Space` remains an
  explicit compatibility override.
- Empty downgrade takes an exclusive maintenance fence on SQLite/PostgreSQL and
  refuses to destroy populated Agent Pool tables.

## Verification

- Full API run before the final expected-feature assertion update:
  `1106 passed, 13 skipped, 1 failed`; the only failure was the old exact settings
  feature map. After adding the two default-false orchestration flags to that
  assertion, the failed test passed.
- Focused Agent Pool, tenancy, config, migration, and settings regression after the
  privacy correction: `28 passed`.
- Complete migration selection before the downgrade fence correction:
  `68 passed, 6 skipped, 1 failed`; the failure demonstrated a concurrent write
  window during 0014 downgrade. The corrected failing test plus all 0014 migration
  tests then passed `4 passed`.
- Shared client core: `11 passed`.
- Web TypeScript and production build passed.
- `git diff --check` passed.

## Explicitly not accepted yet

- `WorkStepLease`, ready-step DAG evaluation, Job/Execution creation, and automatic
  dispatch are not implemented.
- Project member-management mutations and ProjectGrant enforcement on existing Work
  APIs remain.
- Agent Pool Web administration and Canvas reassign mutation remain.
- Claude Code and OpenCode structured Runtime Adapter conformance remain.

The next slice is a fenced `WorkStepLease` acquired only against an existing active
Runtime generation and authorized profile. It must reject revoked/expired grants,
wrong Worker or generation, stale Step versions, duplicate attempts, and unacknowledged
Handoff digests before any automatic Job creation is added.

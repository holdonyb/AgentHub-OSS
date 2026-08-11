# Runtime Fabric P1 Implementation Plan

> **Approval gate:** Execute this plan only after ADR-0001 Decisions 1–7 are reviewed and accepted. Production migration/deployment is out of scope until the P0 gates are green.

**Goal:** Add a generation-fenced, append-only Runtime Fabric event authority with a
deterministic projection while preserving AgentHub 1.0 workers, clients, IDs, and
snapshot behavior.

**Architecture:** Add a pure field-level reducer, additive runtime tables, one
domain service shared by private/relay endpoints, a negotiated worker outbox, and a
Codex structured-event adapter. Run shadow-only first; the existing session surface
remains the compatibility projection and rollback path.

**Tech stack:** FastAPI, Pydantic, SQLAlchemy/Alembic, SQLite/PostgreSQL-compatible
DDL, Python worker runtime/httpx, pytest, Vitest/Jest clients.

---

## Task 1: Lock the reducer contract with failing tests

**Files:**

- Create: `apps/api/app/core/runtime_fabric.py`
- Create: `apps/api/tests/test_runtime_fabric_reducer.py`

Write table-driven failing tests for every ADR precedence pair, generation fence,
producer epoch, duplicate, gap, cancellation, permission, timeline, expiry, and
revision invariant. Implement only pure immutable reducer/value objects; no DB or
router dependency.

Run:

```powershell
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_runtime_fabric_reducer.py -q
```

Expected: fail before implementation, then pass with the smallest reducer that
matches the ADR. Re-run with mutation/negative cases so removing a precedence rule
causes a test failure.

## Task 2: Add additive models and migration

**Files:**

- Modify: `apps/api/app/models.py`
- Create: `apps/api/alembic/versions/0009_runtime_fabric_v1.py`
- Modify: `apps/api/tests/test_alembic_bootstrap.py`
- Create: `apps/api/tests/test_runtime_fabric_migration.py`

Add conversation, runtime instance, accepted event, projection, ingest cursor,
capability, and writer-lease tables with space-scoped foreign keys/indexes and the
ADR uniqueness rules. Do not alter/drop current session/timeline constraints in
this migration. Prove fresh and already-versioned upgrade, repeatability, index
names, uniqueness, and rollback behavior on disposable databases.

Use the exact table/index/timestamp contract in
`docs/next/2026-08-12-p1-runtime-fabric-schema-security.md`. Add SQLite 3.22
execution coverage and PostgreSQL dialect compilation/concurrency coverage; do not
assume row locks exist on SQLite.

Do not run this migration on the unversioned production database. The exact
production snapshot first requires the separate schema-adoption rehearsal.

## Task 3: Implement one transactional domain service

**Files:**

- Create: `apps/api/app/services/runtime_fabric.py`
- Create: `apps/api/tests/test_runtime_fabric_service.py`

Implement idempotent open/reattach, generation issuance, hashed writer lease,
bounded event acceptance, per-stream checkpoints, pending gaps, deterministic
fold, expiry transitions, and payload-free rejection audit. All tenant/owner/
generation/lease validation and event insertion/projection update happen in one
transaction.

Tests must inject commit failure, concurrent open/batch CAS races, and retry to
prove no event/projection split-brain.

## Task 4: Add versioned private and relay APIs

**Files:**

- Modify: `apps/api/app/schemas.py`
- Modify: `apps/api/app/routers/internal.py`
- Modify: `apps/api/app/routers/worker_relay.py`
- Modify: `apps/api/app/main.py` only if router registration changes
- Create: `apps/api/tests/test_runtime_fabric_api.py`

Expose both ADR endpoint families through the same service. Add stable error codes,
limits, response acknowledgements, and lease-token redaction. Parameterize every
behavior test across private and public-relay routes.

## Task 5: Add shadow-only legacy adapter

**Files:**

- Create: `apps/api/app/services/runtime_compat.py`
- Modify: `apps/api/app/routers/internal.py`
- Modify: `apps/api/app/routers/worker_relay.py`
- Modify: `apps/api/app/routers/sessions.py`
- Modify: `apps/api/app/services.py`
- Create: `apps/api/tests/test_runtime_fabric_compat.py`

Convert old discovered-session/timeline/provider-snapshot writes into synthetic
low-authority observations when shadow mode is enabled. Initially do not change
client responses. Record canonical-versus-legacy mismatches with bounded,
payload-free diagnostics. Prove legacy replacement cannot delete structured
timeline authority.

## Task 6: Add worker negotiation and durable outbox

**Files:**

- Modify: `workers/shared/agenthub_worker/client.py`
- Modify: `workers/shared/agenthub_worker/runtime.py`
- Create: `workers/shared/agenthub_worker/runtime_events.py`
- Modify: `apps/api/tests/test_worker_runtime.py`
- Create: `apps/api/tests/test_worker_runtime_events.py`

Advertise flat `runtime_events_v1`, parse optional server settings, persist producer
epoch/streams/outbox under the worker data directory, retry idempotently, and fall
back without a probe storm when the server lacks support. Enforce byte/event/disk
bounds and surface degraded health rather than silently discarding authoritative
events.

## Task 7: Implement the Codex structured adapter

**Files:**

- Modify: `workers/shared/agenthub_worker/codex_app_server.py`
- Modify: `workers/shared/agenthub_worker/runtime.py`
- Create: `apps/api/tests/test_codex_runtime_events.py`

Map app-server lifecycle, turn, permission, timeline, and terminal RPC/events to the
versioned schemas. Preserve provider event IDs/revisions. Use transcript tail only
for explicit lower-authority backfill with persisted file identity/offset/hash.
Instrument tests to prove normal polling never reads an entire large transcript.

## Task 8: Expose additive reads without a UI rewrite

**Files:**

- Modify: `apps/api/app/schemas.py`
- Modify: `packages/protocol/agenthub_protocol/models.py`
- Modify: `packages/protocol/ts/src/index.ts`
- Modify: `packages/client-core/src/index.ts`
- Add focused API/protocol/client tests beside the modified modules

Add optional projection identity/revision/control/provenance fields or a versioned
projection endpoint. Existing fields remain unchanged. New clients gracefully
ignore/fall back when fields are absent. Do not refactor Cockpit/Session UI in P1.

## Task 9: Prove shadow, mixed-version, rollback, and bounds

**Files:**

- Create: `apps/api/tests/test_runtime_fabric_e2e.py`
- Modify: relevant existing worker/session/notification/timeline tests
- Add a fixture/generator for large sparse transcripts without committing large data

Execute the acceptance matrix in
`docs/next/2026-08-12-p1-runtime-fabric-acceptance.md`, including old/new
server-worker-client combinations, disconnect/retry, worker and provider restart,
permission lifecycle, stale generation, same-time cursors, large-session bounded
reads, shadow mismatch classification, and behavior rollback.

Required local verification:

```powershell
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests -q
npm run web:test
npm run web:build
npm run mobile:test
npm run mobile:native:test
npm run mobile:native:typecheck
npm run desktop:test
npm run desktop:build
npm run worker:cli:test
npm run client:core:test
npm run release:version:check
git diff --check
```

Repeat JavaScript checks on supported Node 22. Production remains untouched until
the P0 restored-snapshot migration, artifact consistency, canary, health, and
rollback gates are independently green.

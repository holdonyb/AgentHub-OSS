# Runtime Fabric P1 Local Acceptance Evidence

Status: local implementation gate complete; production release gate not entered

Date: 2026-08-12

Branch: `feature/runtime-fabric-v1`

Base: `origin/main` at `1910ee6a06f8bdfd07512ce68038ef7c29e3c883`

## Scope and safety result

This evidence covers the approved ADR-0001 Decisions 1–7 and P1 Tasks 1–9. The
Runtime Fabric remains disabled by default, the 1.0 Session read/write paths remain
the compatibility and rollback surface, and no Cockpit or Session UI was rewritten.
No production service, database, deployment overlay, public artifact, or user main
worktree change was made.

This is not a production-release acceptance. Exact restored-production migration,
shadow classification, immutable candidate artifact reconciliation, canary, and
physical-device checks remain gated by P0 and require a separately authorized
deployment/rehearsal phase.

## Acceptance traceability

| Contract area | Direct local evidence | Result |
| --- | --- | --- |
| Identity, open, reattach, generation, leases | `test_runtime_fabric_service.py`, `test_runtime_fabric_api.py`, `test_runtime_fabric_e2e.py` | Tenant-scoped uniqueness, deterministic legacy identity, safe same-worker legacy-shadow promotion, idempotent open/reattach and renewal response-loss replay, uncertain-continuity generation advance, lease hashing/rotation, and stale-writer fencing pass. An unproven generation is persistently quarantined until explicit recovery; unsafe collisions still fail closed. |
| Ordering, idempotency, concurrency | Reducer/service/API/PostgreSQL tests | Duplicate batch/provider IDs are stable; gaps remain pending and fold once; bounded resync, sequence reuse rejection, commit rollback, projection CAS retry, and concurrent open/batch/server-state convergence pass. An exact terminal batch can return its committed ACK after response loss across a delayed retry or worker restart without reopening the generation or fencing a newer active generation. A disposable PostgreSQL 16 instance directly proves convergence, single active runtime, duplicate-batch idempotency, and concurrent server-owned attention acknowledgement. |
| Field semantics and expiry | Table-driven reducer, service, API, and E2E tests | Independent control, execution, attention, connectivity, health, capability, cancellation, permission request identity, terminal protection, source precedence, clock-skew diagnostics, and expiry rules pass with winning provenance/revision assertions. Canonical reads lazily materialize due expiry under CAS; derived `unseen`, human `seen`, and resolved attention cannot remain stale or regress. Existing seen/terminate routes emit server-owned attention/control evidence. |
| Timeline authority | Reducer/service/compat/Codex/E2E tests | Structured revisions beat transcript and legacy observations, transcript fills only missing items, historical winners keep their own producer epoch across reattach, and multiple same-batch items use the in-transaction winner. Projection reads batch-load timeline history once. |
| Ingestion/security bounds | Migration/service/API tests | 64 KiB event, 256 KiB batch, count/gap/text/schema/source limits, streamed enforcement without relying on `Content-Length`, authenticated tenant/worker binding, right-to-left trusted-proxy chain parsing, bounded payload-free rejection aggregation, hashed lease storage, provenance skew diagnostics, and response/log redaction pass. |
| Durable worker path | `test_worker_runtime_events.py`, `test_worker_runtime.py`, `test_runtime_fabric_e2e.py` | Negotiation, lock-serialized atomic outbox operations, event/disk bounds, `5xx`, acknowledgement loss including terminal commit/response loss through the real publisher, crash/restart, new producer epoch, proven reattach, persistent quarantine after an unproven generation, degraded health, and 404/426 cooldown pass. |
| Codex adapter and large transcript | `test_codex_runtime_events.py` | Structured lifecycle/execution/permission/timeline/terminal mapping and provider IDs/revisions pass. Provider references are worker-salted opaque HMAC identifiers, so local transcript paths never cross the worker boundary. Backfill is explicit and lower-authority; its cursor persists file identity/offset/hash locally. A sparse 2 GiB fixture proves bounded reads without whole-file scanning. |
| Mixed versions and rollback | API/compat/client-core/E2E tests | Feature-off old/new workers stay on 1.0 paths; private/relay parity passes; old client payloads are unchanged; new clients fall back on 404/426; shadow is non-owning; disabling canonical reads/writes leaves legacy access usable and retains the ledger. |
| Migration and retention posture | `test_runtime_fabric_migration.py` and opt-in PostgreSQL tests | Fresh and `0008 -> 0009 -> 0008` disposable migrations, migration-local immutable shape fingerprints (types, nullability, PK/FK/CHECK, index order/uniqueness/predicates), SQLite 3.22-compatible DDL, and real PostgreSQL 16 `create_all -> stamp 0008 -> upgrade 0009` adoption pass. Compaction/retention jobs do not exist and are therefore disabled for initial rollout. |
| Scope containment | Branch diff and version checks | No P2 Work Graph or P3 scheduler behavior was added; all package/release versions remain `1.0.10`. |

## Mixed-version holistic scenario

`test_runtime_fabric_worker_to_server_restart_permission_timeline_and_rollback_e2e`
starts with a 1.0 discovery shadow, promotes the same authenticated worker/provider
identity to the structured adapter without changing the canonical conversation ID,
publishes through the durable outbox, resolves a permission request, prevents a
same-batch transcript downgrade, restarts the worker under a new producer epoch,
proves reattach, accepts terminal state, fences the stale writer, disables Runtime
Fabric behavior, confirms the old Session endpoint still works, and confirms ledger
rows remain auditable.

The feature-off matrix separately covers workers that do and do not advertise
`runtime_events_v1`. Existing protocol and client-core tests cover new-client
fallback against old/disabled servers; route parameterization covers private/relay
equivalence.

## Local performance baseline

Measured on a disposable local SQLite database and temporary worker state; these
numbers establish a comparison point, not a production SLO:

| Measurement | Result |
| --- | ---: |
| 1-event ingest transaction | 26.774 ms |
| 25-event ingest transaction | 28.131 ms |
| 100-event ingest transaction | 84.555 ms |
| Projection read after 10,000 events | 1.319 ms |
| One-session 10,000-event replay | 197.697 ms |
| Replay revision | 10,000 (exact) |
| Disposable DB size after 10,000 events | 12,771,328 bytes |
| Rough whole-DB growth ratio | 1,277.13 bytes/event |

Pending-gap and durable-outbox limits are executable tests. Production-scale
session/tenant latency, restored-production storage growth, and any future
compaction policy remain canary/rehearsal evidence; no compaction is enabled in P1.

## Verification record

Python verification used the project virtual environment; all Node verification used
Node `22.22.1`:

- Runtime Fabric focused API suite: `282 passed, 4 skipped`
- Full API: `754 passed, 8 skipped`
- Disposable PostgreSQL 16 adoption/concurrency suite: `4 passed`
- Web: `226 passed`; production build passed
- Capacitor/WebView mobile: `16 passed`
- React Native: `221 passed`; TypeScript typecheck passed
- Desktop: `34 passed`; TypeScript build passed
- Worker CLI/macOS asset flow: `21 passed`
- Shared client core: `9 passed`
- Release version check: `1.0.10`
- `git diff --check`: passed

The PostgreSQL tests are opt-in and skipped unless a disposable test DSN is supplied;
the recorded four-test run used a local throwaway PostgreSQL 16 container. Its random
loopback port was closed and the container was removed after the run. No remote or
production database was contacted.

The first complete API rerun exposed two pre-existing discovery-cache tests whose
hard-coded July `running` timestamps had aged past the staleness window and whose
default cache path was outside the restricted test workspace. The tests now pin their
cache to `tmp_path` and make the staleness assumption explicit; both isolated tests and
the subsequent complete API run pass.

## Remaining release gates

The next evidence requires deployment/rehearsal authority and is intentionally not
performed by this branch:

1. Take a fresh WAL-consistent production backup and validate restore.
2. Rehearse schema adoption and `0009` on an exact restored production snapshot;
   classify every shadow mismatch and record production-scale replay/storage data.
3. Repair and verify the public worker bundle/manifest/checksum split, then build an
   immutable reviewed candidate from main with Node 22.
4. Canary mixed workers/clients and exercise disconnect, worker/provider restart,
   permission, large sessions, health, and behavior rollback.
5. Complete separate physical Android WebView and React Native checks plus required
   signed Windows/macOS/iOS distribution evidence.

Until those gates are green, Runtime Fabric stays disabled by default and P1 must
not be described as production-ready or released.

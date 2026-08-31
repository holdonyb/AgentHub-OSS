# Work Graph P2A Local Acceptance Evidence

Status: local implementation and test evidence complete; independent pre-landing and production gates remain open

Evidence refreshed: 2026-09-01

Branch: `feature/agenthub-work-os-beta`

Base: `origin/main` at `9aa8abc4d760247197ccbd4eab32eb67be54eeb3`

## Scope and safety result

This checkpoint implements the approved P2A Work Graph core on top of the replayed
Runtime Fabric. It preserves `AgentTask`, Job, Session, Artifact, and the 1.0 API as
compatibility primitives. Work Graph V2 API and canonical writes remain independently
disabled by default. No production service, database, deployment overlay, public
artifact, or original dirty checkout was changed.

P2A deliberately does not include scheduling leases, automatic assignment, retry
policy, workspace ownership, `FileRef`, UI redesign, deployment, or production
migration. Those belong to P2B/P2C/P3 and later rollout gates.

## Twelve-item acceptance traceability

| # | Contract evidence | Direct tests and verified result |
| ---: | --- | --- |
| 1 | Additive migration, immutable shape, and fail-closed adoption | `test_work_graph_migration.py` proves fresh bootstrap, `0009 -> 0010 -> 0011 -> 0009`, repeated upgrade, immutable historical fingerprints, partial/unknown/populated refusal, SQLite 3.22-compatible DDL, and maintenance-lock behavior. A disposable local PostgreSQL 16.15 runtime passed all migration and concurrency tests: `45 passed`. |
| 2 | Flags-off 1.0 compatibility | `test_work_graph_compat.py::test_flags_off_keep_legacy_task_json_free_of_graph_fields`, API default-off tests, projection shadow tests, and the full API suite prove old task payloads and behavior remain available without graph fields. |
| 3 | Bounded, resumable, idempotent adoption | `test_adoption_uses_frozen_selection_and_leaves_legacy_task_unchanged`, source-change quarantine, UTF-8 bytewise ordering, run CAS, exact replay, and V2 bounded-adoption API tests prove frozen selection, durable cursor/outcomes, no-op replay, and no invented provenance. |
| 4 | Relation integrity and atomic cycle rejection | `test_work_graph_relations.py` covers parent/blocker DAGs, canonical related edges, one-parent uniqueness, duplicate/self/cross-project/cross-tenant rejection, stale revisions, limits, deletion replay, and concurrent cycle formation. |
| 5 | Frozen runs and one active run | `test_work_graph_runs.py` covers exact task/criterion snapshots, topology freeze, dependency rejection, stale activation, successor history, and concurrent activation. `test_two_postgres_drafts_cannot_both_become_active` proves the arbitration on PostgreSQL. |
| 6 | Concurrent independent step convergence | `test_parallel_step_updates_converge_to_one_task_projection` covers SQLite multi-session convergence. `test_parallel_postgres_steps_converge_one_task_projection` proves two PostgreSQL writers commit independently and converge to the deterministic task projection revision. |
| 7 | Idempotent mutation receipts and stale-write fences | Service/API replay tests, commit-failure injection, relation replay, and the holistic ACK-loss scenario prove exact retry responses. Mutation-ID reuse, task/graph/run/step version conflicts, and sequence conflicts fail closed. |
| 8 | Immutable checkpoint, handoff, evidence, and review truth | `test_work_graph_evidence.py` proves checkpoint predecessor fencing, concurrent non-forking chains, envelope digest acknowledgement, inline hash verification, append-only criterion verification, exact artifact-set review, human acceptance, and immutable successor runs. The V2 golden API test proves multi-criterion Evidence Pack state without collapsing criterion decisions. |
| 9 | Producer, tenant, and review isolation | Projection/evidence/API tests reject wrong Worker, stale Runtime generation, stale Attempt, stale proposal/review, changed verification sets, CSRF failure, cross-tenant IDs, compressed bodies, and oversized bodies without canonical or legacy state changes. |
| 10 | Restartable transcript-free golden flow | `test_multistep_graph_survives_restart_and_rolls_back_to_legacy_projection` uses only public/operator/Worker APIs to adopt tasks, create a plan/parallel implement-test/review DAG, attach an existing execution, checkpoint, hand off, capture hash-bound evidence, restart the app, fence stale state, replace an Attempt, and reach explicit human acceptance without transcript scanning or direct graph-row seeding. |
| 11 | Behavior rollback | The holistic E2E disables all V2 flags after acceptance and proves the accepted 1.0 Workbench projection remains readable while immutable graph evidence is retained. Client core falls back only on absent/disabled capability and propagates authorization/server errors. |
| 12 | Phase containment | Diff review and version checks show no WorkStep lease, scheduler, workspace/FileRef ownership, UI redesign, deployment, or production mutation. Package versions remain `1.0.10`. |

## PostgreSQL defects found and closed

The first real PostgreSQL run failed before acceptance and exposed defects that SQLite
could not reveal:

- self-referential tenant foreign keys were emitted before their composite unique
  indexes existed; they are now added after index creation while preserving the final
  constraint shape;
- PostgreSQL reflection rewrites `IN` checks, boolean grouping, and partial-index
  predicates into equivalent SQL forms; the frozen fingerprint code now canonicalizes
  only those observed equivalents and keeps exact real-PostgreSQL digests;
- the parallel projection test expected revision 2 even though its initial revision is
  1 and two committed step transitions deterministically produce revision 3.

The final isolated PostgreSQL 16.15 run passed `45 passed`: 42 migration/schema tests
plus three real concurrency tests. The server listened only on a random loopback port,
used trust authentication only for the disposable local cluster, and was stopped after
the run. It never connected to production or another remote database.

## Verification record

Final P2A verification used the project virtual environment (Python `3.11.2`) and the
current shell Node runtime (`20.9.0`). Earlier complete client-matrix verification on
this branch also exercised the repository's newer Node toolchain; versions were not
bumped because P2A is not a release.

- Work Graph/service/API/protocol focused suite: `219 passed, 5 skipped`
- Final full API after the PostgreSQL-discovered migration corrections: `985 passed, 13 skipped`
- Disposable PostgreSQL 16.15 migration/concurrency suite after correction: `45 passed`
- Shared client core: `11 passed`
- Web: `226 passed`; production build passed
- Capacitor/WebView mobile: `16 passed`
- React Native: `221 passed`; TypeScript typecheck passed
- Desktop: `34 passed`; TypeScript build passed
- Worker CLI/macOS asset flow: `21 passed`
- Release/version checks: `1.0.10`
- Python compile check and `git diff --check`: passed before final documentation commit

PostgreSQL tests skip in ordinary full-suite runs unless
`AGENTHUB_TEST_POSTGRES_URL` is explicitly supplied; the separate 45-test result is the
authoritative real-PostgreSQL evidence.

## Review record

A complete local pre-landing self-review found and corrected two Evidence Pack issues
before acceptance: multi-criterion verification was collapsed to one artifact-level
decision, and artifact-set/review validation performed one query per evidence item.
Regression tests now preserve every criterion decision and require one batched
verification read.

The environment policy for this run did not permit dispatching an independent review
agent. Therefore the independent-review process gate remains explicitly open even
though the implementation and direct-test contract is green. No Critical or Important
finding from the completed self-review remains unresolved.

## Remaining gates

1. Obtain an independent pre-landing review of the complete integration diff.
2. Take a fresh WAL-consistent production snapshot and validate isolated restore.
3. Rehearse `0009 -> 0010 -> 0011` and rollback against that exact restored snapshot;
   do not stamp or upgrade the unversioned live database directly.
4. Run default-off, shadow, one-Space dogfood, two-partner, and ten-team canaries in
   order, with rollback evidence at every stage.
5. Complete P2B workspace/FileRef ownership and P2C Work-first UI before claiming the
   transcript-free user experience is available.
6. Complete signed artifact, physical Android/iOS, Desktop, notification, and mixed-
   version release verification before any Beta publication.

Until those gates are green, Work Graph V2 stays disabled by default and must not be
described as production-ready or released.

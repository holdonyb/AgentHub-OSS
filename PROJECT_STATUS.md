<!-- PROJECT-CAPSULE:START
{
  "schema_version": 1,
  "generated_at": "2026-08-31T16:43:19Z",
  "project_root": ".",
  "git": {
    "available": true,
    "branch": "feature/agenthub-work-os-beta",
    "head": "81e222ead33865d353af3e336ad3ef1286a86627",
    "dirty_paths": []
  },
  "versions": {
    "package.json": "1.0.10",
    "apps/web/package.json": "1.0.10",
    "apps/desktop/package.json": "1.0.10",
    "apps/mobile/package.json": "1.0.10",
    "apps/mobile-native/package.json": "1.0.10",
    "apps/mobile-native/app.json": "1.0.10",
    "packages/worker-cli/package.json": "1.0.10"
  }
}
PROJECT-CAPSULE:END -->
# Project Status

## Active integration — 2026-10-18

### Latest checkpoint — 21:24 China time

The older checkpoints below are historical. Current candidate: **1.1.0**, branch `feature/agenthub-integration-20261018`, latest product implementation commit **758070d2fd0475079c0cbc1d2b0298d6787ffb08**. A request-local authorization optimization was added after the previous `d0257db` candidate; final artifacts and validation are being regenerated. The earlier source-equivalence receipt applies only through `d0257db`, not this product change. Exact archive comparison is retained under `E:/Work/AgentHub-artifacts/2026-10-18/source-equivalence-73c3c3f-to-d0257db.json`.

- Final Web unit checks: **489 passed**, then **21 affected checks passed** (overlapping counts); typecheck and clean build passed. Final browser acceptance: **11 stages passed**, desktop/mobile screenshots inspected, no browser errors. Evidence: `E:/Work/.tmp/agenthub-integration-20261018/browser-acceptance/run-in8hg5_3/result.json`.
- Actual Codex and Claude each completed two dependent Work steps with canonical evidence, lease watchdog and explicit delivery acceptance on fresh synthetic projects. Reports are in `E:/Work/tmp/real-agent-acceptance-9nv4zf7y/attempt-20261018T121021-c30b75/` and `real-agent-acceptance-p7fr_27r/attempt-20261018T120844-70dfd4/`. The acceptance harness now sorts evidence IDs before proposing delivery.
- Windows/Linux cross-machine **9 flows passed**; separate Debian containment **3 flows passed** (cancel, normal exit, Worker SIGKILL with detached descendants). Both disposable GCP instances and all test disks/network resources were independently verified deleted. Receipts: `E:/Work/.tmp/agenthub-integration-20261018/gcp/cleanup-result.json` and `gcp-containment/cleanup-result.json`.
- Mixed-version actual HTTP/client/Worker compatibility: **14 passed**, report `E:/Work/.tmp/agenthub-integration-20261018/mixed-clients/mixed-version-http-dslvd47m/result.json`. Manual human-written summary sharing: **6 browser stages passed**, report `browser-acceptance/summary-share-6yaj7pzn/result.json`. No Recorder raw history was uploaded and sharing did not enqueue execution.
- Source compatibility: Native **240 + 5**, WebView **16**, client-core **11**, Worker CLI **21**; native/Desktop typechecks and Desktop tests passed. These are not signed package or physical-device cold-start results.
- CapsWriter candidate: **24 synthetic voice/TTS** and **7 real HTTP** flows passed. ActivityRecorder combined candidate: **289 full tests passed** including derived retention and replay prevention. Original installations are preserved. Physical microphone/SAPI playback and project-whitelist analysis remain unavailable/unverified; recorded events lack reliable project identity. Source bundles and limits are in durable artifacts `clients-README.md`.
- API/PG matrix **74 passed**. Prior full API was **1640 passed, 1 failed, 4 skipped**; the sole failure was a wrong test primary-key/assertion, corrected with **18 affected tests passed**. An intermediate rerun exhausted the local test disk; final full rerun is active in `output/validation/integration-api-162f01c-resumed.log`. Do not claim a full-suite pass before its terminal result. It collected tests before the latest smoke-harness-only correction; those additional namespace tests passed **10/10** separately.
- Real production snapshot stayed on the same host, SHA256 `a702817f52d0d83164f75512afde92b1e29a7a96e99dba6f1823fddf16858a3d`. **Two independent migrations passed**, each preserving every old column/row in all 25 original tables, integrity/FK checks passed, semantic schemas equal. Round 1 SHA `4007c53f56ba59fcc79fede34d81f8fe3815d3ba40946e14521e143fe1164e5d`. Old-schema restore has the exact original snapshot hash. These actually executed at `73c3c3f`; receipts retain that identity.
- Current/old HTTP smokes are being completed. First attempt exposed `/proc/1/ns/net` permission denial after dropping all capabilities; the launcher now records the host namespace before isolation and the unit independently proves a distinct namespace. Capabilities remain empty and production paths inaccessible. The correction is in `d0257db`; **22 overlay release-tool tests passed**. Current smoke uses the exact clean `candidate-d0257db` source.
- User approved a temporary **40 GiB encrypted ESSD** attached to ECS `i-2ze5ng9w6gdnx99d6szx`: disk `d-2zehehuvi1f1ymtusxej`, mount `/opt/agenthub-rehearsal-20261018/storage`, device `/dev/vdb`, serial verified. Price **CNY 0.084/hour**. `nodev,nosuid,noexec`, mode 0700, no fstab or system-disk change. User then authorized releasing it after work completes; retain required backups safely before unmount/detach/delete. Do not create a second disk.
- Production API/Worker remain active on **b1eb9f97eb916378a3e4c3ab5f8ea2c98f68e4b1**. No code/DB/config switch, tag, push or publication. Before final production approval: finish full API and current/old smoke, preserve full old assets/config/runtime, seal and verify release inputs. Final freeze snapshot and migration happen only after actual ingress/writer freeze. Do not invoke old `deploy-vm-safe.sh`/`deploy-linux.sh` unchanged.

Release artifacts: `E:/Work/AgentHub-artifacts/2026-10-18/agenthub-1.1.0-d0257db-source.tar.gz` (SHA256 `11fdb39c294b80eddf620c26a0feaa4e3c98a204c86350c84650897b957a4338`), `web-d0257db/`, `worker-bundles-d0257db/`. Web build originally executed at `46fd2ba`; exact Web/build sources are unchanged. Neither manifest relabeling nor API source tests prove a new native package.

Heavy local checks run serially. Disposable PostgreSQL remains on loopback 45093; stop it after testing with the existing `postgres_harness.py stop`. Its private URI file must never be printed. Existing historical server files and unrelated user work must not be removed; only the newly approved temporary disk has explicit eventual-release authorization.


- The full API run at `162f01c` completed: **1641 passed, 4 skipped**, PostgreSQL enabled, 1907.41 seconds. Skips are four Linux-shell checks on Windows. Current and rollback historical DB HTTP smokes at `d0257db` both passed (9/8 checks, exact runtime/source receipts, original snapshot unchanged). New list response was 8.607 seconds versus old 0.882 seconds. A synthetic 121-session regression reproduced **1041 SQL statements**. Commit `758070d` reuses the existing authorization decision by `(worker, root)` within one listing only; the regression now passes with fewer than 50 statements and confirms revocation on the next request. No cross-request or execution authorization cache was added. Full API and real-copy migration/current/rollback checks must be rerun for this product correction before release inputs are sealed.
- Full same-host old asset/config/runtime preservation is running on the temporary disk. It remains an online pre-maintenance copy, not the final frozen production DB backup.

### Earlier checkpoint — 19:10 China time

Active continuation of the request to finish AgentHub, including the website. Worktree: `E:/Work/AgentHub-OSS/.worktrees/agenthub-integration-20261018`; branch `feature/agenthub-integration-20261018`. The inherited capsule above is historical. Beta base `7d3372a6abe56d46438dbdf2a8806ad1eca41f16` is being merged with stable privacy snapshot `347bc2285a40aa2dd8bfda80400d6c9aa6984f2f`. The merge is not committed; original Beta, stable and canonical user worktrees are preserved.

### Verified current evidence

- Real Windows/Linux acceptance passed all nine flows: file list/read/write and stale-write refusal, 574256-byte hash-verified upload/download/Range/tickets, offline queue with one claim/completion on reconnect, repository-bound environment preparation, early rejection of a same-named different repository, file-ref hash rejection, snapshot handoff into an isolated Linux worktree, and revocation fences surviving reauthorization. Both original Git checkouts remained unchanged. Report: `E:/Work/tmp/cross-machine-qxarr2wk/acceptance-result.json`.
- The user-authorized temporary Google Cloud instance, boot disk, both firewalls, subnet and VPC were deleted. Independent inventory checks returned zero remaining resources at 19:06 China time. Receipt: `E:/Work/.tmp/agenthub-integration-20261018/gcp/cleanup-result.json`. No cloud resource from this test remains active.
- Website on verified Node 22.23.3: 470 unit tests passed; typecheck and production build passed. Eleven real browser stages passed, including desktop login/Space isolation, member resource grants, environment preparation, reload without mutation replay, evidence review/acceptance, synthetic voice preview/explicit commit, official MCP SDK 1.30.0 authorization/scope/revocation, privacy opt-in/exclusion/server-content deletion and mobile viewport entry points. Desktop/mobile screenshots were inspected; no browser errors. Report: `E:/Work/.tmp/agenthub-integration-20261018/browser-acceptance/run-kkz_21xh/result.json`. Voice ASR/planner and the browser delivery report were synthetic; MCP used real HTTP and the official SDK.
- Real Codex CLI acceptance passed two dependent Work steps under continuous dispatch with lease watchdog, canonical evidence/hash checks and explicit operator acceptance. Only a fresh synthetic conversation/project was used. Report: `E:/Work/tmp/real-agent-acceptance-9nv4zf7y/attempt-20261018T110650-a5eb2e/acceptance-result.json`. Claude acceptance is still pending.
- Native: 240 Jest tests and five node tests passed; native typecheck passed. Desktop tests/typecheck passed. The native first cold-load timeout was resolved by a test-runner-only 20-second limit; assertions/product code were unchanged for that rerun. WebView 16 tests passed after preserving real Git index metadata in the isolated harness. Shared client/Worker CLI suites are running. These are separate source compatibility checks, not signed packages or physical-device validation.
- API targeted repairs: 88 execution/ACL regressions, seven snapshot regressions and 18 release-rehearsal/isolation/reclamation tests passed. Earlier privacy/recovery/continuous and official MCP groups also passed focused checks. Counts overlap and must not be added. Last full API run was 1449 passed / 35 failed / 13 skipped before the fixes; a final complete run is still required. Current migration head is `0022_session_privacy`; PostgreSQL matrix previously passed 50 checks before the last privacy migration and must be repeated.
- CapsWriter isolated candidate: `E:/Work/.tmp/agenthub-integration-20261018/capswriter-candidate`. Twenty-four synthetic voice/TTS tests and a real HTTP seven-flow protocol harness passed; no physical microphone/TTS playback acceptance. ActivityRecorder combined candidate: sibling `activity-recorder-candidate`, 280 tests passed before the new derived-retention fix below. Neither candidate is installed; original installations, processes and private history remain untouched.

### Active corrections and remaining work

- Final review found Web retained already-loaded private session content after a resource denial; explicit-denial cache/view invalidation and late-response fencing are being added. Worker strict CLI execution must fail when its bound workspace disappears instead of falling back to the process working directory. Repeat affected tests and browser/real execution as needed.
- ActivityRecorder raw-event retention does not yet remove all corresponding derived analysis content. The candidate is being fixed with source provenance, shared analysis locking and replay prevention. Project-whitelist analysis remains explicitly unavailable because collected events have no reliable project identity. Do not substitute event-type filtering for project scope.
- Production remains unchanged and active at clean commit `b1eb9f97eb916378a3e4c3ab5f8ea2c98f68e4b1`. Its SQLite database has 25 unversioned tables, approximately 2.44 GB plus WAL; runtime Python 3.10.0 / SQLite 3.22.0. Exact legacy schema SHA256: `8b53ffeaba974ec0cbd591c03514465ffdcab728b48a9ceeeec063e8a1fb7e52`.
- An owned, private same-host rehearsal area `/opt/agenthub-rehearsal-20261018` contains a separately verified Python 3.12.12 / SQLite 3.50.4 runtime and 52 wheels individually checked against official PyPI hashes. Candidate source v2 is exported with a file manifest. A newer export is required after current corrections. No production data has left the host, and no database snapshot/migration/smoke has run yet. Preserve old code/runtime, take a WAL-consistent snapshot, perform two migration runs and isolated current/old API HTTP smokes. Follow `docs/SQLITE_ADOPTION_REHEARSAL.md`; do not run the old overlay deployment script unchanged.
- Full API/PG regression, Claude execution, updated Web/Worker/Recorder checks, same-host migration/rollback evidence, durable candidate commits and final release preparation remain. Physical microphone, signed mobile builds and device cold starts remain unverified. Refer to the full S0–S7 overlay plan; do not silently drop gates.
- No production deployment or push has occurred. Request final concrete release approval only after exact immutable revision, complete validation and tested backup/rollback evidence are available.

### Execution constraints

- Run heavy tests, builds, browser and model processes serially. Use `E:/Work/.tmp/agenthub-integration-20261018` or owned synthetic `E:/Work/tmp` paths; D: is almost full.
- Shared Python/dependency junctions are read-only inputs. Test-only `.deps` must be initialized with `site.addsitedir('.deps')`; do not commit dependencies, raw logs, recordings, credentials or temporary keys. Durable acceptance harnesses are under `scripts/acceptance`; local logs are ignored under `output/validation`.
- Disposable PostgreSQL 15.15 remains on loopback port 45093, data in the owned `pgdata-verified` directory. Read credentials only from the private test env file; stop it using `postgres_harness.py stop` after validation. Existing installed PostgreSQL is untouched.

## Purpose

AgentHub is a public, self-hosted control plane and workbench for Codex, Claude,
Kimi, OpenCode, and similar agent runtimes running on users' own machines. The
server owns authentication, task/session state, audit data, and client access.
Windows, Linux, and macOS workers discover local sessions and execute scoped work.

## Historical release baseline (August; not current deployment evidence)

- Repository main: `9aa8abc4d760247197ccbd4eab32eb67be54eeb3`
- Latest public release: `v1.0.10` at commit
  `613e62a173790f876a03329b388c85eeae78de4c`
- Repository/package version: `1.0.10`
- Database migration head: `0009_runtime_fabric_v1` on the Work OS integration branch;
  production remains at its previously observed unversioned schema
- P0 baseline date: 2026-08-12

AgentHub 1.0.x includes Session and Workbench modes, secure remote workspace,
runtime/attention projection, notification ledger, per-device push code, Windows/
Linux/macOS workers, Windows/macOS Electron packaging, React Native Android/iOS
source, and the separate Capacitor/WebView compatibility client.

## Historical production evidence (August; superseded by the October checkpoint)

Production is healthy at the basic service level, but it is not currently a clean,
reproducible deployment of `v1.0.10`:

- the production checkout is `7fbe224ea163a305c10754d6ef0802fa8600b012`,
  nine commits behind current main, and its tracked versions are `1.0.3`;
- seven tracked production files are modified, while the served Web build is newer
  than the checkout commit and service start;
- direct API, nginx-proxied, and public `/healthz` checks pass;
- the populated SQLite database has no `alembic_version` table and differs from a
  fresh main schema in tenant indexes and uniqueness constraints;
- public Android downloads match GitHub `v1.0.10`, but the public worker update
  path serves bundle `7fbe224` while the release manifest describes `613e62a`.

These facts supersede earlier claims that production and all public release paths
were aligned. No production mutation was made while collecting the evidence.

## AgentHub Next P0

P0 established the compatibility baseline and release gates without changing
product code or production state:

- [truth and production baseline](docs/next/2026-08-12-p0-truth-baseline.md)
- [capability ledger and branch decisions](docs/next/2026-08-12-capability-ledger.md)
- [compatibility, backup, migration, health, and rollback gates](docs/next/2026-08-12-compatibility-release-gates.md)
- [P1 Runtime Fabric proposal for review](docs/next/2026-08-12-p1-runtime-fabric-design.md)
- [ADR-0001 recommended Runtime Fabric v1 contract](docs/next/adr/0001-runtime-fabric-v1-contract.md)
- [P1 Runtime Fabric acceptance contract](docs/next/2026-08-12-p1-runtime-fabric-acceptance.md)
- [P1 schema, concurrency, and security contract](docs/next/2026-08-12-p1-runtime-fabric-schema-security.md)
- [approval-gated P1 implementation plan](docs/superpowers/plans/2026-08-12-runtime-fabric-p1.md)

ADR-0001 Decisions 1–7 were accepted on 2026-08-12. The reviewed P1 implementation
was replayed without conflicts onto `origin/main` at `9aa8abc` in the isolated
`feature/agenthub-work-os-beta` worktree on 2026-09-01. The contract separates runtime
generation from worker producer epoch, uses a hashed writer lease, accepts only
schema/source-authorized events, and defines field-specific state precedence,
bounded gap handling, mixed-version fallback, and behavior rollback. Product code
changes remain feature-disabled until their own tests pass; production state remains
unchanged until the P0 rollout gates are satisfied.

The first P1 checkpoint adds only the pure, immutable Runtime Fabric reducer and
its contract tests. It has no database tables, routes, worker negotiation, or read
path activation. The reducer covers field-specific precedence, generation and
producer-epoch fences, causal sequence handling, terminal-generation protection,
permission request identity, expiry-to-unknown, capability authority, and timeline
downgrade prevention.

The second checkpoint adds seven empty, additive `runtime_*` ORM tables and the
`0009_runtime_fabric_v1` migration. Disposable SQLite tests prove fresh bootstrap,
real `0008 -> 0009 -> 0008` migration, repeatability, compatibility-bootstrap
adoption, fail-closed partial/incompatible adoption, uniqueness and bounds, and
model/migration PK/FK/CHECK/index parity. PostgreSQL DDL compilation covers all
tables and partial unique indexes. No migration was run against production or a
production database copy.

The third checkpoint adds one route-independent transactional domain service for
runtime open/reattach, generation CAS, lease rotation/fencing, bounded event
acceptance, idempotency, contiguous acknowledgement, pending gaps, deterministic
state/capability folding, and expiry materialization. Commit-failure injection and
real concurrent SQLite sessions prove conversation/runtime/projection/lease and
event/cursor/projection changes do not split. The service has no registered HTTP
route and remains unreachable from deployed workers or clients.

The fourth checkpoint exposes private and relay `runtime/v1/open` and
`runtime/v1/events` routes through that same service, but a new server setting keeps
them disabled by default. Strict envelopes require offset-bearing provenance
timestamps, derive tenant/worker identity from authentication, reject compressed or
oversized bodies before handlers, return stable errors, redact lease tokens, and
apply runtime-specific rate limits. Enabled test instances prove private/relay
parity; existing deployments receive `RUNTIME_FABRIC_DISABLED` until negotiation is
explicitly enabled in a later rollout gate.

The fifth checkpoint adds a separate default-off shadow flag for old worker
discovery, timeline, and provider snapshot writes. The compatibility adapter emits
bounded lowest-authority observations without changing legacy responses or owning
the legacy transaction, preserves canonical writer provenance, retains structured
timeline winners, and records only payload-free mismatch/failure classifications.
Disabling shadow and event ingestion leaves the 1.0 write path usable and retains
the append-only ledger for audit and replay. No canonical projection is written
back into `agent_sessions` while this slice remains shadow-only.

The sixth checkpoint adds explicit heartbeat negotiation and a bounded durable
worker outbox. Workers advertise flat `runtime_events_v1`, activate only from a
valid enabled server contract, and cool down after `404/426`. Windows, Linux, and
macOS store the single-writer atomic outbox beside their worker credential state;
unsent events, runtime proof, and lease continuity survive restart without entering
logs or health payloads. ACK loss and `5xx` replay identically, a new process uses a
new producer epoch, stable event IDs deduplicate across proven reattach, and an
unproven generation change retains events while surfacing degraded health.

The seventh checkpoint adds the first authoritative provider adapter for Codex
app-server. It maps structured lifecycle, execution, permission/user-input,
capability, terminal, and revisioned timeline evidence into negotiated schemas and
the durable outbox while keeping legacy timeline publication unchanged. Transcript
ingestion is an explicit lower-authority backfill only; its protected worker-local
cursor records file identity, byte offset, and last-record hash, and synthetic
multi-gigabyte sparse-file tests prove bounded reads. Timeline precedence is folded
from accepted ledger history across proven producer-epoch reattach, so a restart
cannot erase a structured winner. The full API suite passes with this slice, and
production remains untouched.

The eighth checkpoint adds a separate authenticated Runtime Fabric projection read
for clients without changing the existing Session list/detail contract or UI. The
versioned response exposes canonical conversation/runtime identity, generation,
revision, independent state dimensions, capabilities, and bounded winning-event
provenance; it excludes writer leases and producer epochs. Shared Python and
TypeScript protocol models are additive. Client core returns `null` for an old
server, disabled feature, or session without a projection, while preserving
authorization and server failures. Feature-off tests prove the 1.0 Session response
remains unchanged.

The ninth checkpoint closes the local mixed-version and rollback slice. A holistic
test now starts from a legacy discovery shadow, safely promotes the same authenticated
worker/provider identity to the structured adapter, exercises durable delivery,
same-time ordering, permission resolution, structured-over-transcript timeline
precedence, proven worker restart, terminal state, stale-writer fencing, and behavior
rollback while retaining the ledger. Unsafe identity collisions still fail closed,
and an in-transaction timeline winner cache prevents a lower-authority event later in
the same batch from replacing the structured winner. The detailed local evidence and
remaining production gates are recorded in
[the P1 local acceptance report](docs/next/2026-08-12-p1-local-acceptance.md).

An independent pre-landing review then found two critical and six important safety
gaps in the first acceptance candidate. The follow-up hardening makes open requests
truly idempotent, persistently quarantines workers after an unproven generation,
serializes every durable-outbox state transition, replaces Codex transcript paths
with worker-salted opaque references, materializes due expiry on canonical reads,
connects existing seen/terminate actions to server-owned evidence, validates the
complete adopted-schema shape, enforces body limits while streaming, and replays
historical timeline rows against their own producer epochs. It also batches timeline
history reads and binds forwarded-address rate limiting to configured trusted proxies.
Focused regression tests and a disposable PostgreSQL 16 concurrency run cover these
corrections; production remains untouched and the release gates below remain open.

A second independent review of that hardening candidate found one critical and six
important gaps. The final correction allows only exact committed terminal-batch ACK
replay after response loss, recovers the latest deterministic lease after a lost
renewal response, expires all attention dimensions, prevents resolved or repeated
seen acknowledgements from revising canonical state, parses trusted proxy chains from
the trusted edge inward, records configured provenance-clock-skew diagnostics, and
replaces ORM-dependent adoption checks with immutable 0009 fingerprints. A real
PostgreSQL 16 `create_all -> stamp 0008 -> upgrade 0009` rehearsal now joins the
concurrency tests. These are local disposable-database results, not production
migration authority.

## AgentHub Next P2 Design

On 2026-08-13 the user approved the additive Work Graph architecture: P2A Graph
Core with a 1.0 compatibility projection, followed by P2B workspace/FileRef and P2C
surface/E2E slices. The formal P2A contract is
[the Work Graph V2 core design](docs/superpowers/specs/2026-08-13-work-graph-v2-core-design.md).
It specifies project/task graph revisions, separated lifecycle/execution/review/
attention dimensions, draft-frozen run topology, independently versioned steps,
immutable checkpoints/handoffs/review decisions/artifact evidence, mutation receipts,
historical adoption, mixed-version projection, and behavior rollback. It explicitly
excludes P3 scheduling/leases and P2B workspace/FileRef behavior. Product implementation
has not started; the next gate is user review of the written spec, followed by a TDD
implementation plan. Production and the deployment overlay remain untouched.

Old feature branches were evaluated at capability level. Workbench, Remote
Workspace, notification/attention, Runtime Cockpit, per-device push, native parity,
desktop, and macOS worker capabilities are already represented or superseded on
main; those branches must not be merged wholesale. Rokid companion is the only
substantive branch-only product slice identified and is deferred for selective P4
porting after protocol/privacy review and real-device acceptance.

## Fresh P0 Verification

The isolated P0 worktree passed:

- API: `492 passed, 4 skipped`
- Web: `226 passed`; production build passed
- React Native: `221 passed`; TypeScript typecheck passed
- Capacitor/WebView: `16 passed`
- Desktop: `34 passed`; TypeScript build passed
- Worker CLI and macOS asset flow: `21 passed`
- Shared client core: `7 passed`
- Release version check: `1.0.10`

The P1 JavaScript verification repeated the complete local matrix under supported
Node `22.22.1`: Web `226 passed` plus build; Capacitor/WebView `16 passed`; React
Native `221 passed` plus typecheck; Desktop `34 passed` plus build; Worker CLI/macOS
asset flow `21 passed`; client core `9 passed`; and version check `1.0.10`. The full
API suite passed `754 passed, 8 skipped`; the focused Runtime Fabric suite passed
`282 passed, 4 skipped`, and its opt-in disposable PostgreSQL 16 suite passed
`4 passed`. The terminal-event replay evidence includes delayed retry, worker restart,
and replay of an older terminal generation while a newer generation remains active;
server-owned state mutation also converges under concurrent SQLite and PostgreSQL
writers. These are local implementation results,
not substitutes for restored-production, canary, signed-artifact, or real-device
evidence.

## Work OS Beta Integration

The six-month Work OS Beta program is active in the isolated
`feature/agenthub-work-os-beta` worktree. The program plan and the Runtime Fabric,
Work Graph/workspace, Agent Pool/orchestration, and voice/context execution plans
live under `docs/superpowers/plans/2026-08-31-*.md`.

Runtime Fabric P1 was replayed as its original 14 ordered commits after the current
main commit, preserving the newer Codex desktop owner bridge. No cherry-pick conflict
or manual whole-file replacement occurred. All Runtime Fabric and shadow flags remain
false by default.

Fresh integration evidence on supported Python `3.12.13` and Node `24.19.0`:

- focused Runtime Fabric/worker protocol selection: `250 passed, 4 skipped`;
- full API: `763 passed, 8 skipped`;
- Web: `226 passed` plus production build;
- Capacitor/WebView: `16 passed`;
- React Native: `221 passed` plus TypeScript typecheck;
- Desktop: `34 passed` plus TypeScript build;
- Worker CLI/macOS assets: `21 passed`;
- shared client core: `9 passed`;
- release version check: `1.0.10`.

The optional PostgreSQL Runtime Fabric tests were not freshly executed in this
worktree because no Docker daemon, local PostgreSQL service, or disposable
`AGENTHUB_TEST_POSTGRES_URL` was available. The earlier P1 evidence records four
passing PostgreSQL tests, but that evidence is not treated as a fresh integration
run. Production remains untouched.

The existing 19-commit P2A Work Graph branch was replayed without conflicts after
the verified P1 base. Its pure contract, additive `0010`/`0011` migrations, ORM
schema, Project CRUD, mutation receipts, and bounded historical adoption are now
part of this integration branch.

Seven new TDD checkpoints complete the next graph layers:

- `ab04f93` adds tenant/project-scoped `parent`, `blocks`, and canonical `related`
  relations; project `graph_version` serializes topology writers before cycle
  validation, one-parent and relation limits are enforced, and create/delete
  mutations have actor-bound receipts and audit events.
- `81e222e` adds draft Work Runs with exact task-revision and criterion digests,
  bounded steps and dependency DAGs, activation-time freezing, stale-task fences,
  one-active-run arbitration, and immutable successor history for requested changes.
- the execution-projection checkpoint binds only pre-existing jobs/executions through
  a trusted operator/server command, fences worker/runtime generation and stale
  attempts, CASes step and task-head projections, and routes enabled legacy job
  transitions through the canonical service. Default-off and payload-free shadow
  modes preserve the 1.0 path; late completion cannot overwrite an accepted Work.
- the immutable-evidence checkpoint adds version-bound checkpoints with a non-forking
  predecessor chain, digest-bound handoff envelopes and receiver acknowledgements,
  inline artifact byte/hash verification, append-only criterion decisions, exact
  artifact-set completion proposals, human-only acceptance/rejection, and successor
  runs for requested changes. Legacy path-only artifacts remain visible but unverified.
- the default-off V2 API checkpoint exposes tenant-scoped Project, graph snapshot,
  task detail, Run topology, execution binding, adoption, checkpoint, handoff,
  Evidence, and human review routes. Every write uses the domain service and stable
  mutation/version envelopes; authenticated Worker routes have private/relay parity,
  wrong-worker producers fail closed, oversized or compressed bodies are rejected,
  and read models omit lease tokens, local paths, checkpoint bodies, and handoff bodies.
  Payload-free shadow-comparison diagnostics are available to tenant viewers.
- the mixed-version checkpoint adds matching Python/TypeScript models for Project,
  task head, Run, Step, relation, Evidence, project graph, and task detail reads.
  Client core returns `null` only for absent/disabled V2 capability while preserving
  authorization and server failures. Adopted Work reviewed through the 1.0 Workbench
  now creates immutable graph review decisions; compatible single-step rework creates,
  activates, dispatches, and binds a successor Run, while graph-inexpressible legacy
  actions fail closed. Unadopted and flag-off tasks retain the original 1.0 path.
- the holistic acceptance checkpoint exercises the public/operator/Worker APIs without
  directly seeding graph rows: two-task adoption, snapshot pagination fencing,
  relation and review ACK-loss replay, a plan → parallel implement/test → review DAG,
  versioned checkpoints, inline hash-bound Evidence, application restart, stale Step
  and review rejection, old Runtime generation fencing, a replacement Attempt, human
  acceptance, and behavior rollback to the accepted 1.0 projection. A new opt-in
  PostgreSQL case drives two Step writers into one convergent task projection.

Pre-landing self-review then corrected two Evidence Pack defects: an artifact with
multiple criteria no longer collapses its criterion decisions into one last-write
state, and artifact-set/review validation now batch-loads verification history instead
of issuing one query per artifact/criterion. The API exposes the ordered per-criterion
decisions and derives the artifact-level summary deterministically.

A fresh disposable PostgreSQL 16.15 run exposed and closed three additional gaps that
SQLite could not reveal: self-referential composite foreign keys are added after their
unique indexes exist; reflected `IN` checks and partial-index predicates are normalized
without weakening frozen schema fingerprints; and the concurrent projection test now
expects the correct initial revision plus two committed transitions. The final schema
and constraints are unchanged by the DDL ordering correction.

Fresh Work Graph evidence:

- replayed contract/migration/service selection: `187 passed, 2 skipped`;
- Relation plus Workbench regression: `65 passed, 1 skipped`;
- Run/Relation/Service/Core/legacy task regression: `178 passed`;
- dedicated Relation tests: `6 passed`; dedicated Run tests: `5 passed`;
- dedicated execution/projection tests: `8 passed`; focused projection, lifecycle,
  Workbench, and settings regression: `55 passed`;
- dedicated evidence/review tests: `10 passed`; full Work Graph plus Workbench
  regression: `196 passed`;
- dedicated V2 API tests: `12 passed`; focused API/config/projection/evidence/legacy
  regression: `79 passed`;
- full API before the final two API-boundary additions: `976 passed, 12 skipped`;
  those additions then passed their dedicated V2 API suite and compile check;
- shared protocol/legacy compatibility regression: `43 passed`; shared client core:
  `11 passed`; Web TypeScript/production build passed;
- full API after the mixed-version checkpoint: `982 passed, 12 skipped`;
- holistic SQLite restart/rollback E2E: `1 passed`; the combined E2E/PostgreSQL
  selection reports `1 passed, 3 skipped` without a configured PostgreSQL DSN;
- final focused Work Graph/service/API/protocol suite: `219 passed, 5 skipped`;
- final full API: `985 passed, 13 skipped`;
- disposable PostgreSQL 16.15 migration and concurrency suite: `45 passed`, covering
  fresh bootstrap, `0009 -> 0010 -> 0011 -> 0009`, repeated migration, maintenance
  locking, cycle arbitration, one-active-run arbitration, and parallel Step projection;
- final shared client core: `11 passed`; Web production build passed; the complete
  client matrix remains Web `226`, Capacitor/WebView `16`, React Native `221` plus
  typecheck, Desktop `34` plus build, and Worker CLI/macOS assets `21`.

The P2A local evidence is recorded in
[the Work Graph P2A local acceptance report](docs/next/2026-08-13-p2a-local-acceptance.md).
Its direct implementation/test contract is green; independent pre-landing review and
all production rollout gates remain open. The next implementation slice is P2B
workspace/FileRef. V2 routes are registered but hidden unless both API and
canonical-write flags are enabled; feature-off 1.0 behavior remains the deployment
default.

UI/UX is an explicit Beta gate. Before Phase 3 implementation, the current Workbench
must be audited and three visual directions must be evaluated; the selected direction
then becomes the visual QA target for Web and mobile critical flows. Golden-loop
usability, accessibility, responsive behavior, product copy, failure/recovery states,
and transcript-free Evidence review are release evidence rather than optional polish.

## Release Blockers and Proof Gaps

1. Create a fresh WAL-consistent production database backup and prove restore and
   migration on an isolated copy. Do not directly stamp or upgrade the unversioned
   live database.
2. Repair and reverify the public worker bundle/manifest/checksum split.
3. Build from a clean immutable main commit using the supported toolchain.
4. Prove current React Native Android cold start and timeline/notification behavior
   on a physical device; keep WebView and React Native validation separate.
5. Prove Windows signing, macOS signing/notarization, and iOS signed-device delivery
   separately before making those distribution claims.
6. Complete cross-agent Workbench acceptance rather than treating code/test
   presence as real workflow acceptance.

## Safety Constraints

- Do not deploy from a feature/research worktree or replace the production database.
- Deploy only immutable, reviewed main artifacts whose public hashes match one
  release manifest.
- Treat GitHub release publication and live `/downloads` publication as separate
  gates.
- Rehearse backup, schema adoption, health checks, and rollback from an exact
  production snapshot before any stateful migration.
- Preserve old API, worker, Web, WebView, React Native, desktop, CLI/MCP, and data
  contracts through capability negotiation and additive migrations.
- Keep the deployment overlay a thin shell; product code belongs in AgentHub-OSS.

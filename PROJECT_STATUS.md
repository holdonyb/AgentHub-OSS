# Hosted onboarding and first-use runtime — 2026-12-20

The active worktree is `feat/devin-hosted-20261220`. It contains the recovered website, onboarding, quota, model gateway and runtime work, including commits `e873dd7` and `d866a99`. See [the delivery contract](docs/HOSTED_ACCEPTANCE.md), [deployment](docs/HOSTED_DEPLOYMENT.md) and [provider setup](docs/HOSTED_GATEWAY.md). The earlier deployment notes below describe historical checkpoints.

The 1.5.0 pilot includes the Web, Windows, native Android and Android compatibility entry points. Hosted registration uses either a username or verified email. The first submitted task requests a metered per-member machine. Opening the client, registering and reading history should allocate no machine. The public pilot uses a local, demand-loaded provider. Hosted inference is distinct from self-hosted subscriptions, team model policies and explicit local workspace grants. The pilot does not collect payments.

The bilingual website, downloads and hosted application went live from `59306a4` on 2026-12-20. The [pilot record](docs/HOSTED_PILOT_150.md) separates the GCP machine exercise, provider exercise, installed-client observations and deployment boundaries. The application and API advanced to `fe75a67` at 16:31 UTC with a pre-upgrade backup. All 13 public deployment checks passed. The running image was verified against the actual HTTPS inference provider with a synthetic machine. The 1.5.0 client downloads are unchanged. Recheck the current release marker, active deployment state and cloud inventory for operational decisions.

## Historical checkpoints

## One-click small-server Docker candidate — 2026-12-18

## Elastic per-user cloud runtime — 2026-12-20

The branch now contains a user-scoped GCP runtime lease. Selecting the elastic cloud source on the Assistant panel creates one deterministic e2-small worker per Space member and profile on first use, waits for the Worker heartbeat before queueing inference, stops the VM after the idle deadline, and deletes it after the retention deadline. Provider-side deletion rotates the Worker identity before reprovisioning. A failed startup is deleted after the bounded provisioning timeout instead of remaining billable indefinitely. The manual cloud-runtime stop endpoint and status projection are available to authorized Space members.

Validation includes 21 focused API tests, 17 execution tests, 2 migration checks, Web Assistant tests and a production Web build. A real GCP lifecycle smoke created an e2-small, installed the Linux Worker, observed the lease become `ready`, forced idle stop, forced retention deletion, and verified the disposable tenant and cloud resources were cleaned up. The dedicated team control-plane VM is running the branch head and `/healthz` returns 200.

This is the elastic runtime foundation for the team-hosted flow. Public self-signup, billing/quota enforcement, domain-backed HTTPS, provider subscription login, and production rollout approval remain separate product work. The current GCP endpoint is a test deployment over HTTP and must be placed behind HTTPS before real credentials are used.

## Team Workbench continuation — 2026-12-18

This branch keeps the existing Organization, WorkGraph, runtime fencing and transparent-session model. Following the public Multica workbench pattern, the WorkGraph inbox now accepts bounded team search (`q`), project filtering, and execution/review state filtering. The response includes the visible project picker and echoes the effective filters. Filtering is applied after the existing Space/project access query, so an inaccessible project returns an empty result without becoming an existence oracle. The Web Mission Control queue uses the same endpoint, debounces search input, clears stale selection before a filtered refresh, and keeps the queue height elastic as filter controls expand or collapse.

The same Workbench continuation now exposes the existing WorkGraph project list as a real Project Center. It is a read-through view over `/api/work-graph/v2/projects` and the permission-checked project graph endpoint. It shows visible active and archived projects, active/running/review/attention counts, project work, and a direct return path to the existing filtered Mission Control queue. Inaccessible projects are never added to the picker. The project center does not create a second task model, grant execution rights, or reveal private workspace/session data.

The Workbench Knowledge entry is now live as a read-only projection of the existing versioned `/api/team/skills` catalog. It lists active and archived team skills, opens the selected revision content, exposes its digest and revision count, and keeps retry/error states explicit. It reuses the existing skill and project authorization checks and does not add a parallel knowledge store or grant model/file execution access.

The queue now also supports personal saved views. A saved view contains only the current lens, keyword, state and project filter, is stored in browser local storage under the authenticated member and space, and can be applied or deleted from the queue. It also supports saving an unfiltered team queue, while the search input follows the server's 160-character bound. It never stores Session content, files, credentials or permissions, and it does not create a shared-view API surface. This keeps the current WorkGraph authorization boundary intact while leaving room for a later explicitly authorized team-view feature.

The project graph reader follows the server cursor up to a bounded page ceiling and pins the returned graph version across pages. Opening Project Center also pauses task-specific orchestration polling until the user returns to a Work detail view.

Focused API regression: **15 passed** (`test_work_graph_api.py`), including the attention-lens regression that keeps failed execution visible even when no separate attention flag was persisted. Focused Web regression: **191 passed** across `apps/web/src/features/work-os` after adding the Knowledge panel and personal saved views, including the Project Center, the project-to-Work handoff, and the unfiltered team-queue view. Web production build passed. Empty filtered results are distinguished from an actually empty team, so the UI does not suggest duplicate creation. This is an additive discoverability slice, not a replacement for the existing WorkGraph or Organization execution path. General blackboard facts, shared team views, and a complete autonomous manager wake-up loop remain separate follow-up work.

The current branch `feat/server-one-click-20261218` contains the first shippable small-server path. It adds Linux and Windows Docker Desktop installers, generated stable secrets, optional Caddy HTTPS, loopback-safe defaults, per-install Compose project isolation, read-only/minimal-privilege API and Web containers, Node 22 alignment, shared protocol import fixes, and configurable PostgreSQL support. Local-file access remains an explicit Worker enrollment with workspace roots. The control plane never mounts a user's home directory by default.

PR #162 is open against `main`. Local onboarding assets passed (`6 passed, 2 skipped`), Docker Compose config passed, and a real temporary GCP `e2-medium` smoke VM built both images, returned `/healthz` 200, served the Web root and Worker manifest, created an owner, logged in after container restart, imported `agenthub_protocol` in the API image, and confirmed API/Web read-only roots plus non-root API. The VM and boot disk were deleted and the smoke resource query returned zero. Existing production GCP instances were not modified.

Remaining rollout boundary: merge after CI, then decide separately whether to deploy the Docker bundle to a dedicated team VM. A managed service still needs domain/DNS, backup policy, PostgreSQL/object storage decisions, provider credentials, and the existing Worker/local-file authorization flow. `PROJECT_STATUS.md` is a handoff record and must not be treated as proof of production rollout.

---
# Team Work verification candidate — 2026-12-17

Local integration against main `0edf461`. The existing release metadata is 1.4.1. This candidate has no new public tag or production rollout. See [team verification](docs/WORK_VERIFICATION.md) for controls, upgrade order, preflight and rollback.

- The task revision freezes automatic criteria. A leased Worker validates a clean Git candidate in a temporary copy. The server records per-check evidence, rejects stale or failed delivery, and rechecks grants and commit ancestry before merge. The merge preflight leaves branch updates to a protected merge actor.
- Agent profiles can select role-specific models. Checked plans can run independent steps with bounded concurrency. Web and native Team share execution evidence and review state. Granting review access does not grant access to an unrelated session, account or local directory.
- Migration head is `0033_cloud_runtime_leases`. PostgreSQL tests that change schema now create disposable databases, avoiding cross-test contamination from the changelog staging table. SQLite bulk timeline hashing compares repeated metadata in the same read snapshot and falls back to full rows on a change.
- Tested on Windows and an isolated Linux Worker. The Windows to Linux transfer, reconnect, identity, hash and revocation rehearsal passed all nine checks. A real Claude run completed two read-only tasks, automatic checks and scripted approval. Codex reported model capacity during a dependent step. The run stopped without switching identities. Verify a full Codex run when capacity returns.
- Web passed 608 tests and built. Desktop passed 42 tests. Native passed 341 Jest and five script tests plus type checking. Android approval was exercised on an emulator. The separate arm64 QA package launched on a locked physical device and was removed. The existing production installation was preserved.
- Keep production grants unchanged. A production rollout needs a reviewed main merge, release version and signed distribution artifacts, plus explicit provisioning of any execution identities. Inference-only Workers remain inference-only. Project scripts require independent local trust. The acceptance protocol is documented in [acceptance scripts](scripts/acceptance/README.md).

---

# Release v1.1.0 Preparation & CI Parity — 2026-12-01

Aligned all release assets, shared design tokens, public-export guardrails, and CI test suites ahead of `main` fast-forward merge and signed `v1.1.0` cross-platform release:

- **Public-export hardening**: Parameterized `scripts/install-vm-traffic-monitor.ps1` and `scripts/report-vm-traffic.ps1` to require explicit `-HostName` and `-KeyPath`, and added host/key-filename checks to `scripts/audit-public-export.py` (`0` findings).
- **Cross-surface design token parity**: Synced the Track D refined Light/Dark neutral palette into `packages/design-tokens/palette.json` and `apps/web/src/tokens.css`, keeping Web, Mobile Native, and Android resource themes aligned at >= 4.5:1 WCAG AA contrast (`designTokens.test.ts` 4/4, native theme plugin tests 5/5).
- **CI test alignment**: Updated `apps/mobile/android-ci.test.ts` to `versionCode 26` / `versionName "1.1.0"`, aligned 14 Alembic migration & legacy-rehearsal test suites to current schema head `0029_job_progress_index` (`105 passed`), and stabilized async delta/lazy-canvas assertions in `App.test.tsx` (184/184) and `WorkOsShell.test.tsx` (17/17).
- **Pre-release verification**: `release:version:check` (`1.1.0`), `audit-public-export.py` (`0` blockers), `mobile:test` (16/16), `desktop:test` (35/35), `mobile:native:test` (260/260 + 5 Node tests), `client:core:test` (11/11), `worker:cli:test` (21/21), `web:test` (546/546), mapped `tsc --noEmit` for Web & Mobile Native (`0` errors), and `scripts/build-worker-bundle.py` all passed.

---

# Full-Stack Performance & Modern UI Elevation (Track D / Gate G1.5) — 2026-12-01

Completed Track D (D1a–D3) on `integration/team-design-20261109` on top of Gate G1 (`2ec4b52`), delivering measured 7x–27x SQL reductions, 50%+ Web chunk cuts, sub-5 ms live browser typing latency, non-blocking Mobile Native startup, lazy Desktop Island windowing, and unified Light/Dark visual polish across Web, Desktop, and Mobile Native:

- **D1a (`798269f`)**: Eliminated hot-path N+1 queries and the `GET /timeline` DB write lock; added 10 idempotent SQLite composite indexes (`_ensure_compatible_indexes`; PG indexes deferred to a future Alembic migration), SQLite WAL/cache/mmap pragmas, `?session_id=` pushdown on `GET /api/jobs`, and unified `timeline_digest` on `GET /api/sync/session/{id}` (`GET /api/sync/inbox` 375q -> 14q / 26.8x; `GET /api/organization` 364q -> 19q / 19.2x; `GET /api/jobs?session_id=` 263q -> 22q / 12.0x; `GET /api/sync/status` 405q -> 29q / 14.0x).
- **D1b (`96393f4`)**: Eliminated unrelated `getComputedStyle` reflows in `useDialogFocus.ts`, fused `renderAssistantMarkdown` into single-pass sanitize + bounded LRU caches, memoized `AssistantTurnItem` and `TimelineText` (with lazy portal JSX and ref-stabilized callbacks), repaired broken `App.tsx` `useMemo` chains, parallelized visibility-gated `syncNow()` (dropping `GET /api/sync/status` when `timeline_digest` is present + structural bailouts), lazy-loaded `byted-ailab-speech-sdk`, `WorkCanvas`/`@xyflow/react`, `ExternalConnectionsPanel`, and `PrivacySettingsPanel`, and added Rollup `manualChunks` (`index.js` 663.91 kB -> 325.11 kB, `WorkOsShell.js` 353.27 kB -> 154.36 kB).
- **D1c (`2cd7e86`)**: Mobile Native `listJobs(sessionId)` pushdown, non-blocking cached theme startup, `freezeOnBlur` + memoized `navigationTheme` + organization notification deep-linking in `MainTabs`, `React.memo` on `RichMarkdown`/`SessionRow`/`TimelineItemRow`, `AppState` background-pause silent polling, and FlatList virtualization tuning across all 7 FlatLists; Desktop Electron lazy `islandWindow`, `ready-to-show` reveal, dark/light theme-aware `backgroundColor`, and adaptive Setup HTML.
- **D2 + D3**: Unified `--ah-*` design tokens (`tokens.css`, `workspace.css`, `styles.css`, `organization.css`, `assistant.css`, `external-connections.css`, `privacy-settings.css`, `voice-actions.css`), eliminated hardcoded white modal surfaces and 24 blue focus-halo panel shadows, lifted `10px` Chinese metadata to readable scale, added CSS `content-visibility: auto`, fixed inline Markdown bold rendering and selected tab badge contrast, and refined Mobile Native typography/status dots/pills (`theme.ts`, `SessionsScreen`, `SessionDetailScreen`, `MainTabs`). Live headless Chrome verification across Desktop 1440×900 (Light/Dark) and Mobile 390×844 (Dark) confirmed `0` console/page/5xx errors, `0 px` mobile overflow, and `3.35–3.94 ms` avg (`4.7–4.9 ms` p95) composer typing latency. Full measurements recorded in [performance & UI benchmark report](docs/testing/PERFORMANCE_AND_UI_BENCHMARK_2026-12-01.md).

---

# Autonomous project manager loop & organization completeness (Track B / Gate G1) — 2026-12-01

Completed Track B (B1–B5) on `integration/team-design-20261109` on top of hardened `worker.infer` baseline `853fe23`, with zero schema migrations (`0029_job_progress_index` preserved):

- **B1 (`b54ec92`, hardened in `d99b8f2`)**: Pre-dispatch independent reviewer availability validation in `organization_runtime.py` and `OrganizationExecution.tsx`, aligning executor/verifier/reviewer role maps with `orchestration_service`, requiring `profile.status == "ready"`, and preventing single-reviewer deadlock in `work_guard`.
- **B2 (`723c28c`, hardened in `d99b8f2`)**: Added objective-wide read-only manager tools (`list_objective_work` and extended `read_project_work`) with per-project `project.read` + `allow_model_send` checks, `AssistantReference` registration for revocation hiding, stripped peer session/receipt metadata, and strict run pinning (`_pinned_run`) so superseded or mismatched runs are never served as current evidence.
- **B3 (`b03cae6`, hardened in `291069f`)**: Upgraded `organization_followup.py` to a durable completion/blocked/dependency-ready event inbox (`GET /mandates/{id}/followup/inbox`) with `advisory` vs `bounded_replan` modes, strict tool whitelisting (`FOLLOWUP_REPLAN_TOOLS`) across `assistant_execution` and `assistant_service`, authority ceilings, concurrency/attempt/turn caps, persisted restart cursors, live objective access checks on inbox reads, and snapshot-pinned `validate_source`.
- **B4 (`01586b4`)**: Added immutable `supersede` and `withdraw` actions on `OrganizationDecision` (updating `handoff.decision`, `execution_context`, `list_objective`, Web `OrganizationPanel`, and React Native `TeamScreen`); added permission-filtered organization-scoped notifications (`organization_objective`, `organization_responsibility`) with live revocation hiding across listing, transitions, and Expo push dispatch; hardened `useDialogFocus.ts` against narrow-screen iframe `MutationObserver` and `getComputedStyle` errors.
- **B5**: Added `test_organization_two_project_e2e.py` exercising two real isolated Git repositories, 3 accounts, rejection -> bounded repair -> coordinator restart recovery -> cross-member read -> responsibility handoff -> decision supersede -> evidence-bound acceptance; fixed `test_organization_migration.py` against `0029_job_progress_index`; added `test_organization_postgres.py` (gated on `AGENTHUB_TEST_POSTGRES_URL`, blocked locally because Docker Desktop resides on a 0.07 GB free `D:` drive and no local PostgreSQL binary is installed); refreshed [multi-member acceptance ledger](docs/testing/ORGANIZATION_MULTI_MEMBER_ACCEPTANCE.md).

Two independent read-only security audits (Audit #1 after B1–B2, Audit #2 after B3–B4) caught and resolved 6 blocking defects in total and closed with **PASS (0 blocking)**. Full Gate G1 verification and Track D (full-stack performance & modern UI elevation) follow next.

---

# Dedicated team inference workers hardened and committed — 2026-12-01

Audited, hardened, and committed the 2026-11-20 `worker.infer` dedicated inference worker work on `integration/team-design-20261109`. An independent read-only security audit and broader regression run caught and closed three issues before commit:

- `grant_worker_creator()` now grants only `worker.read` and `worker.manage` (excluding `worker.infer`, `worker.execute`, `file.*`, and `session.*`) when enrolling/registering an inference-only worker, preventing silent cross-identity inference access for enrolling admins.
- `_capable()`, `require_worker_access()`, and `visible_worker_ids()` now enforce `INFERENCE_ONLY_CAPABILITIES` for inference-only workers so legacy `worker.execute`-only grants cannot leak `worker.read` or `worker.execute` visibility.
- `assistant_execution.validate_route()` / `validate_job()` fail closed on missing/mismatched `worker_id`/`backend` (fixing `test_revocation_stops_native_claim_api_poll_and_persisted_answers`), `Settings.inference_only_worker_ids` accepts empty/comma-separated/JSON formats without crashing startup, Linux Worker `_resolve_inference_only_backend()` fails closed on empty/invalid env values and supports `--machine-name`, `ResourceAccessPanel` disambiguates multi-worker hostnames and legacy empty-permission grants, and the systemd template defaults `AGENTHUB_WORKER_MAX_CONCURRENT_JOBS=1` before `EnvironmentFile=` with kernel/privilege hardening.

Verified: affected API & Worker pytest **76 passed** (`test_assistant_execution`, `test_assistant_inference_worker`, `test_resource_access_edges`, `test_remote_projects`, `test_organization_manager`, `test_organization_runtime`, `test_organization_followup`), Web `ResourceAccessPanel` **8 passed**, Web TypeScript mapped to worktree `@agenthub/protocol` passed (`exit 0`), `release:version:check` passed (`1.1.0`), independent security re-audit passed (`0` blocking defects). `audit-public-export.py` reports only 2 private-domain strings in historical status/test docs (`PROJECT_STATUS.md:91`, `docs/testing/TEAM_DESIGN_MERGE_2026-11-09.md:27`). No production deployment, public push, or file deletion performed yet.

---

# Dedicated team inference workers — 2026-11-20

The integration worktree adds `worker.infer`, a dedicated Worker mode limited to one backend and exact inference assignments, independent per-identity Compose volumes, and a native systemd service template. Setup and grants are documented in [Team sessions and cloud](docs/TEAM_SESSIONS_AND_CLOUD.md#团队专用推理节点). The server rechecks the initiating member's original grant version at claim, on the lease, and before consuming an inference result. Project-file scope and model consent remain separate. Ordinary Workers retain their existing inference authorization.

Focused tests passed for API and grant enforcement, Linux Worker behavior, the Web permissions panel and Web TypeScript. GCP test containers ran non-root with a read-only root, separate identity and Worker volumes, and no Docker socket. Current GCP Docker rejects Codex 0.167.0's read-only sandbox namespace setup. The Worker refused startup before registration. Two native transient systemd services on the same GCP host used distinct unprivileged users and private state. Both passed the Codex sandbox check and denied a sandboxed file write. Each was prevented from reading the other's synthetic state. The existing GCP service remained active. Disposable services, state, Docker resources and staging were reclaimed without creating a VM.

The integrated changes have no production deployment or second real provider identity yet. Next acceptance is two provider-authorized execution identities, each linked to its intended member, and a scoped read-only WebCodex call using each identity. Provider authorization, quotas and enforcement remain external. The native systemd path has the verified sandbox prerequisites on the current GCP host.

---

# Internal team runtime isolation audit — 2026-11-20

The current native model route selects a Worker, a Codex or Claude backend, and a model. Each Worker uses its installed CLI's current authenticated identity. Live GCP has the existing Codex systemd user service and a Docker binary. The repository Compose file packages the API and Web, and the GCP pilot does not provision per-identity containers. There is no team workflow yet for onboarding multiple authorized runtime identities, assigning them to members, and isolating their credentials and workspaces.

The verified WebCodex bridge pins the remote project and checks the current member, project-file grants and model consent before and after reading. The existing file-only conversation is private and limited to one project. Goal-linked session sharing is separately authorized. Native inference registration and job authorization currently rely on `worker.execute`, which is also used by native session entry points. The proposed first internal pilot needs a dedicated inference permission for member-granted runtimes alongside the existing file permissions, and per-identity execution isolation on GCP. Provider authorization should come from approved team accounts or an organizational API arrangement. Payment is outside this phase.

Remote projects, team session sharing, and native inference regression suites passed 28 tests. The audit queried the live Worker read-only and did not change deployments or member grants.

---

# Windows desktop and WebCodex acceptance — 2026-11-20

The existing WebCodex connector read AgentHub-OSS through the online Work Windows Runner. Separately, the production AgentHub API at `3dc8640` ran a one-project file-only thread through the existing GCP Codex Worker and the dedicated read-only Windows bridge. Turn `atu_f952fc1249a54c9d8fbab80c15f315d8` completed with two successful subscription-backed inference jobs and exactly one file read. It returned `README.md` lines 1–4, headed `# AgentHub`, with SHA-256 `331f9b95d8dbeb73334a798e7a73799e9c05399e8f33d636fac7e04769fa6378`, matching the direct connector. The first acceptance poll classified `processing` prematurely, so verification resumed against the same persisted turn. Both short-lived API credentials were revoked and rejected with HTTP 401. Production grants were untouched, transient staging was removed, and no GCP infrastructure was allocated.

Windows desktop TypeScript and 34 desktop tests passed. The packaged Electron runtime loaded first-run setup, saved the loopback address through the native bridge, signed in as an isolated member, and opened the shared goal in Organization at 1306×823 with no captured renderer exceptions. The test used the exact Web payload from `3dc8640`. Electron's application window was verified through local debugging because the Browser plugin cannot attach to a native executable. The first NSIS package attempt exhausted the system drive cache. The next attempt put packaging caches on E: and reused the same unpacked candidate.

The final Windows x64 portable EXE repeated the full desktop smoke after self-extraction. No renderer errors were captured, and no framework overlay appeared. Local package: `E:/Work/AgentHub-OSS/artifacts/team-2026-11-20/AgentHub-1.1.0-3dc8640-windows-x64.exe`. SHA-256: `22f455829fd6e9b4ba0cf020c51436a3bcc9f82f825b41d0b6e5ae609310d5c3`. Authenticode status is NotSigned. Screenshot: `E:/temp/agenthub-desktop-cloud-20261120/desktop-portable.png`. Verified the test tray process and both local listeners stopped, then removed the disposable database, fixture credentials and duplicate runtime binaries.

---

# Android handset acceptance — 2026-11-19

Built and installed a standalone preview of `3dc8640` on a Huawei NOH-AN01 running Android 12. The low-space local build reused the verified November 9 native preview shell, regenerated the current Expo/Hermes application bundle, and verified that its 1,598 other non-signature APK entries were unchanged. The debug signature, alignment, and Hermes libraries passed inspection. The installed APK hash matched the local artifact. The separate official Android application stayed at its existing version.

The phone and PC used independent accounts against an isolated API built from `3dc8640`. On the phone, the receiving member opened the current formal decision and accepted the handoff. The PC owner's API query verified the recipient as the sole active owner. The phone displayed the automatic sharing label and answer, loaded a 10,514-character original message, and displayed its tool arguments and result. When the owner withdrew sharing, the phone cleared the loaded content during polling and stayed in the team view. No fatal crash signal was recorded for the running preview.

APK: `E:/Work/AgentHub-OSS/artifacts/team-2026-11-19/agenthub-team-3dc8640-preview.apk`. SHA-256: `6a3ae57951e2bfafb2453e9241ab997aa5a661a893bac0fc6d8d67e6f866b059`. This is a local Android acceptance package. Production signing and distribution are pending.

Signed out of the test account and restored the preview's production login URL and the original phone keyboard. Verified the test listener stopped and removed the disposable database, redundant APKs, USB reverse route, and device scratch files. The host blocked recursive removal of the staging directory, so build caches and test scripts remain at `D:/agenthub-native-acceptance-14e1a1ca`.

---

# Team collaboration Web and API release — 2026-11-19

Production Web and API run `3dc8640541c731d501af74df702c57ef95996d55` from `integration/team-design-20261109`. The new goal flow includes member-controlled session sharing, accepted handoff with source evidence, project-scoped cloud file reads, a configurable independent review profile, opt-in review after acceptance, and explicit skill publication from accepted work. The review can recommend next steps and has no tool permissions. WorkGraph continues to advance authorized dependencies. The database schema is `0029_job_progress_index`.

Final affected suites passed 71 API tests and 53 Web tests, including concurrent scheduling, restart, and revocation. Web types and the production build passed. All 15 published Web files matched the release manifest. Production health returned 200, the API exposes both new routes, and the existing Worker remained active. The latest release changed no Android source after the prior 258 native tests. The completed phone-sized browser test used a separate login.

The release rehearsal ran with a disposable synthetic database on the API host. The second account read a real Windows project through the existing bridge. The check covered write denial and access withdrawal. A separate inference on the existing GCP Codex subscription returned the expected result. These checks did not compose a single live cross-member GCP inference and Windows read. Production accounts and grants were untouched. No GCP infrastructure or credentials were created. The GCP test directories and production release staging were independently verified absent.

The cutover wrote a successful receipt before a final shell check mistook its proof file for a scratch directory and returned status 1. Verified the live commit, public assets, and service status independently before removing staging. The private release script now checks for scratch directories explicitly. The rollback receipt and previous Web entry are retained at `/opt/agenthub-backups/agenthub-team-20261118-180910-3dc86405`.

---

# Session sharing and cloud read-only access — 2026-11-19

The team integration worktree retains the captured November frontend refresh and the objective handoff batch. Web members can opt into automatic publication of their own new, objective-bound, read-only assistant conversations. The start time and source grant version are recorded per member. Explicit publication remains available, and Android identifies automatically shared conversations in its reader.

The browser test exposed a race between an independently refreshed list and conversation tail. Web now checks the authorized list and refreshes the tail in order. Every denied read clears displayed content and in-flight pages through the same path, with a visible reason. The API repeats authorization after collecting page content. This covers a source that changes while a reply is being built.

The cloud project card shows effective file access and offers a one-project read-only conversation with its own history. File-only turns use the member's current read grant and model consent, and cannot delegate work, read other sessions, modify files, or switch to another project. The selected inference runtime remains governed by its own permissions. Also fixed a WorkGraph recovery issue. A confirmed plan save releases its navigation lock as part of the same transition that closes the dialog.

Tested 37 API cases, all 258 Android component tests, and all 537 Web tests across two runs. Forty Web files passed in the full run. Two App cases hit the default five-second timeout, then the complete App file passed all 184 tests with a 15-second limit. Web and native type checks and production Web bundling passed. Real local browser flow with two independent test accounts verified a complete 10,000-character conversation, no visibility of the older private session, removal and notice after withdrawal, and the narrow-screen project read-only entry. The browser fixture uses a simulated bridge and lacks a live model. The inbox preview iframe emitted a MutationObserver error. Desktop logs were clean. Android hardware was absent. Live cross-member GCP and Windows file access is the next field check. [State and authorization rules](docs/TEAM_SESSIONS_AND_CLOUD.md#跨层状态与验收)

---

# Objective handoff — 2026-11-19

First implementation batch is in the integrated `integration/team-design-20261109` worktree. Organization goal details show the latest formal decision for the current objective version, linked responsibilities, the current and incoming owners, and handoff notes. Web jumps to the original decision and opens linked WorkGraph evidence. Android's Team screen renders the same goal projection and opens original evidence with the existing WorkGraph read endpoint. The intended recipient can accept inside the goal. Existing assignment version checks protect against concurrent acceptance. Handoff evidence references only the linked current run and task revision. Reads use existing objective, responsibility, and project permissions.

Local checks passed for the production Web build, Web and native TypeScript, 39 API tests, 10 Web tests, and 11 native tests. The type checks mapped the workspace protocol source explicitly because this checkout reuses another worktree's installed dependencies. Two isolated logins on the local production build verified desktop and 390px Web: recipient opened the decision, accepted, opened the retained report, and the sender saw the new owner on refresh. API coverage includes out-of-scope reads, removed grants, current-versus-prior evidence, concurrent acceptance and objective-version changes. The narrow iframe emitted a MutationObserver console error while all scoped interactions passed. Desktop tab reported no errors or warnings in the checked flow.

Next checkpoint: physical Android and first-time human handoff. No phone was connected or advertised through ADB during the run. Development remains local pending that checkpoint. The next planned work is task-session automatic sharing and cross-member cloud read access to a specified project.

---

# Team patterns audit and local safety fixes — 2026-11-14

Continued in the integrated `integration/team-design-20261109` worktree from `f3345d7`; the canonical dirty checkout remains preserved. The supplied security lecture was read and live code audited. AgentHub has durable shared organizational facts, scoped manager dispatch, independent-review scheduling and bounded deterministic repair. It does **not** yet have completion-triggered manager replanning or an objective-wide manager tool for other members' results. A single selected profile can also leave independent review waiting. Full two-project native recovery/acceptance, PostgreSQL concurrency and real-person usability remain open.

Fixed two reproduced local defects: read-only manager work previously gained write authority when repair fell back to a broader mandate; repair now preserves the pinned execute-step ceiling and stops with a durable attention signal when authority/run/revision cannot be established. Shared execution context previously mixed historical runs with current evidence; current/dependency runs are now pinned, repair predecessor evidence is explicitly historical and versioned, and per-source authorization remains enforced.

Validation: manager/runtime/reconciliation/remote-project tests **40 passed**; final context tests **4 passed**. Review caught feedback loss during authority reconciliation; a failing regression reproduced it, the correction preserves feedback separately from diagnostic signals, and final manager/runtime/reconciliation tests **33 passed**. Across batches this covers **45 distinct tests** (33 final core, 8 unchanged remote-project tests, 4 context tests). The overlapping context/runtime batch **21 passed** is not additional coverage to sum. New repair regressions first failed twice; new context regressions first failed twice, confirming both bugs before their fixes. Existing Pydantic `schema` warning remains. No migrations, frontend changes, production rollout or new access grants were performed. These are code-boundary tests with synthetic model responses, not proof of general prompt-injection resistance. Read [audit and remaining work](docs/testing/TEAM_PATTERNS_AUDIT_2026-11-14.md). Latest verified deployed behavior remains the dated records below; today's patches are local pending release.

---

# Frontend/team integration — 2026-11-09

Active integrated branch: `integration/team-design-20261109`, worktree `.worktrees/team-design-20261109`. Latest frontend design is merged onto the deployed team/cloud source; original canonical design files remain unchanged. Web 531 tests and production build passed; native 257 tests + 5 script tests and typecheck passed. Real Huawei phone + desktop with independent test accounts passed full-session reading, pagination, receiver-confirmed handoff and unpublication clearing. Standalone Android preview installed and verified; production Android package was preserved.

Read [integration evidence](docs/testing/TEAM_DESIGN_MERGE_2026-11-09.md). Web source `fdc3e6b` was published to the configured production HTTPS console alongside an isolated debug-signed preview path. Public HTTPS hashes verified for 15 Web files, the preview APK, and the unchanged official updates page. API health returned 200; API/Worker PID and start time, official downloads, and updates hashes were unchanged. This was not production-signed Android delivery; exact host URLs, rollback paths, and private evidence remain in the private deployment overlay.

The previous GCP authentication follow-up below is historical: real cloud Codex → WebCodex → local README read succeeded after the `1836da5` fix, with complete shared tool records verified; temporary operator token was revoked. Live API stays at that snapshot for this frontend-only release.

---

# Live deployment and cloud pilot — 2026-11-08

Authentication follow-up: GCP device login succeeded. Real native inference ran, but its first file-tool attempt exposed a closed-savepoint error: the native scheduler wrapped a remote tool's durable pre-dispatch commit in a transaction context. The unknown turn is retained. The correction separates remote consumption from local atomic savepoints, persists a bounded round claim and rotates the turn token to fence competing schedulers. Uncertain writes remain non-replayable after a crash. Native/remote/API async regressions **24 passed**; read/concurrent-scheduler and uncertain-write/expired-claim checks **2 passed**; organization-manager/session checks **10 passed**. Batches overlap. Deploy and rerun the real cloud read before claiming acceptance; pending-login statements below are historical.

User explicitly authorized updating the existing AgentHub and selected GCP server, initially owner-only / AgentHub-OSS / read-only. API/Web is deployed at the existing site; schema is now `0029_job_progress_index`. Isolated production-copy migration preserved all baseline row counts and passed SQLite quick_check. Full source and frozen database backup is retained in the private overlay deployment record. GCP `gcp-codex` Worker is online and discovers only an isolated empty session home. It uses the existing ChatGPT credential store without copying it, but actual authentication is expired; stored login metadata was insufficient to establish usability. A separate WebCodex user/Runner exposes one local AgentHub-OSS project, has only runtime/project read scopes and rejects other projects. Windows login startup is configured through HKCU Run after Task Scheduler registration failed with C: full; no unrelated files were deleted.

Preserve the first failed inference (lease cancellation) and second failed inference (old Codex strict configuration unsupported). Corrected the deployment runtime to the prior service's Python 3.12.12. The deployed partial index removes whole-Space progress scans: live query 0.000090 seconds, thread response 0.106 seconds; receipt/index tests **3 passed**. Installed a dedicated Codex 0.167.0 for the GCP Worker, preserving the global CLI. Actual invocation then returned expired authentication; user device login is pending. Added sanitized auth/quota/runtime error classification, native inference Worker tests **15 passed**. The public download/update page is `/updates/`; deployment identity and bundles are tracked in the private overlay record.

Live server → WebCodex → Windows read of README lines 1–8 succeeded. Write access is denied; disabling the binding prevents reads; unpublishing the session prevents shared access; both settings were restored to the authorized pilot state. These are direct service integration checks, **not** a successful GCP model round-trip. Next: user reauthenticates the GCP account, then verify one actual cloud model read plus the complete shared tool record. Real multi-person takeover, added members/computers, write access and native mobile release remain outside completed acceptance. Earlier checkpoints below are historical; their pending-deployment/approval statements are superseded by this checkpoint.

# Task session transparency and cloud bridge — 2026-11-08

User confirmed that “筛选” means the complete task **session**, and selected the existing GCP Agent server for cloud Codex. Implementation continues in this worktree; all pre-existing uncommitted Companion/organization changes are preserved. No production deploy, worker registration, remote grant or actual remote file mutation occurred.

Added objective full-transparency mode and explicit per-session publication of canonical execution sessions and goal-only assistant conversations. Full recorded messages/tool payloads are paged without text truncation; the Web panel refreshes the visible tail, clears revoked content and aborts stale reads. Original publisher membership/project/worker grant epochs, goal scope, source references and deletion guards are rechecked. Shared viewing does not confer machine control; accepted responsibility handoff and existing WorkGraph run controls remain authoritative.

Added optional server-mediated WebCodex `read_remote_file` and `apply_remote_patch` tools to existing API/native assistant routes. Private connection aliases are pinned to exact Space/project/remote-project identities. Explicit member grants, project capabilities, selected per-turn authority and model consent are required. Single-file add/update uses `exact_unique`; no shell/delete/move tool is exposed. Pre-dispatch receipts prevent repeating uncertain writes, preserve full tool arguments/results, and withhold results after in-flight revocation. Revocation remains possible if the bridge configuration disappears. No new tables/migration: existing settings and mutation receipts are reused.

Runtime corrections: metadata edits preserve content_version; semantic criteria/description/scope edits invalidate evidence. Unclassified execution failures create a reconciliation signal and keep the original run; only review rejection or explicit member feedback creates bounded repairs.

Validation: combined API regression **60 passed** (organization, full sessions, runtime, reconciliation, remote bridge, native assistant, multi-account manager); Web organization/assistant **25 passed**; TypeScript/Vite production build passed. Real in-app browser with isolated SQLite and synthetic accounts verified full conversation/tool details and 390px layout with no horizontal overflow. No production data used. A focused post-refactor session check is recorded in the acceptance note. Existing warnings: Pydantic schema name, stale Browserslist data, large main bundle.

Read-only GCP checks: Codex CLI **0.140.0**, **ChatGPT login**, required isolation flags available; no AgentHub user-level unit found. GCP → existing WebCodex MCP discovery and `exact_unique` patch **dry-run succeeded** without file mutation. Existing service lacks `write_project_file`; implementation uses supported `apply_patch` instead. Cloud Worker enrollment, actual cloud model round-trip, production API/Web release and project/member authorization remain pending. Production PostgreSQL and real multi-human usability acceptance from the prior checkpoint remain open. Dida tooling was unavailable.

Usage, private config shape and concrete rollout scope: [TEAM_SESSIONS_AND_CLOUD.md](docs/TEAM_SESSIONS_AND_CLOUD.md). Final focused check: organization + sessions **16 passed**, including preserving paused state on metadata edits. [Acceptance note](docs/testing/TEAM_SESSIONS_CLOUD_2026-11-08.md). Production approval was requested for the existing AgentHub plus the selected GCP server, initially only this user and the AgentHub-OSS project with read access; the answer is pending. Do not infer blanket local-file authorization. Before-state copies for this turn are outside the repo at `E:/Work/contexts/survey_sessions/agenthub-20261108-before/`.

# Organization implementation checkpoint — 2026-11-03

The user authorized implementation ("好，开始做吧") and explicitly requires multi-person collaboration tests. Worktree `companions-team-20261030`, branch `feat/companions-team-20261030`, live base `a4eb2de`. Prior shared-skills and Worker CLI edits are preserved. No commit, production change or deployment occurred. Organization availability defaults off.

Implemented: additive schema/migration `0028_organization` after `0027_shared_skills`; shared objectives, persistent responsibilities, accepted owner handoffs, versioned decisions and auditable conflicts; exact task/projection/run acceptance and revalidation; mandates pinned to accepted assignments, original project/profile grants and model-context consent; Space/goal/mandate attempt and concurrency limits covering manager inference and work leases; independent reviewer/profile/runtime selection; bound cross-project dependencies with combined cycle checks; bounded failure/feedback repair retaining prior failures; Web organization/execution panels and separate objective conversations through existing assistant tools. All work uses the existing WorkGraph scheduler, Jobs, leases and artifact evidence.

Latest validation batches overlap and must not be summed: organization/runtime/admission **32 passed**; affected assistant, native inference Worker, API inference, work/provider and atomic dependency regression **71 passed**; independent three-account/two-manager parallel dispatch and common acceptance **1 passed**; decision-conflict/rollback/revalidation/feedback checks **4 passed**; Web organization/assistant/navigation **27 passed**; final Web typecheck and production build passed. Earlier broad API regression **138 passed** predates the final manager additions. The temporary global-savepoint regression was corrected and relevant tests rerun successfully. Logs/XML live in `.runtime/organization-validation/`.

Actual browser evidence: three independent origins with separate cookies/cache and synthetic users; proposed/accepted handoff and two concurrent target edits, one rejected without losing input; zero console errors; 390px page/panel without horizontal overflow. Actual native evidence: one read-only Codex subscription job through organization admission, lease, Worker claim, isolated Git workspace and canonical artifact evidence; random marker matched, repository clean, one attempt, no heartbeat failures. This is not a complete two-project native exercise. Browser tabs were closed and this task's preview API/Vite processes stopped.

Read [organization usage](docs/ORGANIZATION.md), [dated implementation verification](docs/testing/ORGANIZATION_IMPLEMENTATION_2026-11-03.md), [multi-member matrix](docs/testing/ORGANIZATION_MULTI_MEMBER_ACCEPTANCE.md), [design](docs/superpowers/specs/2026-11-03-organization-operating-layer.md) and [O1–O4 checklist](docs/superpowers/plans/2026-11-03-organization-operating-layer.md). O1 is verified; O2/O3 core code is present; complete O4 acceptance remains open. Dida integration was unavailable.

Next: complete two-project native integration failure → independent review → repair → coordinator restart → executor replacement → common acceptance; PostgreSQL concurrency/constraints/recovery; three-real-person usability exercise and native mobile entry/latency. Decision supersede/withdraw and organization-specific notifications remain unimplemented. Keep these pending; three automated accounts do not establish three-person usability. No release is authorized by this checkpoint. Earlier Companion/shared-skills scope below remains active.

# Active implementation — 2026-10-30

Worktree: `companions-team-20261030`; branch `feat/companions-team-20261030`; base `83705d0`.

The current user request is to implement the companion, cross-repository/cross-agent continuity, native subscription inference, result/mobile workflow, and enterprise governance discussed in the Cindy research. The user additionally prioritizes visible command progress and responsiveness. The ordered product contract and acceptance ledger are in [COMPANIONS_AND_TEAM.md](docs/COMPANIONS_AND_TEAM.md).

Current changes (not released): observed command receipts with worker execution/return milestones and access fencing; Web progress cards; durable native manager inference rounds using existing Jobs, explicit native model-source selection, server-mediated tool calls, source revalidation and no paid fallback. Private companion profiles now store user-authored preferences/memory, project associations and a default route; each turn pins its profile revision, and project revocation hides derived answers. Web companion settings are connected. Additive migrations `0024_assistant_execution` and `0025_companions`.

Next implementation slice: explicit session handoff/review API and desktop/narrow-screen entry now carry goal, observed completed/pending steps, acceptance criteria, checkpoints and known file/workspace versions. Preview hashes reject stale context; request keys survive disconnects and prevent duplicate execution; source revocation blocks both claim and persisted-content reads. This starts a fresh native session on the same workspace and does not yet transfer a canonical WorkGraph lease. API manager requests can now opt into `Prefer: respond-async`: persisted rounds acknowledge immediately, recover queued work, stop on cancellation, and require explicit retry after a lost provider response. Existing synchronous clients retain their contract.

New validation: handoff API **3 passed**, Web handoff **2 passed**, combined Web assistant/handoff **16 passed**, TypeScript passed. Async API focused tests **4 passed** after isolating the background scheduler for deterministic claim/revocation tests. The initial broader run had **45 passed / 3 failed** from these scheduler-racing test cases; the corrected focused cases passed separately. All use fake model responses. No additional real model tokens consumed. In-app preview still has no attached browser tab; visual inspection remains outstanding.

Canonical project work is now connected: a turn can explicitly authorize up to five selected projects and a read/write ceiling. Server tools create at most one canonical WorkGraph task per selected project, activate bounded execution/verification/review steps, and create the existing run control in the same transaction. Per-turn scope and task links use additive migration `0026_assistant_work`. Source permissions propagate to later run dispatch and execution claims. Main conversation cards show execution and acceptance separately, expand executor receipts and open the existing Work UI for review/rework. Canonical task continuation routes to existing executor controls; the session handoff endpoint refuses to fork a competing continuation for canonical work or a still-running source.

Project-work evidence: focused work/migration/handoff **13 passed**, including two projects and inherited source revocation; initial combined work/native/provider/migration **23 passed / 1 failed** from an old fixed tool count, corrected provider **5 passed**. Web manager/navigation **19 passed**, handoff/navigation **7 passed**, TypeScript passed. The final navigation consumption latch is being rechecked with bounded Vitest workers (the previous unrestricted runner was slow on this host). No live worker project execution or browser/native UI acceptance is claimed.

Evidence so far: the broad assistant/provider/receipt/migration/worker run reported **227 passed, 2 failed**; both failures were old exact heartbeat dictionaries missing the new capability, and the corrected cases passed separately (**2 passed**). Companion integration/assistant regression run reported **48 passed, 1 failed** (revocation HTTP code expectation); the corrected companion and migration set passed (**8 passed**). Web assistant/reading tests **16 passed**, companion settings retry test **1 passed**; TypeScript passed after companion UI integration. Logs are in `.runtime/`. The first CLI probe inherited an app-isolated CODEX_HOME without CLI login. The normal native CLI home is already authenticated: one real Codex gpt-6.1-sol smoke request returned `ready` with zero tool calls; evidence is `.runtime/native-smoke.json`. No login state was modified. Claude OAuth returned 401 (expired), so further Claude sampling is suspended to conserve the user's quota. This smoke validates the native inference adapter, not the complete remote-worker workflow. No credentials copied and no production changes made.

Still required: real UI inspection (in-app browser webview failed to attach twice; documented troubleshooting was exhausted, no tabs created); full worker/native e2e beyond the minimal adapter smoke; shared versioned skills; WorkGraph orchestration and cross-engine handoff/review; full results/native-mobile integration; team governance; remote-assistance integration; deployment/package validation. Preserve the complete scope across context recovery. Do not treat this handoff as completion.

---

# Project Status

## Forward native session-start discovery repair — 2026-10-20

This independent worktree is `E:/Work/AgentHub-OSS/.worktrees/claude-start-discovery-20261020`,
branch `fix/claude-start-discovery-20261020`, based on sealed release
`aee68d8f51af768c33e84de505edeea1c26b62af`. The sealed manager-reading tree and
running services are not modified by this work.

Real release acceptance found that Claude print mode completed its synthetic
reply and wrote a transcript, but session-start failed because the incremental
discovery path did not see a new project bucket absent from Claude history.
The focused repair adds that exact bucket to before/after discovery (even if the
entire native provider root is created by the first launch), parses its
complete direct-file baseline, and retains global fallback, new-ID checks,
exact workspace matching and normal session publication. It does not recursively
scan other projects. A large existing target bucket still incurs a complete
baseline read; avoiding old IDs falsely becoming new takes precedence over
paging this baseline.

The original source reproduced the failure with the first added regression.
The initial repair passes **180 tests**: seven new file-based cases plus the full
worker executor and discovery suites. After adding the missing-provider-root
case, the final affected start/root coverage passes **19 tests**, including all
eight new file-based cases; the unchanged broader suite is not claimed rerun.
Tests use temporary native homes
and isolated caches; CLI execution and publication are replaced by test doubles.
No real model call, production update or real-session publication is claimed.
Evidence: `E:/Work/AgentHub-artifacts/2026-10-20/manager-reading/validation/claude-start-forward-tests.log`
and its XML report; final coverage is in `claude-start-forward-final-focused.log`
and XML beside it. A separate Codex start had a similar symptom, but its current
rollout/index probe succeeds and its original transient cause is unproven. This
repair deliberately does not claim to fix Codex or general background discovery.

The only runtime changes are `workers/shared/agenthub_worker/paths.py` and
`workers/shared/agenthub_worker/executor.py`. The new paths option defaults to the
old behavior, allowing an additive update in paths-then-executor order and
rollback in reverse order. Versioned Windows/Linux/macOS bundles are being
prepared locally for the release owner; no publication or service update is
authorized by a successful build alone.

The older deployment checkpoints below are historical; current production
operations are owned by `E:/Work/AgentHub-overlay/PROJECT_STATUS.md`.

## Manager and reading implementation — 2026-10-20

User explicitly requested implementation and deployment. Active worktree is
`E:/Work/AgentHub-OSS/.worktrees/manager-reading-20261020`, branch
`feature/manager-reading-20261020`, based on `85672d17` and including the native
source-name repairs below. The new candidate adds persistent manager threads,
bounded model tool calls, article/selection context, exactly-once selected-session
dispatch and durable Job receipts. Migration head is `0023_assistant`.

Focused API, migration, concurrency, privacy and provider-protocol checks passed.
Independent review reproduced and closed session-file privacy/deletion gaps and
CLI delivery misclassification. Final Web focused tests: 31 passed; typecheck and
production build passed. A full Web run had 500 passed and one existing timing
failure; the complete affected WorkOsShell file passed 17 tests when rerun.
Full current API regression is running. Browser has verified selection questions
and reload recovery; final dispatch and responsive acceptance remains in progress.

Production remains old `b1eb9f9`; no maintenance, service, code or DB switch yet.
Three exact old eee rehearsal database copies were hash-verified and reclaimed
(7,796,207,616 bytes) while retaining the formal frozen source, source code and
all receipts. The configured old model gateway timed out; an existing self-hosted
gateway is being tested with synthetic inputs before applying any provider change.

Next: seal this clean candidate, complete real-provider and UI checks, run two
same-host legacy migrations and isolated current/old HTTP smokes, then deploy
under the user's current authorization. Current phase, artifacts and rollback
preparation: `E:/Work/AgentHub-artifacts/2026-10-20/manager-reading/RELEASE_PREFLIGHT.md`.
Do not reuse the old eee release manifest for this candidate.

## Native source session names fixed locally — 2026-10-19 09:18 China

User requested existing Codex/Claude names instead of the first input/command.
Implemented and committed at **3a51b20e040f17d4d83b3802a27f134c4d93909a** on
`fix/source-session-titles-20261019`, based on native fixes `6b3b9f7`, in
`E:/Work/AgentHub-OSS/.worktrees/source-session-titles-20261019`.

Codex now reads native DB `name`, session_index `thread_name`, then legacy title;
Claude reads custom-title/ai-title and compatible index/summary metadata. Renames
invalidate the individual cached publication without unrelated DB writes causing
mass republishing. Existing AgentHub manual names remain preferred. API title
validation now preserves ordinary names such as Database refresh.

**97 tests passed** (19 new naming, 73 discovery, 5 related API), including actual
API list/detail/rename round trips. Actual local native-name metadata matched;
counts/timings only were saved, with no real names/history/session IDs exported.
All three Worker archives contain the exact committed module and discovery code.
Report: `E:/Work/AgentHub-artifacts/2026-10-19/session-titles/SESSION_NAMES.md`.

No running API/Worker/site/device update, push or public release occurred. Sealed
eee54a5 production inputs are unchanged and **exclude both this naming repair and
the 6b3b9f7 native repairs**. A release including them needs a new candidate and
corresponding verification/seal; do not reuse the old manifest as evidence for
these changes. Previous production approval/temporary-disk state is unchanged.

## Failed production canary — 2026-10-19 00:16 China

**00:48 repair validation:** Event/Job permission repair passes 32 focused regressions and 35 same-host isolated real HTTP checks. Peak RSS 418 MiB; first event request 10.829 s, steady polls 1.281–1.360 s, slowest of 8 concurrent startup requests 6.503 s. Detailed evidence/limits: `docs/next/2026-10-19-event-query-release-recovery.md`. Full API suite with disposable PostgreSQL is currently running (`output/validation/integration-api-event-repair-full.log`). Old b1 production remains open and healthy; no repaired release deployment yet. Source edits are limited to resource access, event routes, focused tests and the expanded isolated smoke.

**00:27 update:** Complete b1/old DB/runtime/Workers rollback verified and old ingress reopened at 16:27:36 UTC. Real browser remains logged in with 2468 inbox entries; both online Workers have current heartbeats, 0 nonterminal Jobs, 0 enabled schedules, 25 old artifacts match backup hashes. New release is failed. Temporary disk/evidence retained. Current uncommitted event SQL repair plus meaningful event-limit/revocation/tombstone regressions passes **31 focused tests**; no product repair deployed. Next: same-host isolated real-data profiling, then broader tests and newly sealed release evidence.

4389 installed, but real logged-in browser polling exposed `core/resource_access.py:filter_events_query` scanning all ~3.7 million Event rows before router LIMIT. API memory exhausted the shared host; no public release or canonical-write/scheduler/MCP enablement occurred. Writers are stopped and full maintenance 503 restored. Windows original Worker and frozen cache restored/verified (110 files), still stopped. Server full DB/code/runtime rollback is active; the overlay PROJECT_STATUS and `/opt/agenthub-release-ops-4389fcb/rollback-restored.json` are current operational authority. Do not start failed new code. Complete old service/account/Worker validation and reopen old ingress first.

Required source follow-up: bounded event authorization preserving resource ACL and revocation, meaningful regression tests, and same-host private real-data endpoint latency/memory acceptance including events/SLO and actual initial browser routes. Previous nine smoke checks omitted events. Existing sealed 4389 artifacts remain immutable; repairs require new candidate identity/evidence. Temporary disk still retains required backups and cannot yet be released.

## Active integration — 2026-10-18

### Active approved maintenance — 23:14 China time

Final production approval was received (“好的”) for the fixed 4389 candidate, 35–50 minute maintenance, exact three-copy reclamation and eventual temporary disk release. Reclamation is complete; root has about 11 GiB free. Maintenance began 23:12:20 China: public/loopback/Tailscale ingress returns 503, Linux API/Worker stopped and masked, Windows service stopped/disabled with all five owned processes gone. The exact new Windows bundle is installed and 29 files verified; service remains stopped. Existing private state is preserved. Offline third Worker has zero nonterminal jobs and blocked ingress; physical process shutdown on that laptop is unverified.

Frozen old-assets delta/private config/cache are preserved. Official final DB snapshot is running, **DB/code not yet switched**. Follow the live phase and receipts in `/opt/agenthub-release-ops-4389fcb` and the overlay's newest status; do not ask again for the already approved maintenance. User supplied an authenticated Chrome session for acceptance. Earlier preparation checkpoints below are historical; all source artifacts remain pinned to 4389 despite this documentation-only update.

### Latest checkpoint — 22:24 China time

Release candidate is **1.1.0 / 4389fcb9269980e66e847a3263ddfa6b9608e654** on `feature/agenthub-integration-20261018`. Source, Web, all three Worker bundles, permanent runtime and real-copy migration/smoke evidence are sealed at `E:/Work/AgentHub-artifacts/2026-10-18`. The final `release-4389fcb.json` passed the release verifier with status **inputs_verified_pending_operator_approval**, manifest SHA256 `8f6efce7633ce877317e8dae7d20041106f3a29e1dd043d57dd717ed2521168b`. Production is still the original clean **b1eb9f9**; no service/code/DB/nginx switch, push, tag or public release occurred. This handoff was updated after sealing the candidate and is an intentional documentation-only working-tree change; do not relabel artifacts to a later docs commit.

Verified final results:

- Full API: **1647 passed, 4 platform skips**, PostgreSQL enabled, 1313.85 seconds. All four skipped Linux shell checks subsequently **passed on isolated Ubuntu**. Local disposable PostgreSQL is stopped. Logs: `output/validation/integration-api-performance-final.log`, `evidence-4389fcb/linux-shell.json`.
- Web: **489 full tests**, then **21 affected tests** (counts overlap); final clean typecheck/build passed and every built file matches `web-manifest-4389fcb.json`. Final browser **11 stages passed**, no browser errors; desktop and mobile screenshots inspected. Report: `E:/Work/.tmp/agenthub-integration-20261018/browser-acceptance/run-37bkszq8/result.json`.
- Actual Codex and Claude each completed two dependent Work steps with canonical evidence, lease watchdog and explicit delivery acceptance. Reports: `E:/Work/tmp/real-agent-acceptance-6lsu5ex4/attempt-20261018T135306-68ad56/acceptance-result.json` and `real-agent-acceptance-qpqy3qt_/attempt-20261018T135107-c02378/acceptance-result.json`.
- Final mixed-version actual HTTP/client/Worker **14 passed**: `mixed-clients/mixed-version-http-j7t5ybxs/result.json`. Earlier real Windows/Debian cross-machine **9 flows** and Linux containment **3 flows** retain their original execution identity. Worker/protocol bytes are unchanged; final API changes received new full API/browser/provider/mixed-client checks. Both temporary GCP machines and associated resources are deleted and verified. Manual human-written summary sharing **6 stages passed**; no Recorder raw-history upload or automatic anonymization claim.
- Both final **4389 real production-copy migrations passed**, preserving all original rows/columns in all **25 tables**, integrity/FK passed, equal semantic schemas. Round 1 SHA `7b4bd31259f72471b554ef7f09a4ae95a9f9fded50c40330bd5d880bfc12fd91`, round 2 `c8a405092f404db3ee1721ae9cd81371c8aac36fc02b061f3433e8c53a924c03`. Old-schema restore matches original snapshot SHA `a702817f52d0d83164f75512afde92b1e29a7a96e99dba6f1823fddf16858a3d`. Reports in `evidence-4389fcb/migration.json`; databases remained on the same server.
- Final isolated current API **9 checks** and old API **8 checks passed**, with exact before/after source/runtime identity and distinct network namespace evidence. New API uses the permanent Python 3.12/SQLite 3.50 runtime, old API its preserved Python 3.10/SQLite 3.22 runtime. Final 2467-session list is **1.068 seconds**, versus earlier pre-fix 8.607 seconds. Request-local authorization reuse is covered by a query-count and next-request revocation regression; no cross-request cache. Final release does **not** use the old test-only source-equivalence shortcut.
- Release helpers **23 synthetic tests passed**. Exact tools frozen at `tools-4389fcb-final/`; final release verification directly binds the 4389 source archive SHA `01fa9bb8eb6aedd44c100f6cc9a2b952f6a9a175ff72cec55b6cd986b0e18e9b`.

Prepared operating state:

- Inactive exact candidate `/opt/agenthub-release-1.1.0-4389fcb`; permanent runtime `/opt/agenthub-runtime-1.1.0-4389fcb/runtime/venv`. Existing private config copied on the same host, not exported; feature flags not yet applied. Discovery-cache copy must be refreshed after actual Worker stop.
- Full old assets/config/runtime preserved with 139413 archive members and no source drift; compressed backup 2,830,202,364 bytes, decompression hash verified. This is an online preparatory preservation, not the final frozen database backup. Same-filesystem atomic directory exchange probe and actual-host final/maintenance nginx config tests passed; no live nginx changes.
- Actual local Worker is `E:/AgentHubWorker/win-pj-redmi`, managed by **AgentHubWindowsWorker**, an automatic Windows service with 60-second recovery restart. Old scheduled tasks are disabled. Full private online backup: `E:/AgentHubWorker/.release-backups/1.1.0-4389fcb-online` (2123 files); original service still runs. Freeze must disable auto-start, stop this service, check its owned descendants and refresh SQLite backup. Do not only stop a scheduled task or kill generic Python processes.
- Approved temporary Alibaba ESSD: disk `d-2zehehuvi1f1ymtusxej`, 40 GiB encrypted, CNY 0.084/hour, mounted `/opt/agenthub-rehearsal-20261018/storage`, `nodev,nosuid,noexec`, 0700. User authorized release when finished. An empty state subdirectory is bind-mounted at `/opt/agenthub-release-state/agenthub-1.1.0-4389fcb-20261018`; no fstab change. **Both mounts** must be removed before detach/delete. Keep official rollback backups safely on permanent same-host storage first.
- Root filesystem has about **3 GiB** free. A read-only exact reclamation plan for three superseded, closed rehearsal copies (7,792,455,680 bytes) passed hash/sidecar/open-handle checks; deletion requires the final maintenance scope approval because the user earlier declined general cleanup. Preserve original snapshot, new evidence, production DB and all existing user files. No reclamation performed yet.

Server-side verification of all 67 transported input files and the release manifest also passed; its receipt is release-4389fcb-server-verified.json. Latest old production health is ok, both services active, zero nonterminal jobs and zero enabled schedules. Next action: request the one final concrete production approval required by the S7 plan. Planned maintenance is roughly **35–50 minutes** for ingress/writer fencing, new final frozen snapshot, one verified migration, atomic code/DB replacement, closed API/Worker canary, route checks and reopening. Freeze claims must be backed by current live evidence, including offline Worker isolation; do not pre-fill approval or freeze booleans. Use the overlay cutover plan, not the old deployment scripts unchanged.

Remaining limits outside a Web/API/Worker rollout: no signed native package or physical-device cold start; physical microphone/SAPI unverified; CapsWriter/Recorder candidates not installed; Recorder project whitelist unavailable without reliable project identities. Native **240 + 5**, WebView **16**, client-core **11**, Worker CLI **21**, Desktop/type checks are source-level evidence. CapsWriter **24 synthetic voice/TTS + 7 real HTTP**, Recorder **289 tests** passed in isolated candidates, originals preserved. Production Linux has **cgroup v1** and cannot execute strict Work (fails closed); strict Linux containment was verified on Debian 12, and Windows strict execution on the local candidate. Do not claim the full S0–S7 scope or all platforms physically accepted.

Heavy local checks stay serial. No raw private history left its machine. Older checkpoints below are historical and must not override these pinned receipts.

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

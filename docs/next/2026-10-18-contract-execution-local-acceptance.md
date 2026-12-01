# Contract to execution — local acceptance

Continuation of the delivery and Agent Pool checkpoint on the isolated
`feature/agenthub-work-os-beta` branch. This slice connects the saved Work Contract
to an explicit execution plan and the existing scheduler, then returns actual
terminal reports to the human delivery review flow.

## Acceptance criteria

- Saving a bounded plan creates and activates one Run atomically, without starting
  a Job. Exact replay returns the same Run; invalid graphs leave no partial rows.
- Starting and dispatching are explicit actions. A lost response preserves the
  original request and keeps navigation locked until replay confirms the outcome.
- Worker heartbeat renews only the reported live attempt, up to its Job timeout.
  Expired, revoked, cancelled or superseded attempts cannot enter delivery review.
- Successful real terminal output becomes bounded, hash-bound evidence. It does
  not verify itself, submit completion or accept a delivery.
- An operator reads and verifies each criterion, submits the exact current
  evidence set, and makes the final acceptance or rework decision.
- Rework activates the copied successor plan without appending duplicate steps.

## Execution prerequisites

A ready Agent Profile needs an authorized project grant, suitable roles and
capabilities, an online Worker, exactly one active project workspace binding on
that Worker, and an active compatible Runtime for a session at that workspace.
Creating an Agent Profile alone does not create this execution environment.
Repository references are operator-managed; workspace bindings are supplied by
the authenticated Worker after checking its registered workspace, base commit and
clean Git state. This slice does not add an operator impersonation route.

New plans request enforced workspace controls. Codex uses its explicit read-only
or workspace-write sandbox with noninteractive approvals. Claude uses its plan
or acceptEdits permission mode and direct execution; this is not an OS filesystem
sandbox. Providers without this control adapter are excluded from these plans.
Existing plans retain their prior behavior.

The Worker must advertise `work_execution_workspace_controls_v1` through its
authenticated heartbeat. Strict plans reject older Workers that do not advertise
this capability, even if the installed provider itself supports the flags.

## Validation record

Validation runs were serialized on Windows using the project Python virtual
environment and Node 24.18.1.

- Full API: **1296 passed, 13 skipped** in 614 seconds. The skips require
  PostgreSQL or Linux. Evidence: `output/validation/execution-api-full.log` and
  `.xml`.
- After the additional Worker capability gate, **146 focused API/Worker tests
  passed** against the final implementation, including the gate, strict controls,
  heartbeat, existing lease behavior and human proposal route. Evidence:
  `output/validation/execution-api-final.log`.
- Full Web: **368 passed** across 19 files, including the lost-response,
  permission-loss, scope-preservation and rework cases. Evidence:
  `output/validation/execution-web-full.log`.
- TypeScript and the production Web build passed. The existing large-chunk and
  outdated Browserslist data warnings remain. Evidence:
  `output/validation/execution-web-build.log`.

- Real-API browser acceptance passed on desktop (1440 × 1024) and mobile
  (390 × 844), with no page errors. The disposable SQLite flow covered a
  two-step read-only plan, saved-response loss and exact replay for plan/start/
  completion submission, missing-Agent feedback, criterion verification,
  submitted delivery, and activation of the copied rework plan. Evidence:
  `output/validation/execution-browser.log`; screenshots under
  `output/playwright/execution-plan-desktop.png`, `execution-plan-mobile.png`,
  `execution-no-agent.png`, `execution-delivery-submitted.png` and
  `execution-rework-plan.png`. The screenshots were visually checked; the
  mobile plan footer remains accessible and the dialog does not overflow.
- Real Codex execution passed using CLI 0.160.0 and a fresh provider session in
  an isolated Git workspace. The authenticated Worker registered the Runtime
  and workspace binding, received the explicitly dispatched Job, ran the CLI
  with read-only controls, and returned actual final text as canonical evidence.
  The model read a randomly generated marker from the workspace; the marker
  was not embedded in its prompt. The harness verified the marker, report hash
  and unchanged Git state before acting as the synthetic human operator to
  verify, propose and accept delivery. The product still requires these
  operator actions. No heartbeat failures occurred.
- The real execution result is retained locally at
  `D:/AgentHubTaskTemp/real-agent-acceptance-9730n4l2/acceptance-result.json`,
  alongside the report and disposable database. Run:
  `wrn_852a15a40de74dd58b53705326479bae`; Job:
  `job_988da57523004767841f402af8d132fc`; canonical evidence:
  `wae_328b5b3838254d8296d5f8da90b93ab9`; SHA-256:
  `5e3cb553dfab39dd6d51f9f02748777ea6493ae16c4f1c85994070a66bc2763f`.
  The complete successful run is recorded in
  `output/validation/execution-real-agent-resumed.log`, using
  `output/validation/real-agent-acceptance.py`.

The initial inherited CLI home had no login. The successful child process used
the existing authenticated local CLI home through a process-scoped environment
override; no credentials or global configuration were changed. Earlier test
harness fixture failures and the initial unauthenticated attempt are excluded
from the successful acceptance result. Browser contexts and temporary preview
servers were closed after validation. All artifacts remain local.

## Remaining scope

There is no recurring dispatch coordinator: after a prerequisite completes,
dispatch the next ready step explicitly. Read polling only updates progress.
Runtime cancellation and revocation fence subsequent writes and lease renewal;
an already running CLI can continue until its timeout. Full user-to-machine and
user-to-project ACLs, stale-proposal replacement, grant reauthorization,
PostgreSQL concurrency acceptance and production rollout remain separate work.
Live provider evidence covers Codex only; Claude's adapter has regression
coverage but was not exercised against a live Claude session in this slice.

The next useful integration is the project/workspace onboarding flow: make the
required repository reference, authorized Worker binding and compatible Runtime
visible and actionable for an operator, then validate a real multi-step job
through that flow. Keep the stable multi-account/privacy candidate isolated
until its authorization and merge gates are addressed.

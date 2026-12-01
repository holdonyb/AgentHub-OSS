# Work Delivery Loop Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement task-by-task in the existing isolated worktree. Preserve unrelated changes. Do not deploy or enable flags.

**Goal:** Let users create a Work Contract, inspect its delivery, request changes and accept it through the Work UI.

**Architecture:** Keep Work Graph V2 canonical, with AgentTask as a compatibility projection. New UI lives in focused work-os modules; Mission Control and Canvas share selection. Mutations use scoped requests, exact replay receipts and version checks. Creation saves a contract, never dispatches a Job implicitly.

**Tech Stack:** FastAPI, SQLAlchemy, existing SQLite/PostgreSQL schema, React/TypeScript, Vitest/Testing Library, Playwright.

## Approved design and sequencing

Basis: `docs/next/2026-09-08-product-ux-system-review.md`, approved in the conversation on 2026-09-08. The user requested a plan followed by implementation, without another design approval round.

1. Creation: UI entry, project selection/first project, contract, failure recovery, selection of created Work.
2. Delivery: inspect evidence, criterion coverage, human accept/request changes, stale-evidence rejection.
3. Execution: build a Run from a contract, continuous coordination and recovery, real three-provider acceptance.
4. UX: state-dependent primary actions, Canvas focus, mobile chain, keyboard/focus validation.
5. Evaluation: ten real internal Works, intervention count and acceptance without raw Sessions.

These are separate acceptance milestones. A completed creation slice does not mean the whole delivery loop or Beta is complete. Existing Runtime/Graph/Orchestration/Voice-Context plans remain authoritative for later subsystem work.

## Visual and interaction design for creation

- Visual thesis: quiet dark workspace, readable typography, blue primary action, no decorative card grid.
- Content: heading and save-only explanation; project; short title; objective; acceptance criteria, one per line; final create action.
- Interaction: native modal focus containment and focus restoration; disabled submit while saving; inline failures preserve entered content; narrow screens use a full-width scrollable sheet with reachable actions. Respect reduced motion.
- Entry appears in the desktop toolbar and mobile queue; an empty Space also offers the first-work action. Existing filtered-empty, load-error and read-only states stay distinct.
- No credentials, local filesystem paths, Session IDs or provider selection in the contract form.
- No projects: allow explicit creation of a named project, then retain that project across Work-submit retries. No hidden default-project creation.

## Slice 1: Work creation

### Task 1 — Canonical create API

Files:
- Modify `apps/api/app/work_graph_service.py`: bounded CreateWorkTaskCommand, WorkTaskCreateResult, transactional create_task, receipt integration.
- Modify `apps/api/app/schemas.py`: strict WorkTaskCreateIn.
- Modify `apps/api/app/routers/work_graph.py`: POST /tasks with existing API/write flags and operator role.
- Modify `packages/protocol/ts/src/index.ts`: request/result types.
- Create `apps/api/tests/test_work_graph_create.py`.

- [x] Write route tests before implementation. Request example:

```json
{"mutation_id":"create-work-1","expected_version":1,"project_id":"wpr-example","title":"Fix duplicate notifications","brief_markdown":"Ensure one notification per event","acceptance_criteria":["One notification per event","Regression test passes"]}
```

`expected_version` is the selected project's graph_version. Response includes task_head_id, task_id, task_revision_id, version=1 and new graph_version. Criteria receive stable server-generated keys criterion-1…N and manual_review verification contracts.

- [x] Run `.venv/Scripts/python.exe -m pytest apps/api/tests/test_work_graph_create.py -q`; observe missing route failures.
- [x] Implement one transaction: exact receipt lookup; mutable project lookup; CAS graph revision; task limit; legacy draft + head + immutable revision + receipt + audit. Do not create Run, Job or Lease. Reuse existing digest/receipt/CAS helpers; no new schema needed.
- [x] Bound UTF-8 title to 240 bytes, objective to 64 KiB, 1–64 nonempty criteria each at most 4096 bytes and combined contract at most 64 KiB. Reject whitespace-only values, extra payload fields and nonpositive versions.
- [x] Prove exact replay returns identical IDs, changed-content replay conflicts, stale revision leaves no partial rows, archived projects reject, feature-off rejects, and normal role/Space checks apply. Verify legacy GET and V2 inbox/detail see the same new draft.

### Task 2 — Creation form and resilient request state

Files:
- Create `apps/web/src/features/work-os/CreateWorkDialog.tsx` and `CreateWorkDialog.test.tsx`.
- Create `apps/web/src/features/work-os/create-work.css` and `WorkContractSummary.tsx`.
- Modify `apps/web/src/features/work-os/WorkOsShell.tsx`, its tests, and minimally `apps/web/src/App.tsx` for writable capability.

- [x] Write component tests: submit contract with selected graph version and scoped header; first-project flow; write-disabled entry absent; double-submit blocked; retry after response loss uses the same mutation_id; conflict preserves draft and refreshes project revision only on explicit retry; switching Space drops the old dialog/result.
- [x] Run focused tests and observe missing behavior.
- [x] Implement POST through existing apiPost with csrfToken and X-AgentHub-Space. Keep a request envelope until resolved; retries use identical body. Definitive version conflict may refresh project data and require another explicit submit; do not silently repeat a changed mutation.
- [x] Add final localized utility copy (zh-CN/en/zh-TW), native dialog with focus return, labels, validation and mobile layout. Keep draft component keyed by Space so callbacks cannot inject old-Space work into the new view.
- [x] Integrate entries and capability from existing canonical-write flag; read-only mode remains functional. Server remains the authority for membership and project access.

### Task 3 — Created Work selection and refresh

Files:
- Modify `apps/web/src/features/work-os/useWorkOs.ts` and `useWorkOs.test.tsx`.
- Modify shell integration tests.

- [x] Write failing tests: ordinary same-Space refresh preserves selected Work if present; refreshed missing selection falls back; new Work is selected after returning to My Work; old Space responses cannot replace current state.
- [x] Implement refresh selection without clearing the current choice before data arrives. After creation move to My Work and select returned task_head_id, even if the inbox is truncated; load canonical detail directly.
- [x] Re-run all hook and shell tests.

### Task 4 — Validate and record

- [x] Full Web tests and production build with Node >=22.12.
- [x] Work Graph API tests and full API suite if runtime permits; explicitly record PostgreSQL unavailability rather than treating SQLite as equivalent.
- [x] Browser inspect 1440x1024 and 390x844, empty/create/saving/error/success states, keyboard close/focus and English/Chinese copy. Use isolated local data only.
- [x] Review changed strings and diff; `git diff --check`.
- [x] Write acceptance checkpoint under `docs/next/`; do not overwrite user-owned PROJECT_STATUS.md. Keep implementation milestones distinct from real-Agent evidence.

## Subsequent acceptance slices

Delivery uses `routers/work_graph.py` review/verification endpoints, artifact content APIs, `WorkTaskDetailV2` and a separate `WorkDeliveryPanel.tsx`. It must not mark content verified merely because it has a hash. Human review is tied to the current proposal, task version, Run revision and evidence digest; request_changes creates a successor Run. Before exposing actions, tests must cover stale proposals and preserving failure notes.

Execution extends existing orchestration service and Run controls, never creates a second scheduler in the browser. Project access checks and Agent Pool onboarding precede shared-team execution. PostgreSQL budget range mismatch and provider conformance are release gates, not cosmetic follow-ups.

Evaluation uses real repositories and consenting internal users. Synthetic screenshots and unit-test fixtures are not counted as completed Works or design-partner validation.

## Current progress

- [x] Inspect current code and reviewed design; confirm missing V2 creation API.
- [x] Preserve existing worktree and original dirty files.
- [x] Write phased plan and creation acceptance contract.
- [x] Slice 1 implementation and validation.
- [x] Slice 2 delivery UI and Agent Pool onboarding implemented and locally exercised; final regression evidence is recorded in the October 18 checkpoint.
- [ ] Execution and evaluation slices.

Slice 1 checkpoint: `docs/next/2026-09-08-work-create-local-acceptance.md`. Browser verification also led to explicit bidirectional Tab containment and title focus; a regression test covers request IDs without secure-context randomUUID. PostgreSQL and real-device validation remain unrun. Save-only contracts are displayed without empty execution metrics or Inspector.

Slice 2 checkpoint: `docs/next/2026-10-18-delivery-agent-pool-local-acceptance.md`. Added bounded evidence content, current proposal checks, human verification/acceptance/rejection/rework, exact retry and navigation protection. Agent Pool now supports profiles and personal project grant/revocation. Synthetic real-API browser checks cover lost responses after server commit, notes, desktop/mobile layouts and grant history. Stale proposal replacement, revoked-scope reauthorization, full human/machine/project authorization and real-Agent execution remain explicit later work.

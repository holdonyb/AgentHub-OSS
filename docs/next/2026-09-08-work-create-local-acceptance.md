# Work creation — local acceptance

Date: 2026-09-08. Branch: `feature/agenthub-work-os-beta`; base commit: `2ab4ad4`.
Plan: `docs/superpowers/plans/2026-09-08-work-delivery-loop.md`.

## Accepted scope

Slice 1 now supports creating a canonical Work Contract from the Work UI. This is a save-only contract, not a completed execution or delivery loop. Mission Control and Canvas remain available for existing multi-Step Works.

- Desktop toolbar, mobile queue and first-Work empty state expose creation only when canonical writes and the operator capability are available.
- Select an existing active project, or explicitly name the first project. Enter title, objective and one acceptance criterion per line.
- `POST /api/work-graph/v2/tasks` checks the existing API/write flags and operator role. `expected_version` is the selected Project's `graph_version`.
- The service reuses existing receipts, canonical digests and graph CAS. One transaction writes the legacy draft, canonical head, immutable revision, receipt and audit event. It does not create a Run, Job or Lease.
- Exact request replay returns the same IDs; changed-content replay and stale project versions fail. Bounds, archived projects, task limits and missing projects leave no partial contract.
- UI retains the exact request envelope on an uncertain response, disables edits, and retries it explicitly. Definitive conflicts retain the draft, reload the project version and require another explicit submission. A successfully created first project is retained if the subsequent Work save fails.
- New Work opens in My Work; ordinary same-Space refresh preserves selection. Space changes isolate dialog state and late responses.
- The saved-contract view shows objective and numbered criteria, with explicit not-started copy. Empty progress and Inspector are hidden until an execution exists.
- Chinese, traditional Chinese and English product copy; responsive modal, 44px primary controls, title focus, bidirectional Tab containment, Escape and focus restoration. Request ID fallback uses `crypto.getRandomValues` when `randomUUID` is unavailable on a private HTTP origin.

## Verification

| Check | Result |
| --- | --- |
| Full API: `.venv/Scripts/python.exe -m pytest apps/api/tests -q --disable-warnings --tb=short` | 1191 passed, 13 skipped; exit 0 |
| Final creation API file | 16 passed; includes three additional limit/role/missing-project tests added after full-suite collection |
| Final `npm run web:test` | 277 passed, 15 files |
| Final `npm run web:build` | passed, TypeScript + Vite; existing Capacitor mixed-import and >500kB main chunk warnings |
| `npm run client:core:test` | 11 passed |
| `npm run worker:cli:test` | 21 passed |
| `npm run mobile:native:test` | full rerun: 5 script tests and 221 Jest tests passed |
| `npm run mobile:native:typecheck` | passed |
| `npm run desktop:test` / `npm run desktop:build` | 34 tests passed / build passed |
| `git diff --check` | passed; Windows line-ending notices only |
| PostgreSQL | not run: `AGENTHUB_TEST_POSTGRES_URL` absent |

The first Native run had one existing SessionDetailScreen test exceed its 5000ms timeout while multiple heavy checks ran concurrently. A complete rerun passed without code or timeout changes. This is recorded as a non-reproduced timing failure, not evidence of a diagnosed root cause. No APK, device cold-start, iOS or installer-release validation was performed. Full Web includes the user's existing uncommitted Agent Pool tests; passing them does not imply that WIP is part of this slice or fully reviewed.

## Real-API browser evidence

Local page: `http://127.0.0.1:51247/output/playwright/create-2026-09-08.html` (append `?en` for English).
The preview renders actual product components against an isolated FastAPI instance on `127.0.0.1:43080`. Its fresh SQLite file is `E:/temp/agenthub-work-create-fp6nf8fx/acceptance.db`. No production database or Worker is connected. Preview flags are enabled only in that temporary server; shipped defaults are unchanged.

Verified desktop 1440×1024 and mobile 390×844:

1. Explicit first-project creation followed by a real canonical Work save, landing in its contract details.
2. After the API committed a second Work, the browser response was deliberately dropped. Retry sent an identical body. Read-only database inspection found one row for each test title, two heads total and zero Jobs.
3. Modal title autofocus, forward/backward Tab wrapping, Escape closing and focus returning to the opener.
4. Mobile page width 390 equals scroll width; modal content has no horizontal overflow and its primary action is 44px tall. Chinese filled form, English form, retry state and saved-contract views were visually inspected.

Local-only evidence under `output/playwright/`: `create-dialog-desktop.png`, `create-dialog-mobile.png`, `create-dialog-mobile-en.png`, `create-retry-desktop.png`, `create-success-desktop.png`, `create-success-mobile.png`. Preview harnesses and screenshots are not staged as product code. Expected preview bootstrap/login errors and the deliberately dropped response are not treated as product regressions.

## Remaining boundaries and next slice

- Human delivery review, evidence content preview, acceptance and successor-Run rework UI are next. There is no new execution-plan creation UI yet; saving does not claim an Agent started.
- Request-envelope recovery is in memory for the current dialog. Browser reload/closure recovery is not durable. First-project creation and Work creation are separate transactions; the named project may remain if the Work cannot be saved.
- ProjectGrant enforcement, continuous coordination, real Claude/Codex/OpenCode conformance, the PostgreSQL budget integer-range issue and real-team usage remain release gates from the product review. Space-scoped helpers in this slice do not establish complete project-level isolation.
- These two local draft contracts are test data, not two completed real Works or design-partner evidence. No deployment, publication, production flag change or migration was performed.
- User-owned `PROJECT_STATUS.md`, prior `apps/web/src/api.ts` changes and the two Agent Pool WIP files are preserved and excluded from this commit. This report and the plan are the recovery checkpoint.

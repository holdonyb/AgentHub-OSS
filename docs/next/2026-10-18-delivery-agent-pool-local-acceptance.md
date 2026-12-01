# Work delivery and Agent Pool continuation

Date: 2026-10-18. Base: `0d7d4ea`, branch `feature/agenthub-work-os-beta`.

## Recovery and scope

The September 8 task paused after Work Contract creation. This continuation implements the next delivery review slice and completes the existing Agent Pool Web WIP. The stable-line multi-account/privacy candidate remains separate at `../multimachine-privacy-20261013`; neither candidate has been deployed by this task.

The previous dirty `api.ts`, `useAgentPool.ts` and tests were continued in place. The pre-existing PROJECT_STATUS capsule change is preserved until a fresh machine capture. No unrelated product checkout or production database was changed.

## Implemented behavior

- Evidence content is read through a Space/task/run-bound JSON endpoint. Only bounded inline text is available: UTF-8, 1 MiB, allowed MIME, byte count and SHA-256 must match. A path artifact never triggers a filesystem read. Responses use no-store; the browser renders text without executing markup.
- Current proposal metadata includes its exact identity and immutable task/run/evidence snapshot. Accept, reject and request-changes recheck current contract, verification digest and actual artifact content. Exact replay returns the original result; changed-content replay fails.
- The evidence view supports pre-proposal criterion verification, current-proposal acceptance/rejection/rework, notes and review history. Pending proposals lock further verification in the UI. Hash integrity alone never implies criterion acceptance.
- An uncertain save retains its original request. Retry uses the same mutation ID and body. Permission loss after an uncertain save preserves the envelope until access is checked again. Shell navigation and application mode switching are locked during pending/uncertain operations; browser unload receives a pending-operation prompt.
- Same-Work refresh and overview/canvas/evidence changes preserve the delivery panel and notes. A definitive version conflict requires refreshed evidence and another explicit decision.
- Agent Pool supports private/team profiles, paused creation, name/status changes, personal project grants, optional expiry, and confirmed revocation. Team profiles remain Space-wide under the existing scheduler; their historical grants are read-only and are not represented as project isolation.
- UI permissions use the active Space role. Team profile management requires admin/owner; personal profile management follows the existing service. Authorization failures clear displayed private profile data. Feature flags and legacy fallbacks remain unchanged.

## Validation checkpoint

| Check | Evidence |
| --- | --- |
| Backend delivery/API/create/service/run/E2E focused regression | 88 passed |
| Delivery component | 31 passed |
| Agent Pool hook/component | 22 passed |
| Shell integration/navigation | 20 passed |
| Work refresh/criterion model | 13 passed |
| Full Web regression, serial worker | 334 passed across 18 files; final status-label/navigation checks also passed (9 tests, two files) |
| Browser desktop 1440x1024, mobile 390x844 | Evidence body read, notes preserved across tabs; accept and profile-create responses dropped after real API commit; identical retries succeeded; no page errors or horizontal overflow |
| Database inspection after browser retry | One accept decision and one private profile, matching the two logical actions |
| Browser profile status and project access | Enabled profile, granted project access, revoked access and confirmed Chinese reload |
| Browser request-changes after response loss | Identical request replay; one successor draft, one request_changes decision, original Run preserved as superseded; no page errors |
| TypeScript and production Web build | Passed again after the final status-label change with Node 24.18.1; existing mixed-import/chunk-size and Browserslist age warnings remain |
| Public export audit and version alignment | Passed; version 1.0.10 |
| Full API regression | 1214 passed, 13 skipped, 743.52 seconds; nine PostgreSQL tests require an opt-in test database, four shell tests require Linux |

The first full Web run exposed a missing React `useCallback` import in the new application mode guard; it was corrected. A second Web run and the full API run were interrupted when the host application restarted around 14:02 after virtual-memory pressure. The partial API dots are not counted as a passing full suite. Recovery at 14:10 confirmed the prior command processes were gone and the synthetic browser database retained its one acceptance and one profile. Subsequent verification runs use bounded/serial execution.

Browser scripts/screenshots are local-only under `output/playwright/`. The first synthetic database is `D:/AgentHubTaskTemp/delivery-20261018-yljny56o/work-graph-evidence.db`. No real Worker, provider execution or production service participates.

The rework browser database is `D:/AgentHubTaskTemp/delivery-20261018-pz4yqxzw/work-graph-evidence.db`. Visual review found that the common `review_required` attention state was hiding `changes_requested`; Work cards and headings now use explicit “Changes requested” / “待修改” wording. English/Chinese reload and retained review history were verified again after this fix. The existing attention/lens contract is unchanged. All temporary preview servers started by this task were stopped after validation.

Durable local test evidence: `output/validation/api-20261018.log`, its JUnit XML, `web-20261018.log`, `web-final-focused-20261018.log` and `web-final-build-20261018.log`. The full API run completed successfully after recovery; earlier interrupted runs are excluded from the counts.

## Remaining boundaries

- A proposal made stale by another client's post-proposal verification/content change is rejected safely, but the existing backend has no replacement-proposal recovery API. This slice does not imply that recovery exists.
- Revoked grants retain their unique scope; the existing backend cannot recreate that exact scope. The UI preserves the history and does not offer duplicate creation.
- Pending envelopes are held in the current page, not durable across forced reload/process termination. Ordinary unsaved notes are not retained across selecting a different Work or leaving the delivery workspace.
- Full per-person machine/project action authorization remains S2. AgentGrant authorizes profiles for orchestration; it is not a complete user-to-machine ACL. No wholesale merge of the large Beta branch into the stable candidate was attempted.
- Run-plan creation from a saved contract, continuous coordination, real multi-provider work, PostgreSQL concurrency/range validation, two physical machines, native/mobile release artifacts and production backup/rollback remain later gates.

## Next useful work

Add a reviewed replacement-proposal recovery contract and AgentGrant reauthorization lifecycle before expanding shared-team execution. Continue the existing execution-plan slice without adding a second browser scheduler. Production rollout remains a separate final action against an exact reviewed revision.

# Team sessions / cloud bridge acceptance — 2026-11-08

## Authenticated runtime follow-up

The user completed GCP device login successfully. A real native model round completed, but the remote tool remained unknown because its durable pre-dispatch commit closed the native scheduler's surrounding savepoint. The failure was reproduced locally before correction. Remote rounds now use a persisted bounded claim with a rotated turn token; local-only tools retain their atomic savepoint. A competing scheduler cannot consume the live in-flight receipt. After a simulated write/crash and claim expiry, recovery uses the original unknown receipt without sending the write again. Native/remote/API regressions **24 passed**, focused read/competing-scheduler and uncertain-write recovery **2 passed**, organization-manager/session authorization **10 passed**; batches overlap. The previous unknown turn is preserved. Actual cloud-read acceptance must be rerun after deployment.

Worktree: `companions-team-20261030`, branch `feat/companions-team-20261030`, base `a4eb2de`. Existing work was preserved. This is a local implementation checkpoint, not production deployment acceptance.

## Verified

| Area | Evidence |
| --- | --- |
| API regression | 60 passed in 177.22s: organization, organization_sessions, organization_runtime, organization_reconciliation, remote_projects, assistant_execution, organization_manager |
| Final metadata-state correction and session authorization refactor | 16 passed in 48.15s: organization + organization_sessions; omitted state preserves paused goals |
| Web | 25 passed: OrganizationPanel, OrganizationSessions, AssistantPanel |
| Build | TypeScript and Vite production build passed |
| Browser | Real in-app browser against an isolated loopback API/SQLite with synthetic accounts; goal → shared session → complete conversation/tool details; desktop and 390×844 viewport; panel scrollWidth == clientWidth == 375 |
| GCP runtime | Read-only SSH check: codex-cli 0.140.0; ChatGPT subscription login; strict-config, ignore-user-config, ignore-rules, ephemeral and output-schema available |
| Existing WebCodex | GCP authenticated tools/list; existing read_file/apply_patch available; write_project_file absent; exact_unique patch dry-run succeeded without writes |

The batches overlap and must not be added together. Tests use temporary databases and fake model/transport results except the explicitly listed GCP metadata and WebCodex preflight. They do not prove human usability or PostgreSQL behavior.

The session tests cover a 53-turn conversation, 10,000-character messages without truncation, pagination, complete native tool output, private conversation exclusion, publication owner checks, project revocation, regrant epochs, and shared reading without machine access. Browser component tests include late responses after revocation.

The bridge tests cover exact server-side project mapping, member exclusion, changed-request rejection, durable ambiguous outcomes, in-flight revocation, single-file patch scope, no delete/move, explicit patch completion, revocation with missing configuration, and JSON/SSE MCP envelopes with credentials confined to headers. No arbitrary shell execution is exposed.

Runtime tests retain explicit reviewer/feedback repair coverage while unclassified execution failures now require reconciliation. Initial failures were the old automatic-repair expectation and a synthetic native-session fixture missing runtime_session_ref; both were corrected and rerun.

## Live release and observed failures

The user authorized deployment on 2026-11-08. The existing SQLite production database was copied, upgraded from 0023 to 0028, checked with `quick_check`, and verified to preserve users, sessions, timeline, jobs and assistant row counts. Production API/Web was updated, with the prior source and a frozen DB retained for rollback. Existing GCP now runs a private AgentHub Worker with isolated session discovery. One owner-only AgentHub-OSS binding uses a dedicated WebCodex user/Runner whose inventory contains exactly one read-only project; another project ID is rejected.

Live data exposed an unbounded progress lookup through `ix_events_space_created_at`. Migration 0029 adds `ix_events_job_progress`; the same production query now uses that partial index, takes about 0.00009 seconds, and the full conversation endpoint takes about 0.106 seconds. Focused receipt/migration tests: **3 passed**. Deployment Python was corrected to the existing production 3.12.12 runtime; the generic host python3 alias had selected 3.10.

The first GCP inference failed after the slow server invalidated its lease. The next failed before inference because Codex 0.140.0 rejects `features.view_image`. A dedicated Codex 0.167.0 installation accepts the strict isolation configuration; the original server CLI remains unchanged. Actual provider access then returned 401 / invalid_jwt and failed token refresh. A saved CLI login is not proof of a working subscription. Native inference error classification now handles JSONL and stderr without copying raw diagnostics into Jobs; focused Worker tests: **15 passed**. User reauthentication is required before any further model test.

Actual server-to-Windows bridge read of README.md passed. Write authority was denied, disabled binding denied reading, and an unshared session became inaccessible; the owner-only binding and publication were restored. Full recorded turns, including the failed attempts, remain visible. These checks do not constitute a successful cloud-model round trip. Private operational evidence and rollback paths belong to AgentHub-overlay.

## Remaining acceptance

- Restore the GCP ChatGPT login, then complete one real native model round-trip through the deployed AgentHub adapter.
- PostgreSQL concurrency/recovery for future PostgreSQL installations; the actual production deployment uses SQLite.
- A controlled exact patch → inspect scenario if write access is requested later. The authorized pilot is read-only.
- Three-real-person collaboration and native mobile acceptance from the prior organization checkpoint.

Known nonblocking warnings: existing Pydantic `schema` name warning, stale Browserslist data and main-bundle size warning. Local preview was stopped and its browser tab closed after verification.

See [usage, configuration and rollout](../TEAM_SESSIONS_AND_CLOUD.md).

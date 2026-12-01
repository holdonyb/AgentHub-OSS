# Multi-machine, account, voice and privacy candidate

Date: 2026-10-13. Branch: `feature/multimachine-privacy-20261013`. Base: `b1eb9f9`, version `1.0.10`. This is an uncommitted local candidate; production was neither changed nor freshly verified.

## Delivered behavior

- One account can join several active spaces with independent roles. Existing-account invitations verify its password and preserve existing credentials and membership roles. Invitations are claimed atomically. Only an owner may invite another owner.
- Browser users can accept invitations, create private/team spaces and switch between them. API and media requests select the authenticated page's space. Switching reloads the page; login cookies remain shared across tabs. The Electron Island displays its independently selected space.
- Revoked memberships stay revoked after server restart. Explicit invalid space selection is rejected. Server sessions expire after 14 days. Declared PAT scopes that are not actually enforced are rejected.
- Generic file jobs require a worker and registered root. The server validates creation and claim, and the worker independently resolves local paths within its roots. Revoked creators cannot claim queued file work. Descendant session directories remain supported.
- Legacy file bodies are available only in their creator's operator detail response. Shared lists, synchronization, schedules and error events return metadata; background cleanup removes expired body fields. Transfer tickets recheck current issuer access.
- Voice planning accepts only bounded selected-session conversation and visible permission choices. Tool calls cannot target another session or approval. Invalid calls and provider errors report failure instead of speaking a prewritten success response.

## Evidence

All automated fixtures use synthetic accounts, events and temporary files. No private recordings or real credentials were used as test inputs.

| Check | Result at this checkpoint |
| --- | --- |
| Full API first run | 552 passed, 4 skipped, 4 failed; the failures exposed descendant session-path and creator-response compatibility regressions |
| Original session-file compatibility tests after fix | 6 passed, without weakening those original assertions |
| Final API coverage after fix | 572 distinct cases passed, 4 skipped, matching all 576 collected cases. Shard 1: 265 passed / 4 skipped; resumed shard 0 excluding discovery: 234 passed; discovery: 73 cases passed across the initial run and three focused retries described below |
| Worker discovery recovery | 70 passed, 3 failed in a standalone 73-case run; the three original failures then passed independently without product or assertion changes. A real Windows private-ACL probe passed. Original underlying exceptions were not captured; do not call the first run clean |
| File-boundary and runtime focused validation | 72 passed; earlier related worker/executor check: 174 passed |
| Voice existing and new safety tests | 30 passed |
| Account/security focused validation | 20 passed before final stale-membership logout regression was added |
| Web final tests | All 251 distinct cases passed across the full run and focused retries: full run 243 passed / 8 timed out at 5 seconds; seven retries passed with a 15-second ceiling; the remaining multi-step file workflow passed with its original assertions in 11.993 seconds under a 30-second ceiling. This is not a single clean default-timeout run |
| Web typecheck and production build | Passed on the final UI source; existing chunk-size and Browserslist warnings remain |
| Real browser with disposable real API | Passed: create/join two teams, wrong-password denial, existing-account join, operator/viewer switching, removed-membership recovery and space creation, failed-logout privacy after reload, successful logout despite a removed-space header. 1440/390/320 px, no horizontal overflow, no JavaScript errors |
| Public export / version | No public-export blockers; consistent version 1.0.10 |

The failing first full run is retained here to distinguish compatibility repair from a clean first pass. Final coverage includes every collected API case and every Web case, with the retry and timeout qualifications above. No unresolved functional assertion failures remain in this local candidate; default-timeout reliability on this host is not claimed.

Browser fixture evidence is in `.runtime/space-smoke/real-result.json`; screenshots include `space-menu-mobile-320.png`, `space-create-desktop.png`, and `no-space-recovery.png`. The disposable browser, Vite server and API were stopped after verification. No real worker or production database was used.

Resumed validation logs and JUnit XML are saved outside the repository under `D:/AgentHubTaskTemp/`: `resume-worker-discovery.*`, `resume-discovery-failures.*`, `resume-api-shard0.*`, `web-resume-final.*`, `web-resume-retries.*`, and `web-file-flow-final.*`. The Web retries change only the command-line timeout. Temporary timing instrumentation confirmed progress through the file workflow and was removed by restoring the original test bytes. No product logic or test assertion was relaxed to make retries pass. These functional runs are not a performance benchmark.

## Known limits and next work

Space operators still share access to all workers in that space. Fine-grained personal Agent, machine and project authorization belongs to the separate Work OS Beta line, which already contains grant models and services but still needs UI integration and execution-path coverage. File roots restrict file tools, not arbitrary agent processes; separate OS identities or containers are required for different trust groups.

Do not register the same runtime history in multiple spaces: the current timeline unique key lacks `space_id`. This needs a migration and cross-space collision regression. Main console and Electron Island space selection are window-local. Legacy Android/WebView and React Native multi-space/background notification behavior is not validated by this Web change.

The voice change is a safety repair to the existing assistant. Cross-machine target preview, explicit commit, request idempotency and the CapsWriter bridge remain separate work. Conversation text can reach the configured model provider; this candidate does not promise end-to-end encryption or blanket sensitive-data removal.

Real Windows-to-Linux/macOS operation, physical mobile clients, real microphone recognition, PostgreSQL concurrency, retained-backup cleanup and production upgrades still require their own validation. A release must include an exact reviewed revision, aligned server/worker packages and backup/rollback checks.

See [user setup and boundaries](MULTI_MACHINE_SPACES.md) and [security model](SECURITY.md).

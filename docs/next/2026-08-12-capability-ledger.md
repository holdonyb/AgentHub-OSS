# AgentHub Next Capability Ledger

Status: P0 decision record

Decision base: `origin/main@1910ee6a06f8bdfd07512ce68038ef7c29e3c883`

## Decision vocabulary

- **KEEP**: current main is the authority; retain compatibility and improve in place.
- **EQUIVALENT**: the old branch patch is patch-equivalent to main; do not merge it.
- **SUPERSEDE**: main contains the capability through squash merges and later fixes,
  even though `git cherry` still reports branch-only patch IDs.
- **PORT**: preserve a bounded capability by selective review/cherry-pick or
  reimplementation in a later phase; never merge the whole branch implicitly.
- **DROP**: retain only as historical evidence; do not use as an integration source.

`Code`, `Test`, `Package`, `Signed`, `Deployed`, and `Device` are independent proof
dimensions. `Present` is not a release claim; `Not proven` is intentionally
different from `Failed`.

## Capability proof ledger

| Capability | Authority on main | Code | Test | Package | Signed | Deployed | Device | Decision / next gate |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Session console and multi-provider discovery | main session API, protocol, workers, Web clients | Present | Local suites pass | `v1.0.10` | N/A | Production is older/drifted | Not rerun in P0 | KEEP; P1 adds an event authority without breaking snapshot clients. |
| Workbench tasks, attempts, artifacts, review, approval/rework | `e1cede1` and later main fixes | Present | API/Web suites pass | Included | N/A | Production lineage unclear | Real end-to-end acceptance not proven | SUPERSEDE `v1/agent-workbench`; require cross-agent acceptance before release claim. |
| Secure Remote Workspace v2 and transfer records | main via `25d5b51` | Present | Current API/Web/client suites pass | Included | N/A | Production checkout predates clean release | Current production behavior not proven | KEEP; no branch port. Preserve v1 worker fallbacks. |
| Attention, execution state, notification ledger | main, including runtime-attention and ledger work | Present | Current suites pass | Included | N/A | Production source predates current main | Background push not proven | EQUIVALENT branches; P1 supersedes only the authority/precedence model. |
| Runtime Cockpit projection and quiet interaction model | main via `51344ac` and later fixes | Present | Web suite/build pass | Included | N/A | Dirty production Web may differ | Current-device UX not proven | SUPERSEDE old cockpit branches; keep UI stable during P1. |
| Per-device Expo push lifecycle | main via `695b760` | Present | React Native suite passes | Android assets present | Not independently proven in P0 | No enabled production push devices observed | Suspended/terminated physical-device smoke not proven | SUPERSEDE branch; do not claim delivery until real-device proof exists. |
| React Native native console parity | main via `6d583fc`, `5897ab4`, and 1.0.10 stability fixes | Present | `221` tests + typecheck pass | Android APK/AAB present; iOS source only | Android/iOS signing not independently proven in P0 | Public Android bytes match release | 1.0.10 cold-start/parity smoke not rerun | SUPERSEDE branch; preserve separate native and WebView artifacts. |
| Compatibility Capacitor/WebView Android | `apps/mobile` on main | Present | `16` tests pass | APK present | Not independently proven in P0 | Public bytes match release | Current physical-device smoke not rerun | KEEP as a distinct compatibility client through 1.1. |
| Electron Windows/macOS desktop | main via `e1cede1` and packaging fixes | Present | `34` tests + build pass | Windows EXE and macOS DMG/ZIP present | Windows signing and macOS signing/notarization not proven | Public release assets present | Real packaged-device acceptance not proven | KEEP; signing/notarization/device gates remain red. |
| Windows/Linux/macOS workers and verified updates | main worker CLI and macOS bundle path | Present | `21` CLI/asset tests pass | GitHub bundles present | Checksummed, not code-signing proof | Public worker path is stale/contradicted | Update behavior not rerun | KEEP code; distribution must be repaired before rollout. |
| Rokid glasses companion and phone bridge | `feature/rokid-companion-v1@88dfe438` only | Branch-only | Branch evidence only | Branch artifact only | Not proven | Not deployed | Real phone + glasses proof not proven | PORT selectively in P4 after protocol/privacy review; do not merge the branch wholesale. |
| Runtime Fabric canonical event/state authority | Not implemented | Partial primitives only | Not applicable | Not applicable | N/A | Not deployed | Not applicable | New P1 work; design requires review before code. |
| Work Graph dependency/version/handoff semantics | Not implemented as a complete authority | Workbench primitives only | Not applicable | Not applicable | N/A | Not deployed | Not applicable | P2; do not relabel current tasks as a completed Work Graph. |
| Orchestration leases, recovery, policy budgets, concurrency | Not implemented as a complete plane | Partial job/recovery primitives | Not applicable | Not applicable | N/A | Not deployed | Not applicable | P3; keep outside P1 implementation scope. |

## Branch disposition

`git cherry` is evidence about patch identity, not feature absence. Each apparent
unique branch was also checked against main file history and the merge/squash
commits named below.

| Branch | `git cherry origin/main` | Disposition | Evidence and rationale |
| --- | ---: | --- | --- |
| `feature/remote-workspace-v2@e1d2c771` | `+0 / -1` | EQUIVALENT | Main contains the patch; retain main. |
| `feature/runtime-attention-notifications@a339854b` | `+0 / -1` | EQUIVALENT | Main contains the patch; retain compatibility projection. |
| `feature/native-notification-ledger@a9271183` | `+0 / -1` | EQUIVALENT | Main contains the patch. |
| `feature/quiet-cockpit-20260721@c49a5663` | `+0 / -1` | EQUIVALENT | Main contains the patch and later fixes. |
| `v1/agent-workbench@49503a83` | `+8 / -0` | SUPERSEDE | Workbench, desktop, client-core, React Native, and macOS worker landed through squash commit `e1cede1` and later fixes. Patch IDs differ; capability is not missing. |
| `feature/herdr-runtime-cockpit@16c4a04b` | `+5 / -0` | SUPERSEDE | Runtime Cockpit landed through `51344ac` and later interaction fixes. P1 replaces inferred state authority, not the cockpit surface. |
| `feature/per-device-background-push@92cb40f4` | `+6 / -0` | SUPERSEDE | Capability landed through `695b760`; real background-device acceptance remains unproven. |
| `feature/native-mobile-parity-console@5098168a` | `+3 / -0` | SUPERSEDE | Native parity landed through `6d583fc`, then was completed by `5897ab4` and subsequent runtime fixes. |
| `feature/rokid-companion-v1@88dfe438` | `+1 / -0` | PORT | Its merge base is current main and its glasses app/phone bridge are genuinely branch-only. Review and port as a bounded P4 slice. |
| `v1/agenthub-1.0@f4b3f15e` | `+47 / -0` | DROP | Historical integration branch has been superseded by main and must not be merged wholesale. Mine history only when evidence is needed. |

## Other unmerged remote refs

The remaining remote refs are not additional Next product-capability authorities:

| Ref(s) | Classification | P0 disposition |
| --- | --- | --- |
| `origin/backup/main-ahead-20260611` | archival backup | DROP as an integration source; retain Git history only. |
| `origin/codex/session-sync-cursor-stable-20260706`, `origin/feat/ws-a-a4-observability-on-sync-hotfix-20260706`, `origin/fix/selected-session-sync-cache-20260705`, `origin/fix/session-delta-pagination`, `origin/fix/session-summary-fallback-same-time` | old sync/observability maintenance | Outside the Next capability-port set. Re-evaluate individual bugs against main before any maintenance PR; do not merge the refs wholesale. |
| `origin/fix/android-adaptive-icon-visible` | Android packaging maintenance | Outside the Next capability-port set; validate separately for each Android artifact. |
| `origin/fix/deploy-linux-worker-prestart-permission` | deployment maintenance | Overlay/deploy review only; it cannot introduce product code into the overlay. |
| `origin/dependabot/npm_and_yarn/apps/desktop/electron-39.8.10`, `origin/dependabot/npm_and_yarn/apps/web/dompurify-3.4.13`, `origin/dependabot/npm_and_yarn/electron-39.8.10`, `origin/dependabot/npm_and_yarn/fast-uri-3.1.5`, `origin/dependabot/npm_and_yarn/postcss-8.5.23`, `origin/dependabot/npm_and_yarn/tmp-0.2.6`, `origin/dependabot/npm_and_yarn/undici-6.28.0`, `origin/dependabot/npm_and_yarn/vitest-4.1.8` | dependency maintenance | Keep in the normal dependency/security review flow; not AgentHub Next product capabilities. |
| `origin/v1/agent-workbench` | historical product branch | Covered by the SUPERSEDE decision above. |

No old integration or research branch is authorized for wholesale merge.

## Exit decision

P0 accepts the current main implementations as the 1.0.x compatibility baseline,
with proof gaps carried explicitly rather than disguised as missing code. Only
Rokid requires later selective product-code porting. P1 may now design the new
Runtime Fabric contract, but implementation must wait for design review and must
preserve old worker/client snapshot paths.

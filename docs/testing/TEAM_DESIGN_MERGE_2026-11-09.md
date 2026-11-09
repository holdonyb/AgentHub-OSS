# Team capabilities and frontend design integration — 2026-11-09

Integrated the design-only snapshot `2d02704190dbcb947a768be0149b76daffaa7d1a` (canonical source at `295bfb1`) onto deployed team/cloud snapshot `1836da5391e70da51043623c0bd9178025f0ac68`. Worktree: `.worktrees/team-design-20261109`, branch `integration/team-design-20261109`. The 43 original design-source file hashes remain unchanged; unrelated canonical changes were not imported.

## Result

Shared Web/native theme and redesigned navigation coexist with organization goals, explicit full-session publication, cloud/local project access, assistant reading, handoff, invitation and Space access-loss handling. Restored SpaceSwitcher base styles, retained one responsive SpaceSwitcher, exposed Team/Assistant in the desktop rail and preserved mobile menus. Modal focus ignores hidden panels and avoids duplicate local focus handlers. Organization/assistant use shared semantic colors. The native app adds My → Team for goals, complete shared records and receiver-confirmed responsibility handoff. Native publication and handoff proposals remain Web operations.

Native reads reauthorize on refresh/10-second polling, clear on denial/unpublication/background, and reject aborted late responses. Silent polls wait for slow in-flight reads; a 30-second read regression verifies they are not repeatedly cancelled.

## Verified

- Web: 531 tests passed, production TypeScript/Vite build passed. Earlier failures exposed localized login assertions and duplicate label queries; tests now target the correct UI regions. Native: 257 Jest tests plus 5 build-script tests passed, typecheck passed.
- Independent review fixed missing SpaceSwitcher styles, unlabeled compact-navigation icons, duplicate modal focus handling and slow native polling. Original mobile three-column topbar retained by keeping the single SpaceSwitcher inside the brand wrapper while exposing it on desktop.
- Real loopback API + separate SQLite, two independent accounts, no model/Worker execution: 53 shared turns paginate 50+3, a 10,514-character original message and tool arguments/results preserved; private session, unauthorized machine and wrong-recipient access rejected.
- Actual desktop UI: complete shared records and final page, desktop light/dark and 320px navigation checked. Actual Huawei NOH-AN01 Android 12: independently logged-in member reads the 10,514-character message, loads page 2, confirms handoff; desktop owner refresh sees the new member as current responsible person. Desktop unpublishing removes loaded native text within the polling window. Sharing restored afterward.
- Android preview `1.1.0-design-preview`, package `dev.myagenthub.mobile.designpreview`, versionCode 25, arm64-v8a. SHA256 `a1eb302775a0c9e9937f81ee6fe3c93fa6d445c27f55666e21669c7b1d704075`. APK signature verifies (Android Debug), Hermes/tooling present, JSC absent, new architecture matches config, 19 light/dark resource pairs verified. Installed over prior preview, actual cold start and flow passed, no fatal runtime signal. Production app preserved.

## Release boundary

This local preview is separately installed and debug signed; it is not a production-signed Android upgrade. Production signing is configured in CI but unavailable in this local process. Web-only deployment can retain existing API/DB/Workers and official downloads. Publication outcome is tracked in PROJECT_STATUS.md and private operations record `E:/Work/AgentHub-overlay/deploy/team-design-20261109/`.

This validates two independent test identities on a real phone and desktop, not a two-human usability study. Production cloud inference/read round-trip was verified on 2026-11-08 and its backend is unchanged. Full multi-project orchestration recovery, PostgreSQL concurrency, real additional-member/machine file grants, write authorization, iOS and signed production Android remain outside this pass. Sessions still require explicit publication; unrecorded model internal reasoning is not session content.

## Publication result

Web source `fdc3e6b` is live at https://agenthub.ifix.xin/. Independent debug-signed preview: https://agenthub.ifix.xin/previews/team-design-20261109/. Official https://agenthub.ifix.xin/updates/ and APK/Worker downloads are unchanged. All 17 public files match expected SHA256; health is 200 and the production page loaded without console errors. API/Worker PIDs and start times are unchanged. An initial SSH disconnect occurred before cutover; the unchanged old index was inspected before retrying successfully. Web-only rollback: `/opt/agenthub-team-design-20261109/apply-20261109-085206-e9d652`.

The phone test account was signed out, the original keyboard restored, and the preview now points to the production HTTPS login screen. The production Android application and its login were preserved.

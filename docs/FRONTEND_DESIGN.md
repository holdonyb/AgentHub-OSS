# Frontend design refresh — 2026-11-08

## Scope and visual language

The Web console, Electron console/Island view, Capacitor WebView, and independent
React Native app use the existing AgentHub mark and blue accent. Neutral surfaces,
restrained borders, clearer typography, and semantic status colors replace the
previous mixture of local light/dark overrides. Business APIs and native runtime
flags are unchanged.

- `packages/design-tokens/palette.json` owns shared light/dark color roles.
- Web uses `tokens.css` for colors and `workspace.css` for the new layout and components.
- React Native uses the palette through `ui/theme.ts`; the Expo plugin generates
  matching Android `values` and `values-night` resources. Regenerate resources through
  the existing native build workflow before installing a new binary.
- Appearance offers light, dark, and system. Device choices survive reloads; an
  existing device choice wins over a subsequently fetched account setting. Explicit
  light/dark choices still sync through the existing account API.

## Main changes

- Persistent desktop navigation, compact tablet rail, and mobile workspace switcher.
- Runtime overview with four status tiles, search, grouped sessions, and recoverable
  empty results. The native overview uses the same hierarchy.
- Two-pane task review with searchable tasks, visible acceptance controls, and a
  mobile list/detail flow.
- More readable session rows, timeline spacing, safe inline Markdown for short
  messages, and a two-row mobile composer. Long output still uses the existing
  bounded preview and full reader.
- Consistent files, workers, settings, forms, dialogs, login, and loading surfaces.
  Settings puts account and appearance before client downloads. Island retains
  quick reply, with a horizontally scrollable session selector.
- Focus containment/restoration and Escape support for modal dialogs, visible
  keyboard focus, and reduced-motion support.
- Native screens share semantic selected, warning, error, and success surfaces;
  theme changes update mounted native views through reactive palette hooks without
  remounting navigation or losing drafts. Device testing exposed stale Android
  `PlatformColor` values, so native text and surfaces now receive explicit colors.
- Native bottom navigation includes the system inset, and the session composer
  avoids adding that inset a second time. Task filters use a compact horizontal
  strip, and the file workspace picker has a bounded height.

## Reproducible preview

From the repository root, with Node 22.12 or newer:

```powershell
node scripts/ui-preview.mjs
```

Open `http://127.0.0.1:43173/`. The preview binds only to loopback and serves synthetic
sessions, tasks, workers, and messages. Mutations are rejected except ephemeral
preference changes and marking synthetic sessions seen. It does not connect to the
database or real workers. `?preview=login` shows login; `?view=island` shows the
desktop compact console. The preview is not the normal development server.

For an Android device connected by USB, run `node scripts/ui-preview.mjs --native`
and `adb reverse tcp:43174 tcp:43174`, then configure the preview app with
`http://127.0.0.1:43174`. Synthetic login: `preview@example.com` / `preview-pass`.
This separate mode provides cookie authentication, a 40-item timeline, in-memory
replies, and synthetic file jobs. It does not contact a real worker. Keep the
server running and USB connected while using this device preview.

## Validation

- Web: 230 tests passed across nine suites. After the final copy and Island changes,
  the affected login/auth and Island tests passed again. TypeScript/Vite build passed.
- React Native: 224 Jest tests across 32 suites and five native script tests passed;
  typecheck passed. After device fixes, the affected 43 resource-screen tests and
  36 session-detail tests passed again. The theme regression verifies mounted
  text/surface changes in both directions while retaining a draft.
- Desktop shell: 34 tests passed. Capacitor client: 16 tests passed.
- Android Metro/Hermes bundle export and ARM64 preview APK build passed. The final
  APK passed signature verification, ZIP integrity, runtime-library checks, and
  all 19 light/dark resource-pair comparisons against the shared palette.
- Browser inspection covered 1440px desktop, 840px tablet, 390px/320px mobile, and
  420px Island layouts. Checked light/dark surfaces, navigation, search/empty results,
  login failure, task detail, settings, files/workers, modal focus and Escape return.
- Palette tests check text/status contrast and Web/native token parity; inline
  Markdown tests reject embedded style/script/interactive markup.

Screenshots and bundle output are local ignored artifacts under
`artifacts/design-2026-11-08/`; command logs are under `.runtime/`.

## Local Android preview

- APK: `artifacts/design-2026-11-08/agenthub-design-preview-android.apk`
- Package: `dev.myagenthub.mobile.designpreview`; label: `AgentHub Preview`.
- Version: `1.0.10-design-preview` (code 24); ARM64; 36,972,769 bytes.
- SHA-256: `c37e2e9400a61deb41815aaea0a8683d4d27cfb713db82d463248a1ebb2fe045`.
- Uses a local Android debug certificate with a verified v2 signature. Its separate
  application ID allows installation alongside the production app.
- Includes the JavaScript bundle, Hermes and Hermes tooling, and no JSC. Expo and
  generated Gradle runtime flags agree. Detailed resource evidence is in
  `artifacts/design-2026-11-08/android-preview-verification.json`.

The APK was built locally from the current worktree with an ignored Gradle init
script that adds the preview identity. Network failures during the cold build were
resolved using temporary repository configuration and checksum-verified dependency
downloads; production repository configuration and dependency versions were unchanged.

## Android physical-device validation

Tested on the connected Huawei NOH-AN01, Android 12 / API 31, on 2026-11-08.
The separate preview package is installed alongside the original app. The final
APK cold-start command reported `Status: ok`, `LaunchState: COLD`, and 288 ms
activity startup; this is not a full data-load benchmark. The captured app-process
log contains no fatal exception, React Native JavaScript error, or library-load error.

- Server setup, synthetic login, and persisted authentication across upgrades and
  process restarts worked.
- Explicit light/dark and system light/dark updated the existing screens. A reply
  draft survived tab navigation and theme changes. The original system night mode
  and input method were restored; the preview app now follows system appearance.
- Bottom tab labels remain above Android navigation. The reply keyboard leaves
  the input and send button visible; the composer no longer has a duplicate inset.
- At timeline bottom, the latest item remains visible. Scrolling away reveals one
  jump control. A background update preserved the older reading position, and
  jumping returned to the latest reply. Sending a synthetic reply cleared the
  draft and followed the subsequent assistant response without a refresh overlay.
- Task rows, horizontal filters, empty group, detail, artifact, review controls,
  and creation form were inspected. File workspace selection and Markdown preview,
  plus online/offline worker rows and worker detail, were inspected.

Evidence is under `artifacts/design-2026-11-08/device/`, including
`final-home.png`, `final-tasks-compact.png`, `final-task-review.png`,
`final-task-empty.png`, `final-files.png`, `file-preview.png`, `final-composer.png`,
the theme/draft/timeline snapshots, `final-cold-start.txt`, and `final-logcat.txt`.
Some Huawei UIAutomator tab bounds were clipped; visibility was checked against
screenshots and actual taps, rather than relying on those bounds alone.

## Remaining release validation

The device pass used the synthetic loopback service, not a production backend.
Real agent execution, push delivery, microphone capture, file upload/write, and
production authentication were not tested. Before distributing native binaries,
build production-signed packages through the existing guarded scripts, verify their
runtime flags and APK contents, and repeat device checks against the intended server.
iOS runtime and Electron/Capacitor installed applications were not launched on
devices in this task. No release or deployment was performed. Existing Vite
bundle-size and Capacitor import warnings remain.

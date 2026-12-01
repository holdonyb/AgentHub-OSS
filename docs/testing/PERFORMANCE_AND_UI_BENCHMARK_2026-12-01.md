# Full-Stack Performance & UI Elevation Benchmark — 2026-12-01 (Track D / Gate G1.5)

> Scope: `integration/team-design-20261109` (`2ec4b52..HEAD`), covering API/DB hot paths (D1a), Web browser rendering & bundle splitting (D1b), Mobile Native & Desktop Electron fluency (D1c), and cross-platform modern UI elevation (D2).
>
> All measurements below are empirical local results on isolated synthetic SQLite workspaces and local production builds (`apps/web/dist`). No production database or live host was touched.

## 1. API & Database Hot-Path Benchmarks (`test_performance_hot_paths.py`)

Seeded workspace: 40 sessions across 20 workspace roots, 300 timeline entries on the active session, 600 historical jobs, 20 permissions, 30 notifications, 12 organization objectives, 12 responsibilities, and 12 projects.

| Endpoint | Before (SQL / Latency) | After (SQL / Latency) | Reduction / Speedup | Key Structural Fix |
|---|---:|---:|---:|---|
| `GET /api/sessions` | 136q / 297.73 ms | **17q / 67.34 ms** | **8.0x fewer SQL · 4.4x faster** | Batched `visible_session_ids()` + project/grant prefetch |
| `GET /api/sync/inbox` | 375q / 544.89 ms | **14q / 36.20 ms** | **26.8x fewer SQL · 15.1x faster** | Fixed 8 missing columns in `SESSION_SYNC_LOAD_ONLY` (eliminated 240 lazy loads) |
| `GET /api/sync/session/{id}` | 268q / 348.03 ms | **27q / 74.03 ms** | **9.9x fewer SQL · 4.7x faster** | Batched authorization + unified indexed `timeline_digest` on `SessionSyncOut` |
| `GET /api/sessions/{id}/timeline` | 21q (**1 write lock**) / 77.58 ms | **16q (0 writes) / 47.98 ms** | **0 write locks on GET** | Removed `UPDATE`/`COMMIT` and 300-row scan from read endpoint |
| `GET /api/jobs?session_id=...` | 263q / 325.17 ms | **22q / 52.60 ms** | **12.0x fewer SQL · 6.2x faster** | Added `?session_id=` SQL pushdown + composite index |
| `GET /api/notifications` | 139q / 177.82 ms | **19q / 39.26 ms** | **7.3x fewer SQL · 4.5x faster** | Batched org/session/permission live authorization checks |
| `GET /api/organization` | 364q / 545.04 ms | **19q / 44.06 ms** | **19.2x fewer SQL · 12.4x faster** | Batched mandate/work/decision/handoff queries |
| `GET /api/organization/objectives/{id}` | 27q / 98.44 ms | **25q / 54.41 ms** | **O(1) vs O(N) · 1.8x faster** | Batched per-objective member/work lookups |
| `GET /api/sync/status` | 405q / 416.55 ms | **29q / 91.56 ms** | **14.0x fewer SQL · 4.5x faster** | Replaced full `AgentTimeline.text` load with `func.length` digest + skipped from Web 15s poll |

Also added 10 idempotent SQLite composite indexes (`database.py`; PostgreSQL deployments should apply them via a follow-up Alembic migration) and tuned SQLite connection pragmas (`WAL`, `synchronous=NORMAL`, `cache_size=-32000`, `temp_store=MEMORY`, `mmap_size=268435456`) with zero schema migration changes (`0029_job_progress_index` preserved).

## 2. Web Production Bundle Splitting (`apps/web/dist`)

| Asset / Chunk | Before (`2ec4b52`) | After (`D1b + D2`) | Impact |
|---|---:|---:|---|
| Entry app chunk (`index-*.js`) | 663.91 kB (gzip 205.99 kB) | **325.11 kB (gzip 100.87 kB)** | **-51.0% entry app chunk** |
| Cached vendor chunks (`vendor-react`, `vendor-markdown`, `vendor-icons`) | Bundled inside `index.js` | 143.09 / 68.79 / 31.96 kB | Independently cached across app deploys |
| `WorkOsShell-*.js` | 353.27 kB (gzip 109.54 kB) | **154.36 kB (gzip 46.21 kB)** | **-56.3% (-57.8% gzip)** |
| `vendor-xyflow-*.js` + `WorkCanvas` | Eager in `WorkOsShell` | **184.07 kB + 7.71 kB (+15.87 kB CSS) — Lazy** | Verified `false` on idle load; fetched only on Canvas tab |
| `vendor-voice-sdk-*.js` (`byted-ailab-speech-sdk`) | Eager in `index.js` | **77.65 kB (gzip 22.97 kB) — Lazy** | Verified `false` on idle load; fetched only on streaming voice |
| `ExternalConnectionsPanel` / `PrivacySettingsPanel` | Eager in `index.js` | **12.65 kB / 14.82 kB — Lazy** | Loaded on demand when settings modal opens |

## 3. Live Headless Chrome Responsiveness & Visual Audit

Executed real headless Google Chrome (CDP) against `apps/web/dist` served by the real FastAPI app on an isolated temp SQLite database:

- **Console / Runtime Errors**: `0` console errors, `0` uncaught page exceptions, `0` 5xx responses.
- **Composer Typing Latency (50 rapid keystrokes on live Markdown/table/code session)**:
  - **Average**: **3.35–3.94 ms**
  - **p95**: **4.70–4.90 ms**
  - **Max**: **5.00–5.10 ms** (well under both 60Hz 16.67 ms and 120Hz 8.33 ms frame budgets)
- **DOM Reflow Elimination (`useDialogFocus.test.tsx`)**: `0` `getComputedStyle` calls across 50 unrelated DOM `class`/`style` mutations and 50 typing keystrokes even while a hidden dialog is mounted.
- **Single-Pass LRU Markdown (`assistantMarkdown.test.ts`)**: Collapsed double-DOMPurify + `<template>` re-parse into single-pass sanitize + bounded LRU cache (200 repeated renders verified `<150 ms`).
- **Idle Network Overhead**: Parallelized `syncNow()` via `Promise.all`, gated timers on `document.visibilityState !== 'hidden'`, dropped `GET /api/sync/status` when `sessionDelta.timeline_digest` is present, and added structural equality bailouts so unchanged 15s polls produce zero React re-renders.
- **Dark-Mode Dialog Computed Verification**: `.privacy-settings-panel` renders `rgb(24, 33, 46)` (`#18212e`) background with `rgb(234, 240, 247)` (`#eaf0f7`) foreground under `:root[data-theme='dark']` (all hardcoded `#fff`/`.theme-dark`/`var(--surface)` removed from `external-connections.css`, `privacy-settings.css`, and `voice-actions.css`).
- **Mobile 390×844 Viewport**: `scrollWidth === 390`, `clientWidth === 390` (`0 px` horizontal overflow).
- **Visual Defect Fixes Caught During Screenshot Review**:
  1. Replaced 24 non-focus-ring blue `--ah-focus` halo shadows on floating panels/toasts/popovers in `styles.css` with neutral `--ah-shadow-*` tokens.
  2. Fixed `.timeline-tabs button.selected span` badge contrast in both Light and Dark themes.
  3. Scoped `.message-line .rich-preview strong` so inline Markdown bold renders inline without inheriting sender-header `display: flex; text-transform: uppercase`.

## 4. Mobile Native & Desktop Electron Fluency

- **Mobile Native (`apps/mobile-native`)**:
  - Added `sessionId` pushdown to `api.listJobs(sessionId)` in `SessionDetailScreen`.
  - Removed blocking network `/api/settings` startup gate in `App.tsx`; `loadAndApplyThemePreference` applies cached SecureStore theme immediately without waiting on network.
  - Enabled `freezeOnBlur: true` and memoized `navigationTheme` in `MainTabs.tsx`, plus organization notification deep-linking to Team view.
  - Wrapped `RichMarkdown` (`useMemo` block parsing), `SessionRow`, and `TimelineItemRow` (custom equality comparator) in `React.memo`.
  - Added `AppState` background/inactive guards and `reloadSilently()` to polling loops in `SessionsScreen` and `SessionDetailScreen`.
  - Tuned FlatList virtualization (`windowSize={7}`, `maxToRenderPerBatch`, `initialNumToRender={12}`, `removeClippedSubviews={Platform.OS === 'android'}`, `scrollEventThrottle={64}`) across all 7 FlatLists.
  - Elevated typography/spacing hierarchy (`theme.ts`), added semantic status dots + soft tinted status pills in `SessionsScreen`, `hitSlop={8}` on compact controls, and softer `borderSoft` surfaces.
- **Desktop Electron (`apps/desktop`)**:
  - Deferred `islandWindow` creation until first user demand (tray click / menu / IPC), halving cold-start renderer memory.
  - Added `ready-to-show` window reveal with a 1200 ms safety fallback and theme-aware `backgroundColor` (`#10151d` dark / `#f5f7fa` light) to eliminate dark-mode startup flash.
  - Upgraded first-run Setup HTML to adapt cleanly to light/dark system themes.

## 5. Automated Verification Summary

- **API**: `test_performance_hot_paths.py`, `test_organization_two_project_e2e.py`, `test_resource_access_edges.py`, `test_notification_ledger.py`, `test_organization.py` — **all passed**.
- **Web**: 11 Vitest suites (**272 tests passed**, including `App.test.tsx` 184/184, `WorkOsShell.test.tsx` 17/17, `AssistantPanel.test.tsx` 17/17, `OrganizationPanel.test.tsx` 12/12, `useDialogFocus.test.tsx` 6/6, `assistantMarkdown.test.ts` 3/3); mapped TypeScript `0 errors`; production `vite build` passed.
- **Mobile Native**: **34 Jest suites / 260 tests passed** (0 failures); mapped TypeScript `0 errors`.
- **Desktop**: **8 Vitest suites / 35 tests passed**; `tsc -p tsconfig.json` build passed.

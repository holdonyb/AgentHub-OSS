# Work OS Mission Control — Local Acceptance

**Date:** 2026-09-01

**Branch:** `feature/agenthub-work-os-beta`

**Scope:** The first capability-gated Web vertical slice: Work inboxes, Mission Control, Work Canvas, Step Inspector, Evidence Pack, and the mobile Work list / Step chain.

## Accepted behavior

- A Server advertising `work_graph_v2_api_enabled` opens new installations in Work mode; existing stored Session/Workbench preferences remain unchanged.
- My Work, Needs Attention, Needs Review, and Team Queue are tenant-scoped and preserve deterministic selection.
- Space or lens changes fence late inbox/detail responses and clear stale Work detail.
- Overview, Canvas, and Evidence share the same selected Work and Step.
- Desktop Canvas renders a zoomable, pannable canonical DAG. Canvas mode removes the secondary Work queue so the graph and Inspector own the operating surface.
- Step nodes expose role, execution state, Runtime generation, Attempt count, Evidence, Handoff, and Checkpoint signals.
- A command such as `把测试改派给 OpenCode` previews exactly the affected test Step and performs no mutation.
- Mobile starts in a Work list, opens detail explicitly, provides a Back to Work list control, and renders the DAG as a vertical dependency-aware Step chain with horizontally browsable Attempts and Handoffs.
- The Evidence Pack groups hash-bound artifacts by acceptance criterion and shows verification state without requiring a Session transcript.
- The feature remains read-only in this slice. No command palette action mutates Work state.

## Automated verification

Successful commands:

```powershell
.\.venv\Scripts\python.exe -m pytest apps/api/tests/test_control_plane.py apps/api/tests/test_work_graph_api.py -q
npm run client:core:test
npm run web:test
npm run web:build
```

Results:

- API control-plane and Work Graph: **89 passed**.
- Client core: **11 passed**.
- Web: **243 passed** after the final mobile-list refinement.
- Production build: succeeded. Work OS remains a lazy chunk (`WorkOsShell`, 218.33 kB minified / 70.20 kB gzip) and is not added to the legacy default-off entry chunk.

## Visual QA

A disposable SQLite deployment was opened in Chrome through Playwright at the real Web/API boundary. The dataset contained one blocked Work and one review-required Work. The active review Work contained:

- a branched five-Step DAG;
- Claude Code planning, two Codex implementation Attempts, OpenCode verification, and a Claude reviewer;
- a replacement Session resumed from a Checkpoint;
- an accepted Handoff envelope;
- criterion-bound Evidence in verified and hash-verified states;
- a pending human review gate.

Inspected captures (local QA artifacts, intentionally not committed):

- `output/playwright/work-os-needs-attention-1440x1024.png`
- `output/playwright/work-os-needs-attention-blocked-and-review-1440x1024.png`
- `output/playwright/work-os-canvas-branched-selected-1440x1024.png`
- `output/playwright/work-os-evidence-1440x1024.png`
- `output/playwright/work-os-work-list-mobile-390x844.png`
- `output/playwright/work-os-detail-mobile-390x844.png`
- `output/playwright/work-os-step-chain-mobile-390x844.png`

The 1440×1024 screens were compared with the audited current Workbench capture at the same desktop scale. The new shell preserves AgentHub's existing dark palette, typography, borders, icon family, density, and top-level mode controls while making Work—not transcript—its primary information hierarchy.

Final browser console state after reload and interaction: **0 errors, 0 warnings**. The mobile accessibility snapshot exposes names for every bottom-navigation action and the explicit Back control. No horizontal page overflow was observed; the Attempt/Handoff rail scrolls independently by design.

Visual QA led to four changes before acceptance:

1. Canvas mode now hides the secondary queue on desktop to give the DAG a materially larger operating surface.
2. React Flow attribution is shown and its Pro-only suppression warning is removed.
3. Command matching uses token boundaries, so `OpenCode` no longer accidentally targets an Implement Step through the substring `code`.
4. Mobile now has a real Work-list/detail transition and accessible names for icon-only navigation.

## Known non-blocking warnings

- The API suite reports existing `datetime.utcnow()` and Starlette TestClient deprecation warnings.
- Vite reports the existing Capacitor mixed static/dynamic import warning and a legacy main chunk over 500 kB. Work OS itself is separately lazy-loaded.
- A React Flow container-size warning occurred only while Playwright live-resized an already-mounted desktop canvas into compact mode. Fresh compact renders use the HTML Step chain and the final console was clean.

## Rollback

Set `AGENTHUB_WORK_GRAPH_V2_API_ENABLED=false`. The Server stops advertising Work OS, and Web immediately uses the existing Workbench/Session paths. V2 tables, Work history, and immutable Evidence remain intact; rollback requires no destructive migration.

## Boundary of this checkpoint

This accepts the first Web vertical slice, not the full six-month Beta. Mutating orchestration commands, Agent Pool, ProjectGrant, Voice Work turns, Context Infrastructure, and the React Native approval/acceptance flows remain subsequent milestones in the master Beta plan.

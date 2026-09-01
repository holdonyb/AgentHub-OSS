# Work OS Mission Control and Canvas Web Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver a default-off, canonical Work Graph-powered Mission Control shell with a synchronized Work Canvas, Work-first inboxes and evidence-oriented task detail while preserving the existing Workbench when V2 is disabled.

**Architecture:** The API exposes one tenant-scoped, bounded Work inbox projection and advertises Work Graph capability through settings. A focused `apps/web/src/features/work-os/` module owns data loading, deterministic DAG layout, Mission Control rendering, Canvas rendering and styles; `App.tsx` only selects the new feature when the server capability is enabled. Overview, Canvas and Evidence share one selected Work and Step, while reads use V2 Work Graph objects and fail closed on Space changes or API errors.

**Tech Stack:** FastAPI, SQLAlchemy, Pydantic, shared TypeScript protocol, React 18, TypeScript, `@xyflow/react` 12.11.5, Vitest/Testing Library, CSS, Playwright/Chromium visual QA.

---

### Task 1: Advertise Work OS read capability

**Files:**
- Modify: `apps/api/app/schemas.py`
- Modify: `apps/api/app/routers/settings.py`
- Modify: `apps/api/tests/test_control_plane.py`
- Modify: `apps/web/src/App.tsx`

- [ ] **Step 1: Write the failing API settings test**

Add an assertion to the authenticated settings test:

```python
assert baseline.json()["features"] == {
    "work_graph_v2_api_enabled": False,
    "work_graph_v2_canonical_writes_enabled": False,
}
```

- [ ] **Step 2: Run the focused API test and verify the missing field failure**

Run:

```powershell
npm run api:test -- --no-cov apps/api/tests/test_control_plane.py -k settings
```

Expected: FAIL because `features` is absent.

- [ ] **Step 3: Add the typed capability field**

Extend `SettingsOut`:

```python
class SettingsOut(BaseModel):
    preferences: UserPreferencesOut
    worker_runtime_defaults: WorkerRuntimeSettingsOut
    features: dict[str, bool] = Field(default_factory=dict)
    options: dict[str, Any] = Field(default_factory=dict)
    limits: dict[str, Any] = Field(default_factory=dict)
```

Return:

```python
features={
    "work_graph_v2_api_enabled": app_settings.work_graph_v2_api_enabled,
    "work_graph_v2_canonical_writes_enabled": app_settings.work_graph_v2_canonical_writes_enabled,
},
```

Extend `AgentHubSettings` with the same optional booleans so older servers remain compatible.

- [ ] **Step 4: Run the focused test and verify it passes**

Run the command from Step 2. Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add apps/api/app/schemas.py apps/api/app/routers/settings.py apps/api/tests/test_control_plane.py apps/web/src/App.tsx
git commit -m "feat(settings): advertise Work OS capabilities"
```

### Task 2: Add a bounded tenant-scoped Work inbox

**Files:**
- Modify: `packages/protocol/ts/src/index.ts`
- Modify: `apps/api/app/routers/work_graph.py`
- Modify: `apps/api/tests/test_work_graph_api.py`

- [ ] **Step 1: Write failing inbox tests**

Cover:

```python
response = client.get(
    "/api/work-graph/v2/inbox?lens=needs_attention&limit=50",
    headers=headers,
)
assert response.status_code == 200
assert response.json()["schema"] == "work-graph.inbox.v2"
assert response.json()["items"][0]["attention_state"] != "none"
assert response.json()["counts"]["needs_attention"] == 1
```

Create a second Space and assert its task IDs never appear in the first Space response. Add a bound test asserting `limit=501` returns 422 and `truncated` becomes true when `limit + 1` rows exist.

- [ ] **Step 2: Run the focused tests and verify 404/route failure**

```powershell
npm run api:test -- --no-cov apps/api/tests/test_work_graph_api.py -k inbox
```

Expected: FAIL because `/inbox` does not exist.

- [ ] **Step 3: Add shared inbox contracts**

```ts
export type WorkInboxLens = 'my_work' | 'needs_attention' | 'needs_review' | 'team_queue';

export interface WorkInboxItemV2 extends WorkTaskHeadV2 {
  project_name: string;
  brief_markdown: string;
  updated_at: string;
}

export interface WorkInboxV2 {
  schema: 'work-graph.inbox.v2';
  lens: WorkInboxLens;
  counts: Record<WorkInboxLens, number>;
  items: WorkInboxItemV2[];
  truncated: boolean;
}
```

- [ ] **Step 4: Implement the endpoint**

Add `GET /api/work-graph/v2/inbox` before the dynamic task route. It must:

- require `viewer` and `_require_api(request)`;
- filter every query by `actor.space_id`;
- define My Work as Work whose current revision was created by the current user;
- define Needs Attention as `attention_state != 'none'`;
- define Needs Review as pending review or `review_required` attention;
- define Team Queue as active Work in the Space;
- order by attention priority, `updated_at DESC`, then `task_head_id ASC`;
- fetch `limit + 1`, return at most `limit`, and set `truncated`;
- return project name and current brief without exposing local workspace paths.

- [ ] **Step 5: Run API and protocol tests**

```powershell
npm run api:test -- --no-cov apps/api/tests/test_work_graph_api.py -k inbox
npm run client:core:test
```

Expected: PASS.

- [ ] **Step 6: Commit**

```powershell
git add packages/protocol/ts/src/index.ts apps/api/app/routers/work_graph.py apps/api/tests/test_work_graph_api.py
git commit -m "feat(work-graph): add tenant-scoped Work inbox"
```

### Task 3: Build pure Work OS view models

**Files:**
- Create: `apps/web/src/features/work-os/workOsModel.ts`
- Create: `apps/web/src/features/work-os/workOsModel.test.ts`

- [ ] **Step 1: Write failing model tests**

Test deterministic attention labels, ordered Steps, evidence grouped by criterion, abbreviated hashes, missing evidence and DAG layering:

```ts
expect(buildCriterionEvidence(detail)).toEqual([
  expect.objectContaining({ key: 'criterion-1', state: 'verified' }),
  expect.objectContaining({ key: 'criterion-2', state: 'missing' }),
]);
expect(orderSteps(detail.steps).map((step) => step.key)).toEqual(['plan', 'implement', 'test']);
expect(shortHash('a'.repeat(64))).toBe('aaaaaaaaaaaa');
expect(buildCanvasGraph(detail).nodes.map((node) => node.depth)).toEqual([0, 1, 1]);
```

- [ ] **Step 2: Run the focused test and verify module-not-found failure**

```powershell
npm run web:test -- --run apps/web/src/features/work-os/workOsModel.test.ts
```

- [ ] **Step 3: Implement pure helpers**

Export:

```ts
export function orderSteps(steps: WorkStepV2[]): WorkStepV2[];
export function buildCriterionEvidence(detail: WorkTaskDetailV2): CriterionEvidenceView[];
export function buildCanvasGraph(detail: WorkTaskDetailV2): WorkCanvasGraph;
export function attentionLabel(item: WorkTaskHeadV2, locale: LocaleCode): string;
export function shortHash(value: string): string;
```

Criteria accept `key`, `title` or `description` fields from the current generic contract. Unknown shapes render a stable `criterion-N` key and human-readable fallback instead of being discarded. `buildCanvasGraph` performs deterministic topological layering, preserves `sequence_hint` ordering inside a layer, marks cyclic input as invalid and still returns the ordered text alternative.

- [ ] **Step 4: Run focused tests**

Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add apps/web/src/features/work-os/workOsModel.ts apps/web/src/features/work-os/workOsModel.test.ts
git commit -m "feat(web): add Work OS view models"
```

### Task 4: Implement the Work OS data boundary

**Files:**
- Create: `apps/web/src/features/work-os/useWorkOs.ts`
- Create: `apps/web/src/features/work-os/useWorkOs.test.tsx`

- [ ] **Step 1: Write failing hook tests**

Verify the hook:

- loads `/api/work-graph/v2/inbox?lens=...`;
- loads the selected `/api/work-graph/v2/tasks/{task_head_id}`;
- clears selected detail before a new Space fetch;
- ignores a late response from the previous lens/Space;
- exposes retry without retaining stale detail.

- [ ] **Step 2: Run the focused hook tests and verify failure**

```powershell
npm run web:test -- --run apps/web/src/features/work-os/useWorkOs.test.tsx
```

- [ ] **Step 3: Implement the hook**

```ts
export function useWorkOs({ spaceId, initialLens = 'needs_attention' }: UseWorkOsOptions) {
  // generation counter fences late responses
  // inbox and detail have independent loading/error state
  // first visible item is selected deterministically
}
```

Use `apiGet` only; do not add mutation behavior in this slice.

- [ ] **Step 4: Run the focused tests**

Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add apps/web/src/features/work-os/useWorkOs.ts apps/web/src/features/work-os/useWorkOs.test.tsx
git commit -m "feat(web): add fenced Work OS data loader"
```

### Task 5: Render the synchronized Work Canvas

**Files:**
- Modify: `apps/web/package.json`
- Modify: `package-lock.json`
- Create: `apps/web/src/features/work-os/WorkCanvas.tsx`
- Create: `apps/web/src/features/work-os/WorkCanvas.test.tsx`
- Create: `apps/web/src/features/work-os/work-canvas.css`

- [ ] **Step 1: Install the pinned graph renderer**

```powershell
npm install @xyflow/react@12.11.5 --workspace @agenthub/web
```

Expected: the Web workspace and root lockfile record exactly `12.11.5`.

- [ ] **Step 2: Write failing Canvas tests**

Test that the Canvas:

- renders every canonical Step and dependency;
- exposes the graph as `region` named `Work Canvas`;
- synchronizes node click with `onSelectStep`;
- exposes keyboard-selectable nodes and an ordered text alternative;
- renders a vertical dependency-aware Step chain when `compact=true`;
- shows the text alternative plus retry copy when layout is invalid.

- [ ] **Step 3: Run the focused test and verify component-not-found failure**

```powershell
npm run web:test -- --run apps/web/src/features/work-os/WorkCanvas.test.tsx
```

- [ ] **Step 4: Implement the Canvas**

```ts
interface WorkCanvasProps {
  detail: WorkTaskDetailV2;
  selectedStepId: string | null;
  compact: boolean;
  onSelectStep: (stepId: string) => void;
}
```

Use `ReactFlow` for desktop pan, zoom and fit-to-view. Use semantic buttons in the custom Step node, the existing Lucide icon family, and the pure layout from Task 3. `compact=true` must render the vertical HTML Step chain instead of initializing a two-dimensional canvas. The ordered text alternative remains available in both modes.

- [ ] **Step 5: Run the focused tests**

Expected: PASS without uncaught ResizeObserver or canvas warnings.

- [ ] **Step 6: Commit**

```powershell
git add apps/web/package.json package-lock.json apps/web/src/features/work-os/WorkCanvas.tsx apps/web/src/features/work-os/WorkCanvas.test.tsx apps/web/src/features/work-os/work-canvas.css
git commit -m "feat(web): add accessible Work Canvas"
```

### Task 6: Render Mission Control

**Files:**
- Create: `apps/web/src/features/work-os/WorkOsShell.tsx`
- Create: `apps/web/src/features/work-os/WorkOsShell.test.tsx`
- Create: `apps/web/src/features/work-os/work-os.css`

- [ ] **Step 1: Write failing component tests**

Test final visible copy and semantics:

```ts
expect(screen.getByRole('navigation', { name: 'Work OS' })).toBeInTheDocument();
expect(screen.getByRole('heading', { name: 'Needs Attention' })).toBeInTheDocument();
expect(screen.getByRole('region', { name: 'Work Contract' })).toBeInTheDocument();
expect(screen.getByRole('list', { name: 'Work steps' })).toBeInTheDocument();
expect(screen.getByRole('region', { name: 'Evidence Pack' })).toBeInTheDocument();
expect(screen.getByRole('button', { name: 'Canvas' })).toBeInTheDocument();
expect(screen.queryByText(/transcript/i)).not.toBeInTheDocument();
```

Also cover loading, empty, retryable error and 390 px mobile detail-back behavior.

- [ ] **Step 2: Run the focused tests and verify failure**

```powershell
npm run web:test -- --run apps/web/src/features/work-os/WorkOsShell.test.tsx
```

- [ ] **Step 3: Implement the semantic component**

The component accepts only:

```ts
interface WorkOsShellProps {
  locale: LocaleCode;
  spaceId: string;
}
```

Use Lucide icons already installed by the Web app. Render navigation, lens counts, Work rows, Work Contract, attention summary, Handoff/Checkpoint recovery summary and criterion evidence. Overview, Canvas and Evidence use one selected Step state; switching views preserves it. Sessions is visible as a disabled diagnostic destination until the high-level router callback is added.

- [ ] **Step 4: Implement responsive styles**

Desktop uses `220px minmax(320px, 380px) minmax(0, 1fr)`. The Canvas consumes the operating surface and the selected Step Inspector docks to its right without adding a fourth global column. At 900 px, the navigation becomes a horizontal lens strip. At 760 px, list and detail become mutually exclusive screens, Canvas becomes the vertical Step chain, and all controls have 44 px touch targets with no horizontal page overflow.

- [ ] **Step 5: Run focused tests and stylesheet checks**

```powershell
npm run web:test -- --run apps/web/src/features/work-os/WorkOsShell.test.tsx apps/web/src/styles.test.ts
```

Expected: PASS.

- [ ] **Step 6: Commit**

```powershell
git add apps/web/src/features/work-os/WorkOsShell.tsx apps/web/src/features/work-os/WorkOsShell.test.tsx apps/web/src/features/work-os/work-os.css
git commit -m "feat(web): render Work OS mission control"
```

### Task 7: Integrate capability-gated routing

**Files:**
- Modify: `apps/web/src/App.tsx`
- Modify: `apps/web/src/App.test.tsx`

- [ ] **Step 1: Write failing integration tests**

Add two tests:

1. `features.work_graph_v2_api_enabled=false` renders the existing `任务收件箱` and never calls `/api/work-graph/v2/inbox`.
2. The flag enabled renders Work OS, calls the inbox endpoint and makes Workbench the primary stored mode for an installation without `agenthub.appMode`.

- [ ] **Step 2: Run focused integration tests and verify failure**

```powershell
npm run web:test -- --run apps/web/src/App.test.tsx -t "Work OS capability"
```

- [ ] **Step 3: Add the narrow integration**

Import the feature module and stylesheet. In the Workbench branch:

```tsx
{settings.features?.work_graph_v2_api_enabled && activeSpaceId ? (
  <WorkOsShell locale={locale} spaceId={activeSpaceId} />
) : (
  <WorkbenchShell {...legacyProps} />
)}
```

Do not move unrelated App state or alter Session mode behavior.

- [ ] **Step 4: Run integration and complete Web tests**

```powershell
npm run web:test
npm run web:build
```

Expected: all tests pass; production build succeeds with only existing chunk-size warnings.

- [ ] **Step 5: Commit**

```powershell
git add apps/web/src/App.tsx apps/web/src/App.test.tsx
git commit -m "feat(web): gate Work OS mission control"
```

### Task 8: Verify the vertical slice and record the checkpoint

**Files:**
- Create: `docs/next/2026-09-01-work-os-mission-control-local-acceptance.md`
- Modify: `docs/superpowers/plans/2026-09-01-work-os-mission-control-web.md`

- [ ] **Step 1: Run focused backend and frontend validation**

```powershell
npm run api:test -- --no-cov apps/api/tests/test_control_plane.py apps/api/tests/test_work_graph_api.py
npm run client:core:test
npm run web:test
npm run web:build
git diff --check
```

- [ ] **Step 2: Run local visual QA**

Start a disposable V2-enabled local API/Web instance, seed at least one blocked Work and one review-required Work, and capture:

- 1440×1024 Needs Attention;
- 1440×1024 Work Canvas with a branched Run and selected Step Inspector;
- 1440×1024 Evidence Pack;
- 390×844 Work list;
- 390×844 vertical Step chain and Work detail.

Inspect each capture for clipped controls, spacing, typography, contrast, empty/error copy and horizontal overflow. Compare against the audited current Workbench at the same viewport.

- [ ] **Step 3: Record exact evidence**

Write the commands, pass counts, screenshots inspected, known warnings and feature-flag rollback behavior in the acceptance document. Do not claim complete visual QA without inspected captures.

- [ ] **Step 4: Mark completed checkboxes and commit**

```powershell
git add docs/next/2026-09-01-work-os-mission-control-local-acceptance.md docs/superpowers/plans/2026-09-01-work-os-mission-control-web.md
git commit -m "docs: accept Work OS mission control slice"
```

## Rollback

Set `AGENTHUB_WORK_GRAPH_V2_API_ENABLED=false`. The server stops advertising the capability, the Web app renders the existing Workbench, and all immutable V2 tables remain intact. No destructive schema rollback is required.

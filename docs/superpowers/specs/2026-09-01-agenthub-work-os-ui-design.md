# AgentHub Work OS UI/UX Design

**Status:** Approved for implementation on 2026-09-01  
**Selected direction:** Mission Control Shell + Work Canvas（任务指挥中心外壳 + 工作流画布）
**Decision source:** Local desktop/mobile Workbench audit, followed by the user's explicit decision to combine the recommended Mission Control direction with the Work Canvas direction.

## 1. Product Position

AgentHub is a Work operating system, not a chat client with task metadata. Its primary object is a durable `Work`; Sessions are replaceable execution surfaces used for diagnosis and intervention.

The hero flow is:

```text
Goal → Work Contract → cross-Agent execution → Evidence Pack → human decision → durable context
```

The interface must let a team lead answer four questions without opening a Session:

1. What outcome did we ask for?
2. What is executing, blocked, or waiting for review?
3. Why did AgentHub assign and transition the Work this way?
4. What evidence justifies the next human decision?

## 2. Target Users and Surfaces

- Primary user: technical lead or senior engineer in a 1–20 person AI-native development team.
- Secondary user: implementer monitoring their own Work and handling permission or workspace blockers.
- Desktop Web: complete Work operating surface.
- React Native: Needs Attention, approvals, evidence review, voice control, and acceptance.
- Desktop shell: reuses the Web experience.
- WebView: compatibility only.

## 3. Information Architecture

The canonical navigation order is:

1. My Work
2. Needs Attention
3. Needs Review
4. Team Queue
5. Projects
6. Agent Pool
7. Knowledge
8. Sessions

New installations enter My Work, biased toward Needs Attention. Existing installations preserve their stored mode while Work OS remains behind the V2 capability flag. Sessions appear last and are labelled as diagnostic surfaces.

Space and Project context remain visible in the product rail, but do not occupy the main task surface. Switching Space invalidates all Work data and selection before fetching the new tenant scope.

## 4. Desktop Mission Control Layout

The product uses Mission Control as its persistent shell and daily triage surface. Work Canvas is a first-class view inside the selected Work, not a separate application mode. The shell uses three regions:

### 4.1 Product rail

- 208–232 px wide.
- Space/project context at the top.
- Work-first navigation and attention counts.
- Sessions visually separated at the bottom as a diagnostic destination.
- A single `New Work` action; no competing `New Session` action in Work OS mode.

### 4.2 Work queue

- 340–400 px wide.
- Rows are grouped by the selected Work lens, not rendered as independent cards.
- Each row shows title, project, execution/review state, attention reason, and update time.
- Status colors are semantic and secondary to text.
- Sorting is deterministic: attention severity, review requirement, most recently updated, stable Work ID.

### 4.3 Work operating surface

The selected Work provides three closely related views: Overview, Canvas and Evidence. Overview is the default for routine Work; Canvas is the default when the current Run contains branching or parallel dependencies; Evidence opens directly when review is required.

Overview reads top-to-bottom as one operational narrative:

1. Work Contract summary: title, goal, scope, risk and current state.
2. Step chain: Planner → Implementer → Verifier → Independent Reviewer, using the actual `WorkStep` order and state.
3. Attention callout: exact blocker, recovery or approval reason, and one primary next action.
4. Evidence Pack: acceptance criteria with bound evidence, verification state, source and abbreviated SHA-256.
5. Decision area: Accept, Request changes, or risk-specific intervention. Final acceptance remains a user action.

The layout uses spacing, alignment, typography and dividers before borders. Cards are reserved for independently actionable objects such as one attention request or one evidence artifact.

## 5. Work Canvas

Work Canvas makes cross-Agent orchestration visible and operable without turning the entire product into a diagram editor.

- The canvas renders the current `WorkRun` DAG from `WorkStep` and `WorkStepDependency`.
- A node shows Step role/kind, title, execution state, assigned Agent when available, Attempt count and evidence presence.
- Edges show dependency direction. The active path receives the primary blue emphasis; completed or irrelevant branches recede without disappearing.
- Handoffs, Checkpoints, approvals and review gates attach to their owning Step rather than floating as unrelated alerts.
- Selecting a node opens the same right-side Inspector used by Overview. Inspector content and commands do not fork by view.
- Pan, zoom, fit-to-view, keyboard node traversal and a text alternative are required on desktop.
- Voice commands highlight every affected node and edge before confirmation. No mutating voice command executes from a diagram-only selection without the normal authorization and risk checks.
- When the graph is linear, Overview remains the fastest representation; Canvas is still available but never forced.

Canvas and Overview share selection in both directions. A Step selected in Canvas is the selected Step in Overview and Evidence provenance; changing views does not lose the user's place.

## 6. Progressive Disclosure

The default view shows outcome, current Step, blocker and evidence coverage. It hides low-level identifiers until requested.

- Level 1: human-readable Work state and next action.
- Level 2: Agent role, Run revision, Attempt, Worker and recovery summary.
- Level 3: immutable IDs, generation, lease epoch, hashes and raw Session links.

Session transcript content never appears in the primary Work narrative. A diagnostic link may open the relevant Session or Runtime generation in a separate view.

## 7. State and Attention Language

Human-facing labels are derived from canonical Work Graph state:

- `attention_state=blocked`: Blocked / 已阻塞
- `attention_state=approval_required`: Approval needed / 待批准
- `attention_state=review_required`: Ready for review / 待验收
- `execution_state=running`: In progress / 执行中
- `execution_state=queued`: Queued / 排队中
- `review_state=accepted`: Accepted / 已验收

The UI must not collapse execution state, attention state, and review state into one ambiguous badge. A Work may be execution-succeeded while still requiring review.

## 8. Evidence-first Review

Acceptance criteria are first-class rows. Evidence is grouped by `criterion_key` and shows:

- artifact title and content kind;
- producer/runtime provenance when available;
- verification state;
- abbreviated SHA-256 with a copy affordance;
- explicit missing-evidence state.

Accept is enabled only when the server exposes an actionable review state. Request changes requires a note and creates a successor Run; the UI never rewrites reviewed history.

## 9. Voice

Desktop provides a persistent but subdued voice command entry. React Native treats voice as a primary control surface.

- Low-risk commands show a concise preview and may continue after the normal confirmation policy.
- Ambiguous commands ask a bounded clarification.
- External publication, destructive operations and credential-scope changes always transition to visual or device-level confirmation.
- Eyes-free mode reads Work state, evidence summary and outstanding confirmations.
- Audio is discarded after ASR by default; command text, risk decision and result remain auditable.

Voice does not create a parallel navigation model. It invokes the same versioned Work commands as visual controls.

## 10. Mobile Principle

Mobile is not a scaled desktop dashboard. It presents one decision per screen:

```text
Needs Attention list → selected Work narrative → evidence or blocker → one primary decision
```

The desktop Work Canvas becomes a vertical Step chain, preserving dependency groups and branch labels. Users may swipe between alternative Attempts and Handoffs, but the mobile client never shrinks or horizontally pans the desktop graph. DAG detail, Attempt history and raw identifiers are secondary sheets. Primary actions remain reachable above the safe-area inset and support 44 px minimum targets.

## 11. Visual System

- Preserve AgentHub's dark navy technical identity and restrained blue primary accent.
- Provide complete light-theme parity.
- Body text: 14–16 px; compact metadata: 11–13 px; page titles: 24–30 px.
- Base spacing unit: 8 px.
- Control/card/panel radii: 8/12/14 px.
- Use the existing Lucide icon family; no emoji, handmade SVGs or text-symbol icons.
- Purple, orange, red and green are reserved for approval, running/warning, failure and verified/success semantics.
- No decorative gradients, glassmorphism, nested-card grids or oversized marketing typography.
- WCAG AA contrast, visible keyboard focus, logical tab order, semantic landmarks and reduced-motion support are required.

## 12. Loading, Empty and Failure States

- Loading: preserve layout geometry and state which Work surface is loading.
- Empty My Work: explain how to create the first Work; do not show a blank canvas.
- Empty Needs Attention: confirm that no intervention is required and link to active Work.
- V2 disabled: render the existing Workbench unchanged.
- V2 read failure: show a retryable Work OS error without falling through to a different tenant or stale Space.
- Selection disappeared after refresh: clear the detail view and select the first visible Work deterministically.
- Stale review action: retain the user's note, refresh the Work, and explain that the evidence or version changed.
- Graph cannot be laid out: preserve the Work selection, show the ordered Step text alternative and offer retry; never hide the Work behind a blank canvas.

## 13. Feature Boundary

New Work OS code lives under `apps/web/src/features/work-os/`. `App.tsx` owns only capability selection and high-level routing; it must not absorb Work OS rendering or derived-state logic.

The first implementation slice is read-focused and default-off:

1. expose V2 capability in `/api/settings`;
2. provide a tenant-scoped Work inbox endpoint;
3. render My Work, Needs Attention, Needs Review and Team Queue from canonical Work Graph state;
4. render Work Contract, Overview, a read-only but selectable Work Canvas, Handoff/Checkpoint summary and criterion-bound Evidence Pack;
5. keep Overview/Canvas/ Evidence selection synchronized;
6. preserve the current Workbench when V2 is disabled.

Canvas mutations, Agent Pool, Knowledge and full voice commands remain separate independently testable slices. Their destinations may be visible but disabled with final product copy until their backing capability is enabled. The first canvas slice proves the shared navigation and inspection model before enabling graph mutation.

## 14. Acceptance Criteria

The first slice is accepted when:

1. V2 disabled produces the unchanged existing Workbench.
2. V2 enabled shows Work OS as the primary Work mode without exposing raw Session transcript.
3. Inbox lenses use canonical execution, attention and review state without conflation.
4. Work detail renders ordered Steps, accepted/rejected Handoff receipts, latest Checkpoint summary and Evidence grouped by criterion.
5. Canvas renders the canonical DAG, synchronizes selected Step with the Inspector and exposes keyboard navigation plus an ordered text alternative.
6. Mobile replaces the canvas with a vertical dependency-aware Step chain.
7. Cross-Space Work never appears in inbox or detail responses.
8. Desktop 1440×1024 and mobile 390×844 have no clipped controls, horizontal page overflow or inaccessible primary actions.
9. Loading, empty, API-disabled and retryable-error states use final bilingual product copy.
10. Existing Web tests and production build continue to pass.

## 15. Deferred Work

This design does not authorize unrelated `App.tsx` refactoring, a general design-system rewrite, hosted billing, public Shell access, generic office connectors or WebView parity. Those remain outside the Beta slice.

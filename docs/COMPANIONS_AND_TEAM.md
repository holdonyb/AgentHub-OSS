# Companions, execution visibility, and team governance

Implementation baseline: `83705d0` (manager/reading assistant plus Claude session discovery recovery).

## Product contract

AgentHub owns the user's objective, conversation, permissions, execution receipts and deliverables. A native engine owns its runtime session. A model source owns its authorization, limits and billing. Changing engines transfers an explicit work checkpoint; it does not migrate opaque native state.

The user can use an already authenticated Claude/Codex installation without configuring another inference API. Paid APIs and a managed gateway are explicit alternatives. Offline workers, expired authorization and exhausted quotas never trigger a silent paid fallback. Unknown cost is displayed as unknown, not zero.

This work implements the user's October 30 request. It supersedes the older product freeze for these features, while retaining self-hosting and the separation between product delivery and public billing/deployment.

## Organization operating layer — November 3 direction

The user confirmed adding an organization operating layer to the existing Space. It connects shared objectives, durable responsibilities, assignments, scoped operating authority, resource limits and attributable decisions. Companions may participate while retaining private memory; WorkGraph and the existing scheduler continue to own delivery and execution. Responsibilities may span projects and survive replacement of a person, engine or session.

The [organization design](superpowers/specs/2026-11-03-organization-operating-layer.md) and [implementation plan](superpowers/plans/2026-11-03-organization-operating-layer.md) define both single-person and multi-member first-release flows: at least three separately authenticated members and their agents, two projects, concurrent work, handoff, a deliberate integration failure, bounded repair and common acceptance. The user explicitly requires testing how multiple people collaborate. The [multi-member acceptance matrix](testing/ORGANIZATION_MULTI_MEMBER_ACCEPTANCE.md) covers twelve scenarios and separates automated accounts, live engines and a three-person usability exercise. This is a design addition, not implemented functionality. It extends cross-repository collaboration and team governance in the ordered contract below; existing unfinished requirements remain in scope.

## Ordered delivery and acceptance

| Order | Work | Acceptance evidence |
| --- | --- | --- |
| 1 | Durable command receipts and responsive UI | Immediately show server acceptance; distinguish worker queue, claim, actual execution, permission wait, result delivery and validation; show timestamps, offline reasons and recoverable failures. Reload preserves the exact request without duplicate dispatch. |
| 2 | Native subscription manager | With independent API configuration disabled, choose an authorized worker and its native Claude/Codex runtime, ask a reading question and dispatch work. The manager has only server-mediated tools; it does not acquire the worker's arbitrary local tool authority. Cancellation, restart and lease recovery work. |
| 3 | Companion identity and project associations | Private continuous conversation, explicit persistent instructions/memory, authorized repository bindings, versioned skills and selected model route. Association never grants resource access. Revocation removes derived context. |
| 4 | Cross-repository execution and handoff | One objective connects front/back tasks using existing WorkGraph/Jobs. Independent executors and reviewer have explicit workspace, authority and acceptance conditions. Handoff includes goal, completed work, source versions, outstanding work and evidence. Idempotent retry, steering, stop and rework remain connected to the original conversation. |
| 5 | Main task and executor views | Main view shows aggregate progress and unresolved decisions; executor detail shows current work, exact receipt, source, outputs and controls. Execution completed and accepted are separate states. |
| 6 | Mobile result workflow | Open an output, quote a passage with its version, ask or request a change, and obtain the new output. The same work and version remain available after switching devices. Responsive Web/desktop shell and native mobile entry points must be checked separately. |
| 7 | Team governance | Three members, two repositories, shared versioned skills, role/resource grants, model policies and usage attribution. Revoke/regrant cannot revive queued authority. Descendant execution cannot widen permissions. Budget reservation and settlement are idempotent and concurrent-safe. Subscription limits and metered API money are different measures. |
| 8 | Remote assistance | Per-worker authorized remote-control entry point for login, dialogs or GUI work, linked back to the waiting task. Evaluate existing remote tools; don't build another remote-desktop protocol. Human takeover and agent computer-use have distinct permissions. |
| 9 | Model service readiness | Common route/catalog/provenance and accounting contracts support BYO subscription, BYOK, organization gateway and future managed service. Document unit economics and deployment requirements. No checkout, credit purchase, public service or claim of profitability without explicit commercial rollout and real evidence. |

## Architecture boundaries

- Extend AssistantThread/AssistantTurn and WorkGraph; no parallel task engine.
- New inference jobs use the existing worker queue, durable IDs and authorization fencing. Manager inference releases the worker slot before dispatched execution; it never waits for a child in the same slot.
- Keep provider credentials on the authorized worker or configured server secret store. Do not copy or expose native subscription tokens.
- Context inherited from project/session/file references retains its original access/privacy dependencies. Check again before each model request and dispatch, including asynchronous recovery.
- Team skills distribute versioned instructions, not permissions. Active tasks pin revisions; rollback changes future tasks. Inaccessible project knowledge must never become unrestricted team memory.
- Money uses integer minor/micro units with explicit currency. A reservation is not an invoice. Missing usage remains unknown; execution counts cannot be presented as monetary spend.
- A receipt describes observed evidence. Worker claim is not proof the model started, native input delivery is not task completion, and successful process exit is not independent acceptance.

## Validation

Use temporary SQLite databases and synthetic workers for deterministic authorization, idempotency, recovery, concurrent budget and migration tests; run relevant existing assistant, job, worker and orchestration regressions. Typecheck/build Web and native integrations. Inspect actual UI on desktop and a narrow viewport, including loading, empty, denied and failure states. Real native runtime validation must be identified separately from simulated worker tests. Never use the production database for test fixtures.

## Implementation ledger

- [x] Research, live baseline and isolated feature branch selected.
- [ ] Command lifecycle projection and visible receipt UI.
- [ ] Native subscription inference and asynchronous manager recovery.
- [ ] Companion identity, project/skill associations and persistent context.
- [ ] WorkGraph dispatch, cross-engine handoff, review/rework and result return.
- [ ] Unified executor/result/mobile workflows.
- [ ] Team membership/model/skill/budget governance and audit.
- [ ] Organization objectives, durable responsibility, scoped operating authority and cross-project feedback/acceptance loop (O1–O4).
- [ ] Multi-member organization acceptance M01–M12, isolated browser sessions, live execution and a three-person collaborative exercise.
- [ ] Remote-assistance entry point and deployment documentation.
- [ ] Security/recovery/migration regressions and real UI/native acceptance.

This ledger records actual progress, not promised completion. Update it with evidence as each milestone passes.

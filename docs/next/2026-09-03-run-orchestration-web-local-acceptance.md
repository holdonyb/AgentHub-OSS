# Run Orchestration Web Local Acceptance

Date: 2026-09-03

## Accepted scope

- Mission Control resolves the canonical current Run from the Work task head, with
  an active-Run fallback for compatible historical records. The client never
  constructs Agent, Worker, Session, Runtime, generation, Attempt, or Lease identity.
- A dedicated Run control surface exposes not-started, running, paused, cancelled,
  loading, unavailable, and read-only states. Start, dispatch, pause, resume, and
  cancel actions use the versioned orchestration hook and reload both Work detail and
  inbox projections after mutation.
- Cancellation is presented as a high-impact action and requires a separate visual
  confirmation that explains which live execution state changes and which immutable
  history remains.
- Server-owned readiness is shared across Mission Control, the Work Canvas, the
  mobile Step chain, the accessible graph outline, and the Step Inspector. Ready,
  waiting, active, blocked, and terminal states therefore have one canonical source.
- The Inspector names blocking Steps instead of exposing opaque dependency IDs when
  the Work detail contains their titles. Server reason codes remain bounded and are
  translated into final product copy.
- Dispatch results report the number of evaluated ready Steps and explain every
  unassigned decision without rendering credentials, prompts, local paths, or raw
  diagnostic payloads.
- Compact layouts keep mutation targets at least 44 pixels high, allow the action row
  to scroll independently, and retain the vertical Step-chain presentation rather
  than shrinking the desktop graph.
- Orchestration remains capability gated. When disabled, existing Work OS views do
  not expose the new controls; when read-only, state and explanations remain visible
  while mutation actions are absent.

## Verification

- Focused Run hook, Work Canvas, and Work OS shell regression: `18 passed`.
- Full Web regression: `256 passed`; TypeScript and production build passed.
- `git diff --check` passed apart from Windows line-ending notices.

## Explicitly not accepted yet

- A real-browser authenticated visual pass with production-like Work data remains a
  Beta UX evidence gate; component tests and a production build are not a substitute.
- Automatic timeout materialization, acknowledged-Handoff retry, budget enforcement,
  and recurring coordinator wakeups remain separate orchestration slices.
- This is local engineering evidence, not production rollout or real-device mobile
  acceptance evidence.

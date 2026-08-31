# Voice Work And Context Infrastructure Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Operate critical Work flows by voice and turn accepted evidence into scoped, reviewable, reversible organizational context.

**Architecture:** A versioned Work voice endpoint converts utterances into bounded typed intents and two-phase confirmations; it never grants authority by prompt. Accepted Work produces immutable episodes, derived candidates, and explicitly promoted context entries with deterministic scope and provenance.

**Tech Stack:** FastAPI, existing ASR services, React Native/Expo audio and system TTS, Work Graph, SQLAlchemy/Alembic, scoped full-text retrieval.

---

### Task 1: Define Work voice intents

- [ ] Add failing API tests for create, query, clarify, resolve-blocker, approve, reassign, request-changes, and accept intents.
- [ ] Add `/api/voice/work/turn` without changing the Session voice endpoint.
- [ ] Return target identity, proposed command, risk, spoken summary, `requires_confirmation`, expiry, and a single-use confirmation token.
- [ ] Require `mutation_id` for state changes and bind confirmation to actor, Space, target version, command digest, and expiry.
- [ ] Reject ambiguous target, stale target, replay, expired token, changed evidence, and authority mismatch without mutation.

### Task 2: Enforce risk-aware voice behavior

- [ ] Allow read-only and bounded low-risk commands to execute without a second turn when policy permits.
- [ ] Require explicit confirmation for dispatch, approval, reassign, request changes, and final acceptance.
- [ ] Require visual/device confirmation for destructive actions, external publication, credential-scope changes, and authority expansion; Eyes-free mode must pause and explain why.
- [ ] Discard audio after ASR by default and store only bounded transcript, intent/risk digest, actor, result, and audit classification.

### Task 3: Build the React Native critical flow

- [ ] Add Work voice capture, confirmation, cancellation, status summary, Needs Attention, Evidence summary, request-changes, and acceptance screens.
- [ ] Use system TTS for Eyes-free prompts and support interruption/cancellation without double execution.
- [ ] Add tests for ASR timeout, weak recognition, app background/foreground, duplicate tap/utterance, stale confirmation, and offline recovery.
- [ ] Validate Android and iOS on real devices before release claims.

### Task 4: Add evidence-bound context layers

- [ ] Add immutable `WorkEpisode` records only after accepted reviews.
- [ ] Add `ContextCandidate` with source evidence, scope, kind, confidence, extraction version, conflict state, and status.
- [ ] Add versioned `ContextEntry` and `PolicySkill` with predecessor, promotion actor/policy, revocation, and applicability scope.
- [ ] Default every project to manual promotion. Permit high-confidence automatic promotion only when the project enables it and repeated independent evidence, full provenance, and no conflicts are proven.
- [ ] Keep current Memory APIs compatible but stop treating their rows as canonical Work OS context.

### Task 5: Retrieval and acceptance

- [ ] Build on-demand project capsules from active scoped entries plus current Work facts.
- [ ] Implement deterministic scope filters and SQLite/PostgreSQL full-text retrieval; optional embeddings may rerank but cannot bypass scope or provenance filters.
- [ ] Test promotion replay, conflicting candidates, supersession, revocation, wrong-scope retrieval, policy-version change, and rollback.
- [ ] Prove text and voice creation produce equivalent Work Contracts and that accepted Work yields candidates without auto-polluting active context.


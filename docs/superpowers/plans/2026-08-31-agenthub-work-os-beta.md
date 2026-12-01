# AgentHub Work OS Beta Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship a self-hosted `v1.1.0-beta.1` in which one-person and 1-20 person engineering spaces can delegate durable Work across Codex, Claude Code, and OpenCode, review proof-carrying results, operate critical flows by voice, and promote accepted experience into scoped context.

**Architecture:** Runtime Fabric owns provider-neutral runtime truth; Work Graph owns durable work truth; a deterministic orchestration plane owns assignment, leases, retries, and recovery. Web is the full work surface, React Native is the voice and attention surface, and legacy Session APIs remain compatible diagnostic paths.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2, Alembic, SQLite/PostgreSQL, TypeScript, React, React Native/Expo, Electron, shared Python/TypeScript protocol packages.

---

## Product Contract

- Target users are 1-20 person AI-native engineering units. A personal install is a one-member Space.
- The hero path is text/voice goal -> Work Contract -> plan -> implementation -> verification -> independent review -> Evidence Pack -> human acceptance -> context candidates.
- Codex, Claude Code, and OpenCode must use one Runtime Fabric and orchestration contract.
- Agents may propose completion. Only an authorized human or an explicit versioned policy may accept it; the Beta keeps final acceptance human-owned.
- Low-risk work may advance automatically. Permission expansion, destructive actions, external publication, budget overflow, and final acceptance pause for confirmation.
- Self-hosted is the release target. Hosted billing, arbitrary public shell, broad office connectors, and WebView parity are excluded.

## Experience Contract

UI/UX quality is a Beta gate, not a post-Beta polish task. AgentHub must feel like a
calm work operating system rather than a chat dashboard with more panels.

- Work, attention, evidence, risk, and the next human decision form the primary
  information hierarchy. Session transcripts and runtime diagnostics are progressive
  disclosure, never the default reading burden.
- Every critical Work state has designed loading, empty, partial, offline, conflict,
  permission, failure, recovery, and success states. Internal agent reasoning,
  implementation notes, and raw orchestration payloads never appear as product copy.
- The text and voice paths produce the same understandable Work Contract and expose
  the same risk and confirmation semantics. Eyes-free interaction must announce what
  will happen, why confirmation is required, and what changed afterward.
- Web supports keyboard-first operation, visible focus, reduced motion, responsive
  layouts, and WCAG 2.2 AA contrast/semantics. Mobile critical controls meet touch
  target and one-handed-use requirements.
- Before production UI implementation, audit the existing Workbench flow and create
  three distinct visual directions for the Work surface. Implementation starts only
  after one visual target is selected; rendered design QA then compares every critical
  screen and state against that target.
- Usability acceptance requires representative users to create a Work, resolve a
  blocker, review an Evidence Pack, request changes, and accept completion without
  facilitator explanation or opening a raw Session. Time-on-task, wrong-action rate,
  abandonment, and transcript fallback are recorded.

## Program Order

- [ ] **Phase 1: Land Runtime Fabric on current main**

  Execute `2026-08-31-runtime-fabric-integration.md`. Preserve default-off behavior, old worker/client compatibility, and the durable ledger on rollback.

- [ ] **Phase 2: Finish Work Graph and workspace identity**

  Execute `2026-08-31-work-graph-workspace.md`. Do not begin automatic scheduling until graph identity, evidence, handoff, and workspace safety are stable.

- [ ] **Phase 3: Deliver the Web Work golden loop**

  Add feature-owned Web modules for Projects, My Work, Needs Attention, Needs Review, Team Queue, Evidence, and Review. Existing installs retain their selected mode; new installs default to Work only after the empty state and onboarding are complete.

  Begin with an evidence-based audit of the current Workbench and exactly three visual
  directions covering desktop and narrow layouts. Establish reusable design tokens and
  Work primitives before composing pages. Run accessibility, responsive, interaction,
  copy, and visual-regression QA on the chosen direction before design-partner rollout.

- [ ] **Phase 4: Add Agent Pool and deterministic orchestration**

  Execute `2026-08-31-orchestration-agent-pool.md`. The required acceptance path is Claude plan -> Codex implement -> OpenCode verify/review -> human accept, with roles swappable by policy.

- [ ] **Phase 5: Add mobile voice and context infrastructure**

  Execute `2026-08-31-voice-context.md`. Audio is discarded after ASR by default; command intent, risk, confirmation, and outcome remain auditable.

- [ ] **Phase 6: Harden and release the Beta**

  Fault-inject worker death, network loss, ACK loss, stale leases, duplicate completion, provider capacity, database interruption, and failed upgrade. Rehearse snapshot restore, migration, capability rollback, and mixed-version clients before building immutable release artifacts.

## Program Acceptance

- [ ] Ten external 1-20 person teams use AgentHub for four consecutive weeks.
- [ ] Each team completes at least five real Works per week.
- [ ] At least 80% of accepted Works are reviewed without opening a raw Session transcript.
- [ ] At least 80% of first-time design-partner users complete the golden Work loop
  without facilitator help; no critical accessibility or destructive-action UX defect
  remains open.
- [ ] Fault-injection recovery succeeds in at least 95% of supported restart/disconnect scenarios.
- [ ] Every risky mutation, review decision, and context promotion has tenant-scoped audit evidence.
- [ ] Cross-Space access, wrong-scope credential use, and workspace contamination remain at zero.
- [ ] `npm run api:test`, Web, client-core, Worker CLI, React Native, Desktop, PostgreSQL concurrency, release checks, and `git diff --check` pass from one clean immutable commit.

## Rollout

Roll out in this fixed order: local default-off -> shadow -> one-Space dogfood -> two design partners -> ten teams -> `v1.1.0-beta.1`. Every new read/write path has an independent flag and capability negotiation. Behavior rollback disables canonical reads/writes while preserving additive tables and immutable evidence.

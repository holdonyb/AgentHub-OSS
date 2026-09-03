# Agent Pool And Orchestration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a Space safely schedule durable Work across team and explicitly shared personal Agent Profiles using deterministic, explainable assignment and recoverable Step leases.

**Architecture:** Agent Profiles expose capabilities and authorization metadata, never credentials. A deterministic coordinator evaluates ready graph steps, grants fenced leases, creates existing Job/Execution primitives, and records immutable execution links; agents propose plans and results but do not own scheduler truth.

**Tech Stack:** FastAPI, SQLAlchemy, Alembic, Runtime Fabric, Work Graph, cross-platform Workers, React Web administration.

---

### Task 1: Finish team tenancy

- [x] Add tests proving an existing user can accept another Space invite and switch active Space.
- [ ] Add Space list/switch and member-management APIs while retaining `X-AgentHub-Space` compatibility. (Space list/switch and header compatibility are complete; member-management mutations remain.)
- [x] Add project grants for `work.create`, `work.dispatch`, `work.review`, `agent.use`, and `project.manage`.
- [ ] Prove every new lookup, unique constraint, audit event, and error is tenant-scoped and does not reveal foreign existence.

### Task 2: Add Agent Pool

- [x] Add failing model/service tests for `AgentProfile` ownership (`space | user`), provider/Worker selectors, roles, capabilities, concurrency, status, and version.
- [x] Add `AgentGrant` scoped to a project or Work with allowed roles, authority ceiling, expiry, and revocation.
- [x] Keep provider credentials on the selected Worker or behind existing Secret references; reject plaintext credential material in API payloads and logs.
- [ ] Build Web administration for team profiles, private profiles, grants, readiness, and why a profile is unavailable.

### Task 3: Implement deterministic scheduling

- [x] Define `WorkStepLease` with step, attempt number, AgentProfile, Worker, Runtime generation, lease epoch, expiry, state, and terminal reason.
- [ ] Add failing tests for ready-step calculation, dependency gating, authorization, capability matching, workspace reachability, cost/load scoring, tie-breaking, concurrency, budget, timeout, and manual override. (Deterministic graph readiness/dependency gating, authorization/capability/reachability/cost/capacity/tie-breaking explanation, preview-first manual reassignment, bounded automatic ready-Step dispatch, and atomic Lease-timeout materialization are complete; budgets remain.)
- [x] Implement one transactionally claimed lease per attempt and create the existing Job/Execution plus immutable WorkExecutionLink.
- [x] Require an acknowledged Handoff digest before a receiver can acquire a successor lease, including deterministic automatic retry after timeout or fencing.
- [x] Add idempotent start, pause, resume, cancel, reassign, and explain-assignment APIs.

### Task 4: Complete three Runtime Adapters

- [ ] Keep Codex as the reference structured adapter.
- [ ] Add Claude Code lifecycle, execution, permission, capability, timeline, terminal, restart, and bounded transcript-backfill events.
- [ ] Add the equivalent OpenCode adapter.
- [ ] Run one shared adapter conformance suite against Codex, Claude Code, and OpenCode; adapter-specific exceptions must be explicit capabilities, not scheduler branches.

### Task 5: Golden path and recovery

- [ ] Prove Claude plan -> Codex implement -> OpenCode verify/review -> human accept without copying Session IDs or hand-writing prompts.
- [ ] Swap the three roles and prove the coordinator remains provider-neutral.
- [ ] Kill Sessions and Workers between steps; recover from Checkpoint/Handoff while preserving Work/Step/Attempt identity.
- [ ] Prove stale lease, wrong Worker/generation, duplicate completion, revoked grant, and budget overflow fail closed and remain auditable.

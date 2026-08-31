# Runtime Fabric Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Land the reviewed Runtime Fabric P1 implementation on current `origin/main` without changing default 1.0 behavior.

**Architecture:** Replay the existing P1 commits rather than reimplementing runtime identity, leases, reducers, durable outbox, and Codex adaptation. Resolve only current-main integration conflicts, then prove old and new behavior through the existing acceptance matrix.

**Tech Stack:** FastAPI, SQLAlchemy, Alembic, pytest, shared Python/TypeScript protocols, cross-platform Python workers.

---

### Task 1: Establish the integration base

**Files:**
- Verify: `PROJECT_STATUS.md`
- Verify: `docs/next/2026-08-12-p1-local-acceptance.md` after replay

- [ ] Fetch `origin`, record `origin/main`, `feature/runtime-fabric-v1`, and their merge base.
- [ ] Confirm the integration worktree is clean except known line-ending metadata drift.
- [ ] Run the pre-replay full validation matrix and record exact counts.
- [ ] Commit the Work OS plan documents independently of product code.

### Task 2: Replay Runtime Fabric

**Files:**
- Modify through replay: `apps/api/app/runtime_fabric_service.py`
- Modify through replay: `workers/shared/agenthub_worker/runtime_events.py`
- Modify through replay: `packages/protocol`

- [ ] Cherry-pick the ordered commit range after merge base `1910ee6` through `341efe2` onto current main.
- [ ] If a conflict is caused by the newer Codex owner bridge, preserve the newer owner-routing behavior and integrate Runtime Fabric emission around it; do not restore the older executor wholesale.
- [ ] Abort and investigate any conflict that changes migration identity, event precedence, generation fencing, or lease semantics.
- [ ] Verify migration head remains additive `0009_runtime_fabric_v1` and all Runtime Fabric flags default to false.

### Task 3: Validate local acceptance

**Files:**
- Test: `apps/api/tests/test_runtime_fabric_*.py`
- Test: `apps/api/tests/test_worker_runtime_events.py`
- Test: `packages/client-core/src/index.test.ts`

- [ ] Run the focused Runtime Fabric reducer, service, API, migration, compatibility, E2E, and worker suites.
- [ ] Run the disposable PostgreSQL 16 concurrency suite when Docker is available; otherwise record the missing environmental evidence without weakening the gate.
- [ ] Run the full API and JavaScript matrix using supported Node and Python versions.
- [ ] Run `git diff --check`, inspect the aggregate diff, and confirm no feature becomes enabled by default.
- [ ] Update `PROJECT_STATUS.md` with live branch, commit, verification, and next action; refresh the generated project capsule.

### Task 4: Review and checkpoint

- [ ] Perform a pre-landing review focused on tenant scope, body bounds, lease secrecy, ACK replay, producer epochs, and mixed versions.
- [ ] Fix review findings test-first and rerun the affected suite plus the full API suite.
- [ ] Commit the integrated Runtime Fabric as a reviewable checkpoint before beginning Work Graph work.


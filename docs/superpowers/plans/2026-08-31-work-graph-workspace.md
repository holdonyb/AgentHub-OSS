# Work Graph And Workspace Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Finish Work Graph P2A and add safe project/workspace identity so a multi-step Work survives restart, stale clients, Session replacement, and cross-Worker handoff.

**Architecture:** Complete the existing additive Work Graph design beside legacy tasks, then add repository/workspace bindings and immutable FileRefs. Work Graph remains canonical only for explicitly adopted tasks and projects; compatibility projection keeps 1.0 clients usable.

**Tech Stack:** FastAPI, SQLAlchemy, Alembic, SQLite/PostgreSQL, pytest, shared protocol packages, Git worktrees and hash-verified transfer manifests.

---

### Task 1: Rebase and audit the existing P2A core

- [x] Replay the existing Work Graph pure contract, migrations, project service, and adoption commits on the landed Runtime Fabric checkpoint.
- [x] Verify the immutable migration lineage and resolve any stale `PROJECT_STATUS.md` claims.
- [x] Run the existing Work Graph contract, migration, and project/adoption service tests before adding behavior.

### Task 2: Complete graph mutations test-first

**Files:**
- Modify: `apps/api/app/work_graph_service.py`
- Create: `apps/api/app/routers/work_graph.py`
- Test: `apps/api/tests/test_work_graph_service.py`

- [x] Add failing tests for task relations, cycle prevention, project revision conflicts, run activation, frozen topology, steps, and dependencies.
- [x] Implement the smallest service mutations that satisfy those tests with tenant-scoped composite references.
- [x] Add failing tests for execution links, checkpoints, handoffs/receipts, artifact evidence/verification, review decisions, and exact mutation replay.
- [x] Implement immutable records and legacy status projection in the same transaction.
- [x] Add versioned viewer/operator and authenticated worker routes; expose stable error codes without sensitive bodies.

### Task 3: Add repository, workspace, and file identity

**Files:**
- Create: `apps/api/app/workspace_graph_service.py`
- Modify: `apps/api/app/models.py`
- Test: `apps/api/tests/test_workspace_graph.py`

- [x] Define `RepositoryRef` from normalized remote fingerprint plus base commit; never use a local path as cross-Worker identity.
- [x] Define tenant/project-scoped `WorkspaceBinding` records for each registered Worker root.
- [x] Define immutable `FileRef` with repository/workspace identity, normalized relative path, captured digest, size, and producer.
- [x] Reject traversal, unregistered roots, mismatched base commits, dirty conflicts, stale digests, wrong Worker, and cross-Space references.
- [x] Create write Attempts in isolated worktrees. Give verifier/reviewer roles read-only snapshots or separate worktrees.

### Task 4: Add hash-verified cross-Worker snapshots

- [x] Write failing tests for commit/patch bundle manifests, untracked artifact manifests, interrupted transfer, digest mismatch, and incompatible receiver base.
- [x] Implement bounded transfer tickets using the existing worker pull model; do not open inbound Worker ports.
- [x] Bind snapshot receipt and handoff acknowledgement to the exact manifest digest before a later scheduler may grant a lease.

The automatic slice is also complete: handoff creation queues a source capture job,
snapshot registration queues the uniquely bound receiver restore job, internal jobs
retry boundedly with exact mutation replay, pending snapshot objects survive ordinary
transfer expiry, and capture fails on concurrent workspace drift. Agent/runtime identity
assignment remains gated on the later Step Lease scheduler rather than being impersonated
by the snapshot sidecar.

### Task 5: Compatibility and holistic acceptance

- [ ] Keep all V2 flags off by default and retain legacy task reads/writes for unadopted tasks.
- [ ] Prove bounded resumable adoption, stale-write rejection, restart recovery, Evidence Pack review, request-changes successor runs, and behavior rollback.
- [ ] Run SQLite and PostgreSQL concurrency/migration tests, the full API suite, shared protocol tests, and `git diff --check`.

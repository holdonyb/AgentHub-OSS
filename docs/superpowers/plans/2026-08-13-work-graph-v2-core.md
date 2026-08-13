# Work Graph V2 Core Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build P2A's additive, versioned Work Graph core over the existing Workbench while preserving 1.0 reads, feature-off behavior, mixed-version workers, and behavior rollback.

**Architecture:** A route-independent `WorkGraphService` owns all graph writes. New `work_*` tables hold project/task graph, runs, steps, immutable evidence, and idempotency receipts; existing `AgentTask`, job, execution, session, artifact, and Runtime Fabric rows remain compatibility/execution primitives. Target-level CAS protects mutable objects, project/run revisions serialize topology, and a task projection row folds concurrent child state into the 1.0 `AgentTask.status` transactionally.

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2, Alembic, SQLite 3.22-compatible DDL, PostgreSQL 16 concurrency tests, pytest, shared Python/TypeScript protocol packages.

**Normative design:** `docs/superpowers/specs/2026-08-13-work-graph-v2-core-design.md`

**Branch topology:** implementation is intentionally stacked on the reviewed P1
Runtime Fabric checkpoint because P2A consumes its identity/projection contracts. This
branch is local-only and must never deploy. Landing order is P1 first; after P1 reaches
`origin/main`, rebase P2A onto the then-latest `origin/main`, resolve without dropping
P1 evidence, and rerun every P2A/P1 compatibility gate before review or merge.

---

## File Structure

- Create `apps/api/app/core/work_graph.py`: pure enums, limits, canonical hashing, graph validation, state projection.
- Create `apps/api/app/work_graph_service.py`: route-independent transactional service and domain errors.
- Create `apps/api/app/routers/work_graph.py`: viewer/operator V2 API only.
- Create `apps/api/alembic/versions/0010_work_graph_v2.py`: immutable additive schema migration.
- Modify `apps/api/app/models.py`: SQLAlchemy records for all P2A tables.
- Modify `apps/api/app/core/config.py`: default-off flags and bounded limits.
- Modify `apps/api/app/factory.py`: register the V2 router without changing legacy routes.
- Modify `apps/api/app/schemas.py`: request/response envelopes for V2 and worker evidence.
- Modify `apps/api/app/routers/internal.py`: authenticated worker evidence endpoints.
- Modify `apps/api/app/routers/tasks.py`: optional compatibility-write adapter.
- Modify `apps/api/app/task_lifecycle.py`: graph-enabled job/execution projection adapter.
- Modify `apps/api/app/services.py`: stable serializers.
- Modify `packages/protocol/agenthub_protocol/models.py` and `packages/protocol/ts/src/index.ts`: additive shared read models.
- Create focused tests in `apps/api/tests/test_work_graph_*.py`; extend existing task/protocol tests only for compatibility assertions.
- Update `PROJECT_STATUS.md` and create `docs/next/2026-08-13-p2a-local-acceptance.md` after verification.

## Task 1: Pure Work Graph Contract And Reducer

**Files:**
- Create: `apps/api/app/core/work_graph.py`
- Create: `apps/api/tests/test_work_graph_core.py`

- [ ] **Step 1: Write failing enum, bounds, hashing, cycle, and projection tests**

```python
def test_related_relation_canonicalizes_endpoint_order() -> None:
    assert canonical_relation("related", "tsk_z", "tsk_a") == ("tsk_a", "tsk_z")


def test_directed_cycle_is_rejected() -> None:
    edges = (("a", "b"), ("b", "c"))
    with pytest.raises(WorkGraphContractError, match="cycle"):
        validate_directed_edge(edges, ("c", "a"), node_limit=1000)


@pytest.mark.parametrize(
    ("lifecycle", "execution", "review", "attention", "expected"),
    [
        ("archived", "succeeded", "accepted", "none", "archived"),
        ("active", "running", "not_requested", "approval_required", "needs_approval"),
        ("active", "succeeded", "pending", "review_required", "ready_to_review"),
        ("active", "failed", "not_requested", "blocked", "blocked"),
    ],
)
def test_legacy_status_projection_is_deterministic(
    lifecycle: str, execution: str, review: str, attention: str, expected: str
) -> None:
    assert project_legacy_task_status(lifecycle, execution, review, attention) == expected


def test_canonical_envelope_hash_is_key_order_independent() -> None:
    assert canonical_sha256({"b": 2, "a": 1}) == canonical_sha256({"a": 1, "b": 2})
```

- [ ] **Step 2: Run the tests and verify the missing module failure**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_core.py -q`

Expected: FAIL during import because `app.core.work_graph` does not exist.

- [ ] **Step 3: Implement the pure contract**

```python
@dataclass(frozen=True)
class WorkGraphLimits:
    max_tasks_per_project: int = 1000
    max_relations_per_project: int = 2000
    max_steps_per_run: int = 128
    max_dependencies_per_run: int = 512
    max_checkpoint_bytes: int = 64 * 1024
    max_handoff_bytes: int = 128 * 1024
    max_artifacts_per_proposal: int = 256
    max_review_note_bytes: int = 20 * 1024
    max_receipt_response_bytes: int = 64 * 1024


def canonical_sha256(value: object) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def canonical_relation(kind: str, source: str, target: str) -> tuple[str, str]:
    if source == target:
        raise WorkGraphContractError("self relation")
    if kind == "related" and target < source:
        return target, source
    return source, target
```

Implement explicit enum sets, a bounded DFS for `parent`/`blocks` and step DAGs,
`project_run_execution()`, attention derivation, and the exact legacy precedence table
from the spec. Reject unknown values instead of accepting arbitrary strings.

- [ ] **Step 4: Run focused tests**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_core.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add apps/api/app/core/work_graph.py apps/api/tests/test_work_graph_core.py
git commit -m "feat(work-graph): add pure graph contract"
```

## Task 2: Additive ORM And Immutable Migration

**Files:**
- Modify: `apps/api/app/models.py`
- Create: `apps/api/alembic/versions/0010_work_graph_v2.py`
- Create: `apps/api/tests/test_work_graph_migration.py`

- [ ] **Step 1: Write failing metadata and constraint tests**

```python
WORK_GRAPH_TABLES = {
    "work_projects", "work_task_heads", "work_task_revisions",
    "work_task_relations", "work_runs",
    "work_steps", "work_step_dependencies", "work_execution_links",
    "work_checkpoints", "work_handoffs", "work_handoff_receipts",
    "work_review_decisions", "work_artifact_evidence", "work_artifact_verifications",
    "work_mutation_receipts", "work_adoption_runs", "work_adoption_items",
    "work_shadow_comparisons",
}


def test_work_graph_models_are_exact_additive_tenant_tables() -> None:
    assert WORK_GRAPH_TABLES.issubset(Base.metadata.tables)
    for name in WORK_GRAPH_TABLES:
        table = Base.metadata.tables[name]
        assert table.c.space_id.nullable is False
        assert {fk.target_fullname for fk in table.c.space_id.foreign_keys} == {"spaces.space_id"}


def test_task_head_and_active_run_uniqueness() -> None:
    assert "uq_work_task_heads_space_task" in index_names("work_task_heads")
    assert "uq_work_runs_active_task" in index_names("work_runs")


def test_new_graph_references_use_tenant_composite_foreign_keys() -> None:
    assert_composite_fk("work_runs", ("space_id", "task_revision_id"),
                        "work_task_revisions", ("space_id", "task_revision_id"))
    assert_cross_tenant_insert_fails("work_steps", parent_table="work_runs")
```

Add tests for nonnegative versions, enum checks, unique canonical relations, one parent,
one execution-attempt link, immutable evidence/verification/adoption IDs, durable
adoption cursor and classification constraints, payload-free shadow rows,
64-character SHA-256 checks, and SQLite/PostgreSQL compilation of partial active-run
indexes.

- [ ] **Step 2: Verify the schema tests fail**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_migration.py -q`

Expected: FAIL because the tables and revision are absent.

- [ ] **Step 3: Add all ORM records**

Use non-null tenant scope and stable named constraints. The head shape begins as:

```python
class WorkTaskHead(Base):
    __tablename__ = "work_task_heads"
    __table_args__ = (
        Index("uq_work_task_heads_space_task", "space_id", "task_id", unique=True),
        CheckConstraint("version >= 1", name="ck_work_task_heads_version"),
        CheckConstraint("projection_revision >= 1", name="ck_work_task_heads_projection_revision"),
        CheckConstraint("lifecycle_state IN ('active','archived')", name="ck_work_task_heads_lifecycle"),
    )
    task_head_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    projection_revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    lifecycle_state: Mapped[str] = mapped_column(String(24), default="active", nullable=False)
    execution_state: Mapped[str] = mapped_column(String(24), default="not_started", nullable=False)
    review_state: Mapped[str] = mapped_column(String(24), default="not_requested", nullable=False)
    attention_state: Mapped[str] = mapped_column(String(24), default="none", nullable=False)
    current_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
```

Implement every field and relationship named in the design, including immutable
`WorkTaskRevision` and `current_task_revision_id`. Every new parent table has a unique
`(space_id, public_id)` key and every new-table reference uses a composite FK carrying
`space_id`. Use explicit scalar IDs only for compatibility objects where current 1.0
tenant-composite foreign keys do not exist; the service must validate those references.

- [ ] **Step 4: Implement `0010_work_graph_v2` with migration-local shape fingerprints**

The migration must:

```python
revision = "0010_work_graph_v2"
down_revision = "0009_runtime_fabric_v1"
WORK_GRAPH_TABLES = {
    "work_projects",
    "work_task_heads",
    "work_task_revisions",
    "work_task_relations",
    "work_runs",
    "work_steps",
    "work_step_dependencies",
    "work_execution_links",
    "work_checkpoints",
    "work_handoffs",
    "work_handoff_receipts",
    "work_review_decisions",
    "work_artifact_evidence",
    "work_artifact_verifications",
    "work_mutation_receipts",
    "work_adoption_runs",
    "work_adoption_items",
    "work_shadow_comparisons",
}
```

Create all tables/indexes with SQLite 3.22-compatible DDL, adopt only an exact already
created P2A schema, fail closed on partial/unknown shapes, and drop only P2A tables in
reverse dependency order during disposable downgrade. Freeze expected SQLite and
PostgreSQL fingerprints inside this migration; do not import live ORM metadata to
decide compatibility.

- [ ] **Step 5: Prove fresh, upgrade, downgrade, repeat, partial-adoption, and real PostgreSQL migration**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_migration.py -q`

Expected locally: PASS with fresh `head`, `0009 -> 0010 -> 0009`, repeated upgrade,
exact bootstrap adoption, partial-shape rejection, and constraint enforcement on
SQLite. With the disposable PostgreSQL DSN, run the same actual Alembic paths against
PostgreSQL 16: fresh upgrade, `0009 -> 0010 -> 0009`, repeat, exact ORM bootstrap
adoption, partial/unknown shape rejection, and fingerprint mismatch. SQL compilation
is supplemental and never substitutes for those real migrations.

- [ ] **Step 6: Commit**

```powershell
git add apps/api/app/models.py apps/api/alembic/versions/0010_work_graph_v2.py apps/api/tests/test_work_graph_migration.py
git commit -m "feat(work-graph): add additive graph schema"
```

## Task 3: Service Foundation, Receipts, Projects, And Task Adoption

### Task 2.1 prerequisite: Freeze `0010` and add `0011_work_graph_v2_compat`

The schema hardening discovered after `0010` could have been stamped must not rewrite
that revision again. Before Task 3 writes canonical rows, add immutable
`0011_work_graph_v2_compat` with `down_revision = "0010_work_graph_v2"`. It vendors
historical empty-`0010` recognizers and final target metadata/fingerprints. For a
complete recognized empty historical shape, it holds the dialect maintenance fence and
rebuilds only the additive P2A tables to the final target; it rejects populated,
partial, unknown, and semantic-index-drifted shapes before any drop. It must add the
database `DEFAULT 1` for `work_projects.version`; ORM uses both client and server
default. Tests simulate each known historical `0010` form, fresh `0009 -> head`,
`0010 -> 0011`, repeat, empty downgrade/re-upgrade, populated refusal with retained
version/tables, and SQLite/PostgreSQL paths. Never claim data-preserving conversion for
an old non-empty pre-release schema without a separately reviewed migration.

`0010` is frozen after this prerequisite. All future P2A schema changes require a new
revision and a historical-upgrade test; no task may edit its DDL or fingerprints.

**Files:**
- Create: `apps/api/app/work_graph_service.py`
- Create: `apps/api/tests/test_work_graph_service.py`

- [ ] **Step 1: Write failing project, adoption, CAS, and receipt tests**

```python
def test_exact_project_mutation_retry_returns_committed_receipt(db: Session) -> None:
    service = service_for(db)
    command = CreateProject(mutation_id="mut-1", space_id="spc-1", name="Core")
    first = service.create_project(command, actor=operator())
    replay = service.create_project(command, actor=operator())
    assert replay == first
    assert db.query(WorkProject).count() == 1
    assert db.query(WorkMutationReceipt).count() == 1


def test_mutation_id_reuse_with_different_hash_fails(db: Session) -> None:
    service_for(db).create_project(
        CreateProject(mutation_id="mut-1", space_id="spc-1", name="A"), actor=operator()
    )
    with raises_code("WORK_GRAPH_MUTATION_ID_REUSED"):
        service_for(db).create_project(
            CreateProject(mutation_id="mut-1", space_id="spc-1", name="B"), actor=operator()
        )


def test_adoption_does_not_invent_artifact_provenance(db: Session) -> None:
    task = seed_legacy_task_and_report(db)
    result = service_for(db).adopt_task(adopt_command(task), actor=operator())
    assert result.task_id == task.task_id
    assert db.query(WorkArtifactEvidence).count() == 0


def test_adoption_resumes_after_last_committed_cursor(session_factory) -> None:
    run_id = start_adoption(session_factory(), batch_size=2)
    adopt_next_batch(session_factory(), run_id)
    cursor = load_adoption_run(session_factory(), run_id).cursor_after_task_id
    adopt_next_batch(session_factory(), run_id)
    assert adopted_source_ids(session_factory(), run_id) == expected_source_ids()
    assert cursor is not None


def test_ambiguous_adoption_is_durably_quarantined(db: Session) -> None:
    result = service_for(db).adopt_next_batch(run_with_contradictory_source(db))
    assert result.quarantined == 1
    assert load_item(db, result.item_id).outcome == "quarantined"
```

Add commit-failure tests proving no receipt, audit, head, project, or legacy change
survives rollback; changed-source adoption must classify rather than overwrite. Add
rejection tests proving the domain transaction is empty, a separate payload-minimized
failure audit is durable, cross-tenant existence is not disclosed, and failure-audit
persistence failure fails closed.

- [ ] **Step 2: Verify failure**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_service.py -q`

Expected: FAIL because the service is absent.

- [ ] **Step 3: Implement domain commands, stable errors, and receipt wrapper**

```python
class WorkGraphError(RuntimeError):
    def __init__(self, code: str, message: str, *, current_version: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.current_version = current_version


def _with_receipt(self, operation: str, command: object, actor: WorkActor, mutate: Callable[[], T]) -> T:
    request_hash = canonical_sha256(command)
    receipt = self._load_receipt(actor.space_id, command.mutation_id)
    if receipt:
        if receipt.request_hash != request_hash or receipt.operation != operation:
            raise WorkGraphError("WORK_GRAPH_MUTATION_ID_REUSED", "Mutation id has another request")
        return self._decode_result(receipt.response_json)
    result = mutate()
    self._store_receipt(operation, command, actor, request_hash, result)
    self.db.commit()
    return result
```

Amend `WorkProject` / frozen 0010 schema first with a separate `version >= 1` for
content/archive CAS. Keep `graph_version` exclusively for topology. Then implement
create/update/archive project with expected project version, deterministic imported-project creation,
`WorkAdoptionRun`/`WorkAdoptionItem`, bounded single-task and batch adoption, durable
selection/classifier digest and stable cursor, explicit quarantine/reconciliation,
task-head CAS, append-only `WorkTaskRevision` creation for each adopted/edited canonical
brief, tenant checks, success/failure audit writes, and safe serializers. Use one
commit per successful command/batch; cursor advancement, item classification, graph
changes, success audit, and receipt commit atomically. Rejections first roll back and
then use the isolated failure-audit path without a receipt.

Receipt replay is actor-bound: it returns only when tenant, actor class, actor ID,
operation, and canonical request hash all match. Commands use explicit versioned
canonical request serializers (excluding transport-only mutation ID) and bounded,
allowlisted receipt-result codecs; raw dataclasses/Pydantic/ORM dictionaries are never
hashed or persisted. Freeze adoption `selection_json` as a bounded canonical selection
document containing a bytewise-sorted legacy task-ID snapshot and per-source canonical
digests at start; batches cannot include later rows and quarantine
changed/unknown/null-tenant sources. Derive imported project ID from tenant with the
fixed import namespace, never by name. Map legacy task text/status using the exact
criterion schema v1 and lifecycle mapping in the design. Task 3 must not alter legacy
`AgentTask`, legacy routers/lifecycle, feature flags, relation/run/step/evidence tables,
or 1.0 compatibility projection; those are later tasks.

- [ ] **Step 4: Run focused tests and existing Workbench regression**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_service.py apps/api/tests/test_tasks.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add apps/api/app/work_graph_service.py apps/api/tests/test_work_graph_service.py
git commit -m "feat(work-graph): add transactional graph service"
```

## Task 4: Task Relations And Concurrent Cycle Safety

**Files:**
- Modify: `apps/api/app/work_graph_service.py`
- Create: `apps/api/tests/test_work_graph_relations.py`
- Create: `apps/api/tests/test_work_graph_postgres.py`

- [ ] **Step 1: Write failing normalization, cycle, limit, and concurrency tests**

```python
def test_two_concurrent_edges_cannot_create_a_cycle(session_factory) -> None:
    # Both callers start at graph_version 3: A->B exists; they race B->C and C->A.
    # At most one succeeds, and the committed graph remains acyclic.
    outcomes = run_concurrently(
        lambda db: add_relation(db, "B", "C", expected=3, mutation_id="m-bc"),
        lambda db: add_relation(db, "C", "A", expected=3, mutation_id="m-ca"),
    )
    assert sorted(outcome_code(item) for item in outcomes) in [
        ["OK", "WORK_GRAPH_VERSION_CONFLICT"],
        ["OK", "WORK_GRAPH_CYCLE_DETECTED"],
    ]
    assert_graph_is_acyclic(session_factory())
```

Cover separate `parent`/`blocks` DAGs, one parent, related canonical ordering,
cross-project/cross-tenant rejection, exact delete replay, and 2,000-relation bound.

- [ ] **Step 2: Verify tests fail, then implement project-revision serialization**

The service must CAS/lock `WorkProject.graph_version` before loading topology, validate
the candidate against the current committed graph, insert/delete one normalized row,
increment once, write audit/receipt, and commit. Roll back and reload on transient DB
serialization failures; never retry an expected-version conflict.

- [ ] **Step 3: Run SQLite relation tests**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_relations.py -q`

Expected: PASS.

- [ ] **Step 4: Run opt-in PostgreSQL relation concurrency**

Run with disposable DSN:

```powershell
docker run --name agenthub-p2a-pg-20260813 -e POSTGRES_PASSWORD=agenthub -e POSTGRES_USER=agenthub -e POSTGRES_DB=agenthub -p 127.0.0.1:55442:5432 -d postgres:16
$env:AGENTHUB_TEST_POSTGRES_URL='postgresql+psycopg://agenthub:agenthub@127.0.0.1:55442/agenthub'
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_postgres.py -q
docker rm -f agenthub-p2a-pg-20260813
```

Expected: PASS; no split-brain/cycle.

- [ ] **Step 5: Commit**

```powershell
git add apps/api/app/work_graph_service.py apps/api/tests/test_work_graph_relations.py apps/api/tests/test_work_graph_postgres.py
git commit -m "feat(work-graph): enforce versioned task relations"
```

## Task 5: Runs, Steps, Dependencies, And Frozen Topology

**Files:**
- Modify: `apps/api/app/work_graph_service.py`
- Create: `apps/api/tests/test_work_graph_runs.py`

- [ ] **Step 1: Write failing run lifecycle tests**

```python
def test_activation_freezes_topology(db: Session) -> None:
    run = create_draft_run_with_steps(db, ("plan", "implement", "test"))
    activated = service_for(db).activate_run(activate(run, expected_version=run.version))
    with raises_code("WORK_GRAPH_RUN_FROZEN"):
        service_for(db).add_step(add_step(activated, key="review"))


def test_request_changes_creates_successor_instead_of_rewriting_run(db: Session) -> None:
    first = seed_reviewable_run(db)
    successor = service_for(db).request_changes(request_changes(first, "Add Windows proof"))
    assert successor.predecessor_run_id == first.run_id
    assert successor.revision == first.revision + 1
    assert load_run(db, first.run_id).state == "superseded"
```

Cover draft edit CAS, DAG cycle, duplicate step key, step/dependency limits, activation
against stale task version/revision digest, one active run under concurrent sessions,
successor history, and immutable activated definitions plus the exact referenced
`WorkTaskRevision`/criterion snapshot.

- [ ] **Step 2: Implement run/step/dependency commands**

Use run CAS for draft topology, increment `topology_revision` once per successful
topology command, validate the entire DAG on activation, canonicalize and freeze the
referenced task-revision/criterion digest, and enforce the partial unique active-run
index. A successor copies definitions into new rows with new IDs and an explicit
predecessor link; it never mutates predecessor topology or task revisions.

- [ ] **Step 3: Run focused tests**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_runs.py -q`

Expected: PASS.

- [ ] **Step 4: Commit**

```powershell
git add apps/api/app/work_graph_service.py apps/api/tests/test_work_graph_runs.py
git commit -m "feat(work-graph): add frozen versioned runs"
```

## Task 6: Execution Links And Deterministic Compatibility Projection

**Files:**
- Modify: `apps/api/app/work_graph_service.py`
- Modify: `apps/api/app/task_lifecycle.py`
- Modify: `apps/api/app/routers/tasks.py`
- Create: `apps/api/tests/test_work_graph_projection.py`

- [ ] **Step 1: Write failing projection and concurrent-step tests**

```python
def test_parallel_step_updates_converge_to_one_task_projection(session_factory) -> None:
    run, steps = seed_active_parallel_run(session_factory())
    outcomes = run_concurrently(
        lambda db: transition_step(db, steps[0], "succeeded"),
        lambda db: transition_step(db, steps[1], "running"),
    )
    assert all_succeeded(outcomes)
    with session_factory() as db:
        head = load_head(db, run.task_id)
        legacy = load_agent_task(db, run.task_id)
        assert head.execution_state == "running"
        assert legacy.status == "working"


def test_old_job_completion_cannot_overwrite_accepted_task(db: Session) -> None:
    task, stale_job = seed_accepted_graph_task_with_stale_job(db)
    project_task_job_lifecycle(db, stale_job, state="succeeded", at=NOW, detail_text="late")
    assert task.status == "accepted"
```

Cover server-only link creation, one attempt/one step, wrong worker, stale runtime
generation, old attempt completion, failure/blocked attention, archive/restore,
payload-free shadow `match/expected_divergence/unknown/contradiction` records, shadow
commit-failure rollback, and feature-off legacy byte-for-byte behavior.

Add an operator-path test that creates a run/step, creates an ordinary existing
job/execution through supported service fixtures, binds it through the public domain
command, then proves the linked worker update succeeds without direct graph-table
seeding. Prove workers cannot call the binding command and binding does not dispatch,
assign, or create a job.

- [ ] **Step 2: Implement link and projection locking**

An operator or trusted server compatibility adapter calls
`bind_existing_execution()` to create `WorkExecutionLink` after tenant/task/worker and
optional runtime-generation verification. Workers cannot claim links. The binding
command accepts only an already-existing job/execution and performs no dispatch or
assignment. A step update
CASes its version, then locks/CASes the task head, reloads all current-run step states,
folds canonical dimensions, increments `projection_revision` once, and updates
`AgentTask.status` in the same transaction. PostgreSQL uses row locks; SQLite retries
bounded lock/CAS conflicts after full rollback.

- [ ] **Step 3: Route graph-enabled legacy lifecycle through the service**

Keep the current `project_task_job_lifecycle()` path when flags are off or the task is
not adopted. For adopted tasks, call the service with job/execution identity; never
write a graph row directly in the router/lifecycle module.

When only shadow mode is enabled, compute the candidate canonical projection without
writing a task head or legacy status, and append one idempotently keyed
`WorkShadowComparison` containing only statuses, digests, classifier version, and
classification. A comparison write failure rolls back with the legacy mutation; a
missing comparison is observable and is never counted as a match.

- [ ] **Step 4: Run focused and legacy tests**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_projection.py apps/api/tests/test_task_lifecycle_unit.py apps/api/tests/test_tasks.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add apps/api/app/work_graph_service.py apps/api/app/task_lifecycle.py apps/api/app/routers/tasks.py apps/api/tests/test_work_graph_projection.py
git commit -m "feat(work-graph): project linked execution state"
```

## Task 7: Immutable Checkpoints, Handoffs, Artifact Evidence, And Review

**Files:**
- Modify: `apps/api/app/work_graph_service.py`
- Create: `apps/api/tests/test_work_graph_evidence.py`

- [ ] **Step 1: Write failing immutable evidence and review tests**

```python
def test_handoff_receipt_requires_exact_envelope_digest(db: Session) -> None:
    handoff = create_handoff(db)
    with raises_code("WORK_GRAPH_HANDOFF_DIGEST_MISMATCH"):
        service_for(db).acknowledge_handoff(ack(handoff, observed_digest="0" * 64))


def test_stale_review_cannot_accept_new_artifact_set(db: Session) -> None:
    proposal = propose_completion_with_verified_artifact(db)
    attach_another_verified_artifact(db, proposal.run_id)
    with raises_code("WORK_GRAPH_REVIEW_TARGET_STALE"):
        service_for(db).accept_review(accept(proposal))


def test_legacy_path_artifact_is_visible_but_not_verified(db: Session) -> None:
    artifact = seed_path_only_legacy_artifact(db)
    assert service_for(db).artifact_summary(artifact.artifact_id).verification_state == "unverified"
```

Cover predecessor checkpoint digest, payload bounds, immutable update/delete absence,
worker/runtime proof, exact receipt replay, cross-tenant IDs, agent completion proposal,
human-only accept/reject, frozen criterion snapshot digests, append-only artifact
verification decisions, stale predecessor rejection, and request-changes successor run.

- [ ] **Step 2: Implement evidence commands and review state machine**

Canonicalize and server-hash every immutable envelope. Store bodies only in domain
tables; audit/receipt rows contain hashes and classifications. Verify artifact byte
size/hash and producer link while creating immutable evidence. Freeze bounded,
versioned criterion objects and their canonical digest when the run activates. Store
criterion verification/rejection only as append-only `WorkArtifactVerification` rows
bound to evidence digest, criterion key, snapshot digest, and predecessor sequence.
Bind proposals and decisions to exact task version, run revision, proposal ID, sorted
artifact evidence IDs, immutable task-revision/criterion digest, and effective
verification set.

- [ ] **Step 3: Run focused tests**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_evidence.py -q`

Expected: PASS.

- [ ] **Step 4: Commit**

```powershell
git add apps/api/app/work_graph_service.py apps/api/tests/test_work_graph_evidence.py
git commit -m "feat(work-graph): add immutable review evidence"
```

## Task 8: Default-Off Settings And Versioned API

**Files:**
- Modify: `apps/api/app/core/config.py`
- Modify: `apps/api/app/schemas.py`
- Create: `apps/api/app/routers/work_graph.py`
- Modify: `apps/api/app/routers/internal.py`
- Modify: `apps/api/app/factory.py`
- Modify: `apps/api/app/services.py`
- Create: `apps/api/tests/test_work_graph_api.py`

- [ ] **Step 1: Write failing feature-off, auth, stable-error, paging, and retry tests**

```python
def test_v2_is_disabled_by_default(client: TestClient) -> None:
    response = client.get("/api/work-graph/v2/projects", headers=owner_headers(client))
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "WORK_GRAPH_DISABLED"


def test_snapshot_page_rejects_changed_graph_version(enabled_client: TestClient) -> None:
    first = enabled_client.get("/api/work-graph/v2/projects/prj-1/graph?limit=1").json()
    mutate_graph(enabled_client, expected_graph_version=first["graph_version"])
    stale = enabled_client.get(
        f"/api/work-graph/v2/projects/prj-1/graph?limit=1&graph_version={first['graph_version']}&cursor={first['next_cursor']}"
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "WORK_GRAPH_VERSION_CONFLICT"
```

Cover viewer/operator separation, tenant non-disclosure, CSRF, worker token binding,
payload bounds, safe version conflict body, exact mutation replay, private/relay route
parity, operator-only existing-execution binding, adoption cursor/quarantine reads,
shadow classification reads, and no lease/path/body leakage.

- [ ] **Step 2: Add settings**

```python
work_graph_v2_shadow_enabled: bool = False
work_graph_v2_api_enabled: bool = False
work_graph_v2_canonical_writes_enabled: bool = False
work_graph_v2_max_tasks_per_project: Annotated[int, Field(ge=1, le=100_000)] = 1000
work_graph_v2_max_relations_per_project: Annotated[int, Field(ge=1, le=200_000)] = 2000
work_graph_v2_max_steps_per_run: Annotated[int, Field(ge=1, le=2048)] = 128
work_graph_v2_max_dependencies_per_run: Annotated[int, Field(ge=1, le=8192)] = 512
```

Add all payload/response limits from `WorkGraphLimits`; canonical writes require API
enabled, and invalid relationships fail settings validation.

- [ ] **Step 3: Implement Pydantic envelopes and routers**

All mutation inputs include `mutation_id` and exact target versions. Public routes
derive `space_id` from `Actor`; worker routes derive worker/space from bearer auth.
Map only `WorkGraphError` to stable HTTP results. Register `work_graph.router` in
`factory.py` without changing existing route order or response models.

Expose an operator mutation under `/api/work-graph/v2` for binding an existing
job/execution to a step. It delegates to `bind_existing_execution()` and does not expose
a scheduler, worker claim, implicit dispatch, or direct graph-row creation primitive.

- [ ] **Step 4: Run API tests**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_api.py apps/api/tests/test_tasks.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add apps/api/app/core/config.py apps/api/app/schemas.py apps/api/app/routers/work_graph.py apps/api/app/routers/internal.py apps/api/app/factory.py apps/api/app/services.py apps/api/tests/test_work_graph_api.py
git commit -m "feat(api): expose default-off Work Graph V2"
```

## Task 9: Shared Protocol And Legacy Compatibility Adapter

**Files:**
- Modify: `packages/protocol/agenthub_protocol/models.py`
- Modify: `packages/protocol/agenthub_protocol/__init__.py`
- Modify: `packages/protocol/ts/src/index.ts`
- Modify: `apps/api/app/routers/tasks.py`
- Modify: `apps/api/tests/test_protocol_task_types.py`
- Create: `apps/api/tests/test_work_graph_compat.py`
- Modify: `packages/client-core/src/index.ts`
- Modify: `packages/client-core/src/index.test.ts`

- [ ] **Step 1: Write failing Python/TypeScript protocol and fallback tests**

Define additive types for project/task head/run/step/relation/evidence and graph detail.
Assert 1.0 `AgentTask` JSON is unchanged when flags are off. Assert client-core returns
`null` on `404`, `426`, or `WORK_GRAPH_DISABLED`, but propagates auth/server failures.

- [ ] **Step 2: Implement shared read models and client fallback**

```ts
export type WorkLifecycleState = 'active' | 'archived';
export type WorkExecutionState =
  | 'not_started' | 'queued' | 'running' | 'blocked'
  | 'succeeded' | 'failed' | 'cancelled';
export type WorkReviewState =
  | 'not_requested' | 'pending' | 'changes_requested' | 'accepted' | 'rejected';
export type WorkAttentionState =
  | 'none' | 'blocked' | 'approval_required' | 'review_required';

export interface WorkGraphVersionedRef {
  id: string;
  version: number;
}

export interface WorkTaskHead {
  task_id: string;
  project_id: string;
  version: number;
  projection_revision: number;
  lifecycle_state: WorkLifecycleState;
  execution_state: WorkExecutionState;
  review_state: WorkReviewState;
  attention_state: WorkAttentionState;
  current_run_id: string | null;
}
```

The Python protocol package defines the same four `Literal` unions and Pydantic
models with identical field names and nullability. Protocol tests instantiate one
JSON fixture through both the API schema and Python shared model; TypeScript tests
assert the same fixture shape at compile/runtime boundaries.

Keep every existing exported type/source-compatible. Route graph-enabled legacy
create/review through `WorkGraphService` only when canonical writes are enabled and
the task is adopted; otherwise execute the old path exactly.

- [ ] **Step 3: Run protocol/client/compat tests**

Run:

```powershell
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_protocol_task_types.py apps/api/tests/test_work_graph_compat.py apps/api/tests/test_tasks.py -q
npm --workspace @agenthub/client-core run test -- --run
```

Expected: PASS.

- [ ] **Step 4: Commit**

```powershell
git add packages/protocol apps/api/app/routers/tasks.py apps/api/tests/test_protocol_task_types.py apps/api/tests/test_work_graph_compat.py packages/client-core
git commit -m "feat(work-graph): preserve mixed-version Workbench"
```

## Task 10: Holistic Restart, Stale-Write, And Rollback Scenario

**Files:**
- Create: `apps/api/tests/test_work_graph_e2e.py`
- Modify: `apps/api/tests/test_work_graph_postgres.py`

- [ ] **Step 1: Write the holistic failing test**

```python
def test_multistep_graph_survives_restart_rejects_stale_write_and_accepts_verified_evidence(
    app_factory, tmp_path: Path
) -> None:
    # Create/adopt task; build plan -> implement/test parallel -> review DAG; activate.
    # Bind existing jobs/runtimes through the operator API; commit checkpoints and
    # hash-bound artifacts without direct Work Graph table seeding.
    # Close app/DB sessions and recreate the app against the same database.
    # Fetch a full versioned snapshot and prove identical topology/state.
    # Submit a stale step/review version and assert no state/revision changes.
    # Finish remaining steps, propose exact artifacts, accept as human.
    # Disable all V2 flags and prove the 1.0 task remains accepted/readable.
```

Also inject acknowledgement loss after committed relation/review mutations, DB commit
failure, worker restart/new producer epoch, stale runtime generation, and changed graph
during paginated refresh.

- [ ] **Step 2: Run and make the scenario pass without transcript scanning or P3 behavior**

Run: `E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_e2e.py -q`

Expected: PASS. Instrument transcript readers and assert zero full-file reads.

- [ ] **Step 3: Add PostgreSQL adoption/run/projection concurrency**

The opt-in suite must execute fresh Alembic upgrade, `0009 -> 0010 -> 0009`, repeated
upgrade, exact `create_all -> stamp 0009 -> upgrade 0010` adoption, partial/unknown
shape and fingerprint mismatch rejection, concurrent active-run creation, relation
cycle race, and parallel step projection.

- [ ] **Step 4: Commit**

```powershell
git add apps/api/tests/test_work_graph_e2e.py apps/api/tests/test_work_graph_postgres.py
git commit -m "test(work-graph): prove restart and rollback acceptance"
```

## Task 11: Verification, Independent Review, And Local Acceptance

**Files:**
- Create: `docs/next/2026-08-13-p2a-local-acceptance.md`
- Modify: `PROJECT_STATUS.md`

- [ ] **Step 1: Run focused P2A and migration suites**

Run:

```powershell
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_core.py apps/api/tests/test_work_graph_migration.py apps/api/tests/test_work_graph_service.py apps/api/tests/test_work_graph_relations.py apps/api/tests/test_work_graph_runs.py apps/api/tests/test_work_graph_projection.py apps/api/tests/test_work_graph_evidence.py apps/api/tests/test_work_graph_api.py apps/api/tests/test_work_graph_compat.py apps/api/tests/test_work_graph_e2e.py apps/api/tests/test_work_graph_postgres.py -q
```

Expected: all non-PostgreSQL tests pass; PostgreSQL tests skip only without the opt-in DSN.

- [ ] **Step 2: Run the full P1 compatibility/client matrix**

Run:

```powershell
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests -q
npm run client:core:test
npm run web:test
npm run web:build
npm run mobile:test
npm run mobile:native:test
npm run mobile:native:typecheck
npm run desktop:test
npm run desktop:build
npm run worker:cli:test
npm run worker:version:check
npm run release:version:check
```

Expected: PASS across API, client-core, Web, Capacitor/WebView mobile, React Native,
Desktop, worker CLI/macOS asset flow, shared protocol consumers, and version checks;
versions remain `1.0.10` because P2A is not a release.

- [ ] **Step 3: Run disposable PostgreSQL 16 evidence**

Run these commands individually and record exact results:

```powershell
docker run --name agenthub-p2a-pg-20260813 -e POSTGRES_PASSWORD=agenthub -e POSTGRES_USER=agenthub -e POSTGRES_DB=agenthub -p 127.0.0.1:55442:5432 -d postgres:16
$env:AGENTHUB_TEST_POSTGRES_URL='postgresql+psycopg://agenthub:agenthub@127.0.0.1:55442/agenthub'
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests/test_work_graph_migration.py apps/api/tests/test_work_graph_postgres.py -q
docker rm -f agenthub-p2a-pg-20260813
```

Never connect to production. Confirm the named container is removed even if the tests
fail; retain the pytest output, not the database.

- [ ] **Step 4: Run static hygiene**

Run:

```powershell
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m compileall -q apps/api/app apps/api/tests
git diff --check
git status --short --branch
```

Expected: no compile/diff errors; only intentional files are modified.

- [ ] **Step 5: Dispatch read-only drift and pre-landing reviews**

One reviewer checks the full Goal/handover/phase boundary and one reviewer checks the
complete diff for Critical/Important correctness, migration, security, concurrency,
compatibility, and overclaimed acceptance. Fix all Critical/Important findings with a
failing regression test before implementation changes.

- [ ] **Step 6: Write evidence, commit, and refresh the project capsule**

The acceptance report maps all 12 design acceptance items to exact tests/results and
lists restored-production/shadow/canary/release gates as still open. Then:

```powershell
git add docs/next/2026-08-13-p2a-local-acceptance.md PROJECT_STATUS.md
git commit -m "docs: record P2A local acceptance"
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe E:\Work\periodic_jobs\ai_heartbeat\src\project_capsule.py capture --project E:\Work\AgentHub-OSS\.worktrees\work-graph-v2-core-20260813 --status PROJECT_STATUS.md --version-file package.json --version-file apps/web/package.json --version-file apps/desktop/package.json --version-file apps/mobile/package.json --version-file apps/mobile-native/package.json --version-file apps/mobile-native/app.json --version-file packages/worker-cli/package.json
```

Expected: capsule check is fresh; only its machine-owned `PROJECT_STATUS.md` update may
remain dirty. Do not deploy, migrate production, publish artifacts, or mark the full
AgentHub Next Goal complete.

# AgentHub Next Work Graph V2 Core Design

Date: 2026-08-13
Status: approved architecture; drift-audited implementation contract
Branch: `docs/work-graph-v2-design-20260812`
Base: Runtime Fabric P1 checkpoint `341efe2`

This is a local stacked design/implementation base, not a deployment base. P1 must
land first; P2A is then rebased onto the latest `origin/main` and the full P1/P2A
compatibility matrix is rerun before P2A review or merge.

## Decision

AgentHub will evolve the existing Workbench into an additive, versioned Work Graph.
It will not replace `AgentTask`, jobs, sessions, artifacts, or Runtime Fabric.

P2 is split into three reviewable slices:

1. **P2A Graph Core** adds graph identity, relations, versions, runs, steps,
   checkpoints, typed handoffs, review decisions, artifact provenance, transactional
   mutation receipts, and a 1.0 compatibility projection.
2. **P2B Workspace And FileRef** adds workspace/worktree ownership, conflict
   detection, canonical file references, and scoped open/edit tickets.
3. **P2C Surface And E2E** projects the graph into Workbench and proves refresh,
   restart, stale-write rejection, artifact review, and client compatibility.

This document specifies P2A. It defines the contracts P2B and P2C may consume, but
does not implement their behavior.

## Why This Shape

AgentHub already has a useful one-task loop:

```text
AgentTask -> Job -> AgentTaskExecution -> Session -> AgentArtifact -> human review
```

It is deployed as a flat task model. It lacks typed dependencies, optimistic
versions, run/step identity, immutable recovery points, typed handoff acknowledgement,
and verifiable artifact provenance. Replacing that model would make production
adoption and behavior rollback unnecessarily risky. Encoding the graph in task
metadata would preserve the old schema but would not provide enforceable referential,
concurrency, cycle, or audit guarantees.

The chosen design therefore adds canonical graph tables beside the 1.0 objects and
projects compatible state back into `AgentTask.status` in the same transaction.

## Alternatives Considered

### Additive canonical graph with compatibility projection — chosen

New graph records are authoritative only for an adopted graph-enabled task. Existing
objects remain execution and compatibility primitives. This gives P2 real relational
and concurrency guarantees while preserving old reads and rollback.

### Fully event-sourced task graph

An append-only event log with complete replay would give excellent audit history, but
would duplicate the Runtime Fabric machinery and make migration, querying, and failure
diagnosis much larger than P2 requires. Immutable decisions, checkpoints, handoffs,
receipts, and audit events provide the needed evidence without making every task field
event-sourced.

### Replace `AgentTask` and emulate the old API

A clean replacement would simplify the final model but would require a risky data
rewrite and a long-lived semantic adapter for old binaries. It is rejected because
rollback must allow old binaries to read and operate on the existing rows.

## Scope Boundaries

P2A includes:

- logical projects and graph membership;
- typed task and step dependencies with cycle prevention;
- target-level optimistic concurrency and request idempotency;
- immutable checkpoints, handoff envelopes/receipts, review decisions, and artifact
  evidence;
- links from graph steps to existing executions, jobs, sessions, and Runtime Fabric
  generations;
- independent execution, review, and attention state;
- an additive migration, explicit historical adoption, shadow comparison, feature
  flags, and behavior rollback;
- versioned user/operator and authenticated worker APIs;
- SQLite and PostgreSQL concurrency evidence.

P2A explicitly excludes:

- scheduler-owned step leases, retry policy, budgets, or automatic assignment;
- provider/worker capability matching and agent role policy;
- automatic dependency advancement;
- worktree creation, merge policy, workspace ownership, or path resolution;
- canonical `FileRef` and file tickets;
- a Workbench redesign;
- production deployment or migration.

Those exclusions preserve the boundary between P2 graph truth and P3 orchestration.
A handoff acknowledgement does not grant an execution lease, and a dependency becoming
ready does not dispatch work automatically.

## Aggregate Model

```text
WorkProject (graph_version)
  -> WorkTaskHead <-> AgentTask (1.0 compatibility object)
       -> WorkTaskRevision (append-only brief and criterion truth)
       -> WorkTaskRelation (parent | blocks | related)
        -> WorkRun (version, topology_revision, frozen criterion snapshot)
            -> WorkStep (version)
                 -> WorkStepDependency
                 -> WorkExecutionLink
                      -> AgentTaskExecution / Job / Session / RuntimeInstance
                 -> WorkCheckpoint (immutable)
                 -> WorkHandoff (immutable envelope)
                      -> WorkHandoffReceipt (immutable acknowledgement)
                 -> WorkArtifactEvidence (immutable capture/provenance)
                      -> WorkArtifactVerification (append-only criterion decision)
       -> WorkReviewDecision (immutable, version-bound)

WorkMutationReceipt (idempotency result for every V2 mutation)
WorkAdoptionRun -> WorkAdoptionItem (durable cursor and per-source classification)
WorkShadowComparison (payload-free legacy/canonical comparison)
```

All new rows have a non-null `space_id`. Public identifiers remain opaque strings.
Every lookup and uniqueness rule is tenant-scoped even when a public identifier is
currently globally unique in 1.0.

Every new parent table exposes a unique `(space_id, public_id)` key, and every
reference between new P2A tables is a composite foreign key carrying `space_id`.
References to 1.0 tables remain scalar only where those tables have no compatible
tenant-composite key; the service validates those references before mutation. Migration
and service tests prove that a new-table cross-tenant reference fails at the database
boundary as well as the service boundary.

### WorkProject

`WorkProject` is a logical graph boundary, not yet a workspace owner.

Required fields:

- `project_id`, `space_id`, `name`, `description_markdown`;
- `graph_version`, starting at 1 and increasing once for every membership or task
  relation mutation;
- `version`, starting at 1 and increasing once for every mutable project-content or
  archive/restore mutation;
- `created_by`, `created_at`, `updated_at`, `archived_at`.

Graph mutations acquire `graph_version` before validating and writing topology. That
single revision serializes relation writers and makes concurrent cycle checks sound on
SQLite and PostgreSQL. Project-content and archive/restore mutations CAS `version`;
they never consume or falsely conflict with topology revision. An archived project
cannot receive new adoption, task membership, or relations until an explicit CAS
restore.

### WorkTaskHead And WorkTaskRevision

There is at most one head per `(space_id, AgentTask.task_id)`. The mutable head does
not duplicate brief or display fields; append-only revisions preserve their historical
canonical values.

Required fields:

- `task_head_id`, `space_id`, `project_id`, `task_id`;
- `version` for task content, explicit review, and lifecycle mutations;
- `projection_revision` for derived execution/attention and compatibility projection;
- `lifecycle_state`: `active | archived`;
- `execution_state`, `review_state`, `attention_state`;
- `current_run_id`, `latest_review_decision_id`;
- `current_task_revision_id`;
- `compat_source_updated_at`, `compat_projected_at`;
- `created_at`, `updated_at`.

`version` and `projection_revision` have different purposes. Independent steps may
update concurrently using their own versions. Their user-visible summary converges
through `projection_revision` without creating false conflicts on the task's editable
brief or review version.

Each successful task-content mutation appends a `WorkTaskRevision` containing the
exact canonical title, brief, bounded ordered acceptance-criterion objects, criterion
schema version, predecessor revision ID, source classification, and envelope SHA-256.
The head points at the current immutable revision. A criterion has a stable key only
within that revision and includes bounded text plus an explicit verification contract.
Historical revisions never read current mutable `AgentTask` text to reconstruct what
a reviewer saw.

Archiving is a separate lifecycle dimension. It requires no active run, preserves all
relations and evidence, and takes precedence in the 1.0 projection. Restoring an
archived task recomputes its visible status from the retained canonical dimensions.

### WorkTaskRelation

Supported relation kinds are:

- `parent`: parent task to child task; a child has at most one parent in a project;
- `blocks`: blocker task to blocked task;
- `related`: symmetric association stored once with endpoint IDs in canonical order.

Relations cannot cross a project in P2A. Self-relations are invalid. `parent` and
`blocks` each form a directed acyclic graph and are cycle-checked independently.
`related` has no cycle semantics. Duplicate logical relations are rejected by unique
constraints after normalization.

### WorkRun

A run is one versioned execution plan for an exact task version.

Required fields:

- `run_id`, `space_id`, `project_id`, `task_id`, `based_on_task_version`, exact
  `task_revision_id`, and task-revision digest;
- `revision`, `predecessor_run_id`, `version`, `topology_revision`;
- `state`: `draft | active | succeeded | failed | cancelled | superseded`;
- `activated_at`, `terminal_at`, `terminal_reason`, timestamps.

A task has at most one active run. A draft run may add, edit, reorder, or remove
steps and dependencies using `expected_version`. Activation freezes its step
definitions, dependency topology, and exact `WorkTaskRevision` criterion snapshot.
The run stores that snapshot's canonical digest rather than copying mutable current
task text. Rework creates a successor run revision; it does not rewrite an activated
run or reuse a key with different criterion content under the same snapshot digest.

### WorkStep And WorkStepDependency

Step kinds are `plan`, `research`, `implement`, `test`, `review`, `release`, and
`custom`. A custom kind also carries a bounded, namespaced subtype.

Required step fields include:

- `step_id`, `run_id`, `space_id`, `key`, `kind`, `title`, `objective_markdown`;
- `version`, `sequence_hint`, `execution_state`, `terminal_reason`;
- declared `required_capabilities_json` and `authority_policy_json` snapshots;
- timestamps.

The policy snapshots are declarations for P3. P2A validates and displays them but
does not claim command-level enforcement or scheduling.

Dependencies point from prerequisite step to dependent step. They are unique, remain
inside one run, reject self-links, and form a DAG. Run activation validates the whole
graph, including that every step is reachable as a standalone root or through valid
dependencies; disconnected components are allowed because independent work is valid.

### WorkExecutionLink

This immutable link associates one step attempt with existing execution primitives:

- `execution_link_id`, `space_id`, `run_id`, `step_id`, `attempt_number`;
- optional `AgentTaskExecution.execution_id`, `Job.job_id`, `Session.session_id`;
- optional Runtime Fabric `runtime_id` and exact `runtime_generation`;
- `linked_at`, `link_reason`, optional predecessor/supersession reason.

One step may have multiple attempts. An execution attempt links to at most one step.
An operator or trusted server compatibility adapter creates the link by binding an
already-existing job/execution to an active-run step after verifying tenant, task,
worker, and optional runtime-generation association. This is a manual binding command,
not dispatch or assignment. Links have no update/delete API and no mutable
`unlinked_at`; supersession is represented by a later immutable attempt while history
remains intact. The link does not grant ownership. P3 will add a separate
step lease rather than reusing the Runtime Fabric writer lease.

### WorkCheckpoint

A checkpoint is immutable recovery evidence:

- task/run/step identity and exact versions;
- predecessor checkpoint ID;
- producer execution/runtime identity and generation;
- bounded summary, structured state payload, payload schema, and SHA-256 digest;
- creation timestamp.

The server hashes the canonical stored envelope. A checkpoint cannot be updated or
deleted through product APIs. Supersession is represented by a new checkpoint that
references its predecessor.

### WorkHandoff And WorkHandoffReceipt

The handoff envelope is immutable and contains:

- source task/run/step and their exact versions;
- source checkpoint and producer runtime generation;
- objective, constraints, acceptance criteria, unresolved risks;
- artifact/checkpoint references and declared workspace context;
- requested role and bounded authority/capability policy snapshots;
- intended receiver worker/provider/runtime selectors;
- envelope schema and digest.

Acceptance or rejection creates an immutable `WorkHandoffReceipt` containing receiver
identity, observed envelope digest, acknowledgement decision, reason, and timestamp.
The receipt is idempotent for an exact receiver and mutation ID. A mismatched digest
cannot be acknowledged. Receipt creation changes the handoff projection but never
activates a step or transfers a runtime/step lease.

### WorkReviewDecision

Review decisions are immutable and bind to the exact task, run, artifact set, and
versions the reviewer saw, including the task-revision and criterion-snapshot digests.
Decisions are `propose_completion`, `request_changes`, `accept`, and `reject`.

Agents and workers may propose completion. Operators may request changes, accept, or
reject. A future deterministic policy may accept only through a separately versioned
policy decision; P2A does not ship automatic acceptance.

An accept/reject request fails if the task version, run revision, proposal ID, or
artifact evidence set has changed. Requesting changes creates a successor run rather
than mutating the reviewed run.

### WorkArtifactEvidence And WorkArtifactVerification

`WorkArtifactEvidence` is an immutable one-to-one extension of an existing
`AgentArtifact` and records:

- artifact, task, run, step, and optional checkpoint identity;
- producer execution/runtime and runtime generation;
- content/source kind, MIME type, byte size, SHA-256, and capture timestamp;
- whether complete captured bytes were hash-verified at creation;
- the exact run criterion-snapshot digest and stable criterion keys it is offered to
  prove.

Criterion verification is never written back into the immutable evidence row.
`WorkArtifactVerification` is an append-only decision bound to the evidence ID,
artifact digest, run criterion-snapshot digest, one criterion key, predecessor
verification ID/sequence, decision (`criterion_verified | rejected`), verifier
actor/policy identity, reason classification, and timestamp. The effective API state
`unverified | hash_verified | criterion_verified | rejected` is a deterministic
projection of capture verification plus the latest valid decision for the exact
criterion snapshot. Concurrent decisions serialize per evidence/criterion and stale
predecessors fail closed.

An inline body or captured file snapshot can be hash-verified. A mutable legacy path
alone cannot be treated as verified evidence. Existing artifacts without an evidence
row remain visible in old and new clients but cannot automatically satisfy a V2
criterion. A criterion decision with a missing or mismatched snapshot digest/key is
rejected; display text or a bare key is never proof. P2B will replace legacy path
interpretation with canonical `FileRef`.

### WorkAdoptionRun, WorkAdoptionItem, And WorkShadowComparison

`WorkAdoptionRun` is the durable state machine for one bounded historical import. It
stores tenant/project identity, frozen selection/classifier versions and digests,
state, a stable source-order cursor, counters, version, and start/update/completion
timestamps. Each bounded batch advances the cursor and writes its mutation receipt in
one transaction; a restart resumes after the last committed cursor.

`WorkAdoptionItem` records each source task ID, source watermark/digest, adoption
revision, optional task-head ID, and outcome (`adopted | no_op | reconciled |
quarantined`) with a bounded classification code. Unknown, contradictory, or changed
sources are quarantined durably and cannot advance canonical state until an explicit
operator reconciliation mutation records a successor classification.

`WorkShadowComparison` is an append-only, payload-free observation keyed by tenant,
source mutation/audit identity, task, and classifier version. It records source and
canonical digests/statuses plus `match | expected_divergence | unknown |
contradiction`. Shadow mode never makes canonical writes and never treats a missing
comparison as success.

### WorkMutationReceipt

Every V2 mutation supplies a client-generated `mutation_id`. The server stores, in the
same transaction:

- `(space_id, mutation_id)`;
- actor class and stable actor ID;
- operation name and canonical request SHA-256;
- bounded stable response envelope and HTTP status;
- target identity/version and timestamps.

An exact retry returns the stored result before evaluating current versions. Reusing
the ID with a different request hash fails. Receipts contain no secrets, raw handoff
body, artifact content, lease token, or unbounded error text.

P2A enables no receipt compaction. Receipts remain available for the tenant audit
period so a delayed acknowledgement-loss retry cannot re-execute a mutation. Any
future retention policy must preserve a tombstone containing the mutation ID,
operation, request hash, target, and committed outcome classification.

## State Dimensions And Compatibility Projection

Canonical task state is separated into:

- lifecycle: `active | archived`;
- execution: `not_started | queued | running | blocked | succeeded | failed | cancelled`;
- review: `not_requested | pending | changes_requested | accepted | rejected`;
- attention: `none | blocked | approval_required | review_required`.

Attention is server-derived from unresolved review, permission, failed/blocked step,
and handoff conditions. Clients cannot write it directly.

For an active run, execution projection uses this deterministic order:

1. explicit run cancellation;
2. all steps succeeded;
3. any running step;
4. any failed step;
5. any blocked step;
6. any queued step;
7. `not_started`.

This permits parallel work to remain `running` while separately raising attention for
a failed or blocked sibling. Run terminalization remains an explicit, versioned domain
transition; P2A does not automatically cancel siblings.

The 1.0 `AgentTask.status` is updated in the same transaction using this mapping:

| Canonical condition | 1.0 status |
| --- | --- |
| lifecycle archived | `archived` |
| review accepted | `accepted` |
| review rejected | `rejected` |
| attention approval required | `needs_approval` |
| execution blocked or blocking attention | `blocked` |
| execution running | `working` |
| execution queued | `queued` |
| execution succeeded and review pending | `ready_to_review` |
| execution failed | `failed` |
| execution cancelled | `cancelled` |
| otherwise | `draft` |

The precedence prevents an old job completion from overwriting an accepted, rejected,
archived, or cancelled compatibility state. P2A never projects canonical data back
into session runtime fields; Runtime Fabric remains their authority.

## Version And Concurrency Contract

Mutable targets have independent versions:

- project `graph_version` for membership and task relations, and project `version`
  for editable content/archive lifecycle;
- task head `version` for content/review mutations;
- run `version` and `topology_revision` for draft topology and run lifecycle;
- step `version` for step lifecycle.

A mutation carries `expected_version` for its target and, when topology changes,
`expected_graph_version` or `expected_run_version`. A successful transaction increments
each changed aggregate exactly once. A mismatch returns the current version and makes
no partial write.

Project graph writers lock/CAS the project revision before cycle validation. All
relation mutations in a project therefore observe a serialized topology. Step writers
CAS distinct step rows, so independent steps may progress concurrently. Before folding
their summary, the transaction serializes on the task projection row, reloads current
step states, writes one new `projection_revision`, and updates the 1.0 status.

Expected-version conflicts are not retried. Database serialization, deadlock, SQLite
lock, and projection-CAS conflicts may be retried a bounded number of times after a
full rollback and reload. Unique violations are classified into stable domain errors;
they are never returned as raw database errors.

## Domain Services And Transaction Flow

Routes, background jobs, and compatibility adapters call one route-independent
`WorkGraphService`. No route writes graph tables directly.

The mutation sequence is:

1. authenticate actor and resolve tenant from credentials;
2. validate bounded protocol envelope and operation authorization;
3. canonicalize a versioned, allowlisted request envelope and check
   `WorkMutationReceipt` for the same tenant, actor class, actor ID, operation, and
   request SHA-256;
4. load and CAS/lock the target version;
5. validate tenant references, state transition, topology, and frozen-run rules;
6. write immutable evidence and mutable aggregate changes;
7. recompute task projection and update `AgentTask.status` if affected;
8. write payload-minimized audit event and stable mutation receipt;
9. commit once;
10. return the committed version/revision.

Failure before commit leaves no receipt, graph row, compatibility change, or audit
event. Failure after commit is recovered through the receipt. Commit-failure injection
must prove this boundary.

That rule governs the success transaction. After rolling back a rejected security,
tenant, producer-proof, digest, or optimistic-version mutation, the service writes a
separate payload-minimized failure audit transaction containing only actor/operation,
safe target digest, error classification, observed safe version, and timestamp. It
does not create a mutation receipt or reveal whether a cross-tenant public ID exists.
If failure-audit persistence itself fails, the original mutation remains rolled back
and the request fails closed with an internal audit-unavailable classification.

Every command exposes an explicit, versioned `to_canonical_request()` whose envelope
includes its semantics and target versions but never transport-only `mutation_id`.
Every replayable result uses an allowlisted `to_receipt_response()` /
`from_receipt_response()` codec capped at the receipt limit. Receipt responses and
audits exclude title/brief/criteria text, artifact or handoff bodies, paths, tokens,
lease material, arbitrary ORM fields, and raw exceptions. A receipt with the same
mutation ID but a different actor, operation, or request hash is rejected without
disclosing the target or previous actor.

## API Contract

P2A uses a versioned namespace: `/api/work-graph/v2`. Existing `/api/tasks` responses
remain unchanged unless a new client explicitly asks for additive graph fields through
the V2 API.

Viewer endpoints:

- list/get projects and task summaries;
- get a project graph snapshot with `graph_version` through bounded pages. Every page
  carries the requested version; if topology changes during pagination, the server
  returns `WORK_GRAPH_VERSION_CONFLICT` and the client restarts the snapshot;
- get task detail with aggregate versions, current run, steps, dependencies,
  checkpoints, handoffs, review decisions, artifacts, and compatibility links;
- conditionally refresh by revision/ETag; reconnect always supports a full canonical
  snapshot rather than assuming incremental events were retained.

Operator mutations:

- create/update/archive project;
- adopt/create/update a task head;
- add/remove task relation;
- create/edit/activate/supersede a run;
- add/edit/remove draft steps and dependencies;
- bind an already-existing job/execution attempt to an active-run step;
- request changes, accept, or reject exact review proposals.

Authenticated worker mutations:

- emit a checkpoint, handoff envelope, handoff receipt, artifact evidence, or
  completion proposal;
- update a linked step execution state with exact step version and runtime proof.

Worker proof authenticates producer identity. When a Runtime Fabric identity is
present, the server verifies the runtime and generation link and rejects stale or
cross-tenant producers. A worker cannot create or claim an execution link. An
operator/server binding command creates it for an existing job/execution; the worker
may update only that exact linked attempt. This is not a P3 step lease and cannot authorize scheduling,
acceptance, relation changes, or project/task editing.

Stable error codes include:

- `WORK_GRAPH_DISABLED`, `WORK_GRAPH_ADOPTION_REQUIRED`;
- `WORK_GRAPH_NOT_FOUND`, `WORK_GRAPH_TENANT_MISMATCH`;
- `WORK_GRAPH_VERSION_CONFLICT`, `WORK_GRAPH_MUTATION_ID_REUSED`;
- `WORK_GRAPH_CYCLE_DETECTED`, `WORK_GRAPH_RUN_FROZEN`;
- `WORK_GRAPH_ACTIVE_RUN_EXISTS`, `WORK_GRAPH_STATE_INVALID`;
- `WORK_GRAPH_REVIEW_TARGET_STALE`, `WORK_GRAPH_ARTIFACT_UNVERIFIED`;
- `WORK_GRAPH_HANDOFF_DIGEST_MISMATCH`, `WORK_GRAPH_PRODUCER_FENCED`;
- `WORK_GRAPH_LIMIT_EXCEEDED`, `WORK_GRAPH_PROJECTION_CONFLICT`;
- `WORK_GRAPH_AUDIT_UNAVAILABLE`.

Errors expose safe current versions and retry classification but not cross-tenant
existence, raw SQL, local paths, handoff content, or runtime/lease secrets.

## Bounds

Initial server-enforced defaults are:

- 1,000 tasks and 2,000 task relations per project;
- 128 steps and 512 dependencies per run;
- 64 KiB checkpoint envelope and 128 KiB handoff envelope;
- 256 artifact evidence references per completion proposal;
- 20 KiB review note and 64 KiB bounded mutation response;
- bounded cycle traversal that fails closed when the configured graph limit is hit.

Limits are configuration with protocol-advertised effective values. Raising them does
not weaken tenant, version, cycle, or payload-schema validation.

## Security And Audit

- New foreign keys and unique/index shapes include `space_id`; service queries never
  resolve a public ID without tenant scope.
- Viewers read; operators change graph/review state; workers use only authenticated
  internal evidence endpoints bound to their worker and linked execution/runtime.
- Arbitrary JSON fields use explicit schemas, depth/count/text bounds, and known enum
  values. Unknown authority claims are rejected, not silently treated as enforced.
- Successful audit records commit atomically with the domain mutation. Rejected
  security/version attempts use the separate failure-audit transaction described
  above. Both store only operation, safe identities/digests, versions,
  classification, and outcome; sensitive bodies remain in access-controlled tables.
- Artifact/checkpoint/handoff hashes use canonical encoding. A digest mismatch is a
  hard failure.
- Agent-authored text is evidence, never a trusted control-plane instruction.
- No P2 endpoint exposes arbitrary shell execution or creates a worker inbound port.

## Migration And Historical Adoption

Alembic revision `0010_work_graph_v2` creates only new tables, constraints, and indexes.
It does not rewrite `agent_tasks`, `agent_task_executions`, `agent_artifacts`, jobs,
sessions, or Runtime Fabric rows. Its expected schema shape is frozen inside the
migration and tested on SQLite 3.22-compatible DDL and PostgreSQL. Once a revision can
be stamped, it is immutable: later corrective constraints/defaults belong in a new
revision, never a rewritten `0010`.

`0011_work_graph_v2_compat` is the explicit compatibility successor for the pre-release
historical `0010` shapes created while P2A was still write-disabled. It vendors the
known historical fingerprints and the final target metadata inside the migration; it
does not import live ORM metadata. It accepts only a complete, recognized, **empty**
P2A schema, obtains the dialect maintenance fence, and rebuilds the additive P2A tables
to the final target (including database-owned defaults and hardened constraints). It
rejects populated, partial, unknown, or semantically drifted historical shapes before
any P2A drop. A populated historical schema needs a separately reviewed,
data-preserving conversion/recovery plan; P2A has no supported product write path
before Task 3, but manual/experimental data is never silently discarded.

Historical adoption is a separate, idempotent service operation run only in rehearsal
or an enabled tenant:

1. create or reuse one explicit imported Workbench project per space;
2. create a task head for each selected existing task;
3. derive initial execution/review projection from the current task, execution, job,
   artifact, and audit evidence without inventing dependencies or provenance;
4. record source row timestamps/IDs and an adoption digest;
5. compare the projected 1.0 status with the stored status;
6. quarantine unknown or contradictory rows for operator classification;
7. commit in bounded batches with a resumable cursor.

At adoption start, the server resolves selection into a bounded canonical selection
document: a bytewise-sorted array of tenant-scoped legacy `task_id`s plus the exact
canonical source digest keyed by each selected ID, with the document digest recorded
in `selection_sha256`. Batches consume only that frozen task-ID array after
`cursor_after_task_id`; a newly inserted matching legacy task is not silently included.
Before creating an item the service rereads the source and compares its stored canonical
source digest; a changed source is quarantined rather than overwritten. A source with
null `AgentTask.space_id` is not tenant-adoptable and is excluded/rejected without
cross-tenant inference.

The imported project is deterministic and opaque: its `project_id` is derived from the
tenant identity using the fixed `work-graph-import-v1` namespace. Create-or-reuse uses
that exact `(space_id, project_id)` unique key, handles a uniqueness race by reload,
and never chooses a project by name.

Legacy adoption uses criterion schema v1. It maps a non-empty
`success_criteria_markdown` to one criterion object with stable key
`legacy-success-criteria`, exact text, and `manual_review` verification contract;
blank criteria maps to an empty ordered criterion list. Revision title and brief are
copied exactly. `archived_at` or legacy `archived` maps to archived lifecycle;
`draft`, `queued`, `working`, `blocked`, `ready_to_review`, `accepted`, `rejected`,
`failed`, `cancelled`, and `needs_approval` map deterministically to the documented
canonical dimensions. Unknown or contradictory legacy lifecycle/status evidence is
quarantined and never guessed.

Task 3 adoption writes only canonical `work_*` rows, success/failure audit, and
receipt. It records source timestamps on the head but does not update `AgentTask`, its
status, timestamps, router, lifecycle adapter, or feature flags; transactional 1.0
projection routing is intentionally Task 6.

The cursor and each source outcome live in `WorkAdoptionRun` and `WorkAdoptionItem`;
they are not inferred from task-head existence or transient process memory. A batch
cannot mark its cursor past a quarantined source without durably recording that
classification. Operator reconciliation is a separate idempotent mutation.

The operation never fabricates verified artifact evidence. Re-running the same source
digest is a no-op. A changed source is reconciled through an explicit new adoption
revision or classified mismatch, not silently overwritten.

Production remains subject to the P0 gate: exact WAL-consistent snapshot, isolated
restore, repeated `0009 -> 0010` rehearsal, integrity/row-count/compatibility checks,
and proven restore rollback before live schema mutation.

## Mixed Versions And Rollback

Settings are independent and default off:

- `work_graph_v2_shadow_enabled` mirrors eligible legacy mutations and records
  payload-free comparison classifications;
- `work_graph_v2_api_enabled` exposes V2 reads;
- `work_graph_v2_canonical_writes_enabled` makes the domain service authoritative for
  adopted tasks while maintaining the 1.0 projection.

When canonical writes are enabled, current `/api/tasks` create/review actions route
through a compatibility adapter for adopted tasks. Legacy calls without an
`expected_version` retain their 1.0 atomic semantics and bind to the current visible
proposal; only the V2 API promises stale-client rejection. Graph-specific mutations
are never available through the legacy API.

Old servers and old clients ignore new tables and continue reading `AgentTask`. A new
client treats `404`, `426`, or `WORK_GRAPH_DISABLED` as capability absence and falls
back to the legacy Workbench. A graph-enabled server accepts old workers because jobs,
sessions, and artifacts remain valid primitives.

Behavior rollback disables canonical writes and V2 reads, then uses the maintained
`AgentTask` projection. Additive tables remain for audit. If old binaries write during
rollback, re-enablement compares `AgentTask.updated_at` with `compat_projected_at` and
requires explicit reconciliation for impossible or ambiguous transitions.

Schema rollback may drop only empty/unreferenced P2 tables in disposable tests.
Production release rollback restores the complete pre-migration snapshot and old
immutable binaries if schema removal is required.

## Failure And Recovery Behavior

- Lost mutation response: exact `mutation_id` replay returns the committed receipt.
- Concurrent edit: one expected version wins; the loser receives current version and
  a canonical refresh link.
- Concurrent cycle-forming relations: project revision serialization permits at most
  one valid mutation; the other conflicts or detects a cycle.
- Server restart: all graph/run/step/checkpoint/handoff/review state is database-owned;
  full snapshot reconstructs the same result.
- Worker restart: a new Runtime Fabric producer epoch may attach new evidence only
  after the existing execution/runtime linkage is proved; prior immutable evidence
  remains valid.
- Stale runtime or wrong worker: evidence mutation is rejected without changing step,
  task projection, receipt, or compatibility status.
- Partial artifact upload: no evidence row becomes hash-verified until the complete
  captured bytes/digest contract succeeds.
- Projection conflict: rollback, reload child state under the task projection lock,
  and retry a bounded number of times.
- Database interruption: transaction rollback leaves graph and legacy projection at
  the same prior revision.

## Acceptance Evidence

P2A is locally implementation-complete only when direct tests prove:

1. fresh and `0009 -> 0010 -> 0009` disposable migrations, immutable shape checks,
   and fail-closed partial/incompatible adoption on SQLite and PostgreSQL;
2. existing task/session/job/artifact rows and old API payloads remain readable and
   byte-for-byte semantically compatible with all P2 flags off;
3. historical adoption is bounded, resumable, idempotent, and classifies ambiguous
   rows without inventing graph/provenance facts;
4. parent and blocker cycles, duplicate/symmetric relations, cross-project links,
   stale graph revisions, and graph limits are rejected atomically;
5. run activation freezes topology, successor runs preserve history, and only one
   active run exists per task under real concurrent sessions;
6. independent steps update concurrently while task and 1.0 projections converge to
   one deterministic revision;
7. exact mutation retries return stable responses after simulated acknowledgement
   loss, while mutation-ID reuse and sequence/version conflicts fail closed;
8. checkpoints, handoffs, receipts, review decisions, and artifact evidence are
   immutable, tenant-scoped, digest-checked, and bound to exact versions; artifact
   verification is append-only and binds exact evidence and criterion snapshots, and
   historical review truth remains reconstructible from `WorkTaskRevision`;
9. stale completion/review, stale runtime generation, wrong worker, and cross-tenant
   attempts do not change any canonical or compatibility state;
10. one multi-step task survives API/server restart and client full refresh, rejects
    a stale mutation, presents hash-bound artifacts, and reaches explicit human
    acceptance without relying on a transcript scan or direct database seeding; its
    existing execution is attached through the public operator/server binding command;
11. disabling V2 restores the 1.0 Workbench behavior while retaining graph evidence;
12. no scheduler lease, retry policy, automatic assignment, workspace ownership,
    `FileRef`, UI redesign, deployment, or production mutation leaked into P2A.

Focused service/API/migration tests are necessary but not sufficient. The suite must
include real SQLite multi-session concurrency, opt-in disposable PostgreSQL
concurrency/adoption, commit-failure injection, mixed-version behavior, and the
restart/refresh holistic scenario.

## Exit And Next Design Gates

After P2A implementation passes its local gate:

- P2B may define workspace/worktree ownership and canonical `FileRef` against stable
  project/task/run/step identities;
- P2C may render the graph and review evidence without inventing client-owned state;
- P3 may add deterministic step leases, scheduling, capability matching, retry,
  budgets, and cross-agent role assignment without changing P2 evidence identity.

No phase may claim production readiness until the P0 restored-production, shadow,
canary, artifact, real-device, health, and rollback gates are separately green.

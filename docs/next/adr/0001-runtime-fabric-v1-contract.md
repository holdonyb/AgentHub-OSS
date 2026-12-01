# ADR-0001: Runtime Fabric v1 Contract

Status: Accepted — Decisions 1–7 approved by the user on 2026-08-12

Date: 2026-08-12

Compatibility base: AgentHub `1.0.10`, `origin/main@1910ee6`

## Context

Current workers periodically publish a `SessionSnapshot`, replace or append bounded
timeline batches, and publish provider capability snapshots. The server immediately
mutates `agent_sessions` through `set_session_status`. This has useful compatibility
behavior, but it has no runtime generation, producer epoch, causal event sequence,
field-specific source precedence, or authoritative explanation of why a state won.

The current code confirms the boundary:

- `apps/api/app/routers/sessions.py::upsert_session` assigns worker discovery to the
  current session and calls `set_session_status(source="worker")`.
- `apps/api/app/core/session_state.py` increments a local execution sequence only
  when the projected status changes; its `source` is descriptive, not enforced.
- `apps/api/app/services.py::upsert_timeline_items(replace=True)` deletes and
  reconstructs the visible timeline, with heuristics to preserve local inputs.
- `workers/shared/agenthub_worker/runtime.py` bounds session/timeline payloads and
  suppresses identical timeline digests, but publishes snapshots rather than a
  durable event stream.
- the generic `events` table is suitable for audit summaries, not ordered runtime
  ingestion: it has no generation, producer sequence, idempotency, cursor, or fold
  status.

Runtime Fabric v1 must introduce a canonical authority without breaking those 1.0
paths. This ADR resolves the seven decisions left open by the P0 proposal.

## Decision 1: conversation identity

Use the non-null unique key:

```text
(space_id, provider, provider_scope_ref, provider_conversation_ref)
```

`provider_scope_ref` replaces the proposal's nullable `provider_account_ref`.
Nullable components are rejected because SQLite permits multiple `NULL` values in
a unique constraint. The value is an opaque, stable adapter-defined scope, not a
token, username, email address, home path, or other secret/PII.

- An adapter that can prove there is only one local provider profile may use
  `default`.
- A multi-profile adapter derives a stable identifier from a non-secret provider
  profile ID or a locally salted hash of a stable profile locator.
- Legacy backfill uses `legacy-worker:<worker_id>` because the old row cannot prove
  an account scope. Cross-worker consolidation is an explicit later operation; the
  migration never guesses.
- `compat_session_id` preserves the existing space-scoped outward `session_id`.
- Conflicting rows return a stable conflict code and diagnostic; they are never
  silently merged by string similarity.

## Decision 2: generation and producer epoch

Runtime generation and worker-process identity are separate.

- `generation` is a server-issued monotonic integer per conversation. It changes
  when a terminal runtime is restarted, controlling worker ownership changes, a
  handoff is accepted, or the server explicitly fences an unsafe writer.
- `producer_epoch` is a UUID created whenever the worker collector process starts.
  A safe reattach to the same provider runtime may keep the same generation while
  opening a new producer epoch.
- `producer_seq` is strictly increasing per
  `(runtime_id, producer_epoch, stream_id)`, not globally across restarts.
- A producer `event_id` is an opaque idempotency identifier and has no ordering
  semantics. Causal order comes only from producer epoch/stream/sequence and an
  adapter-validated provider revision when available.
- A reattach keeps the generation only when the same authenticated worker presents
  the same provider runtime reference and a still-valid writer lease. When the
  adapter cannot prove continuity, the server conservatively issues a new
  generation.
- Cross-worker handoff always creates a new controlling generation. Non-owning
  workers may submit low-authority discovery observations but cannot publish
  authoritative structured events.
- The worker persists its bounded outbox and last sequence per producer epoch.
  Reconnect does not reset an epoch; process restart creates a new one.

This separation prevents a harmless collector restart from fabricating a runtime
restart while ensuring events from an old process or old controlling worker cannot
alter the current projection.

## Decision 3: field-specific state authority

The canonical projection has independent fields. There is no global source rank.

| Field | Canonical values | Authority and invariant |
| --- | --- | --- |
| `control` | `none`, `start_requested`, `cancel_requested`, `revoke_requested`, `fenced`, `failed` | Authenticated human action, then server policy/lease action. Intent targets one generation and never claims the provider already stopped. |
| `execution` | `unknown`, `idle`, `queued`, `running`, `waiting_input`, `succeeded`, `failed`, `cancelled`, `terminated` | Structured provider event; confirmed AgentHub-managed process/job evidence for its bound runtime; provider hook; transcript observation; process probe; legacy discovery. Only provider terminal evidence, confirmed exit, or fencing closes a generation. |
| `attention_kind` | `none`, `permission`, `user_input`, `review`, `completion`, `failure` | An unresolved server permission/request is authoritative, followed by structured provider evidence, hook, transcript, and legacy discovery. |
| `attention_ack` | `none`, `unseen`, `seen`, `resolved` | User/device acknowledgement is separate from request existence and execution. It resolves only the referenced request. |
| `connectivity` | `unknown`, `online`, `degraded`, `offline`, `exited` | Authenticated runtime heartbeat/exit, then process probe, then discovery observation. Old producer epochs cannot revive a fenced runtime. |
| `health` | `unknown`, `healthy`, `degraded`, `error` | Validated adapter/runtime diagnostics; payload-free server validation failures may degrade health. |
| capability key | typed value plus `unknown` | Structured provider probe, worker capability observation, then configured compatibility fallback. Every value retains source and expiry. |
| timeline item | provider item ID/revision plus bounded content | Structured provider item, then bounded transcript backfill, then legacy replacement. Lower authority may fill gaps but cannot overwrite a structured item without the same provider item ID and a higher revision. |

AgentHub job state is authoritative only for the job. It affects runtime execution
only when the job is explicitly bound to the same runtime/generation and the worker
confirms the managed process transition. A queued prompt is control intent, not
proof that the provider is running.

The current `/terminate` compatibility route may continue returning legacy
`status=terminated` to 1.0 clients. Runtime Fabric records `cancel_requested` and
keeps actual execution `running` or `unknown` until provider acknowledgement or a
confirmed exit. New clients read both dimensions; the compatibility mapping and
its loss of precision are explicit.

## Decision 4: expiry and unknown state

`unknown` is a first-class state. Expiry never manufactures `idle`, `completed`, or
`offline` evidence and never triggers a completion notification.

Recommended initial policy:

| Evidence | Initial validity |
| --- | --- |
| structured running/waiting observation | `max(3 × heartbeat interval, 90s)`, capped at `5m` |
| provider hook | `60s` |
| transcript observation | `120s` |
| process/discovery observation | `max(2 × discovery interval, 120s)` |
| capability snapshot | `5m` |
| explicit terminal event | lifetime of its generation |
| control request | until acknowledgement/rejection or its explicit command deadline |

Each winning field stores `valid_until`. An idempotent server expiry transition
uses `(field, winning_event_id, valid_until)` as its key, changes the effective
field to `unknown`, and increments projection revision. Lazy evaluation may enqueue
the same transition, but every client-visible change must eventually receive a new
revision; a time-dependent value cannot change invisibly.

TTL values are server settings returned with Runtime Fabric limits. They are not
protocol constants and can be tuned from observed adapter behavior.

Validity is calculated from server `received_at`, not the worker clock. The server
retains `provider_at` and `observed_at` for provenance, bounds unreasonable clock
skew, and may accept a requested shorter validity; a worker cannot extend the
server TTL by supplying a future timestamp.

## Decision 5: rejected, duplicate, and out-of-order events

The canonical runtime ledger contains valid accepted events only.

- Duplicate `(runtime_id, producer_epoch, stream_id, producer_seq)` or scoped
  idempotency keys return success with `duplicate`; they do not create a row or
  projection revision.
- Events beyond a sequence gap may be stored with `fold_status=pending_gap` and are
  not folded until all prior sequence numbers arrive. Pending bytes/events are
  bounded; exceeding the bound requests a bounded resync.
- Stale generation, wrong owner, expired/revoked lease, invalid schema, and
  over-limit payloads are rejected before canonical insertion.
- Rejection audit uses the existing generic `events` table with reason, tenant,
  runtime/generation, producer epoch, sequence range, schema name, byte count, and
  payload hash. It never stores the untrusted payload. Repeated identical failures
  are rate-limited/aggregated.
- Provider event IDs add a second deduplication key when the provider supplies one.

This keeps replay deterministic without losing operational evidence or turning an
attacker-controlled invalid payload stream into permanent storage.

## Decision 6: compatibility lifetime

Compatibility is a product contract, not a telemetry heuristic.

- `agent_sessions`, current session/timeline endpoints, old worker discovery, and
  current client response fields remain supported for all `1.1.x` releases.
- Removal requires a future major-version proposal, explicit self-host migration
  tooling, and a published deprecation window; lack of recent telemetry is never
  sufficient because self-hosted nodes can be offline.
- New server + old worker: the server converts snapshot writes into a synthetic
  `legacy-worker:<worker_id>` observation stream with the lowest field authority.
- Old server + new worker: absent server advertisement or endpoint `404/426`, the
  worker does not open Runtime Fabric and continues the existing snapshot path.
- New client + old server: optional projection fields/endpoints fall back to the
  existing session fields.
- Private and public-relay worker transports call the same domain handler and have
  identical tenant, generation, and lease validation.

Runtime Fabric compatibility projection is single-writer when enabled. Existing
routes do not independently overwrite fresh canonical fields; they enter through
the legacy adapter. A feature flag can return reads entirely to the 1.0 projection
without deleting the append-only ledger.

## Decision 7: minimal writer lease

P1 adds a narrow `runtime_writer_leases` record only for event-authority fencing:

- `lease_id`, `space_id`, `conversation_id`, `runtime_id`, `generation`;
- `owner_worker_id`, `owner_producer_epoch`;
- `lease_revision`, `token_hash`, `issued_at`, `renew_by`, `expires_at`;
- `revoked_at`, `revocation_reason`.

The plaintext lease token is returned once and never stored. Every authoritative
batch presents it in `X-AgentHub-Runtime-Lease`; the token is not part of the JSON
body or audit payload. The server verifies token hash, owner, generation, epoch,
and expiry in the same transaction that accepts events. A process reattach presents
the prior lease through the same redacted header and receives a rotated token.
Heartbeat may renew only the same unfenced owner/epoch. Legacy observations use a
server-owned synthetic lease and remain low authority.

P1 does not implement task scheduling, resource budgets, agent selection, work
leases, or concurrent orchestration. Those remain P3. The table name and API must
not imply broader scheduling authority.

## Versioned HTTP contract

Both private and relay routes call one service:

```text
POST /api/internal/runtime/v1/open
POST /api/worker/runtime/v1/open

POST /api/internal/runtime/v1/events
POST /api/worker/runtime/v1/events
```

Workers advertise the existing flat capability `runtime_events_v1: true`.
Heartbeat response adds an optional `runtime_fabric` object with `enabled`, protocol
version, limits, TTL settings, and supported payload schemas. Old parsers ignore it.

### Open request

```json
{
  "worker_id": "worker-id",
  "producer_epoch": "uuid",
  "provider": "codex",
  "provider_scope_ref": "default",
  "provider_conversation_ref": "opaque-provider-ref",
  "provider_runtime_ref": "opaque-runtime-ref",
  "compat_session_id": "existing-session-id",
  "adapter": {"name": "codex-app-server", "version": "1"},
  "mode": "attach",
  "previous": {"runtime_id": null, "generation": null}
}
```

Successful response returns `conversation_id`, `runtime_id`, `generation`,
`producer_epoch`, one-time `lease_token`, lease expiry/revision, projection revision,
accepted protocol/schema versions, and enforced limits. Reattach is idempotent on a
client-generated open idempotency key.

### Event batch

One batch belongs to one stream so sequence gaps are unambiguous:

```json
{
  "batch_id": "uuid",
  "worker_id": "worker-id",
  "runtime_id": "rtm-id",
  "generation": 3,
  "producer_epoch": "uuid",
  "stream_id": "provider-events",
  "first_seq": 41,
  "last_seq": 42,
  "events": [
    {
      "seq": 41,
      "event_id": "uuid-or-ulid",
      "provider_event_id": "opaque-optional-id",
      "event_type": "execution.changed",
      "source": "provider_structured",
      "payload_schema": "execution.changed.v1",
      "provider_at": "2026-08-12T00:00:00Z",
      "observed_at": "2026-08-12T00:00:01Z",
      "payload": {"execution": "running"}
    }
  ]
}
```

The response returns batch status, highest contiguous `acked_through`, duplicate
sequences, pending/missing ranges, current generation, projection revision, and an
optional bounded resync instruction. A sequence gap is a normal `200` protocol
response; ownership/fencing is `403/409`, invalid schema is `422`, oversized input
is `413`, and rate limiting is `429` with `Retry-After`.

The request carries `X-AgentHub-Runtime-Lease`. `first_seq`/`last_seq` must match a
contiguous event sequence in the submitted batch. Source authority is granted by
the server for the adapter/schema negotiated at `open`; a worker cannot obtain
`provider_structured` precedence merely by writing that source string.

Initial enforced limits are proposed as 100 events, 256 KiB per batch, 64 KiB per
event, 256 pending-gap events, and 1 MiB pending-gap bytes per runtime. Exact limits
are settings returned by the server and covered by boundary tests.

## Consequences

Positive consequences:

- state is explainable, replayable, generation-fenced, and resilient to retry;
- collector restarts no longer masquerade as runtime restarts;
- existing clients/workers remain supported without becoming canonical authority;
- rollback can disable projection reads while retaining audit evidence;
- future ACP/A2A adapters implement the same contract without pretending provider
  semantics are identical.

Costs and risks:

- storage and compaction policy are required for the append-only ledger;
- an expiry transition scheduler/lazy materializer becomes operational state;
- adapters must supply stable provider scope/runtime evidence or accept conservative
  new generations;
- the compatibility projection intentionally loses the distinction between cancel
  intent and confirmed termination for old clients;
- production migration remains blocked by the separate unversioned-schema gate.

## Review outcome

Decisions 1–7 were accepted without changes on 2026-08-12. P1 implementation may
proceed test-first in the isolated `feature/runtime-fabric-v1` worktree. Production
migration and deployment remain gated by the P0 backup, schema-adoption, artifact,
health, canary, and rollback requirements.

Review supplements:

- [P1 Runtime Fabric acceptance contract](../2026-08-12-p1-runtime-fabric-acceptance.md)
- [schema, concurrency, and security contract](../2026-08-12-p1-runtime-fabric-schema-security.md)

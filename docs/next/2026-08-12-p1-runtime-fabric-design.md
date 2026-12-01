# P1 Runtime Fabric Identity, Event, and State-Precedence Proposal

Status: **proposal for review; implementation is not authorized by this document**

Compatibility base: AgentHub `1.0.10` on `origin/main@1910ee6`

## Decision summary

Introduce a dedicated, append-only Runtime Fabric event ledger and a server-owned
current projection. Do not make worker snapshots the canonical authority, do not
overload the generic audit `events` table, and do not replace `agent_sessions`
during P1. Existing sessions remain the outward compatibility projection while new
workers negotiate an event protocol and old workers feed a low-authority adapter.

This design separates four identities that are currently conflated:

```text
ConversationRef (stable provider conversation)
    └── RuntimeInstance generation 1 (worker/process lifetime)
          └── RuntimeEvent sequence 1..n
    └── RuntimeInstance generation 2 (restart/handoff)
          └── RuntimeEvent sequence 1..n

RuntimeProjection = deterministic fold of accepted events for the active generation
```

## Alternatives considered

| Alternative | Result |
| --- | --- |
| Continue mutating `agent_sessions` from every poller/provider | Rejected. It preserves last-writer-wins races and cannot explain why a state won. |
| Store runtime facts in the existing generic audit `events` table | Rejected. Audit records lack runtime generation, source sequence, idempotency, cursor, and field-level fold semantics. |
| Dedicated runtime ledger plus projection | Recommended. It provides replay, audit, mixed-version compatibility, deterministic precedence, and a reversible read-path switch. |

## Identity model

### `runtime_conversations`

Stable identity for a provider conversation, independent of a particular worker
process:

- `conversation_id`: AgentHub UUID primary key.
- `space_id`: tenant boundary.
- `provider`: `codex`, `claude`, `kimi`, `opencode`, `acp`, `a2a`, or a registered
  future adapter.
- `provider_scope_ref`: non-null opaque account/profile scope; never a secret or
  direct PII. ADR-0001 defines safe `default` and legacy values.
- `provider_conversation_ref`: provider's stable thread/session identifier.
- `compat_session_id`: existing `agent_sessions.session_id` exposed to 1.0 clients.
- `active_generation`, `projection_revision`, `created_at`, `updated_at`.

Unique key: `(space_id, provider, provider_scope_ref,
provider_conversation_ref)`. Provider refs are normalized only by that provider's
adapter; cross-provider string equality never merges conversations.

### `runtime_instances`

Identity for one attach/start/restart/handoff generation:

- `runtime_id`: AgentHub UUID primary key.
- `conversation_id`, `space_id`, `worker_id`.
- `generation`: server-issued monotonic integer for the conversation.
- controlling `worker_id` plus a separately leased producer epoch.
- `provider_runtime_ref`: optional process/run identifier.
- `adapter_name`, `adapter_version`, `protocol_version`.
- `started_at`, `last_seen_at`, `ended_at`, `terminal_reason`.

Unique key: `(conversation_id, generation)`. A worker may not invent or reuse a
generation. A collector-process restart creates a new `producer_epoch`, not
necessarily a new runtime generation. A proven reattach may keep its generation;
terminal restart, accepted handoff, ownership change, or explicit fencing creates
the next generation. Events from an older generation remain auditable but cannot
change the active projection.

### `runtime_events`

- `server_event_id`: server-generated AgentHub row identity; `event_id` is the
  producer's opaque idempotency ID and carries no ordering semantics.
- `space_id`, `conversation_id`, `runtime_id`, `generation`.
- `producer_epoch`, `stream_id`, and `producer_seq`: the sequence is strictly
  increasing per runtime/producer epoch/stream and may restart only in a new epoch.
- `provider_event_id`: optional provider idempotency identifier.
- `event_type`: versioned name such as `runtime.started`, `runtime.heartbeat`,
  `execution.changed`, `attention.requested`, `permission.requested`,
  `timeline.item`, `capability.snapshot`, `runtime.exited`, or
  `discovery.observed`.
- `source`: `provider_structured`, `agenthub_control`, `provider_hook`,
  `transcript_tail`, `process_probe`, or `legacy_discovery`.
- `source_cursor`, `source_schema`, `payload_schema`, `payload`.
- `provider_at`, `observed_at`, server-owned `received_at` and `expires_at`.
- `idempotency_key`, `accepted`, and optional `rejection_reason`.

Required uniqueness is
`(runtime_id, producer_epoch, stream_id, producer_seq)` plus a scoped provider-event
or idempotency key when present. Payloads are size-bounded and schema-validated
before storage. Secrets and full environment/process command lines are forbidden.

### Projection, capability, cursor, and lease records

- `runtime_projections` stores active runtime/generation, revision, independent
  control/execution/attention/connectivity/health dimensions, and the winning event
  ID, source, observed time, and expiry for each field. Control intent is separate
  from observed provider execution.
- `runtime_capabilities` stores live capability keys, values, source event,
  confidence, observation time, and expiry. A stale capability becomes unknown;
  it does not silently fall back to a hard-coded promise.
- `runtime_stream_cursors` stores server sequence checkpoints and an optional
  opaque source-cursor digest. Detailed transcript file identity/path/offset/hash
  remains in the protected worker-local cursor store. The normal path starts at a
  bounded cursor and never rereads a full multi-gigabyte transcript. Historical
  rebuild is an explicit maintenance operation.
- `runtime_writer_leases` contains only the owner/generation/producer epoch, hashed
  writer token, revision, expiry, and revocation needed to fence event writers.
  Scheduling, budgets, agent selection, and concurrent orchestration remain P3.

## Ingestion protocol

1. Worker authenticates as today and advertises `runtime_events_v1` in its live
   capability snapshot.
2. Server issues or confirms `conversation_id`, `runtime_id`, `generation`, and a
   one-time writer lease token for the producer epoch.
3. Worker sends a bounded single-stream batch containing producer epoch,
   runtime/generation, first/last producer sequence, and schema-versioned events.
4. Server validates tenant and worker ownership, generation, schema, size,
   idempotency, and sequence continuity in one transaction.
5. Accepted events are inserted append-only and folded into the projection. The
   server increments `projection_revision` only when a projected field changes.
6. Response acknowledges the highest contiguous sequence and reports gaps,
   rejected event IDs, current generation, and whether a bounded resync is needed.
7. Worker retains a bounded durable outbox until acknowledgement. Retry is
   idempotent; reconnect does not reset its producer epoch/sequence or reread whole
   histories. A worker-process restart opens a new epoch and reattaches only when
   runtime continuity is proven.

Old workers continue using the existing discovered-session and timeline routes.
The server converts each legacy snapshot into `legacy_discovery` observations under
a synthetic compatibility runtime. These observations are lowest authority and
expire; they cannot overwrite a fresh structured event or a later generation.

## State dimensions and precedence

There is no single global `status`. Projection folds each field independently.
Before source precedence is evaluated, an event must pass tenant/worker identity,
active-generation, schema, and sequence checks.

| Field | High to low authority | Important invariant |
| --- | --- | --- |
| Control intent | authenticated human decision; server policy/lease action; orchestration request | Cancel/revoke intent never pretends that the provider has already stopped. Each command targets one generation and is idempotent. |
| Execution | structured provider event; confirmed AgentHub-managed process/job lifecycle for its own run; provider hook; transcript tail; process probe; legacy discovery | Only provider terminal evidence, confirmed process exit, or server fencing closes actual execution. A closed generation can resume only through a new server-issued generation. |
| Attention | unresolved server permission/user-input request; structured provider request; provider hook; transcript inference; legacy discovery | Read/dismiss changes notification acknowledgement, not execution state. Resolution closes only the matching request. |
| Connectivity | authenticated worker/runtime heartbeat or explicit exit; process probe; discovery observation | Expiry produces `unknown`/`offline`; an old worker boot cannot revive a new runtime. |
| Capability | structured live provider probe; worker capability snapshot; configured compatibility fallback | Expired evidence becomes unavailable/unknown and retains its provenance. |
| Timeline | structured provider event and revision; bounded transcript backfill; legacy replacement | Backfill may fill a gap but cannot replace a structured item without the same provider item ID and a newer revision. |

Within one field, apply this order:

1. reject tenant/worker mismatch and fence older generations;
2. enforce terminal and control-target invariants for the targeted generation;
3. compare field-specific source authority;
4. compare causal/provider sequence within the same source;
5. use observation then receipt time only as tie-breakers;
6. expire observations instead of manufacturing a newer state.

A lower-authority newer observation may fill an unknown or expired field, but may
not override fresh higher-authority evidence. A later-arriving higher-authority
event may correct a lower-authority projection when its provider sequence/causal
position is valid. Sequence gaps are visible health failures, not invitations to
apply later events out of order.

A cancellation request immediately changes the control dimension to
`cancel_requested`; execution stays `running` or `unknown` until the provider
acknowledges termination or the managed process exit is confirmed. This prevents
the UI and orchestrator from treating intent as runtime truth while still fencing
new work for that generation.

Proposed configurable starting TTLs for review are: structured running/attention
observations `90s`, hooks `60s`, transcript observations `120s`, process/discovery
observations two poll intervals, and capability snapshots `5m`. Explicit terminal
events do not expire within their generation. These values are defaults to test,
not fixed protocol constants.

## Compatibility and migration path

1. Add tables and endpoints without changing existing response fields.
2. Backfill one conversation per existing session with a synthetic generation `0`;
   preserve the outward `session_id` and tenant ownership.
3. Dual-write new projections into the existing `agent_sessions` compatibility
   fields behind a server feature flag. Do not dual-author: the Runtime Fabric fold
   is the single writer when enabled.
4. Run shadow comparison against current snapshot projection and publish mismatch
   metrics without changing clients.
5. Enable event-capable workers one provider/OS at a time; keep old workers on the
   compatibility adapter.
6. Let clients opt into new projection metadata only after capability negotiation.
7. Roll back by disabling event projection reads/writes to compatibility fields;
   retain append-only events for audit and replay.

The first implementation slice should use the Codex app-server adapter because it
already exposes structured RPC/events and permissions. It must prove duplicate,
out-of-order, reconnect, restart, generation fencing, permission lifecycle,
bounded transcript fallback, and old-worker coexistence before a second provider
is added.

## Review decisions required

ADR-0001 now gives a recommended resolution for each open question. Reviewers must
explicitly approve or change:

1. the non-null `provider_scope_ref` identity and conservative legacy scope;
2. separation of server-issued runtime generation from worker producer epoch,
   including reattach versus cross-worker handoff;
3. field-specific precedence, especially the boundary between AgentHub job intent
   and provider execution truth;
4. TTL defaults and the representation of expired/unknown state;
5. accepted-ledger-only storage, pending-gap behavior, and payload-free bounded
   rejection audit;
6. the compatibility dual-write duration and removal criteria;
7. the minimal writer-lease fields that fence P1 ingestion without implementing P3
   orchestration.

No Runtime Fabric product code or production migration should begin until these
decisions and the P0 migration/rollback gates are reviewed.

Review packet:

- [ADR-0001 recommended contract](./adr/0001-runtime-fabric-v1-contract.md)
- [P1 acceptance contract](./2026-08-12-p1-runtime-fabric-acceptance.md)
- [schema, concurrency, and security contract](./2026-08-12-p1-runtime-fabric-schema-security.md)
- [approval-gated implementation plan](../superpowers/plans/2026-08-12-runtime-fabric-p1.md)

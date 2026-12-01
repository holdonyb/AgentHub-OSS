# P1 Runtime Fabric Schema, Concurrency, and Security Contract

Status: approved P1 contract; implemented and locally verified; production migration not authorized

This document makes ADR-0001 concrete enough to review against AgentHub's current
SQLite-first implementation. It is normative for P1 implementation after approval.
It does not authorize migration of the populated, unversioned production database.

## Current constraints that shape the design

- AgentHub uses SQLAlchemy with SQLite WAL, `foreign_keys=ON`, a 30-second busy
  timeout, UTC-naive database timestamps, and parameter hiding.
- Production SQLite is 3.22.0. New SQL must avoid newer-only window/DDL features;
  partial indexes are available but must have dialect compilation tests.
- The current production tenant constraints differ from a fresh main database.
  New Runtime Fabric tables cannot safely depend on a composite foreign key into
  `agent_sessions` or `workers` until the P0 schema-adoption gate is complete.
- Worker bearer tokens are SHA-256 hashed and identify one worker/space. A Runtime
  Fabric writer lease is an additional generation-scoped capability, not a
  replacement for worker authentication.
- `SessionSnapshot` currently permits legacy naive timestamps. Runtime Fabric v1
  can require offset-bearing RFC 3339 because it is capability-negotiated.

## Additive table contract

All IDs are opaque strings using the existing `new_id(prefix)` convention unless
the producer supplies its own idempotency UUID. Every query and mutation filters by
`space_id` even when another ID is globally unique. New `space_id` columns are
non-null and reference `spaces.space_id`.

### `runtime_conversations`

| Column | Contract |
| --- | --- |
| `conversation_id` | `VARCHAR(64)` primary key, `cnv_*` |
| `space_id` | non-null tenant FK/index |
| `provider` | normalized lower-case `VARCHAR(32)` |
| `provider_scope_ref` | non-null opaque `VARCHAR(180)` |
| `provider_conversation_ref` | non-null opaque `VARCHAR(320)` |
| `compat_session_id` | non-null existing outward `VARCHAR(180)` |
| `active_generation` | non-negative integer, initially `0` |
| `projection_revision` | non-negative integer, initially `0` |
| `created_at`, `updated_at` | server-owned UTC timestamps |

Required uniqueness:

```text
(space_id, provider, provider_scope_ref, provider_conversation_ref)
(space_id, compat_session_id)
```

There is intentionally no database foreign key to `agent_sessions`. The service
verifies the space/session mapping, and the restored-production migration gate must
first reconcile legacy uniqueness. Runtime Fabric never rewrites a
`compat_session_id` during automatic backfill.

### `runtime_instances`

| Column | Contract |
| --- | --- |
| `runtime_id` | `VARCHAR(64)` primary key, `rtm_*` |
| `space_id`, `conversation_id` | non-null tenant/conversation identity |
| `generation` | positive server-issued integer |
| `owner_worker_id` | authenticated controlling worker ID |
| `provider_runtime_ref` | nullable opaque `VARCHAR(320)` |
| `adapter_name`, `adapter_version`, `protocol_version` | negotiated identity/version |
| `lifecycle_state` | `active`, `terminal`, or `fenced` |
| `started_at`, `last_seen_at`, `ended_at`, `fenced_at` | server UTC timestamps |
| `terminal_reason`, `fence_reason` | bounded code, not arbitrary logs |

Required constraints/indexes:

```text
UNIQUE (space_id, conversation_id, generation)
UNIQUE (space_id, conversation_id) WHERE lifecycle_state = 'active'
INDEX  (space_id, owner_worker_id, lifecycle_state, last_seen_at)
CHECK  (generation >= 1)
```

The partial unique active-runtime index is emitted explicitly for SQLite and
PostgreSQL. P1 tests compile both dialects and execute SQLite 3.22-compatible SQL.
Service-level optimistic compare-and-swap remains mandatory; a unique-index error
is handled as a concurrency result, never as a 500 response.

### `runtime_writer_leases`

| Column | Contract |
| --- | --- |
| `lease_id` | `VARCHAR(64)` primary key, `rwl_*` |
| `space_id`, `conversation_id`, `runtime_id`, `generation` | fenced target |
| `owner_worker_id`, `owner_producer_epoch` | authenticated producer |
| `lease_revision` | positive monotonic integer |
| `open_idempotency_key_hash` | SHA-256 of the client open key; permits response-loss replay without persisting the key |
| `token_hash` | unique SHA-256 of a high-entropy `generate_token("rwl")` value |
| `issued_at`, `renew_by`, `expires_at`, `revoked_at` | server UTC timestamps |
| `revocation_reason` | bounded stable code |

There is at most one non-revoked lease per runtime through a partial unique index.
Before rotation, the old lease is revoked in the same transaction. Expired leases
are explicitly revoked before a replacement is issued. Plaintext tokens appear
only in the open/reattach response and the redacted
`X-AgentHub-Runtime-Lease` request header.

### `runtime_events`

| Column | Contract |
| --- | --- |
| `runtime_event_id` | `VARCHAR(64)` primary key, server-generated `rte_*` |
| `producer_event_id` | producer opaque idempotency ID; no ordering semantics |
| `space_id`, `conversation_id`, `runtime_id`, `generation` | immutable identity |
| `producer_epoch`, `stream_id`, `producer_seq` | causal stream key and positive sequence |
| `provider_event_id` | optional provider idempotency/revision identity |
| `event_type`, `source`, `payload_schema` | server-registered names |
| `provider_at`, `observed_at` | optional normalized provenance timestamps |
| `received_at`, `expires_at` | server-owned authority timestamps |
| `payload_json`, `payload_sha256`, `payload_bytes` | validated bounded content and digest |
| `clock_skewed` | server-owned diagnostic when either provenance timestamp exceeds the configured skew bound |
| `fold_status` | `pending_gap`, `folded`, or `no_projection_change` |
| `projection_revision_applied` | nullable revision produced by this event |

Required uniqueness/indexes:

```text
UNIQUE (space_id, runtime_id, producer_epoch, stream_id, producer_seq)
UNIQUE (space_id, runtime_id, producer_event_id)
UNIQUE (space_id, conversation_id, provider_event_id) WHERE provider_event_id IS NOT NULL
INDEX  (space_id, conversation_id, received_at, runtime_event_id)
INDEX  (space_id, runtime_id, producer_epoch, stream_id, fold_status, producer_seq)
INDEX  (space_id, event_type, received_at)
CHECK  (producer_seq >= 1 AND payload_bytes >= 0)
```

`payload_json` is canonical compact JSON used to calculate `payload_sha256`.
Authentication tokens, lease tokens, environment maps, raw provider configuration,
and full process command lines are not legal schema fields. Timeline/message
content is user data and may itself be sensitive; it is access-controlled and
subject to tenant retention rather than mislabeled as secret-free.

An adapter may set `provider_event_id` only when it is stable and unique within the
provider conversation across reconnect/handoff generations. Otherwise it leaves it
unset or namespaces the provider's narrower identifier with its event domain. This
prevents a replayed provider item from being duplicated after a new runtime
generation without conflating unrelated provider-local IDs.

### `runtime_stream_cursors`

| Column | Contract |
| --- | --- |
| `cursor_id` | `VARCHAR(64)` primary key, `rsc_*` |
| `space_id`, `runtime_id`, `producer_epoch`, `stream_id` | unique stream identity |
| `acked_through`, `highest_seen` | non-negative sequence checkpoints |
| `pending_count`, `pending_bytes` | enforced gap bounds |
| `cursor_revision` | optimistic concurrency revision |
| `source_cursor_digest` | optional opaque digest, never a local absolute path |
| `created_at`, `updated_at` | server UTC timestamps |

Detailed transcript file identity, path, byte offset, and last-record hash remain in
the worker's protected local cursor store. The server needs only event sequence and
an optional opaque digest. This avoids leaking workstation paths through a relay or
backup while still detecting a producer that unexpectedly changes cursor lineage.
The table checks `acked_through <= highest_seen`, non-negative counters, and the
configured pending count/byte ceilings.

### `runtime_projections`

One row per conversation contains hot query fields rather than an unindexed JSON
blob:

- `space_id`, `conversation_id`, active `runtime_id`, `generation`, and `revision`;
- `control_state`, `execution_state`, `attention_kind`, `attention_ack`,
  `connectivity_state`, and `health_state`;
- winning event ID/source/observed time/valid-until for every field;
- optional current attention request ID;
- `next_expiry_at`, `created_at`, and `updated_at`.

Required indexes support Cockpit without a UI rewrite:

```text
(space_id, attention_kind, attention_ack, updated_at)
(space_id, execution_state, updated_at)
(space_id, connectivity_state, updated_at)
(next_expiry_at)
```

Projection-to-event winner IDs are deliberately not foreign keys. Retention may
compact an old payload after preserving identity, hash, provenance, and the winner
snapshot; a dangling relational reference must not block an approved compaction.

### `runtime_capabilities`

One row per `(space_id, runtime_id, generation, capability_key)` stores typed
`value_json`, `value_type`, `availability`, winning event/source, observed time,
valid-until, and update time. `availability` is `known`, `unavailable`, or
`unknown`; expiration cannot reuse an old configured promise.

Indexes support `(space_id, capability_key, availability, valid_until)` and runtime
lookup. Capability keys and value schemas come from the server registry rather than
arbitrary UI strings.

## Timestamp contract

- New v1 API provenance timestamps must include `Z` or an explicit numeric offset.
  Naive values receive `RUNTIME_TIMESTAMP_TIMEZONE_REQUIRED`.
- The server normalizes them to UTC-naive values for the current database convention
  and emits RFC 3339 UTC with `Z` in the API.
- Legacy snapshot timestamps continue to use the documented UTC-naive adapter.
- `received_at`, TTL, lease, revision, and ordering decisions use server time.
- Provider/worker time is provenance only. Values outside the configured skew bound
  are retained with a diagnostic flag but cannot extend authority.
- No cross-stream ordering is inferred from wall-clock timestamps. Producer
  sequence and validated provider revisions are the only causal order.

## Transaction and concurrency contract

Correctness cannot rely on PostgreSQL row locks because SQLite has no equivalent.
The common algorithm uses unique constraints plus optimistic revisions:

1. Authenticate the bearer worker and resolve its immutable `space_id`.
2. Hash and resolve the writer lease; validate space, worker, runtime, generation,
   producer epoch, revision, expiry, and revocation.
3. Validate HTTP/body size, envelope, registered adapter/source/schema, timestamps,
   and canonical payload before opening the mutation transaction where practical.
4. Load the stream cursor and projection revision. Insert each valid event using
   unique keys; classify conflicts as duplicate or conflicting reuse.
5. Advance only the contiguous sequence. Keep later valid events
   `pending_gap` within the configured count/byte limit.
6. Fold contiguous events through the pure reducer. Update the projection with
   `WHERE revision = :expected`; update cursor with the same CAS pattern.
7. Commit accepted events, cursor, projection, lease renewal, and bounded audit as
   one short transaction. On a CAS/unique race, reload and retry a bounded number
   of times; return a stable conflict/resync result after the limit.
8. Acknowledge only committed contiguous sequence numbers.

SQLite lock errors receive bounded jittered retry below the request timeout. No
transaction spans provider I/O, transcript reads, HTTP calls, or notification
delivery. PostgreSQL may add `SELECT FOR UPDATE` as an optimization, but tests must
prove the same observable results without it.

Opening a generation uses a compare-and-swap of
`runtime_conversations.active_generation` and the unique active-runtime index.
Only the winner may issue a writer lease. Losers reload the winning runtime and
return idempotent reattach or a stable fenced/conflict response.

## Trust boundaries

```text
User/client ── authenticated role/CSRF ──> AgentHub API/server/database
                                                ▲
                                                │ worker bearer + writer lease
Provider process/transcript ── adapter ──> Worker ── HTTPS/Tailscale/relay ──┘
```

- The server is the tenant and projection authority.
- A worker is trusted for its registered machine/provider access but is not trusted
  to choose tenant, generation, source rank, schema, or unlimited payload size.
- Structured provider RPC is stronger evidence than a transcript, but both remain
  untrusted content that must pass an adapter-specific schema.
- A public relay transports authenticated traffic. P1 does not claim end-to-end
  encrypted event payloads; TLS/Tailscale remains mandatory.
- A fully compromised authorized worker can fabricate observations and read local
  provider data. P1 limits blast radius to its space/lease/runtime and preserves
  audit evidence; it cannot make the compromised endpoint trustworthy.

## Threat and control matrix

| Threat | Required control | Required evidence |
| --- | --- | --- |
| Cross-tenant IDOR | derive space from bearer; filter every lookup/mutation by it; never trust request `space_id` | parameterized two-space API/service tests for every endpoint |
| Old writer overwrites handoff | server generation, hashed writer lease, producer epoch, CAS projection | stale generation/epoch/lease tests leave revision unchanged |
| Replay/ack loss | sequence and two idempotency keys; committed contiguous ack | retry after response loss creates no row/revision/notification duplicate |
| Source-rank spoof | source/schema granted by negotiated server adapter registry | transcript labeled structured is rejected before ledger insertion |
| Clock manipulation | TTL and lease use server time; strict timezone input; configured skew diagnostics | ±24-hour values preserve authority duration; ±48-hour values are retained and flagged |
| Token leakage | high-entropy token, SHA-256 at rest, custom header redaction, parameter hiding, no audit/body echo | log/audit/error snapshots contain no bearer/lease token |
| Payload/storage amplification | request/content-encoding policy, event/batch/gap/rate/disk bounds, canonical byte count | exact boundary, over-limit, retry, and sparse-large-file tests |
| Parser/injection abuse | versioned Pydantic envelopes with `extra="forbid"`; schema allowlists; UI escapes/sanitizes content | unknown fields/types fail closed; HTML/ANSI/terminal data never renders raw |
| Transcript path disclosure | detailed cursor stays worker-local; server receives digest only | API/DB/audit contain no home/workspace absolute cursor path |
| Permission confusion | request ID + runtime generation binding; separate acknowledgement/resolution | old-generation and wrong-request responses cannot resolve active permission |
| Timeline downgrade | provider item ID/revision plus field authority; legacy replacement is compatibility-only | structured item survives transcript and replacement snapshots |
| Compression/request smuggling | reject unsupported content encoding; enforce proxy and application body limits | direct and proxied over-limit/encoding tests agree |
| Audit flooding | rejection metadata only, keyed aggregation/rate limits, retention | repeated invalid batches remain bounded and diagnosable |
| Backup/retention exposure | same access controls as session data; encrypted transport; restrictive filesystem/backup permissions | restore rehearsal and access audit include new tables |

## Relay and future E2EE boundary

Runtime Fabric v1 requires HTTPS or Tailscale transport and keeps projection payloads
readable by the trusted AgentHub server. It must not advertise E2EE.

A future optional E2EE relay can keep an untrusted forwarding relay blind while the
self-hosted AgentHub server terminates space encryption. Routing metadata that may
remain visible must be documented: tenant routing handle, worker handle, ciphertext
length, timing, protocol version, and replay nonce. Encrypting payloads from the
server itself would prevent server-side projection, precedence, search, audit, and
orchestration and is a different architecture requiring a separate ADR.

P1 schemas reserve no fake `encrypted=true` field and make no downgrade promise.
Negotiation must fail closed when a future node requires E2EE but the peer cannot
provide it.

## Retention and compaction contract

P1 initially ships compaction disabled. Before any production enablement, record
storage growth and approve tenant-configurable policies. Recommended review
starting points are:

| Event class | Proposed minimum/default handling |
| --- | --- |
| control, permission, handoff, terminal, artifact links | retain for the tenant audit period; never compact while referenced by an active review/incident |
| timeline/message | follow session retention and preserve visible item identity/revision |
| superseded heartbeat/process/discovery | eligible after 7 days once no projection/gap references remain |
| superseded capability snapshots | eligible after 30 days once no projection references remain |
| payload-free rejection aggregation | 7 days by default |
| pending-gap event | retain until gap fill/resync; force explicit resync before bounded eviction |

Compaction is an audited transaction. It may remove/replace payload bytes only after
preserving event identity, type/schema, source, causal identity, timestamps,
payload hash, terminal/control/permission provenance, and every projection winner.
It must be restart-safe, tenant-bounded, batch-limited, and excluded from the first
P1 canary unless restore/replay equivalence is proven.

## Migration and rollout consequence

The proposed `0009_runtime_fabric_v1` migration is additive for fresh and properly
versioned databases. It is not sufficient evidence for current production because
that database is populated and unversioned. Required order remains:

1. WAL-consistent production snapshot;
2. isolated restore and integrity/schema fingerprint;
3. explicit legacy schema adoption through the P0 gate;
4. repeatable upgrade to the current pre-P1 head;
5. additive Runtime Fabric migration with feature disabled;
6. shadow-only ingestion, measured storage/query behavior, then canary;
7. behavior rollback proof before any canonical read enablement.

No new Runtime Fabric table, token, event, or migration has been applied to
production by this review work.

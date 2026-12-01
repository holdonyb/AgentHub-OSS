# P1 Runtime Fabric Acceptance Contract

Status: review packet; tests are specified but product implementation is not yet authorized

## Acceptance rule

P1 is accepted only when the event ledger is the proven authority for an enabled
runtime, old workers/clients remain functional, rollback returns reads to the 1.0
projection, and no test relies on production mutation or a full transcript scan.
A green narrow unit test cannot substitute for the mixed-version and failure tests.

## Evidence matrix

| Area | Required proof | Failure it prevents |
| --- | --- | --- |
| Conversation identity | tenant/provider/scope/ref uniqueness; `NULL` scope rejected; legacy scope deterministic; collisions fail closed | cross-account or cross-tenant conversation merge |
| Open/reattach | idempotent open; same proven runtime reattaches across a new producer epoch; uncertain continuity creates a new generation | collector restart inventing or reusing unsafe identity |
| Generation fencing | stale generation, old producer, wrong worker, revoked/expired lease cannot alter projection | old runtime overwriting a new handoff/restart |
| Idempotency | batch retry and provider-event duplicate return the same acknowledgement without a new event/revision | reconnect duplicates and notification replay |
| Ordering | gap is reported; later events remain pending; filling the gap folds once in causal order; pending limits force bounded resync | out-of-order state and unbounded memory/storage |
| Field precedence | table-driven tests cover every source pair for control, execution, attention, connectivity, capability, and timeline | hidden global last-writer-wins behavior |
| Cancel semantics | cancel intent changes control immediately; execution changes only on provider acknowledgement/confirmed exit/fence | presenting intent as runtime truth |
| Expiry | every non-terminal authority expires to `unknown` with a new projection revision; no false completion notification | permanently stale running/capability state |
| Permission lifecycle | request, duplicate request, seen, answer, provider resolution, timeout, and supersession affect only the matching request/generation | resolving the wrong approval or erasing execution |
| Timeline | structured item wins; transcript fills a gap; legacy replace cannot delete/overwrite structured data; local input metadata survives compatibility writes | transcript loss and replacement races |
| Bounded ingestion | 64 KiB event, 256 KiB batch, event count, pending-gap, text truncation, and invalid schema boundaries return stable results | oversized payload or multi-GB history ingestion |
| Durable outbox | network failure, server `5xx`, process crash, restart, acknowledgement loss, and duplicate retry preserve unsent data within the bound | silent event loss on disconnect/restart |
| Mixed versions | old worker/new server, new worker/old server, old client/new server, new client/old server, private/relay parity | forced lockstep upgrades |
| Shadow projection | recorded 1.0 snapshots replay through legacy adapter; mismatches are classified and do not change clients while shadow-only | unmeasured semantic drift |
| Rollback | feature flag stops canonical dual-write/read, old snapshot path remains usable, ledger rows remain auditable | irreversible behavioral rollout |
| Tenant/security | every ID lookup includes `space_id`; lease token is hashed at rest and redacted from logs/audit; payload schema rejects secrets | tenant leak or credential persistence |
| Time/source trust | expiry derives from server receipt time; worker clock skew is bounded; requested source is allowed only for the negotiated adapter/schema | future timestamps or forged source rank extending/overriding state |
| Migration | fresh and versioned local upgrade pass; exact restored production snapshot passes the separate schema-adoption rehearsal | destructive upgrade of the unversioned live database |
| Concurrency | two simultaneous opens/event batches resolve through unique constraints and revision CAS with one winning generation/projection | SQLite/PostgreSQL split-brain or lost update |
| Retention | compaction is disabled initially; later compaction preserves hashes, winners, audit-critical events, replay, and tenant bounds | unbounded growth or audit destruction |

## Required state-machine scenarios

Each scenario asserts the winning event ID/source, field value, validity, and
projection revision—not only the final legacy status.

1. Legacy discovery says `idle`; structured event says `running`; later legacy
   discovery still says `idle`. Execution remains `running` until structured
   evidence expires or a higher-valid causal event changes it.
2. Job is queued and then claimed. Control/job state advances, but execution remains
   `unknown` until the bound runtime confirms `running`.
3. User requests cancel while provider remains active. Control becomes
   `cancel_requested`; execution remains `running`; provider exit then closes the
   generation as `cancelled` or `terminated` with terminal provenance.
4. Permission request makes attention `permission/unseen`. Viewing changes only
   acknowledgement. Answering and provider resolution close the matching request;
   a stale permission from the old generation cannot reopen it.
5. Runtime generation 4 receives sequences 10 and 12. Ten folds, twelve stays
   pending, response reports missing 11. When 11 arrives, 11 then 12 fold once.
6. Generation 5 is opened after handoff. A validly signed retry from generation 4
   is fenced and only a payload-free rejection audit is retained.
7. Worker reconnects with the same producer epoch and replays an acknowledged
   batch. Response is duplicate and revision is unchanged.
8. Worker process restarts with a new producer epoch but proves the same provider
   runtime and holds a renewable lease. Generation stays constant and the new
   stream begins at sequence 1 without colliding with the old epoch.
9. The worker cannot prove provider runtime continuity after restart. Server fences
   the prior runtime and opens the next generation.
10. Structured timeline revision 3 exists. Transcript and legacy replacement
    contain an older form of the item. Neither overwrites revision 3; genuinely
    missing transcript items may be inserted as lower-authority backfill.
11. Running evidence expires after connectivity loss. Effective execution becomes
    `unknown`, projection revision advances, and completion notification is absent.
12. Event ingestion is disabled after shadow/canary. Existing clients and workers
    continue through 1.0 routes without deleting ledger or changing IDs.
13. Worker time is one day ahead and then one day behind. Server TTL/revision
    behavior is unchanged, provider timestamps remain provenance only, and no
    future-dated event becomes permanently authoritative.
14. A worker submits a valid schema while falsely labeling transcript data as
    `provider_structured`. Server rejects the ungranted source and stores only the
    bounded payload-free audit metadata.

## API contract tests

Test both `/api/internal/runtime/v1/*` and `/api/worker/runtime/v1/*` against the
same parameterized behavior:

- `open`: validation, tenant ownership, idempotency, reattach, new generation,
  handoff, lease issuance/renewal/revocation, redaction;
- `events`: empty/malformed batch, sequence envelope mismatch, unsupported schema,
  duplicate, provider duplicate, gap, gap fill, stale generation, wrong epoch,
  wrong worker, revoked/expired lease, limits, and retry headers;
- reads: projection revision/cursor, winning provenance, expiry, legacy mapping,
  and stable pagination under same-time updates;
- audit: rejection records contain hashes/metadata but never event payload or lease
  token.

Expected stable error codes include:

```text
RUNTIME_CONVERSATION_CONFLICT
RUNTIME_GENERATION_FENCED
RUNTIME_WRITER_MISMATCH
RUNTIME_LEASE_INVALID
RUNTIME_LEASE_EXPIRED
RUNTIME_SEQUENCE_INVALID
RUNTIME_SCHEMA_UNSUPPORTED
RUNTIME_EVENT_TOO_LARGE
RUNTIME_BATCH_TOO_LARGE
RUNTIME_RESYNC_REQUIRED
```

## Worker and adapter tests

- Server advertisement absent/disabled: do not call Runtime Fabric endpoints.
- Endpoint `404` or negotiated version rejection: stay on existing snapshot flow;
  do not repeatedly probe every polling cycle.
- Durable outbox survives process restart and removes only contiguous acknowledged
  events. Enforce disk/event bounds and surface degradation rather than silently
  dropping authoritative events.
- New producer epoch is persisted before its first event. Stream sequence and event
  IDs are monotonic/idempotent within the epoch.
- Codex app-server structured events are the first authoritative adapter. Transcript
  tail is explicitly lower authority and uses persisted file identity/offset/hash.
- Routine discovery/tailing instrumentation proves bounded reads and zero
  whole-file reads for a synthetic multi-gigabyte sparse transcript.
- Manual historical rebuild is a separate command/path, rate- and size-bounded,
  never invoked by normal polling.

## Mixed-version E2E matrix

| Server | Worker | Client | Required result |
| --- | --- | --- | --- |
| 1.1 with feature off | 1.0 | 1.0 | Behavior matches current 1.0 smoke. |
| 1.1 shadow | 1.0 | 1.0 | Legacy adapter writes shadow events; client response unchanged. |
| 1.1 shadow | 1.1 event-capable | 1.0 | Canonical/shadow comparison runs; old client remains on compatibility response. |
| 1.1 canary | 1.1 event-capable | 1.1 | New provenance/revision is visible; Session/Cockpit behavior remains stable. |
| 1.0 | 1.1 event-capable | 1.0/1.1 | Worker falls back; new client falls back; no event-endpoint retry storm. |
| 1.1 canary | mixed 1.0/1.1 workers | Web/WebView/RN/Desktop | Each session uses its negotiated authority; no cross-session or cross-worker contamination. |

WebView and React Native are separate artifacts in every mobile row. Windows and
macOS desktop packages are separate release evidence. Physical Android cold start,
timeline bottom-follow, notification, reconnect, and permission handling remain
mandatory before release claims.

## Performance and retention gates

Record baselines and enforce budgets before canary:

- event-ingest transaction latency at 1, 25, and 100 events;
- projection read latency with a production-scale session/event count;
- storage growth per 10,000 representative events;
- pending-gap and durable-outbox disk bounds;
- replay time for one large session and one full tenant;
- compaction/retention behavior that preserves terminal, permission, control,
  artifact, and audit provenance.

Retention may compact payloads only after the immutable event identity, schema,
source, timestamps, hash, projection winners, and required audit policy are
preserved. No retention job is enabled in production until restore/replay is tested.

## P1 release gate

P1 is implementation-complete only after:

1. ADR-0001 Decisions 1–7 are approved;
2. all unit/API/worker/mixed-version scenarios above have direct evidence;
3. shadow comparison has classified every mismatch on restored production data;
4. the P0 backup/migration/artifact/health/rollback gates are green for the candidate;
5. a canary demonstrates disconnect, worker restart, provider restart, permission,
   large-session bounded reads, and behavior rollback;
6. no P2 Work Graph or P3 scheduler behavior has leaked into the P1 lease scope.

Until then, the feature remains disabled by default and production is unchanged.

The exact table/index, timestamp, transaction, trust-boundary, relay, and retention
requirements are normative in the
[schema, concurrency, and security contract](./2026-08-12-p1-runtime-fabric-schema-security.md).

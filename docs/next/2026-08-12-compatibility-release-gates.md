# AgentHub Next Compatibility and Release Gates

Status: P0 normative gate definition

Applies to: every AgentHub Next migration and rollout after the P0 baseline

## Compatibility contract

| Consumer/data plane | 1.0.x contract to preserve | Allowed additive change | Breaking condition / required gate |
| --- | --- | --- | --- |
| REST API | Existing session, task, file, worker, permission, notification, auth, and health endpoints retain response meaning. | New fields, endpoints, capability negotiation, and server-owned projections. | Removing/renaming fields or changing status meaning requires an explicit versioned endpoint and old-client test. |
| Web client | Current Session, Cockpit, Workbench, Files, voice, auth, and notification flows remain usable. | Read new projection fields when advertised; fall back to 1.0 fields. | Runtime Fabric must not trigger an immediate UI rewrite. |
| Capacitor/WebView Android | Package `xin.ifix.agenthub` remains a separate compatibility artifact. | Additive API consumption and critical fixes. | It must not be replaced by or validated through the React Native artifact. |
| React Native/Expo | Package `dev.myagenthub.mobile`, engine/runtime flags, session/timeline behavior, and device ledger remain stable. | Capability-negotiated Runtime Fabric reads. | Prebuild/generated Gradle flags and final APK libraries must agree; physical cold start is mandatory. |
| Desktop | Runtime-configured self-host connection and existing Web surface remain available. | Additive Runtime Fabric and Work Graph UI after Web acceptance. | Windows/macOS packages require separate signing and real-package evidence. |
| CLI/MCP | Existing command and transport behavior remains available to old automation. | New versioned commands/resources with discovery. | Silent semantic changes to existing commands are prohibited. |
| Workers | Old workers may continue snapshot discovery, timeline sync, jobs, and workspace operations. | New workers advertise `runtime_events_v1` and use event batching/acknowledgement. | Server cannot require event ingestion until mixed-version tests and rollback are green. |
| Database | Existing rows and stable outward IDs remain valid. | New tables, nullable/additive columns, indexes built through rehearsed migrations. | Destructive rewrites, direct unverified `stamp head`, or irreversible constraint changes are prohibited. |
| Release assets | GitHub release, public downloads, manifests, and actual file hashes describe the same bytes. | New versioned assets and signed manifests. | Any byte/hash/version split blocks publication. |

## Backup gate

The gate is green only when all of the following evidence is attached to the
candidate release:

1. Record database path, size, WAL mode, SQLite version, schema fingerprint, row
   counts, current application/source/build versions, and free disk space.
2. Produce a fresh online SQLite backup using the SQLite backup API or an equivalent
   WAL-consistent mechanism. Copying only the main `.db` file while writes continue
   is not acceptable.
3. Hash the snapshot, store it outside the live data directory, and verify that the
   backup is readable without opening it for writes.
4. Restore into an isolated rehearsal environment and run `PRAGMA integrity_check`,
   schema inspection, row-count checks, and authenticated API smoke there.
5. Measure restore duration and confirm enough disk capacity for live DB + WAL +
   snapshot + migrated copy + rollback copy with an operational margin.
6. Retain the pre-migration application artifacts and configuration needed to run
   against the restored database.

The current production backup state is red: the newest observed full backup is
2026-07-23 and predates substantial database growth.

## Migration gate

Production is an existing unversioned database, not a clean Alembic database.
Therefore:

- Do not execute `alembic stamp`, `alembic upgrade`, DDL, or schema repair on the
  live database until the exact production snapshot has passed rehearsal.
- Build an explicit schema adoption migration. It must detect each legacy shape,
  fail closed on unknown shapes, create tenant indexes/constraints without losing
  rows, and write the Alembic version only after verification succeeds.
- Rehearse from the exact snapshot at least twice: once to validate the migration,
  once from a newly restored copy to prove repeatability.
- Compare pre/post table counts, foreign-key checks, uniqueness collisions,
  orphaned tenant references, task/session/file-transfer reads, and representative
  large-session queries.
- Prove rollback on the restored snapshot. If a migration is not transactionally
  reversible, rollback means restoring the complete snapshot and old binaries;
  this must be stated before approval.
- P1 schema additions must be additive. Existing `agent_sessions` remains the
  compatibility projection until mixed-version clients and workers are retired.

## Build and artifact gate

1. Build from an immutable clean main commit with Node 22 and recorded toolchain
   versions. No production working-tree build is allowed.
2. Run API, Web, WebView, React Native, Desktop, worker, client-core, schema, export,
   and version checks.
3. After every Expo prebuild, verify generated `newArchEnabled`/`hermesEnabled`
   against `apps/mobile-native/app.json`; inspect final APK libraries.
4. Generate and sign one manifest that covers every published byte. Verify GitHub
   release assets, public `/downloads`, worker auto-update paths, and in-product
   links against that manifest after upload.
5. Treat Windows signing, macOS signing/notarization, Android signing, and iOS
   provisioning as separate evidence dimensions.

The current public worker path is red because it serves bundle `7fbe224` while the
public checksum file and GitHub release describe bundle `613e62a`.

## Staged health gate

Rollout proceeds only through the following stages, with evidence retained at each
boundary:

1. **Offline rehearsal:** restored production snapshot, migrated schema, full test
   suite, integrity checks, and representative large-session performance.
2. **Shadow read:** new code reads copied or replicated evidence without controlling
   live workers; compare old/new projections and count disagreements.
3. **Canary server:** one compatible server instance with old workers and old/new
   clients; event ingestion is optional and can be disabled independently.
4. **Canary workers:** one worker per supported OS/provider, then mixed versions;
   verify duplicate, out-of-order, disconnect, restart, and generation handling.
5. **Client canary:** Web, WebView, React Native, Windows, and macOS are accepted as
   distinct artifacts; perform real-device cold-start, notification, timeline,
   file, permission, and reconnect checks where applicable.
6. **General rollout:** only after public download bytes, manifests, health,
   telemetry, and rollback artifacts agree.

Minimum health is not just `/healthz`. A stage is green only when:

- database integrity and schema version match the approved fingerprint;
- API error/latency and worker reconnect rates remain within the recorded baseline;
- no event-sequence gap, stale-generation fold, tenant-scope violation, duplicate
  permission, or notification replay is unexplained;
- old workers and clients complete their compatibility smoke;
- one content update produces at most one native bottom-follow action, background
  polling stays silent, and Android cold start matches the shipped engine/runtime;
- downloaded artifact hashes match the release manifest.

## Rollback gate

Every stage has two independent kill switches:

- **Behavior rollback:** disable new event ingestion/projection reads and return to
  the 1.0 snapshot projection while retaining append-only events for audit.
- **Release rollback:** restore the previous immutable server/worker/client assets
  and, if the schema is not backward-compatible, restore the complete database
  snapshot during an announced maintenance window.

Rollback is green only when its trigger, owner, command/runbook, expected duration,
data-loss window, and verification query are recorded and rehearsed. A new worker
must not perform a destructive local-state migration before server rollback is
proven. Event tables are additive and may remain after behavior rollback, but old
binaries must never depend on them.

Automatic rollback triggers include failed migration checks, artifact hash drift,
stale-generation state overriding the active runtime, tenant leakage, sustained
worker reconnect loops, Android launch failure, or inability of an old client to
complete the required compatibility smoke.

## Approval record

P0 defines these gates; it does not mark the production gates green. The first P1
implementation PR must link this document, identify which gates it exercises, and
show that it remains disabled or backward-compatible until staged acceptance.

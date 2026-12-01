# AgentHub Next P0 Truth Baseline

Status: accepted P0 evidence baseline; no production mutation authorized or performed

Observed: 2026-08-12 (Asia/Shanghai)

Source branch: `docs/next-p0-baseline-20260812` from `origin/main@1910ee6a06f8bdfd07512ce68038ef7c29e3c883`

## Scope and safety boundary

This report refreshes the repository, public-release, production checkout, service,
database, and download evidence required before AgentHub Next architecture work.
It is a truth snapshot, not a deployment record. Production access was read-only:
no service was restarted, no file was changed, and no SQL statement capable of
changing state was executed.

The user's main worktree remained on
`docs/native-live-follow-guardrails@86223d58fac0` with its three pre-existing
changes untouched. The research worktree remained read-only. All P0 changes are in
the isolated worktree named above.

## Evidence ledger

| ID | Evidence | Reproduction path |
| --- | --- | --- |
| E-P0-001 | `git fetch origin --prune` left `origin/main` at `1910ee6`; it is one documentation commit ahead of release commit `613e62a`. | `git rev-parse origin/main`; `git rev-list --left-right --count v1.0.10...origin/main` |
| E-P0-002 | Repository and all shipped package manifests on main report `1.0.10`; React Native Android reports version code `24`, iOS build `10`, Hermes, and the new architecture. | `npm run release:version:check`; inspect `apps/mobile-native/app.json` |
| E-P0-003 | Latest GitHub release is `v1.0.10`, published 2026-07-29, with Android, desktop, worker, and checksum assets. | `gh api repos/holdonyb/AgentHub-OSS/releases/latest` |
| E-P0-004 | Production checkout is `main@7fbe224ea163a`, nine commits behind `origin/main`, and tracked package versions are `1.0.3`. | Read-only SSH: `git -C /opt/agenthub status --short --branch`, `git rev-parse HEAD`, version-file reads |
| E-P0-005 | Production checkout has seven modified tracked Web/Android files. Its Web `dist` was built 2026-07-29, after the checkout commit and service start. | Read-only SSH: `git status --short`; file metadata under `/opt/agenthub/apps/web/dist` |
| E-P0-006 | API, nginx proxy, and worker services are active; direct, local-proxy, and public `/healthz` return `{"status":"ok"}`. | Read-only `systemctl status`; HTTP GET on the three health paths |
| E-P0-007 | Production SQLite is about 1.925 GB with an active WAL of about 178 MB. It has 24 expected tables but no `alembic_version` table. | SQLite URI `file:/var/lib/agenthub/agenthub.db?mode=ro`, `PRAGMA query_only=1`, schema-only queries |
| E-P0-008 | A fresh main database and production have the same table names but not the same constraints/indexes. Production lacks 11 tenant indexes and retains several pre-tenant global uniqueness constraints. | Compare read-only `sqlite_master`/`PRAGMA table_info`/`PRAGMA index_list` output with a disposable local `init_database` database |
| E-P0-009 | Latest full production database backup is dated 2026-07-23 and is smaller than the live database. The host had about 28.7 GB free during observation. | Read-only backup directory listing and filesystem capacity query |
| E-P0-010 | Public Android downloads and top-level `SHA256SUMS` match GitHub `v1.0.10`. | Download to a disposable local directory; compare byte counts and SHA-256 values |
| E-P0-011 | Public `/downloads/workers/*` is stale at bundle `7fbe224`, while GitHub `v1.0.10` publishes bundle `613e62a`; the public top-level checksum file describes the new files, not the worker files actually served. | Compare public and GitHub worker manifests and SHA-256 values |
| E-P0-012 | Local main regression completed under Node `20.9.0`: API `492 passed, 4 skipped`; Web `226 passed` plus production build; React Native `221 passed` plus typecheck; WebView `16 passed`; Desktop `34 passed` plus build; worker CLI/macOS assets `21 passed`; client core `7 passed`. | Commands in the verification section |

The research inputs were also pinned before use:

| Input | SHA-256 |
| --- | --- |
| Next-generation research report | `D6904D191184AA284F098FBE257BD2EE603C076FD98DF997937A358095E5B00C` |
| Capability matrix | `8335E0410304A8895A7C2513CCE7F3D3EB10B63C9C1F9CC6AB8E759FD5ECD00F` |
| Registry | `CC018CF3C1FC01D98040DE3114AAC23429CCBEBD545906D44F240B4FB08E2CE5` |

## Baseline finding

| Layer | Repository/release truth | Production truth | Finding |
| --- | --- | --- | --- |
| Git | `origin/main@1910ee6`; release tag commit `613e62a` | checkout `7fbe224`, nine commits behind, dirty | Production source is not a reproducible checkout of the current release. |
| Versions | all current package authorities `1.0.10` | checkout manifests `1.0.3` | Version provenance is split. |
| Web artifact | current main builds successfully | `dist` is newer than checkout/service and cannot be derived from clean production Git | Served artifact lineage must be recorded before any rollout. |
| Service health | main tests pass | basic health paths are green | Availability is proven; schema, version, and behavioral compatibility are not. |
| Database | Alembic head `0008_file_transfers` | no Alembic version marker; compatibility-evolved schema | Direct `stamp head` or `upgrade head` is unsafe. |
| Public Android | `v1.0.10` assets | public APK sizes/hashes match | Android distribution bytes are aligned, but physical-device acceptance is separate. |
| Worker updates | `v1.0.10` bundle `613e62a` | public worker directory serves `7fbe224` | Auto-update distribution is contradicted and is a release blocker. |
| Signing | packaging code supports signing when credentials exist | release page proves package publication only | Windows signing and macOS signing/notarization are not proven. |

## Database compatibility delta

Production contains the expected 24 logical tables but lacks tenant indexes for
`access_tokens`, `agent_permissions`, `agent_sessions`, `agent_timeline`, `events`,
`invites`, `jobs`, `memories`, `provider_snapshots`, `schedules`, and `workers`.
Additional consequential differences are:

- `agent_sessions.session_id` is globally unique in production; main expects a
  tenant-scoped unique key and indexes on `archived_at`, `last_activity_at`, and
  `space_id`.
- `workers.worker_id` is globally unique in production; main expects tenant scope.
- `memories` is unique on `(namespace, observation, source)` in production and on
  `(space_id, namespace, observation, source)` in a fresh main database.
- `provider_snapshots` is unique on `(worker_id, backend)` in production and on
  `(space_id, worker_id, backend)` in a fresh main database.
- `agent_timeline.updated_at` is nullable in production and non-nullable in a fresh
  main database.

The current Alembic bootstrap tests prove fresh and already-versioned upgrades.
They do not prove a safe upgrade of this populated, unversioned, compatibility-
evolved production database. That path is therefore closed until the snapshot
restore and migration rehearsal gates in
[`2026-08-12-compatibility-release-gates.md`](./2026-08-12-compatibility-release-gates.md)
are green.

## Local verification

All commands below passed in the isolated worktree:

```powershell
E:\Work\AgentHub-OSS\.venv\Scripts\python.exe -m pytest apps/api/tests -q
npm run release:version:check
npm run web:test
npm run web:build
npm run mobile:native:test
npm run mobile:native:typecheck
npm run mobile:test
npm run desktop:test
npm run desktop:build
npm run worker:cli:test
npm run client:core:test
```

The worktree install and JavaScript checks used Node `20.9.0`, below the repository
requirement of Node `>=22.12.0` and the React Native requirement of Node
`>=20.19.4`. Passing results are useful regression evidence, but a release gate
must rerun them on supported Node 22.

## P0 disposition

P0 establishes the evidence and gates needed to begin P1 design review. It does
not authorize production rollout. Before the first stateful Next migration:

1. create a fresh SQLite online backup and retain the matching WAL-aware snapshot;
2. restore that snapshot into an isolated rehearsal environment;
3. reconcile the unversioned production schema explicitly and prove row counts,
   tenant uniqueness, constraints, and application smoke after migration;
4. fix the public worker asset/checksum split;
5. capture immutable source, build, configuration, database, and health evidence;
6. use a staged rollout with the rollback boundaries defined in the release gates.

The capability decisions are in
[`2026-08-12-capability-ledger.md`](./2026-08-12-capability-ledger.md). The P1
architecture proposal is in
[`2026-08-12-p1-runtime-fabric-design.md`](./2026-08-12-p1-runtime-fabric-design.md).

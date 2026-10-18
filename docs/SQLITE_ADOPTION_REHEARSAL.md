# Existing SQLite adoption and release rehearsal

This procedure prepares evidence for the release gate. It does not authorize a
production cutover. No production database, application, or runtime has been
changed by adding these tools.

## Inspected baseline

The October 18 metadata capture identifies production source commit
`b1eb9f97eb916378a3e4c3ab5f8ea2c98f68e4b1`, 25 tables, no `alembic_version`,
and schema fingerprint
`8b53ffeaba974ec0cbd591c03514465ffdcab728b48a9ceeeec063e8a1fb7e52`.
The fingerprint hashes sorted `sqlite_master` records exactly as documented in
`scripts/sqlite_legacy_rehearsal.py`. The manifest contains DDL only.

The inspected API interpreter is Python 3.10.0 / SQLite 3.22.0. Prepare a separate
modern interpreter and venv; do not replace that interpreter or reuse the running
production venv. The rehearsal tools require Python 3.11+ / SQLite 3.35+ as an
explicit release-tool policy, not a claim that every product feature has that
exact minimum. Record and validate the interpreter actually used by the service.

Two missing parent keys are required before newer child foreign keys can work:
`workers(space_id, worker_id)` and `agent_sessions(space_id, session_id)`.
The old global unique indexes remain intact. Creating matching composite unique
indexes is additive and avoids rebuilding those populated tables.

The timeline still has `uq_agent_timeline_session_seq`. Migration 0018 rebuilds
that table to scope the sequence key by Space. This must be timed on the exact
snapshot, including the extra table/index/WAL space. The captured database was
about 2.44 GB with about 596 MB of WAL. Free disk must be measured again on both
the live database filesystem and the rehearsal filesystem.

## Separate runtime

Provision a verified, separately installed Python distribution, for example a
Python 3.12 standalone build compatible with the host's architecture and libc.
Retain its upstream URL, release identity, full archive SHA256, and license.
Do not run an unverified installer, alter system Python, or replace a live venv.
An interpreter file hash supplements the distribution verification; it does not
replace verification of its shared libraries.

Prepare a Linux wheelhouse for the candidate's `apps/api/requirements.txt` with a
reviewed JSON filename-to-SHA256 manifest. Then run on the host:

```sh
/usr/bin/python3 scripts/prepare-rehearsal-runtime.py \
  --python /opt/agenthub-runtimes/python312/bin/python3.12 \
  --python-sha256 APPROVED_INTERPRETER_SHA256 \
  --wheelhouse /opt/agenthub-release-inputs/wheels \
  --wheel-manifest /opt/agenthub-release-inputs/wheels.json \
  --output /opt/agenthub-rehearsals/runtime-CANDIDATE
```

This uses only supplied wheels, creates a new venv, runs `pip check`, checks real
SQLite foreign-key enforcement, and records the resolved dependency set. It does
not install a service or edit any production file. Actual provisioning and host
execution remain explicit operational steps.

## Snapshot and two independent migration runs

Keep the real snapshot on the same trusted server. Do not upload it, its `.env`,
credentials, private history, or transfer bodies to a developer machine or a cloud
test VM. Run the following only with authorized server access and the new runtime:

```sh
STAGE_PYTHON=/opt/agenthub-rehearsals/runtime-CANDIDATE/venv/bin/python
"$STAGE_PYTHON" scripts/sqlite_legacy_rehearsal.py snapshot \
  /var/lib/agenthub/agenthub.db --output /opt/agenthub-rehearsals/snapshot-CANDIDATE
"$STAGE_PYTHON" scripts/sqlite_legacy_rehearsal.py rehearse \
  /opt/agenthub-rehearsals/snapshot-CANDIDATE/snapshot.db \
  --sha256 RECORDED_SNAPSHOT_SHA256 \
  --output /opt/agenthub-rehearsals/migration-CANDIDATE
```

Output directories must not already exist. Snapshot uses SQLite's online backup
API through a read-only source connection, so committed WAL contents are included.
Rehearsal rejects open WAL inputs, a wrong snapshot hash, unknown schema, tenant
orphans, duplicate scoped identities, or insufficient disk. It never starts API,
background jobs, a Worker, or a model. No private row values are printed.

Each run starts with a fresh byte-identical copy. Within a transaction, adoption
checks the frozen legacy shape and data invariants, creates the two parent indexes,
then writes baseline `0008_file_transfers`. It upgrades that copy through the fixed
`0022_session_privacy` target, creates missing legacy ORM indexes, and seeds the
one-time personal ACL using the normal service. It compares every original column
inside SQLite and emits only changed/added row counts. It also verifies integrity,
foreign keys, scoped references, both output schema fingerprints, and an exact
rollback database copy. The original snapshot remains unchanged.

Each output retains its exact raw schema SHA256. Repeatability also compares a
strict structural SHA256 that sorts only independent table-level CHECK and FOREIGN
KEY declarations, whose output order can vary after Alembic batch reflection.
Column order, names, complete constraint expressions/actions, duplicate clauses,
UNIQUE/PRIMARY KEY order, ON CONFLICT clauses and table options remain significant.
The input legacy schema still requires its exact frozen raw fingerprint.

The output explicitly says
`schema_rehearsal_passed_pending_isolated_api_and_old_binary_rollback`.
Passing this tool does not prove an authenticated API or an application rollback.
The tool records dirty candidate state; a release still requires immutable clean
assets and matching validation evidence.

For a candidate delivered as a tar archive without `.git`, generate its source
manifest from the verified archive and pass it explicitly. Use the actual recorded
commit and dirty state; do not initialize a new Git repo or call an assembled tree
clean. Keep this manifest outside the extracted checkout:

```sh
"$STAGE_PYTHON" scripts/sqlite_legacy_rehearsal.py source-manifest \
  /opt/agenthub-rehearsal-20261018/candidate.tar.gz \
  --sha256 VERIFIED_CANDIDATE_ARCHIVE_SHA256 --commit RECORDED_SOURCE_COMMIT \
  --worktree-state dirty \
  --output /opt/agenthub-rehearsal-20261018/candidate-source.json
```

Add `--candidate-manifest /opt/agenthub-rehearsal-20261018/candidate-source.json`
to `rehearse`. Every listed file is checked against the extracted checkout and
unlisted executable/configuration files are rejected. Include the pinned legacy
schema JSON and `apps/api/alembic.ini` in the archive. Any changed helper requires
a newly hashed archive and manifest before the next rehearsal.

## Isolated current and old-artifact HTTP smoke

The inspected host has systemd 245 with `systemd-run --wait --pipe --property`.
It also has uv 0.10.4; if used to obtain managed Python, set an explicit
`UV_PYTHON_INSTALL_DIR` under the new rehearsal tree, record the downloaded
distribution and hash, and retain production's existing interpreter untouched.
Do not install the stage interpreter under `/root`: `ProtectHome=yes` hides it.

Export the exact old commit into a separate read-only checkout using `git archive`
and preserve its existing dependency environment separately, without `.env`,
`.runtime`, tokens, private data, or background service files. Invoke the copied
venv's Python directly; do not use pip scripts whose shebang still names the live
path. Record the actual Python/SQLite/dependency versions and verify that its base
interpreter and shared libraries are available outside the inaccessible paths.
The old-artifact smoke must use that old runtime, not the upgraded venv.

For this host, the preservation helper is pinned to the existing owned root
`/opt/agenthub-rehearsal-20261018`, the inspected live checkout `/opt/agenthub`,
and commit `b1eb9f97eb916378a3e4c3ab5f8ea2c98f68e4b1`:

```sh
/opt/agenthub-rehearsal-20261018/standalone/python/bin/python3.12 \
  /opt/agenthub-rehearsal-20261018/candidate/scripts/preserve-old-rehearsal-artifacts.py
```

It refuses a reused output, checks the live tracked tree remains clean, writes
`old-b1eb9f9/checkout` from `git archive`, and copies the venv to
`old-b1eb9f9/venv`. It verifies every copied regular file, preserves links into
`/usr/local`, and redirects only internal absolute venv links into the copied venv.
The copied interpreter is probed with `-I -B`: Python 3.10, `/usr/local` base prefix,
and no production checkout on `sys.path`. Its dependency versions and base Python
hash are recorded. Do not activate the copied venv or invoke copied pip shebangs;
call `old-b1eb9f9/venv/bin/python` directly for rollback smoke.

This preserves the API source and dependency environment needed for this smoke.
It does not claim an independent archive of `/usr/local` or of the site's built Web
assets. Both remain production release-backup requirements before a cutover.

Create a fresh, private output parent before each smoke. Run API and its loopback
HTTP probe in one network namespace; do not expose a port outside the unit:

```sh
install -d -m 700 /opt/agenthub-rehearsals/current-smoke-CANDIDATE
systemd-run --unit=agenthub-current-smoke-CANDIDATE --wait --pipe \
  --property=PrivateNetwork=yes \
  --property=ProtectSystem=strict \
  --property=ProtectHome=yes \
  --property=PrivateTmp=yes \
  --property=PrivateDevices=yes \
  --property=NoNewPrivileges=yes \
  --property=CapabilityBoundingSet= \
  --property=RestrictSUIDSGID=yes \
  --property=UMask=0077 \
  --property=RuntimeMaxSec=20min \
  --property=MemoryMax=2G \
  --property='InaccessiblePaths=/var/lib/agenthub /opt/agenthub' \
  --property='ReadWritePaths=/opt/agenthub-rehearsals/current-smoke-CANDIDATE' \
  --property='Environment=PYTHONDONTWRITEBYTECODE=1' \
  /opt/agenthub-rehearsals/runtime-CANDIDATE/venv/bin/python \
  /opt/agenthub-rehearsals/candidate/scripts/isolated-api-smoke.py \
  --checkout /opt/agenthub-rehearsals/candidate \
  --source-database /opt/agenthub-rehearsals/migration-CANDIDATE/round-1.db \
  --source-sha256 RECORDED_ROUND_1_SHA256 \
  --output-parent /opt/agenthub-rehearsals/current-smoke-CANDIDATE --kind current
```

Repeat with a new output parent/unit, `--kind rollback`, the preserved old runtime
and checkout, and `rollback-restored.db` with the original snapshot SHA256. The
smoke script comes from the candidate; it imports application code only from the
explicit checkout. It refuses to run unless its network namespace differs from
PID 1, its effective capabilities are empty, and production paths cannot be opened.
The source is opened read-only and backed up into a new writable copy. It changes
only that disposable copy's owner password to an ephemeral random value, then
checks real login, authenticated reads, session visibility, a bounded page from
the largest timeline, and legacy transfer expiration/authorization behavior.
Private HTTP responses, credentials, emails, paths, and exception details remain
inside the unit. Only codes/counts/timings are emitted. Diagnostic files stay in
the private output directory and must not be published as an artifact.

These commands are prepared, not executed by the preparation tools. Missing
isolation support is a hard stop; do not remove properties to get a green smoke.

## Capacity and exact-copy reclamation

Let B be the current sealed snapshot size, approximately 2.44 GB in the initial
capture. Keeping snapshot, both migration rounds, rollback restore and both smoke
DBs would consume roughly 6B (14.6 GB), before extra indexes, temporary rebuilds,
WAL, runtimes, wheels and production WAL growth. This is too close to the observed
16.9 GB free. Recheck `df -B1` before each phase; do not budget from the old reading.

Use this bounded sequence:

1. Preserve the old code/runtime and prepare the new runtime. Snapshot and migrate
   twice; retain both migration reports and the verified rollback restore.
2. After both rounds pass, reclaim only `round-2.db`. Retain the original snapshot,
   migrated `round-1.db`, `rollback-restored.db`, both logs, and the combined report.
3. Run current API smoke. After its successful unit exits, retain its result/log
   and reclaim only its `run/smoke.db`.
4. Run old-artifact rollback smoke from `rollback-restored.db`. After success,
   retain its result/log and reclaim only its `run/smoke.db`.

This retains about 3B of DB evidence between smoke runs, with only one extra B
smoke copy plus its WAL/rebuild margin at a time. The tool checks space before
snapshot, each migration copy, rollback restore and smoke. Snapshot backup also
checks a 512 MiB free-space floor while copying. A lack of room fails the stage;
it never triggers automatic pruning.

`reclaim-rehearsal-copy.py` defaults to a read-only plan. It accepts only an exact
verified redundant DB inside `/opt/agenthub-rehearsal-20261018`; there is no recursive
delete, directory removal, wildcard, or production path. Example names below must
match the actual owned directories:

```sh
"$STAGE_PYTHON" scripts/reclaim-rehearsal-copy.py round2 \
  /opt/agenthub-rehearsal-20261018/migration \
  --retained-source /opt/agenthub-rehearsal-20261018/snapshot/snapshot.db
# Review the exact path/hash/bytes, then repeat the same command with --execute.

"$STAGE_PYTHON" scripts/reclaim-rehearsal-copy.py smoke \
  /opt/agenthub-rehearsal-20261018/current-smoke/run \
  --retained-source /opt/agenthub-rehearsal-20261018/migration/round-1.db \
  --unit agenthub-current-smoke-CANDIDATE.service
# After verification, repeat with --execute. For rollback smoke use its own unit
# and rollback-restored.db as the retained source.
```

Round 2 requires both successful structural fingerprints and matching hashes for
the snapshot, round 1 and rollback copy. Smoke reclamation requires a passed report,
a stopped API, a sealed copy hash, the retained source hash, and an inactive
successful systemd unit (or a successful report after transient-unit collection).
Open WAL/SHM/journal files, changed hashes, missing evidence, symlinks and paths
outside the owned root are rejected. Every deletion leaves a separate receipt;
reports, logs, original snapshot, old artifacts and retained DBs stay in place.

## Remaining release gates

- Run the new API against a further disposable migrated copy with OS isolation:
  no production paths writable, no production Worker connectivity or outbound
  provider/notification access. Use explicit stage settings and separate transfer
  storage. A changed `file_transfer_dir` alone is insufficient because old transfer
  rows contain absolute `temp_path` values. Lifespan currently starts cleanup.
- Validate login, personal ACL grants, session/task/file-transfer metadata reads,
  large-session query latency, and mixed-version clients/Workers. Keep responses
  host-local; report only status, counts, and timing. Do not execute real queued
  jobs or model requests during a historical-data rehearsal.
- Launch the retained old application/runtime against the restored original copy
  under the same isolation. Verify authenticated reads and record restore/start
  duration. A byte-identical restored DB alone does not prove old binaries work.
- For cutover, drain or explicitly disposition pre-ACL queued/running work, stop
  all writes, and take a final consistent snapshot before migration. Historical
  jobs lack durable human delegation and are intentionally not auto-authorized.
  A final schema change requires repeating adoption validation. Record the owner,
  rollback trigger, exact old assets/config/runtime, and data-loss window.
- On rollback, stop all writers and restore the complete old DB, matching WAL/SHM
  state, and old immutable binaries/runtime together. Do not run old binaries on
  the migrated DB and assume compatibility. Retain failed-stage evidence.

Do not use the existing overlay `deploy-vm-safe.sh` unchanged for this release.
Its stage copies production environment/runtime material and starts API cleanup;
its pre-cutover snapshot precedes the write stop; its rollback restores code but
not the externally stored database. These gaps must be closed and rehearsed before
the final release approval described by `docs/next/2026-08-12-compatibility-release-gates.md`.

# P2B Cross-Worker Snapshot Primitives — Local Acceptance Evidence

Status: local primitives complete; automatic producer/orchestrator integration and production gates remain open

Evidence refreshed: 2026-09-01

Branch: `feature/agenthub-work-os-beta`

## Accepted scope

This checkpoint adds the default-off, hash-bound continuity primitives required for a
Work Step to move between Workers without treating a local path or a Session ID as its
identity:

- immutable `workspace-snapshot.v1` manifests containing one commit bundle, at most
  one patch bundle, and bounded untracked-file objects;
- canonical SHA-256 manifest identity, exact parser reconstruction, object set/digest/
  size verification, and portable fail-closed relative paths;
- additive `WorkspaceSnapshot` and `WorkspaceSnapshotReceipt` persistence in migration
  `0013_workspace_snapshots_v1`, with exact adoption checks and guarded downgrade;
- tenant/project/repository/Worker-scoped registration, pull planning, receiver
  acknowledgement, idempotent mutation receipts, and concurrent duplicate convergence;
- server-derived cross-Worker handoff gating: the receiving Worker must acknowledge
  the exact manifest digest before the handoff can be acknowledged;
- Worker client register/pull/download/ack methods and receiver restoration into a
  detached, clean Git worktree, with remote/base/head ancestry checks and rollback on
  every failed mutation.

The protocol rejects traversal, absolute and drive paths, NTFS alternate streams,
Windows reserved names (including superscript `COM¹–³` and `LPT¹–³` aliases), C0
control characters, case-insensitive path collisions, manifest/body disagreement,
unexpected objects, changed files, symlink escapes, dirty/ignored leftovers, unrelated
heads, wrong receivers, stale versions, and cross-Space or cross-project references.

## Deliberate boundary

This is a primitives checkpoint, not the completed automatic cross-Worker execution
loop. The next slice must still implement:

1. deterministic source-side commit bundle, patch bundle, and untracked object capture;
2. bounded server transfer allocation/upload for those objects;
3. Worker job handling that invokes capture/register on the producer and pull/restore/
   acknowledge on the receiver;
4. orchestration that creates the transfer only when assignment crosses Workers and
   grants the next Step Lease only after the accepted receipt.

Until that slice is accepted, callers can exercise the complete primitives explicitly,
but AgentHub must not claim automatic cross-Worker continuation.

## Review findings closed

Two independent review passes were performed on the complete snapshot-primitives diff.
All Critical and Important findings were corrected, including:

- binding registration and receipt acknowledgement to project, handoff source/receiver,
  repository identity, and the exact create-handoff mutation owner;
- exact canonical-manifest parsing rather than trusting duplicated object fields;
- serializing duplicate registration/acknowledgement on both SQLite and PostgreSQL;
- re-hashing transfer files at the server boundary and preventing client overwrite of
  an existing destination;
- requiring detached, clean worktrees, verifying every configured Git remote, checking
  patch-created collisions before apply, and rolling back after the first mutation;
- exact `0013` PK/FK/index/check adoption and parent-first PostgreSQL downgrade locking;
- rejecting Windows C0 controls and superscript device aliases in portable paths.

The real PostgreSQL gate also exposed a pre-existing Runtime open race: a concurrent
opener could observe a compatibility row after another transaction promoted it, yet
misclassify the now-canonical identity as a conflict. The service now lets the existing
generation/idempotency checks decide that race. The reproducer passed ten consecutive
runs before the complete PostgreSQL matrix was repeated.

## Verification record

- Snapshot/Workspace/Worker/Work Graph focused suite: `83 passed`
- Runtime Fabric focused regression after the PostgreSQL correction: `105 passed`
- Full API before the Runtime race correction: `1076 passed, 13 skipped`
- Final full API after every code correction: `1076 passed, 13 skipped`
- Disposable PostgreSQL 16.15 concurrency and real-migration matrix: `10 passed, 40 deselected`
- Concurrent Runtime open reproducer: 10 consecutive isolated passes
- Shared client core: `11 passed`
- Web: `226 passed`; production build passed
- React Native: `221 passed`; TypeScript typecheck passed
- Desktop: `34 passed`; TypeScript build passed
- Worker CLI/macOS asset flow: `21 passed`

The PostgreSQL server listened only on loopback using a disposable local data directory
and was stopped cleanly after validation. No production service, remote database,
deployment, public artifact, or original dirty checkout was changed. All V2 behavior
remains disabled by default.

## Remaining gates

1. Complete and independently accept the automatic producer/transfer/job/orchestrator
   slice described above.
2. Prove the resulting source-to-receiver flow through public Worker jobs without
   manually supplying a manifest or object path.
3. Re-run SQLite/PostgreSQL fault injection for Worker death, ACK loss, duplicate jobs,
   expired leases, and Server restart around every transfer boundary.
4. Take a fresh production snapshot and rehearse migration/restore before any canary.
5. Keep the fixed rollout order: local default-off, shadow, one Space, two design
   partners, ten teams, then Beta.

This checkpoint is safe to retain as additive, default-off infrastructure. It is not a
production-ready claim and does not authorize UI implementation; the Workbench audit
and exactly three visual directions remain the UI gate.

# P2B Automatic Snapshot Handoff — Local Acceptance

Date: 2026-09-01

## Accepted scope

- A cross-Worker `WorkHandoff` now fails closed unless the receiver Worker and the source `WorkspaceBinding`/`RepositoryRef` route are explicit and both Workers advertise `file_transfer_v2` and `workspace_snapshot_v1`.
- Creating that handoff enqueues an internal, source-bound `workspace_snapshot_prepare` job. The Worker captures the detached attempt worktree as a commit bundle, binary worktree patch, and non-ignored untracked objects; it creates hash-bound `FileRef` records, uploads deterministic transfer objects, and registers one immutable snapshot manifest.
- Registering the snapshot selects exactly one active receiver binding with the same project, repository fingerprint, and base commit, then enqueues `workspace_snapshot_apply` on that Worker.
- The receiver downloads only the manifest-bound objects, restores into its isolated binding, verifies the exact resulting state, records an immutable receipt, and acknowledges the handoff only when no provider/runtime selector still requires an Agent identity check.
- Producer allocation, upload, registration, receiver restore, snapshot receipt, and handoff receipt are replay-safe. Internal snapshot jobs receive at most five attempts; ordinary jobs retain their existing terminal-failure behavior.
- Snapshot transfers remain protected past the normal transfer TTL until the receiver apply job reaches a durable terminal state; failed terminal jobs then return to ordinary TTL cleanup instead of leaking storage. Producer replay, full pull, and per-object fresh-ticket pull renew objects only after checking their bytes against the declared size and SHA-256.
- Capture is serialized per local workspace across processes and rejects the result if `HEAD`, the tracked/index diff, the untracked set, or any untracked object changes while capture is in progress.

## Safety boundaries

- Snapshot job kinds are internal-only and cannot be scheduled through the public job schema.
- A local path is never used as cross-Worker repository identity.
- Missing/ambiguous receiver bindings, base mismatch, stale binding version, wrong Worker, unsupported capability, object drift, expired missing bytes, or digest mismatch all stop the handoff.
- Existing Workspace, Session, and legacy task paths remain unchanged behind the Work Graph feature gates.

## Verification

The final local checkpoint passed:

- focused snapshot, Worker, restart, and routing suite: `184 passed`;
- complete API suite: `1093 passed, 13 skipped`;
- PostgreSQL runtime/work-graph concurrency and migration selection: `10 passed, 40 deselected`;
- Web: `226 passed` and production build succeeded;
- shared client core: `11 passed`; Worker CLI: `21 passed`;
- React Native: `221 passed` and typecheck succeeded (one parallel resource-contention timeout was isolated, then the exact test and the serial full suite passed);
- Desktop: `34 passed` and TypeScript build succeeded;
- Python compilation and `git diff --check` succeeded.

The focused acceptance coverage includes capture drift, restore replay, allocation replay/renewal, pending-object retention through durable apply completion, terminal-failure cleanup, per-object fresh tickets, routing rejection, bounded explicit/orphan retry, Worker client/executor behavior, API isolation, and snapshot mutation concurrency. Independent review reported no remaining Critical or Important findings.

## Remaining P2B gate

The snapshot path provides durable workspace continuity, but the receiver's Agent/runtime assignment is intentionally not impersonated by the sidecar job. Step Lease scheduling must bind the receiving AgentProfile, Worker, runtime generation, and lease epoch before the handoff can become the full cross-Agent orchestration path.

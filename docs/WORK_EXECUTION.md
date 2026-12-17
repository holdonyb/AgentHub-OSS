# Fenced Work execution candidate

New Work execution plans use server-owned step, runtime-generation, attempt and
lease identities. This page describes the integration candidate; legacy jobs
and older installed Workers do not gain these guarantees just by upgrading the
server.

## Prepare and start

A user selects an existing session and requests workspace preparation. The
Worker checks its registered root, clean Git repository and repository identity,
then opens the canonical runtime using its existing publisher/outbox identity.
The server binds the observation to the same preparation job and runtime
generation. The request does not accept a client-supplied root or base commit.

Creating an execution plan does not execute it. An explicit bounded Run start
is required. Optional continuous dispatch advances dependency-ready steps only
for currently started Runs; it rechecks delegated user access, Agent grants,
runtime readiness, budgets and leases on each tick. It is disabled by default:

```env
AGENTHUB_ORCHESTRATION_V1_SCHEDULER_ENABLED=false
AGENTHUB_ORCHESTRATION_V1_SCHEDULER_INTERVAL_SECONDS=5
```

Enabling it also requires the Work Graph, orchestration and runtime features
needed by the prepared environment. The interval accepts 1–300 seconds. Grant
revocation and later reauthorization do not revive an old delegation; resuming
requires a new explicit version-checked user action.

## Worker compatibility and controls

The authenticated Worker heartbeat advertises these capabilities:

- `work_execution_workspace_controls_v1`
- `work_execution_cancellation_v1`
- `work_execution_lease_watchdog_v1`
- `work_execution_preparation_v1`
- `work_execution_process_containment_v1`

New strict plans require workspace controls, process cancellation, the local
lease watchdog and the new process-containment capability. Preparation also
requires its own capability. Candidate selection, preparation and job claim check live advertisements,
not only the provider name or Worker version string. Update the actual Worker
bundle before enabling strict execution. Keep Server and Worker release versions
aligned as described in [Worker package release](WORKER_PACKAGE_RELEASE.md).

| Provider | Read authority | Write authority |
| --- | --- | --- |
| Codex | `--sandbox read-only` | `--sandbox workspace-write` |
| Claude | `--permission-mode plan` | `--permission-mode acceptEdits` |

Codex strict jobs use approval mode `never`; both providers reject `yolo` and
unrecognized payload overrides. Strict jobs execute through the controlled CLI,
without falling back to an existing native owner bridge or interactive terminal.
OpenCode is not eligible for this strict mapping; compatible legacy plans retain
their previous behavior. Claude's permission mode is provider policy, not a
filesystem sandbox. Use dedicated OS identities or containers between trust
groups; an authority label cannot replace that boundary.

Strict execution requires an existing absolute workspace inside a registered
root. It re-resolves both paths and checks directory identity again immediately
before launch. A missing or retargeted directory fails execution. This reduces
path-change races; it is not an atomic directory-handle sandbox against hostile
concurrent filesystem changes.

### Linux process containment

Linux strict execution requires an explicitly delegated cgroup v2 directory:

```env
AGENTHUB_WORK_EXECUTION_CGROUP_ROOT=/sys/fs/cgroup/<delegated-worker-subtree>
```

The Worker must already run inside that subtree. Its identity needs permission
to create child cgroups and write the delegation's `cgroup.procs`. The runtime
checks the actual cgroup2 mount, including hybrid mounts such as
`/sys/fs/cgroup/unified`, domain-group semantics, pidfd support and a functioning
`cgroup.kill` interface. It does not configure mounts, controllers or systemd.
Missing delegation, older kernels without these interfaces, and unsupported
platforms such as macOS do not advertise strict capabilities. Ordinary legacy
session input remains available through its existing execution path.

For each invocation, a trusted Python launcher joins a unique cgroup before
executing any CLI code. An invocation-scoped guardian must become ready before
the CLI startup gate opens. Worker death closes a private lifetime pipe; the
guardian kills the exact launcher using a pidfd and then the cgroup. It exits
afterward, rather than remaining as an unsupervised daemon. Cancellation,
timeout and normal CLI exit also kill the cgroup and confirm it is empty.
This covers descendants that detach with `setsid`. A guardian failure withdraws
strict capability until Worker restart, cancels active local attempts and sends
an immediate heartbeat when the server is reachable.

Use a managed service with `KillMode=control-group` as an additional lifecycle
backstop. A cgroup is not a filesystem sandbox or a boundary against privileged
code, code with authority to move itself to another cgroup, or simultaneous
failure of both Worker and guardian. Separate OS identities/containers remain
necessary between hostile trust groups. After an abrupt Worker death, an empty
per-invocation cgroup may remain for operator cleanup. The implementation never
recursively deletes an operator's delegation.

## Lease loss, cancellation and evidence

Claim and heartbeat responses carry the exact attempt identity, lease version,
server time and expiry. The Worker uses a monotonic deadline derived from request
start and stops early enough to allow process teardown. Late, reordered or
mismatched renewals cannot extend another attempt or revive an expired one.
Renewal is also bounded by the Job timeout and current authorization. This lets
a strict Worker stop after lease loss even when it cannot reach the server.

Strict CLI execution owns a Windows Job Object or the Linux cgroup described
above. Cancellation is asynchronous:
a cancelled Hub Job alone is not proof that an offline legacy process has
stopped. Windows ownership is attached immediately after process creation; this
is not a claim of atomic OS sandboxing before the first child instruction.

A successful, current fenced model attempt can add its terminal report as
canonical evidence. A signed verification Job records the individual results
of a completed check, including failures. A rejected check blocks delivery. Output capture is bounded to 1 MiB of stdout and 64 KiB
of stderr. Cancelled, stale and wrong-scope callbacks cannot add successful
evidence; placeholder success text is not a report. Hash verification records
content integrity. For [automatic criteria](WORK_VERIFICATION.md) the server derives the
decision from the frozen checks and a validated Worker report. Human-only
criteria, submitting for review and final acceptance remain separate actions.

## Release acceptance

Run the cancellation, watchdog, continuous-dispatch, preparation and execution
delivery tests with the API/Worker suite. Then verify fresh real Codex and Claude
sessions in disposable Git workspaces, dependency order, unchanged read-only
files, canonical evidence, disconnection and actual process termination.
Synthetic test operators may exercise review endpoints for protocol coverage;
that does not replace product acceptance by a person.

The standalone `scripts/acceptance/linux-containment-probe.py` exercises
detached marker writers, normal exit, cancellation and Worker SIGKILL without
starting a model or connecting a Worker. See the acceptance README for its
explicit delegation requirements. Earlier cross-machine results do not validate
a later Worker capability generation until that candidate is rerun.

Acceptance entry points are in `scripts/acceptance`; keep their generated raw
provider diagnostics, outbox files and disposable databases outside published
source/bundles. Reports may contain
project content even when authentication tokens are absent. Review any excerpt
before sharing it; local log retention is not automatic redaction.

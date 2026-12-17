# Isolated acceptance scripts

Run Python scripts with the repository Python environment, from the repository root.
They are explicit acceptance entry points, not production services. Run model,
browser, API and build workloads serially on a constrained development host.

## Fresh real provider execution

```powershell
& ./.venv/Scripts/python.exe -u scripts/acceptance/real-agent-acceptance.py --provider codex --run-real-cli
& ./.venv/Scripts/python.exe -u scripts/acceptance/real-agent-acceptance.py --provider claude --run-real-cli
```

Add `--verify` to either command to schedule a third, model-free step for
`git_diff` and `sensitive_paths` in the same Run. It checks the Worker signature,
server-issued timeout, two automatic decisions, three artifacts, review and
the approved merge manifest. The fixture intentionally makes no commit.
Separate writer tests cover a changed HEAD and a moved main branch.
Use `--model <id>` to select an available model explicitly and check the
planner role on both claims and both execution records. No model is used
for the automatic Git checks. The optional `--ignore-codex-config` starts a
fresh read-only trial without user configuration on compatible Codex CLIs.
This flag still uses the existing login. It is scoped to the harness process.

The CLI defaults to PATH lookup. Use `--codex-exe` or `--claude-exe` to pin an
installed binary. `--codex-home` defaults to the current user's `~/.codex` and is
set only in this harness child process. The CLI reads its existing credentials;
the harness does not print or copy credential files. No model run starts without
`--run-real-cli`.

`--temp-root` defaults to `.runtime/acceptance` under the repository. A run
creates a fresh Git workspace, provider conversation and loopback API/SQLite
instance. It prepares the real Worker/runtime, starts a bounded two-step Run,
waits for continuous dispatch and canonical evidence, checks file hashes and
dependency order, then uses a synthetic operator to exercise verification and
acceptance endpoints. That last scripted action is protocol coverage, not a
substitute for human review in the product.

To resume after an API-side failure, pass both the original `--temp-root` and
`--resume-acceptance-dir`. Resume accepts only a direct child with this harness's
ownership record, matching provider, unchanged repository and marker hashes.
It reuses only the conversation created by that harness, opens a new API database
and preserves previous evidence. It cannot select an arbitrary existing session.

## CapsWriter HTTP protocol

```powershell
& ./.venv/Scripts/python.exe -u scripts/acceptance/capswriter-api-acceptance.py --candidate /path/to/independent/capswriter-candidate
```

Provide the independent candidate source directory explicitly. Optional
`--temp-root` selects storage for a fresh synthetic API database and workspace.
This exercises the real cookie HTTP adapter, CSRF, ACL, preview, confirmation,
exact retry, restart recovery, target invalidation, abandonment and revocation.
Only the semantic planner is stubbed. It does not start Tk, ASR, a microphone,
local speech, model inference or the installed CapsWriter service.

The candidate's `tests/test_agenthub_voice.py` and `tests/test_agenthub_speech.py`
can be run directly with the same Python executable. The speech tests use a fake
backend, so they do not play sound. Real microphone and physical confirmation/
speaker checks remain separate.

## Cross-machine workspace snapshots

`cross-machine-acceptance.py` creates separate original repositories and detached
linked worktrees on Windows and Linux. The Worker captures from the isolated
Windows worktree and restores into the isolated Linux worktree; acceptance checks
that both original checkouts remain unchanged. Snapshot capture intentionally
rejects a main checkout or a worktree attached to a branch. This harness does not
establish that an arbitrary existing primary workspace can be migrated directly.
Repository identity, commit ancestry, object hashes and receiver checks remain
part of the product path.

## Independent MCP SDK over HTTP

`mcp-sdk-probe.py` uses the pinned official MCP Python SDK, a real HTTP client
and a new client process. The browser harness supplies its OAuth access token,
endpoint, expected project IDs and mode through subprocess stdin only. Do not
put this input in command arguments, files or logs. The script accepts no CLI
arguments and emits only check results, counts and SDK/protocol versions.

In `authorized` mode it initializes, lists tools and calls
`agenthub_list_projects`, requiring exactly the consented project set. Optional
`deny_submit_project_id` attempts a synthetic submission for a project whose
consent omitted `task:submit_read`; the exact permission-denied response is
required. After revocation, `revoked` mode requires a real HTTP 401 Bearer
challenge during SDK initialization. A network failure or timeout cannot pass.
The rejection occurs before tool execution, which is recorded explicitly.

The probe supports HTTPS and loopback HTTP only, disables ambient proxy settings,
and suppresses exception text that could expose credentials or private content.
It exercises AgentHub's external MCP/OAuth protocol, not a configured ChatGPT
product connector. The integration browser script owns the surrounding login,
consent and revoke actions; run that workflow serially with other validation.

## Isolated Windows client unit/type checks

`client-compatibility.ps1` requires PowerShell 7, an explicit Node 22 binary
(22.12 or newer), and an existing compatible dependency checkout. Preparation
copies the current Git-visible working source, including untracked additions,
into a new owned temporary directory. It checks installed package versions
against this checkout's lock file and creates per-package junctions. All
workspace package aliases point to the copied source. Existing node links and
package installations are left untouched; no package download runs.

```powershell
./scripts/acceptance/client-compatibility.ps1 -DependencyRoot /path/to/installed-checkout -NodeExe /path/to/node22/node.exe -TempRoot /path/to/temp
# Use the new directory printed by preparation:
./scripts/acceptance/client-compatibility.ps1 -RunDirectory /path/to/temp/client-compat-<id> -Suite native-types
./scripts/acceptance/client-compatibility.ps1 -RunDirectory /path/to/temp/client-compat-<id> -Suite all
```

The second invocation is the explicit test phase. Available individual suites
are `native-node`, `native-jest`, `native-types`, `desktop-tests`, `desktop-types`,
`mobile-tests`, `client-tests` and `worker-tests`. `all` runs them sequentially and
stops at the first failure. Logs, Jest/Vite caches, Python bundle-test fixtures
and temporary files stay inside the owned directory. Native uses its separate
React 19 / TypeScript 6 dependencies; the other clients use their locked versions.
The Worker CLI suite includes local archive/updater fixture tests, with no
service installation. `-PythonExe` can override the source checkout's Python
environment for those tests.

Keep the dependency checkout unchanged during validation. A snapshot is fixed
at preparation time: prepare a fresh snapshot after source edits. The manifest
records source hashes, package targets and versions; it is local validation
metadata, not a portable dependency lock. Web's additional dependencies are
outside this check. This does not build or sign an APK, start Electron, or
validate a physical device. No cleanup command follows junctions automatically.

## Linux strict-process containment

`linux-containment-probe.py` uses only synthetic Python processes. It verifies
that a detached session child stops writing after cancellation, normal parent
exit and SIGKILL of the synthetic Worker. The last case also checks the
invocation guardian exits. Kernel cgroup state must become empty; `/proc` is
only a diagnostic, never the mechanism used to find or kill descendants.
It also checks that missing delegation refuses strict execution while the
ordinary executor can still run synthetic input.

Supply an exclusive, empty, already-created cgroup v2 directory with a working
`cgroup.kill` and pidfd support. The probe moves only itself into that directory;
it never creates mounts or changes service/controller settings. Use the
exported Worker virtual environment when passing `--source-root`; the ordinary
executor imports the normal Worker dependencies.

```sh
python scripts/acceptance/linux-containment-probe.py --run-synthetic-processes \
  --cgroup-root /sys/fs/cgroup/agenthub-probe-<id> --temp-root /path/to/disposable/temp
# A cross-machine export includes this probe at its root:
/path/to/export/venv/bin/python /path/to/export/linux-containment-probe.py \
  --source-root /path/to/export --run-synthetic-processes \
  --cgroup-root /sys/fs/cgroup/agenthub-probe-<id>
```

The cross-machine harness now requires `--remote-cgroup-root` for the Linux
Worker. Optional `--remote-sudo-worker` defaults to false. When selected, it
uses `sudo -n` only for the owned companion bootstrap: that process joins the
explicit cgroup, then drops UID/GID to the disposable source directory owner
before starting the Worker. The directory and its `cgroup.procs` must already
be delegated to that user. Other processes, services and Git ownership settings
are untouched. Use a separate exclusive cgroup for the probe and companion;
keep all original nine cross-machine checks enabled.

```powershell
python -u scripts/acceptance/cross-machine-acceptance.py --run-cross-machine `
  --ssh-config /path/to/dedicated/ssh_config `
  --remote-cgroup-root /sys/fs/cgroup/agenthub-cross-<id> --remote-sudo-worker
```

## Output and publication

Raw provider stdout/stderr, terminal reports, claims, evidence, runtime outbox
state and databases stay under the selected temporary root. They may contain
local account paths, provider/session identifiers, project text or diagnostic
details. They are not automatically scrubbed or approved for public release.
Keep `output/`, `.deps/` and `.runtime/` out of exports; review and minimize any
excerpt before sharing it. This repository has no Python dependency lock file:
record the resolved environment when building a release. MCP itself is pinned
to `1.30.0` in the API requirements.

The other scripts here cover independent browser and physical cross-machine
flows. Their presence is not evidence that a particular device, deployed HTTPS
endpoint, external product connector or production rollback has passed.

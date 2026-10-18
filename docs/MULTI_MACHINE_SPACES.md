# Accounts, spaces, and remote machines

AgentHub separates the machine displaying the console from the machine running an agent. Open the console on machine A, select a space and a worker on machine B, then work inside a registered directory on B. The worker connects outbound to the server; the console does not mount B's disk.

## Personal and team setup

1. Sign in through a browser or Electron. Open the space menu beside AgentHub and create a personal or team space.
2. In that space, use Add Worker to issue an enrollment token. Install the worker on the target machine with a narrow set of workspace roots. Each enrollment belongs to the selected space.
3. Select that worker and directory in Files, or select its session to send work. The backend and worker both check file targets against registered roots.
4. A space admin can create a member invitation from the console. Open the invitation link, enter the invited email, and use the existing account password or set a password for a new account. An existing account joins without changing its password or roles in other spaces.
5. Switch spaces from the top bar. Switching reloads the page and clears its active views; save drafts first. A denied or removed space never silently falls back while showing its old content.

The same user can belong to several spaces with different roles. Browser login cookies are shared across tabs, while the selected space is per tab. Use separate browser profiles or private windows to log into different users simultaneously.

Electron's main console and floating Island are separate windows. Space selection is window-local; check the space name shown in each window before acting. Changing the main console does not switch an already-open Island.

The new selector is for browser/Electron. Existing Android WebView notification services and React Native clients require separate multi-space work; the legacy Android bridge remains on its default space. Signed-device validation remains a release step.

## What a space grants

| Role | Access inside the selected space |
| --- | --- |
| viewer | Shared session and operational metadata |
| operator | Session input, permitted approvals, and file operations on registered roots |
| admin | Operator access plus invitations and worker management |
| owner | Administrative ownership; only an owner may invite another owner |

All operators in one space currently share access to its workers. Machine- and project-specific grants are not yet implemented. Use separate spaces for separate trust groups. “Personal” is a space label and initial single-member setup; inviting someone grants that person access according to their space role.

Worker credentials and model-provider accounts are separate from AgentHub user accounts. A runtime uses its target machine's local login/profile. If one physical machine serves different trust groups, isolate worker state and runtime credentials with separate OS accounts or containers. A second worker token alone does not isolate processes or files.

Do not enroll the same runtime history into two spaces. The current timeline uniqueness key does not include the space; duplicating history across enrollments needs a schema migration and compatibility testing first.

## Files, voice, and privacy

- File jobs require an explicit target worker and registered root. The server checks creation and claim; an updated worker also checks its own configuration before execution. A role revoked before claim prevents the queued file operation.
- Legacy file bodies are visible only to their creator through an operator detail request. Lists, synchronization responses, schedules and shared file errors expose metadata. Expired bodies are pruned by the background cleanup worker.
- Transfer content is bound to the creator, space, worker and expiry. Download tickets are short-lived bearer capabilities; possession allows download until expiry, but removal, role downgrade, account disablement or space archival now blocks their use.
- Voice assistant actions are limited to the selected session. Only bounded conversational text and that session's visible permission choices go to the configured planner. Dictation still uses the configured ASR provider. Neither mode promises end-to-end encryption.
- Registered file roots constrain file operations. They do not sandbox an agent process running under a powerful OS account. Use OS isolation when untrusted members can issue agent prompts.
- Plain compatibility PATs inherit the current membership role in one space. Nonempty scopes are rejected until delegated scope enforcement is implemented. Server sessions expire after 14 days; revocation still applies immediately.

See [Security Model](SECURITY.md) for storage, transfer, reverse-proxy and deployment limits. The ASGI server must trust only the actual reverse proxy for forwarded client addresses; application rate limits do not trust arbitrary `X-Forwarded-For` headers.

## Release validation

Use two test users, two spaces and two workers. Verify cross-space access denial, membership removal across a server restart, a stale queued file write after revocation, download-ticket revocation, and preview/download in a non-default space. Then validate Windows-to-Linux/macOS operations on real machines, including offline recovery and conflicting file edits. Unit tests alone do not establish those device results.

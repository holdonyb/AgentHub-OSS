# AgentHub Security Model

AgentHub is designed as a private control plane that may have a public Web/API entry through frpc, but should still be operated as Tailscale-first infrastructure.

## Roles

| Role | Permissions |
| --- | --- |
| `viewer` | Read sessions, jobs, events, memory, and worker status |
| `operator` | Viewer permissions plus session input, permission responses, allowed job creation, and memory writes |
| `admin` | Operator permissions plus worker management and invites |
| `owner` | Admin permissions plus owner bootstrap, user/token control, and dangerous operations |
| worker token | Worker APIs only: private `/api/internal/*` or public relay `/api/worker/*`, always bound to one `space_id + worker_id` |

## Auth

- First startup uses `AGENTHUB_BOOTSTRAP_TOKEN` to create the first `owner`.
- Passwords are stored with Argon2id via `argon2-cffi`.
- Web sessions use `agenthub_session`, an httpOnly cookie.
- Cookie-auth mutations require `X-CSRF-Token`, matching the session's stored token hash.
- Personal access tokens are returned once and stored only as SHA-256 hashes.
- Worker tokens are stored only as hashes and are bound to `space_id + worker_id`.
- Public relay enrollment tokens are stored only as hashes, expire, and are scoped to one `space_id`.
- API secrets are encrypted at rest with `AGENTHUB_SECRET_ENCRYPTION_KEY`; Web clients receive metadata only, and workers can resolve only explicitly referenced secret names for their own space.

## Public Exposure Rules

frpc may expose only the reverse-proxied HTTPS Web/API entry.

Do not expose:

- SQLite/PostgreSQL ports
- worker internal-only ports
- legacy worker registration or heartbeat endpoints on public HTTPS
- SSH/RDP
- direct Uvicorn without HTTPS reverse proxy

The reverse proxy must set:

- HTTPS only
- HSTS
- request body size limits
- rate limits for login, token, and job paths
- forwarded headers
- access logs

## Remote Workspace File Security

Remote Workspace file access remains an operator action scoped to the active space, selected worker, and one of that worker's registered workspace roots. Both dedicated workspace routes and generic file jobs validate the registered root. The server rechecks the root and the creator's current operator authority when a worker claims a queued file job, and the worker independently checks its local root configuration before execution. Workers resolve the requested relative path under that root and reject traversal and symlink escape. Streamed transfers are additionally bound to their worker and expiry and are carried over the worker's existing outbound authenticated HTTPS channel; no SSH service or direct client-to-worker connection is introduced. Transfer jobs must originate from the managed transfer endpoints rather than generic jobs or schedules.

### Temporary bodies and low-cache behavior

- Transfer metadata, hashes, sizes, and audit state are stored in the database. File bodies are staged under `AGENTHUB_FILE_TRANSFER_DIR`, not in the transfer row.
- Upload body acceptance is single-use. The API atomically claims the transfer before accepting bytes, so replay and concurrent writers receive a conflict. Download bodies remain repeatable and range-capable until expiry for media playback and worker retries, while retaining actor, space, and worker binding on every request.
- User content responses set `Cache-Control: private, no-store` and `X-Content-Type-Options: nosniff`. Proxies and clients must not add persistent caching for these routes.
- Active document formats such as HTML, SVG, and XML are forced to download and receive a restrictive CSP sandbox instead of being rendered inline under the AgentHub origin.
- Ranged responses set `Content-Encoding: identity` so intermediaries cannot transform bytes and invalidate the authorized Range boundaries.
- Transfer responses include the stored complete-body SHA-256 digest. Workers verify the digest before replacing a workspace file and remove the downloaded temporary file on mismatch.
- Transfer expiry is enforced on access. A background maintenance pass removes expired bodies even on idle installations, while new-transfer requests also perform scoped cleanup. TTL remains an authorization lifetime and cleanup target, not a secure-erase deadline.
- Legacy file-job bodies are visible only to their creating user through the operator detail API. Shared job summaries, session sync, schedules, and file audit events expose metadata without file bodies or raw file errors. Another operator must make their own authorized file request to retrieve content.
- Legacy file jobs may contain bounded `text` or `data_base64` fields until `AGENTHUB_LEGACY_FILE_JOB_BODY_TTL_SECONDS` elapses. Background maintenance and job-list/detail requests prune these fields, including nested bodies, unstructured file results, and raw file errors. This is a retention target, not a secure-erase guarantee for database pages or backups.
- Native download tickets are short-lived bearer capabilities. A valid ticket can be used without cookies until its expiry; every use rechecks that its issuer is active, retains at least operator membership, and belongs to an unarchived space. Removing that authority invalidates outstanding tickets. Keep ticket URLs out of logs and third-party requests.
- The Web legacy binary fallback refuses responses larger than 16 MiB before materializing the body. This is defense in depth for rolling upgrades, not a replacement for worker/API limits.
- Treat both the transfer directory and the database as sensitive storage. Restrict filesystem access, exclude the transfer directory from static serving and backups where practical, and size reverse-proxy limits consistently with `AGENTHUB_MAX_FILE_TRANSFER_BYTES`.

### Protected-file reveal policy

Protected files such as `.env` variants, credential files, and private keys are denied by default. Reading or downloading one requires an explicit reveal confirmation for that request. The reveal is authorized as an operator action and audited without persisting the file body in events or the session timeline; a previous reveal does not make later requests implicitly readable.

The current built-in policy covers `.env` and `.env.*`, common credential filenames, SSH private-key filenames, kubeconfig, and `.key`, `.p12`, `.pem`, and `.pfx` suffixes. Web and WebView clients show a per-request confirmation, the API propagates only the reveal boolean, and the worker independently enforces the same built-in policy. Operator-configurable sensitive globs are a later hardening option rather than part of the current release contract.

## Threat Controls

| Threat | Control |
| --- | --- |
| Public login brute force | rate limit, audit events |
| Stolen user token | hash at rest, revoke API, audit |
| Stolen worker token | worker-only scope, worker_id binding |
| Leaked API secret | encrypted storage, metadata-only Web API, worker-scoped resolve endpoint |
| Cross-tenant worker access | worker token bound to `space_id + worker_id`, all resource queries filtered by active space |
| CSRF on Web actions | SameSite cookie plus CSRF header |
| XSS in transcript | React text rendering, no raw HTML |
| Prompt/job injection | no arbitrary shell job, white-listed job kinds |
| Worker impersonation | per-worker token plus space-scoped enrollment token |
| Permission spoofing | permission request/resolve endpoints require worker token and worker/session binding |
| Replay completion | job must be `running` and worker-bound |
| Offline worker routing | offline worker claim returns no job |
| frpc overexposure | reverse proxy only, documented allowlist |

## Android APK

The Android APK is a thin WebView wrapper around a configurable AgentHub console URL.
It must not embed API keys, worker tokens, bootstrap tokens, or user credentials.

The APK can be hosted publicly because it contains only the console URL, but it should be treated as a convenience build:

- access is still controlled by AgentHub login
- publish a SHA-256 checksum when sharing the file
- point it at your own server URL before shipping a preconfigured build, or let users enter the URL on first launch
- keep one stable AgentHub upload key so Android can upgrade the app without uninstalling
- keep `.jks`, `.keystore`, and signing passwords out of git; use local environment variables or GitHub Actions secrets
- rotate the owner password if it is ever shared outside the trusted admin channel

## Current Limits

- Rate limiting is in-memory. Use proxy-level rate limits in production.
- SQLite is the default. Use PostgreSQL before multi-user or high-concurrency operation.
- Transcript storage is not end-to-end encrypted.
- Fine-grained per-project ACL is not implemented.
- Sensitive-file rules are built in. Installations that require organization-specific patterns must keep those workspaces out of scope until configurable sensitive globs are added.
- Transfer bodies and expired legacy inline file-job bodies are removed by periodic server maintenance and request-time cleanup. Stopping maintenance can delay removal; database pages and backups require separate retention controls.
- Space roles apply to every worker in that space. An operator's agent runtime may access anything available to its operating-system account; registered file-browser roots do not sandbox arbitrary agent execution. Use separate spaces, worker identities, and operating-system accounts for mutually untrusted users until per-machine/project authorization is implemented.
- Public relay is still polling-first. Long-lived relay transport is a later step.

# External MCP candidate

This integration adds a project-scoped MCP endpoint. It is an opt-in candidate;
its presence in the source tree does not mean a public deployment or a ChatGPT
connection has been configured.

## Enable an isolated deployment

Install the API dependencies from `apps/api/requirements.txt`. The transport uses
the official Python SDK pinned to `mcp==1.30.0`, including its Streamable HTTP
implementation and supported protocol versions through `2025-11-25`. This is a
tested version pin, not a claim to track the newest SDK major release. Python
dependencies do not currently have a repository lock file; `package-lock.json`
locks the JavaScript packages only. Resolve and record the deployed Python
environment separately. Workers do not require the MCP SDK.

After backing up and migrating the database with the normal Alembic upgrade
procedure, configure these settings for the candidate deployment:

```env
AGENTHUB_WORK_GRAPH_V2_API_ENABLED=true
AGENTHUB_WORK_GRAPH_V2_CANONICAL_WRITES_ENABLED=true
AGENTHUB_ORCHESTRATION_V1_API_ENABLED=true
AGENTHUB_ORCHESTRATION_V1_WRITES_ENABLED=true
AGENTHUB_RUNTIME_FABRIC_ENABLED=true
AGENTHUB_EXTERNAL_MCP_ENABLED=true
AGENTHUB_EXTERNAL_PUBLIC_BASE_URL=https://agenthub.example.com
```

MCP is disabled by default. The public base URL must be the fixed HTTPS origin,
without credentials, a path, query or fragment; exact loopback HTTP is allowed
for isolated tests. Configure the reverse proxy for this origin and preserve
the Host and Authorization headers. The SDK also validates Host and Origin.
Do not log Authorization headers, OAuth codes, callback query strings, tokens,
tool request bodies or returned reports.

The transport endpoint is exactly `/mcp`. Discovery is available at
`/.well-known/oauth-protected-resource` and
`/.well-known/oauth-authorization-server`. The token audience/resource is the
configured origin followed by `/mcp`; a user PAT or Worker token cannot replace
this OAuth credential.

## Connect and consent

An owner or administrator registers a public OAuth client with exact callback
URIs and an action ceiling. Client registration has an explicit `request_key`
for safe retries; repeating a revoked registration never revives it. There is
no unauthenticated dynamic client registration endpoint.

The client uses authorization code flow with S256 PKCE. Login returns to the
same authorization request. Consent displays the client, Space, callback host,
projects and actions, with no projects selected by default. The user must
explicitly confirm; opening the authorization page does not grant access.

OAuth scopes are `agenthub:connect` and optional `offline_access`. Project
permissions are a separate intersection of the client ceiling, user consent
and current AgentHub resource access. Access tokens expire after ten minutes;
refresh tokens rotate, and replaying a consumed refresh token revokes its family.
Current grants/families have a thirty-day lifetime. Users can revoke their own
connections; administrators can revoke a client. Revocation and grant versions
are checked again for result reads, Worker claim, renewal and completion.

## Tools and execution limits

| Tool | Authorized behavior |
| --- | --- |
| `agenthub_list_projects` | Lists only consented projects and permitted actions. |
| `agenthub_submit_task` | Creates one canonical Work task and one read-only step, explicitly starts it with at most one attempt and 1,000 cost units, and dispatches it transactionally. Requires both `task:submit_read` and `task:read`. |
| `agenthub_get_operation` | Reads this client/user connection's operation and at most 32 KiB of its latest report; current permissions and the original delegation must remain valid. |

Submit retries must preserve the same `request_key` and body. A key reused for
a different body is rejected. A project must have exactly one active prepared
workspace, a live compatible Worker and an eligible Agent profile/grant. If it
cannot dispatch, the transaction fails without leaving a draft task. The caller
cannot choose an arbitrary machine, Space, filesystem root, command, environment
or provider-control override. Rebinding the project invalidates earlier consent.

Direct file tools, arbitrary commands, write delegation and an MCP cancellation
tool are not exposed in this candidate. Read-only controls are the provider
controls described in [Work execution](WORK_EXECUTION.md), not an independent OS
security boundary. Worker completion adds evidence; a person still verifies
criteria, submits delivery and accepts it in AgentHub.

## Acceptance boundary

The integration has official SDK client/transport and OAuth tests using isolated
data. Their results do not establish a connection from a deployed external
product. The release gate also includes an independent HTTP login, PKCE consent,
tool invocation and revocation exercise, followed by the intended external
product against the approved HTTPS deployment. A ChatGPT product connection is
still unverified until that deployment and real consent flow are exercised.

Relevant suites are `test_external_mcp.py`, `test_external_mcp_migration.py` and
the resource-access/Work execution suites in `apps/api/tests`. No production
enablement is implied by these tests.

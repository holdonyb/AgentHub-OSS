# Organization operation

The organization layer extends an existing Space with common objectives, persistent responsibilities, accepted handoffs, decisions and bounded execution. Personal Companion memory stays private. Execution uses the existing WorkGraph run controls, leases, Jobs and artifact evidence.

## Enable locally

Apply the repository migrations through `0028_organization`, then set `AGENTHUB_ORGANIZATION_ENABLED=true` and restart the API. The default is off. Migration `0028` follows `0027_shared_skills`; both migration files must be present. Existing populated organization tables cannot be downgraded automatically.

Automatic execution also requires the existing WorkGraph API/canonical-write and orchestration API/write/scheduler flags, available workers, project bindings and explicitly granted agent profiles. Enabling the organization flag does not grant project, machine, session or model-context access.

## Use with a team

1. Invite members into the same Space. Grant each member the project capabilities and execution resources their work requires. Set model-context consent for the account and relevant projects before sending shared context to a model.
2. Open **组织**, create a shared objective with acceptance criteria and project scope, then define responsibilities. A proposed owner must explicitly accept a handoff. The current owner remains responsible until acceptance; checkpoints remain in the history.
3. Configure the organization as running. The accepted owner can authorize selected projects and agent profiles with a read/write ceiling, expiration, timeout, concurrency limit and attempt limit. A new accepted owner needs fresh authorization.
4. Create work directly or choose **交给管家讨论或派工**. The latter opens a separate conversation bound to the objective and mandate. Each request retains that scope. Organization conversations cannot import a personal conversation, Companion memory, pasted reading or arbitrary session instructions. Save material intended for shared execution explicitly in the objective or responsibility.
5. When creating dependent work, choose its prerequisite before starting it. The scheduler waits for acceptance of the bound upstream content and run. Cross-project and existing project blocking edges share cycle checks. Work created through the assistant can be connected through the dependency API before execution begins.
6. Review work through its existing Work UI. Independent organization review requires a different profile and runtime from the implementer. A successful Job alone does not accept the objective. Goal acceptance checks the exact displayed task version, projection and run; changing the goal or evidence requires explicit revalidation.

Concurrent edits use version checks. A stale decision is rejected and its opinion is retained as a conflict record, without taking effect. Requests retain an actor-scoped identifier across uncertain responses. Shared recovery storage contains opaque identifiers, not prompt text.

## Bounds and recovery

Space, objective and mandate attempt limits apply together. Each actual manager model round and admitted work lease consumes one attempt; retries consume new attempts and identical replay consumes none. Currency, token usage and native subscription quotas remain unknown unless reported separately. Creating work checks that enough attempts remain for its initial steps; later admission remains authoritative when work competes for the same balance.

Concurrency counts active manager inference and active work leases together. Expiration bounds execution and lease renewal. Revocation, resource-grant changes, membership changes, privacy changes, a paused organization or an accepted responsibility transfer stop subsequent inference and admission; regranting access does not revive the old mandate. In-flight execution stops through the existing claim, heartbeat and cancellation paths; an external model request already sent cannot be recalled.

Failed or rejected work and explicit member rework feedback are consumed by a bounded tick in the existing scheduler. Durable signals prevent duplicate repairs. The failed work remains visible, replacement work keeps incoming dependencies and outgoing dependencies follow the replacement. Exhausted repair or attempt limits require a responsible member to decide the next step.

## Validation status

See the dated [implementation verification](testing/ORGANIZATION_IMPLEMENTATION_2026-11-03.md) and [multi-member matrix](testing/ORGANIZATION_MULTI_MEMBER_ACCEPTANCE.md). Automated multi-account tests, actual browser operation and one native execution are separate evidence. A complete two-project native delivery/recovery exercise, PostgreSQL concurrency verification and a three-person usability exercise remain release acceptance items.

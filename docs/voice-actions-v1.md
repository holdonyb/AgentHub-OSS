# Voice actions V1

The Web assistant uses a preview followed by an explicit confirmation. Dictation remains a separate path. The legacy `/api/voice/turn` endpoint allows read-only plans and rejects any plan containing a write with `VOICE_CONFIRMATION_REQUIRED`.

## Target and planning

`POST /api/voice-actions/v1/previews` accepts `context_id`, `target_revision`, `session_id`, optional `project_id`, `utterance`, and `source` (`web`, `android`, or `capswriter`). The authenticated actor and Space header determine ownership. `source` is a label and grants no authority.

The service resolves the machine and workspace from the selected session and one active workspace binding. A missing or ambiguous binding requires the user to choose or prepare a target. Clients and model output cannot provide filesystem roots. The provider receives selected target metadata, without timeline or permission bodies. Its only accepted actions are `read_session_state`, `send_session_input` and `create_btw`. Approval responses must be handled through the session approval UI.

The `voice-actions.preview.v1` response contains `preview_id`, `context_id`, `target_revision`, a public target descriptor (Space, machine, project and session IDs and names), `actions`, `requires_confirmation`, `confirmation_token`, `expires_at`, and `spoken_text`. A read-only preview has no confirmation token. A preview is valid for five minutes and creates no jobs.

## Explicit confirmation

`POST /api/voice-actions/v1/previews/{preview_id}/commit` accepts `mutation_id`, `context_id`, `target_revision` and `confirmation_token`. The service checks the actor, current resource permissions, grant versions, membership identity and role, selected target snapshot, context revision and expiry. A revoked and subsequently reauthorized grant cannot revive an old preview.

All jobs, execution authorization envelopes and the shared `WorkMutationReceipt` are committed in one transaction. A failure rolls back the whole action list. The `voice-actions.commit.v1` response contains the mutation and preview IDs, `status: queued`, action job IDs and a spoken acknowledgement. Queued means accepted for execution, not finished. Worker claim still rechecks authorization.

An exact mutation replay rechecks current access and returns the original receipt without creating another job. A different mutation cannot reuse a consumed preview. Shared mutation abandonment fences also cover voice commits.

## Target changes and lost responses

Each client context belongs to one authenticated user in one Space. When changing target, clients immediately discard the local confirmation and call `POST /api/voice-actions/v1/contexts/{context_id}/invalidate` with a higher `target_revision`. Invalidation and commit serialize on the context row. An action that already committed before invalidation remains committed.

Web retries an uncertain commit with its exact original body and mutation ID. Across refresh or when the form loses its target, it retains only account/Space/mutation/path/time metadata in session storage. It queries the existing mutation status and abandonment endpoints; it never reconstructs or automatically resends a voice action. Tokens and speech content are excluded from recovery metadata and audit receipts.

Unconfirmed preview action bodies are private database records, removed after expiry by the background cleanup and when another preview is created. A successful commit clears its preview action body. Target/authorization snapshots remain for safe receipt replay. This is not a claim that database backups or storage pages have been erased.

## CapsWriter integration boundary

An independent Windows CapsWriter source candidate now uses this protocol. It is not installed into the existing CapsWriter service or included in a released bundle. Its AgentHub adapter is disabled by default. Only an explicit `AgentHub …` prefix opens target selection; ordinary dictation does not confirm a request. The user logs in independently, chooses Space/project/session and clicks a physical confirmation button after preview.

The adapter keeps cookies and CSRF tokens only in memory, accepts HTTPS (or exact loopback HTTP for tests), and rejects redirects. Its existing localhost `LocalTransport` and DPAPI credentials remain local. The legacy local `can_execute` result cannot automatically commit an AgentHub action. This optional remote connection is a network feature; it is not covered by CapsWriter's offline dictation claim.

Before commit, the candidate stores only origin/user/Space/mutation/time recovery metadata. Current-process retry preserves the original request. After restart, fresh login permits status lookup or abandonment, never automatic reconstruction/resubmission. A result arriving after the window closes cannot delete the remaining recovery identity before it is shown.

The candidate's optional local Windows SAPI announcement is off by default. When explicitly enabled, it speaks only a fixed queue-status acknowledgement after a valid current-target commit result is displayed. It never sends speech text to a new service or reads a private prompt/model response aloud. Stop, edit, target change and window close invalidate pending speech and purge active playback. This is acknowledgement of submission, not a claim of completed execution.

At the 2026-10-18 checkpoint, the adapter's 17 synthetic voice tests, seven fake speech lifecycle tests and isolated real FastAPI/cookie/ACL/receipt harness passed. The speech tests use a fake backend and do not produce sound. Real microphone recognition, target repetition, physical confirmation, sound output and cancellation across two actual machines remain explicit acceptance work. An HTTP protocol pass does not establish end-to-end voice accuracy or deployment.

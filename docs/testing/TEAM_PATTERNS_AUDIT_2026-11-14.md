# Team patterns and authority audit — 2026-11-14

Scope: compare the user's blackboard and superagent/project-manager ideas with the integrated AgentHub implementation. Baseline is `f3345d7` on `integration/team-design-20261109`. The canonical checkout's unrelated design and Worker edits were preserved. This audit and its fixes are local; no production rollout or new access grant occurred.

## Reference and interpretation

The supplied [Google Slides lecture](https://docs.google.com/presentation/d/1YRoBuobe_ztGdrjzjmGc6Qq2NK9JEyYCG86QbneoGa8/edit) was read through its public HTML presentation. It is *Going to Production: Security and Governance*, 136 slides. It does not mention blackboard, superagent or project manager by those names. The relevant sections discuss tool-side policy checks and provenance (87–100), orchestration hijacking (103–115), and distrust of peer-agent messages (117–123). The patterns below are interpretations of the user's quoted discussion, not claims about happyherd's implementation. The friend's model preferences are not a reproducible security evaluation.

## Capability map

| Requested mechanism | Current implementation | Remaining boundary |
| --- | --- | --- |
| Blackboard | Organization objective, responsibility, revision, decision, task/run links, dependencies, artifacts and signals are durable shared facts. Objective details aggregate work. | No general blackboard fact/proposal/promotion API. Manager `read_project_work` remains limited to work created by its own conversation. Human visibility does not imply all managers can read the same authorized shared results. |
| Superagent + project manager | Scoped manager requests create canonical work, execution/test/review plans and bounded run controls. Scheduler persists progress, checks authority, and consumes review rejection/member feedback for repairs. | A completed task does not automatically wake a manager to synthesize outcomes, change the plan and dispatch the next stage. `process_turn` finishes after a bounded request; `run_organization_tick` is deterministic repair handling. |
| Transparent sessions and takeover | Explicitly published objective sessions expose recorded messages/tool payloads with pagination and live source checks. Responsibility transfer takes effect after the receiver accepts. | Private conversations are not automatically published. Visibility is separate from permission to operate a computer. Three synthetic accounts are not a three-person usability trial. |
| Security | Scope pinning, project/profile grants, consent, revocation epochs, claim/heartbeat checks, budgets, independent review exclusions and uncertain-write receipts run outside the model. | No claim of general prompt-injection immunity, complete OS/network isolation, or semantic correctness inside an authorized scope. A different model is not a replacement for these checks. |

Primary code: `apps/api/app/organization.py`, `organization_runtime.py`, `organization_sessions.py`, `assistant_work.py`, `assistant_service.py`, `remote_projects.py` and Worker `assistant_inference.py`.

## Reproduced and corrected

1. **Read-only work could gain write authority during repair.** A manager request could narrow a write-capable mandate to read-only work. The repair tick previously called `create_work` without preserving that narrower ceiling, creating implement/test/review steps under the mandate's write authority. New regressions failed for both review rejection and feedback. Repairs now recover the original execute-step ceiling from the pinned run, require the same current run and task revision, and pass it explicitly to work creation. Missing, malformed or changed authority produces one durable attention signal instead of new work. Feedback text cannot grant permissions. Two consecutive repairs retain read-only research/review steps; existing write repairs remain covered by runtime tests.

2. **Historical evidence could masquerade as current context.** The context builder previously selected the newest six artifacts by task ID across every run. Old-run artifacts could occupy all six slots and exclude the current run. Context now selects the current run for current work, the dependency's bound run for prerequisites, and the original predecessor run for repair history. Each artifact carries source/history and revision metadata. Historical repair evidence remains available as historical reference. Per-source access/consent and captured-content integrity checks remain in place. New tests first reproduced both current-run crowding and mixed dependency/predecessor runs.

These checks test code-enforced properties with isolated SQLite and synthetic model responses. They do not measure how often a real model follows malicious text.

Read-only review of the first repair patch found an additional recovery defect: changing a feedback signal into an authority warning removed it from the scheduler's feedback scan. A new regression reproduced it. Authority warnings now have their own deduplicated signal; the original feedback and its text survive. After authority reconciliation, one repair is created, the warning resolves, and the feedback links to the repair without losing its content. Independent review found no remaining blocking issue in this correction.

## Validation

Commands use the canonical checkout's Python virtual environment with the integrated worktree as the working directory:

```powershell
E:/Work/AgentHub-OSS/.venv/Scripts/python.exe -m pytest apps/api/tests/test_organization_manager.py apps/api/tests/test_organization_runtime.py apps/api/tests/test_organization_reconciliation.py apps/api/tests/test_remote_projects.py -q
E:/Work/AgentHub-OSS/.venv/Scripts/python.exe -m pytest apps/api/tests/test_organization_context.py -q
```

Results: **40 passed** and **4 passed**, respectively. An overlapping context/runtime run also passed 21 tests; do not add it to these totals. The baseline organization manager/reconciliation/session/admission batch passed 16 tests before changes. The new repair tests were red before the change and passed after it; context tests likewise failed before filtering and passed after it. Existing Pydantic `schema` warning remains. No database migration or frontend change is required.

After the feedback-recovery regression was reproduced and corrected, the final manager/runtime/reconciliation batch passed **33 tests**. Together with the eight unchanged remote-project tests from the earlier batch and the four final context tests, **45 distinct tests** passed. The overlapping batches are not separate additional coverage.

## Work still needed for the full pattern

- Add authorized objective-wide result reading to the manager without importing private conversation history or broadening machine authority.
- Define a durable completion-event inbox for project managers, with deduplication, bounded inference, explicit stop conditions and recovery after a coordinator restart. Only approved objectives/mandates may drive replanning; peer text cannot grant actions.
- Validate reviewer availability before dispatch. A single selected profile currently cannot satisfy the separate profile/runtime requirement and can leave work waiting for review.
- Exercise the full two-project native sequence: execution, independent review, rejection, repair, coordinator restart, executor replacement and common acceptance. Existing multi-account protocol tests directly set some states and are not this end-to-end test.
- Validate PostgreSQL concurrency and real-person collaboration separately. Keep full semantic information-flow policy and OS/network isolation as explicit design work rather than claiming they already exist.

Existing deployed evidence remains the 2026-11-08 GCP → WebCodex → local read and the 2026-11-09 desktop/physical-phone acceptance. Neither establishes that the complete autonomous project-manager loop exists.

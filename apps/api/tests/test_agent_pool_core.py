from __future__ import annotations

from app.core.orchestration import (
    AssignmentCandidate,
    AssignmentRequest,
    StepDependencyInput,
    StepReadinessInput,
    evaluate_run_readiness,
    explain_assignment,
)


def test_assignment_is_deterministic_and_explains_rejections() -> None:
    request = AssignmentRequest(
        role="implementer",
        required_capabilities=frozenset({"code", "git"}),
        reachable_worker_ids=frozenset({"worker-a", "worker-b"}),
        preferred_providers=("codex", "opencode"),
    )
    candidates = [
        AssignmentCandidate(
            profile_id="apf-z",
            provider="codex",
            status="ready",
            allowed_roles=frozenset({"implementer"}),
            capabilities=frozenset({"code", "git"}),
            worker_ids=frozenset({"worker-b"}),
            max_concurrency=2,
            active_assignments=0,
            authorization_scope="space",
            cost_priority=20,
        ),
        AssignmentCandidate(
            profile_id="apf-a",
            provider="codex",
            status="ready",
            allowed_roles=frozenset({"implementer"}),
            capabilities=frozenset({"code", "git"}),
            worker_ids=frozenset({"worker-a"}),
            max_concurrency=2,
            active_assignments=0,
            authorization_scope="space",
            cost_priority=20,
        ),
        AssignmentCandidate(
            profile_id="apf-missing-git",
            provider="opencode",
            status="ready",
            allowed_roles=frozenset({"implementer"}),
            capabilities=frozenset({"code"}),
            worker_ids=frozenset({"worker-a"}),
            max_concurrency=4,
            active_assignments=0,
            authorization_scope="work",
            cost_priority=5,
        ),
    ]

    explanation = explain_assignment(request, list(reversed(candidates)))

    assert explanation.selected_profile_id == "apf-a"
    assert explanation.selected_worker_id == "worker-a"
    assert [item.profile_id for item in explanation.candidates] == [
        "apf-a",
        "apf-z",
        "apf-missing-git",
    ]
    rejected = explanation.candidates[-1]
    assert rejected.eligible is False
    assert rejected.reason_codes == ("missing_capability:git",)


def test_assignment_fails_closed_for_capacity_authorization_and_reachability() -> None:
    request = AssignmentRequest(
        role="reviewer",
        required_capabilities=frozenset({"review"}),
        reachable_worker_ids=frozenset({"worker-a"}),
    )
    explanation = explain_assignment(
        request,
        [
            AssignmentCandidate(
                profile_id="apf-private",
                provider="opencode",
                status="ready",
                allowed_roles=frozenset({"reviewer"}),
                capabilities=frozenset({"review"}),
                worker_ids=frozenset({"worker-a"}),
                max_concurrency=1,
                active_assignments=0,
                authorization_scope=None,
                cost_priority=10,
            ),
            AssignmentCandidate(
                profile_id="apf-full",
                provider="codex",
                status="ready",
                allowed_roles=frozenset({"reviewer"}),
                capabilities=frozenset({"review"}),
                worker_ids=frozenset({"worker-a"}),
                max_concurrency=1,
                active_assignments=1,
                authorization_scope="space",
                cost_priority=10,
            ),
            AssignmentCandidate(
                profile_id="apf-remote",
                provider="claude",
                status="ready",
                allowed_roles=frozenset({"reviewer"}),
                capabilities=frozenset({"review"}),
                worker_ids=frozenset({"worker-b"}),
                max_concurrency=1,
                active_assignments=0,
                authorization_scope="space",
                cost_priority=10,
            ),
        ],
    )

    assert explanation.selected_profile_id is None
    reasons = {item.profile_id: item.reason_codes for item in explanation.candidates}
    assert reasons == {
        "apf-full": ("capacity_exhausted",),
        "apf-private": ("not_authorized",),
        "apf-remote": ("worker_unreachable",),
    }


def test_run_readiness_is_dependency_gated_and_deterministically_ordered() -> None:
    readiness = evaluate_run_readiness(
        run_state="active",
        steps=[
            StepReadinessInput("step-review", 40, "not_started"),
            StepReadinessInput("step-plan", 10, "succeeded"),
            StepReadinessInput("step-test", 30, "not_started"),
            StepReadinessInput("step-implement", 20, "not_started"),
        ],
        dependencies=[
            StepDependencyInput("step-implement", "step-test"),
            StepDependencyInput("step-test", "step-review"),
            StepDependencyInput("step-plan", "step-implement"),
        ],
    )

    assert readiness.dispatchable is True
    assert readiness.ready_step_ids == ("step-implement",)
    assert [item.step_id for item in readiness.steps] == [
        "step-plan",
        "step-implement",
        "step-test",
        "step-review",
    ]
    by_id = {item.step_id: item for item in readiness.steps}
    assert by_id["step-plan"].status == "terminal"
    assert by_id["step-implement"].status == "ready"
    assert by_id["step-test"].reason_codes == ("dependencies_incomplete",)
    assert by_id["step-test"].blocking_step_ids == ("step-implement",)


def test_run_readiness_fails_closed_for_terminal_dependency_and_inactive_run() -> None:
    steps = [
        StepReadinessInput("step-plan", 10, "failed"),
        StepReadinessInput("step-implement", 20, "not_started"),
    ]
    dependencies = [StepDependencyInput("step-plan", "step-implement")]

    active = evaluate_run_readiness(
        run_state="active",
        steps=steps,
        dependencies=dependencies,
    )
    dependent = next(item for item in active.steps if item.step_id == "step-implement")
    assert active.ready_step_ids == ()
    assert dependent.status == "blocked"
    assert dependent.reason_codes == ("dependency_failed",)
    assert dependent.blocking_step_ids == ("step-plan",)

    draft = evaluate_run_readiness(
        run_state="draft",
        steps=steps,
        dependencies=dependencies,
    )
    assert draft.dispatchable is False
    assert draft.ready_step_ids == ()
    assert draft.reason_codes == ("run_not_active:draft",)

from __future__ import annotations

from app.core.orchestration import (
    AssignmentCandidate,
    AssignmentRequest,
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

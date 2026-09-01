from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AssignmentRequest:
    role: str
    required_capabilities: frozenset[str]
    reachable_worker_ids: frozenset[str]
    preferred_providers: tuple[str, ...] = ()


@dataclass(frozen=True)
class AssignmentCandidate:
    profile_id: str
    provider: str
    status: str
    allowed_roles: frozenset[str]
    capabilities: frozenset[str]
    worker_ids: frozenset[str]
    max_concurrency: int
    active_assignments: int
    authorization_scope: str | None
    cost_priority: int


@dataclass(frozen=True)
class AssignmentCandidateExplanation:
    profile_id: str
    provider: str
    eligible: bool
    score: int | None
    selected_worker_id: str | None
    authorization_scope: str | None
    reason_codes: tuple[str, ...]


@dataclass(frozen=True)
class AssignmentExplanation:
    selected_profile_id: str | None
    selected_worker_id: str | None
    candidates: tuple[AssignmentCandidateExplanation, ...]


_AUTHORIZATION_SCORE = {"space": 100, "project": 200, "work": 300}


def _provider_score(provider: str, preferred_providers: tuple[str, ...]) -> int:
    if not preferred_providers:
        return 0
    try:
        index = preferred_providers.index(provider)
    except ValueError:
        return 0
    return max(0, 50 - index * 10)


def _candidate_explanation(
    request: AssignmentRequest,
    candidate: AssignmentCandidate,
) -> AssignmentCandidateExplanation:
    reasons: list[str] = []
    if candidate.status != "ready":
        reasons.append(f"profile_status:{candidate.status}")
    if candidate.authorization_scope is None:
        reasons.append("not_authorized")
    if request.role not in candidate.allowed_roles:
        reasons.append("role_not_allowed")
    for capability in sorted(request.required_capabilities - candidate.capabilities):
        reasons.append(f"missing_capability:{capability}")
    if candidate.active_assignments >= candidate.max_concurrency:
        reasons.append("capacity_exhausted")

    eligible_workers = (
        request.reachable_worker_ids
        if not candidate.worker_ids
        else request.reachable_worker_ids & candidate.worker_ids
    )
    if not eligible_workers:
        reasons.append("worker_unreachable")

    selected_worker_id = min(eligible_workers) if eligible_workers else None
    if reasons:
        return AssignmentCandidateExplanation(
            profile_id=candidate.profile_id,
            provider=candidate.provider,
            eligible=False,
            score=None,
            selected_worker_id=None,
            authorization_scope=candidate.authorization_scope,
            reason_codes=tuple(reasons),
        )

    available_slots = candidate.max_concurrency - candidate.active_assignments
    score = (
        _AUTHORIZATION_SCORE.get(candidate.authorization_scope or "", 0)
        + _provider_score(candidate.provider, request.preferred_providers)
        + available_slots * 5
        + max(0, 100 - candidate.cost_priority)
    )
    return AssignmentCandidateExplanation(
        profile_id=candidate.profile_id,
        provider=candidate.provider,
        eligible=True,
        score=score,
        selected_worker_id=selected_worker_id,
        authorization_scope=candidate.authorization_scope,
        reason_codes=(),
    )


def explain_assignment(
    request: AssignmentRequest,
    candidates: list[AssignmentCandidate],
) -> AssignmentExplanation:
    explained = [_candidate_explanation(request, candidate) for candidate in candidates]
    explained.sort(
        key=lambda item: (
            0 if item.eligible else 1,
            -(item.score or 0),
            item.profile_id,
            item.selected_worker_id or "",
        )
    )
    selected = next((item for item in explained if item.eligible), None)
    return AssignmentExplanation(
        selected_profile_id=selected.profile_id if selected else None,
        selected_worker_id=selected.selected_worker_id if selected else None,
        candidates=tuple(explained),
    )


__all__ = [
    "AssignmentCandidate",
    "AssignmentCandidateExplanation",
    "AssignmentExplanation",
    "AssignmentRequest",
    "explain_assignment",
]

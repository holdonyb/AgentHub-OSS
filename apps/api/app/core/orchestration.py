from __future__ import annotations

from dataclasses import dataclass, field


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
    model_policy: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class AssignmentCandidateExplanation:
    profile_id: str
    provider: str
    eligible: bool
    score: int | None
    selected_worker_id: str | None
    authorization_scope: str | None
    reason_codes: tuple[str, ...]
    selected_model: str | None = None


@dataclass(frozen=True)
class AssignmentExplanation:
    selected_profile_id: str | None
    selected_worker_id: str | None
    candidates: tuple[AssignmentCandidateExplanation, ...]
    selected_model: str | None = None


@dataclass(frozen=True)
class StepReadinessInput:
    step_id: str
    sequence_hint: int
    execution_state: str


@dataclass(frozen=True)
class StepDependencyInput:
    prerequisite_step_id: str
    dependent_step_id: str


@dataclass(frozen=True)
class StepReadinessExplanation:
    step_id: str
    execution_state: str
    status: str
    reason_codes: tuple[str, ...]
    blocking_step_ids: tuple[str, ...]


@dataclass(frozen=True)
class RunReadinessExplanation:
    run_state: str
    dispatchable: bool
    reason_codes: tuple[str, ...]
    ready_step_ids: tuple[str, ...]
    steps: tuple[StepReadinessExplanation, ...]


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
    selected_model = select_role_model(candidate.model_policy, request.role)
    if reasons:
        return AssignmentCandidateExplanation(
            profile_id=candidate.profile_id,
            provider=candidate.provider,
            eligible=False,
            score=None,
            selected_worker_id=None,
            authorization_scope=candidate.authorization_scope,
            reason_codes=tuple(reasons),
            selected_model=None,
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
        selected_model=selected_model,
    )


def select_role_model(policy: object, role: str) -> str | None:
    if not isinstance(policy, dict):
        return None
    roles = policy.get("role_models")
    override = roles.get(role) if isinstance(roles, dict) else None
    fallbacks = policy.get("fallback_models")
    first = fallbacks[0] if isinstance(fallbacks, list) and fallbacks else None
    return next((m for m in (override, policy.get("default_model"), first) if isinstance(m, str) and m), None)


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
        selected_model=selected.selected_model if selected else None,
    )


def evaluate_run_readiness(
    *,
    run_state: str,
    steps: list[StepReadinessInput],
    dependencies: list[StepDependencyInput],
) -> RunReadinessExplanation:
    ordered_steps = sorted(steps, key=lambda item: (item.sequence_hint, item.step_id))
    step_by_id = {item.step_id: item for item in ordered_steps}
    if len(step_by_id) != len(ordered_steps):
        raise ValueError("duplicate Step identity")

    prerequisites: dict[str, set[str]] = {item.step_id: set() for item in ordered_steps}
    for edge in dependencies:
        if (
            edge.prerequisite_step_id not in step_by_id
            or edge.dependent_step_id not in step_by_id
        ):
            raise ValueError("dependency references an unknown Step")
        prerequisites[edge.dependent_step_id].add(edge.prerequisite_step_id)

    order_key = {
        item.step_id: (item.sequence_hint, item.step_id) for item in ordered_steps
    }
    explanations: list[StepReadinessExplanation] = []
    for step in ordered_steps:
        blocker_ids = sorted(
            prerequisites[step.step_id], key=lambda step_id: order_key[step_id]
        )
        if step.execution_state in {"queued", "running"}:
            status = "in_progress"
            reasons = (f"step_{step.execution_state}",)
            blocking = ()
        elif step.execution_state in {"succeeded", "failed", "cancelled"}:
            status = "terminal"
            reasons = (f"step_{step.execution_state}",)
            blocking = ()
        elif step.execution_state in {"not_started", "blocked"}:
            failed_dependencies = tuple(
                step_id
                for step_id in blocker_ids
                if step_by_id[step_id].execution_state in {"failed", "cancelled"}
            )
            waiting_dependencies = tuple(
                step_id
                for step_id in blocker_ids
                if step_by_id[step_id].execution_state != "succeeded"
            )
            if failed_dependencies:
                status = "blocked"
                reasons = ("dependency_failed",)
                blocking = failed_dependencies
            elif waiting_dependencies:
                status = "waiting"
                reasons = ("dependencies_incomplete",)
                blocking = waiting_dependencies
            else:
                status = "ready"
                reasons = ()
                blocking = ()
        else:
            raise ValueError(f"unknown Step execution state: {step.execution_state}")
        explanations.append(
            StepReadinessExplanation(
                step_id=step.step_id,
                execution_state=step.execution_state,
                status=status,
                reason_codes=reasons,
                blocking_step_ids=blocking,
            )
        )

    dispatchable = run_state == "active"
    return RunReadinessExplanation(
        run_state=run_state,
        dispatchable=dispatchable,
        reason_codes=() if dispatchable else (f"run_not_active:{run_state}",),
        ready_step_ids=(
            tuple(item.step_id for item in explanations if item.status == "ready")
            if dispatchable
            else ()
        ),
        steps=tuple(explanations),
    )


__all__ = [
    "AssignmentCandidate",
    "AssignmentCandidateExplanation",
    "AssignmentExplanation",
    "AssignmentRequest",
    "RunReadinessExplanation",
    "StepDependencyInput",
    "StepReadinessExplanation",
    "StepReadinessInput",
    "evaluate_run_readiness",
    "explain_assignment",
]

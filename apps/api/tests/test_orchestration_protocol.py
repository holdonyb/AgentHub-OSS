from __future__ import annotations

from agenthub_protocol import (
    WorkStepLeaseListV1,
    WorkStepLeaseV1,
    WorkStepReassignmentPreviewV1,
    WorkRunReadinessV1,
    WorkRunControlV1,
    WorkRunDispatchV1,
)


def test_work_step_lease_protocol_round_trips_public_payload() -> None:
    payload = {
        "schema": "orchestration.work-step-lease.v1",
        "lease_id": "wsl-protocol",
        "run_id": "wrn-protocol",
        "step_id": "wst-protocol",
        "attempt_number": 2,
        "profile_id": "apf-protocol",
        "worker_id": "worker-protocol",
        "runtime_id": "rtm-protocol",
        "runtime_generation": 3,
        "role": "implementer",
        "lease_epoch": 2,
        "acquired_step_version": 4,
        "resulting_step_version": 5,
        "handoff_id": "who-protocol",
        "budget_cost_units": 125,
        "state": "active",
        "terminal_reason": None,
        "version": 1,
        "issued_at": "2026-09-03T10:00:00",
        "expires_at": "2026-09-03T10:05:00",
        "job_id": "job-protocol",
        "execution_id": "tex-protocol",
        "execution_link_id": "wel-protocol",
        "session_id": "session-protocol",
    }
    lease = WorkStepLeaseV1.model_validate(payload)
    envelope = WorkStepLeaseListV1.model_validate(
        {"schema": "orchestration.work-step-lease-list.v1", "items": [payload]}
    )

    assert lease.runtime_generation == 3
    assert envelope.items == [lease]
    assert lease.model_dump(by_alias=True, mode="json") == payload


def test_reassignment_preview_protocol_keeps_impact_and_fencing_identity() -> None:
    payload = {
        "schema": "orchestration.reassignment-preview.v1",
        "source_lease_id": "wsl-source",
        "source_lease_version": 1,
        "step_id": "wst-protocol",
        "step_version": 5,
        "next_attempt_number": 2,
        "role": "implementer",
        "required_capabilities": ["code", "git"],
        "selected_profile_id": "apf-codex",
        "can_reassign": True,
        "impact": {
            "cancel_source_job": True,
            "preserve_work_step_identity": True,
            "create_attempt_number": 2,
            "requires_exact_handoff_ack": True,
        },
        "candidates": [
            {
                "profile_id": "apf-codex",
                "display_name": "Codex Builder",
                "provider": "codex",
                "eligible": True,
                "score": 195,
                "worker_id": "worker-a",
                "runtime_id": "rtm-a",
                "runtime_generation": 3,
                "session_id": "session-a",
                "authorization_scope": "space",
                "handoff_id": "who-a",
                "handoff_sha256": "a" * 64,
                "reason_codes": [],
            }
        ],
    }
    preview = WorkStepReassignmentPreviewV1.model_validate(payload)
    assert preview.can_reassign is True
    assert preview.candidates[0].runtime_generation == 3
    assert preview.model_dump(by_alias=True, mode="json") == payload


def test_run_readiness_protocol_keeps_dependency_explanation() -> None:
    payload = {
        "schema": "orchestration.run-readiness.v1",
        "run_id": "wrn-protocol",
        "run_version": 3,
        "run_state": "active",
        "dispatchable": True,
        "reason_codes": [],
        "ready_step_ids": ["wst-plan"],
        "steps": [
            {
                "step_id": "wst-plan",
                "step_version": 2,
                "execution_state": "not_started",
                "status": "ready",
                "reason_codes": [],
                "blocking_step_ids": [],
            },
            {
                "step_id": "wst-implement",
                "step_version": 1,
                "execution_state": "not_started",
                "status": "waiting",
                "reason_codes": ["dependencies_incomplete"],
                "blocking_step_ids": ["wst-plan"],
            },
        ],
    }
    readiness = WorkRunReadinessV1.model_validate(payload)
    assert readiness.ready_step_ids == ["wst-plan"]
    assert readiness.steps[1].blocking_step_ids == ["wst-plan"]
    assert readiness.model_dump(by_alias=True, mode="json") == payload


def test_run_control_protocol_keeps_versioned_scheduling_state() -> None:
    payload = {
        "schema": "orchestration.run-control.v1",
        "control_id": "wrc-protocol",
        "run_id": "wrn-protocol",
        "state": "paused",
        "version": 2,
        "max_attempts": 12,
        "max_cost_units": 2400,
        "reserved_attempts": 3,
        "reserved_cost_units": 420,
        "budget_revision": 4,
        "last_transition_reason": "operator_pause",
        "started_at": "2026-09-03T10:00:00",
        "paused_at": "2026-09-03T10:05:00",
        "resumed_at": None,
        "cancelled_at": None,
    }
    control = WorkRunControlV1.model_validate(payload)
    assert (control.state, control.version) == ("paused", 2)
    assert control.model_dump(by_alias=True, mode="json") == payload


def test_run_dispatch_protocol_keeps_explainable_assignment_identity() -> None:
    payload = {
        "schema": "orchestration.run-dispatch.v1",
        "run_id": "wrn-protocol",
        "run_version": 3,
        "control_version": 2,
        "state": "partial",
        "ready_step_count": 2,
        "evaluated_step_count": 2,
        "dispatched_count": 1,
        "decisions": [
            {
                "step_id": "wst-plan",
                "step_version": 2,
                "role": "planner",
                "state": "dispatched",
                "selected_profile_id": "apf-claude",
                "selected_worker_id": "worker-a",
                "selected_runtime_id": "rtm-claude",
                "selected_runtime_generation": 4,
                "lease_id": "wsl-plan",
                "reason_codes": [],
            },
            {
                "step_id": "wst-review",
                "step_version": 1,
                "role": "reviewer",
                "state": "unassigned",
                "selected_profile_id": None,
                "selected_worker_id": None,
                "selected_runtime_id": None,
                "selected_runtime_generation": None,
                "lease_id": None,
                "reason_codes": ["no_eligible_agent", "role_not_allowed"],
            },
        ],
    }
    dispatch = WorkRunDispatchV1.model_validate(payload)
    assert dispatch.decisions[0].selected_runtime_generation == 4
    assert dispatch.decisions[1].reason_codes == [
        "no_eligible_agent",
        "role_not_allowed",
    ]
    assert dispatch.model_dump(by_alias=True, mode="json") == payload

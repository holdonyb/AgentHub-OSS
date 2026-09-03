from __future__ import annotations

from agenthub_protocol import (
    WorkStepLeaseListV1,
    WorkStepLeaseV1,
    WorkStepReassignmentPreviewV1,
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

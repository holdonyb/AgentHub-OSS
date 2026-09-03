from __future__ import annotations

from agenthub_protocol import WorkStepLeaseListV1, WorkStepLeaseV1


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

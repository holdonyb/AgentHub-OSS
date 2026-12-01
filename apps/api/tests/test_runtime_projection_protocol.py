from __future__ import annotations

from agenthub_protocol.models import RuntimeProjectionV1


def test_runtime_projection_protocol_fields_are_additive_and_optional() -> None:
    projection = RuntimeProjectionV1.model_validate(
        {
            "protocol_version": "1",
            "conversation_id": "cnv-1",
            "runtime_id": "rtm-1",
            "compat_session_id": "session-1",
            "provider": "codex",
            "generation": 3,
            "revision": 8,
            "execution": {"state": "running", "source": "provider_structured"},
        }
    )

    assert projection.execution.state == "running"
    assert projection.execution.event_id is None
    assert projection.capabilities == []

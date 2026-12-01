from __future__ import annotations

import pytest

from app.core.config import Settings


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("http://localhost:8080", ["http://localhost:8080"]),
        ("[http://localhost:8080]", ["http://localhost:8080"]),
    ],
)
def test_settings_accept_operator_friendly_cors_origin_values(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: str,
    expected: list[str],
) -> None:
    monkeypatch.setenv("AGENTHUB_CORS_ORIGINS", raw_value)

    settings = Settings(_env_file=None)

    assert settings.cors_origins == expected


def test_settings_accept_operator_friendly_trusted_proxy_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTHUB_TRUSTED_PROXY_IPS", "[\"10.0.0.2\",\"::1\"]")

    settings = Settings(_env_file=None)

    assert settings.trusted_proxy_ips == ["10.0.0.2", "::1"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"runtime_fabric_lease_renew_seconds": 300, "runtime_fabric_lease_ttl_seconds": 300},
        {"runtime_fabric_max_event_bytes": 4096, "runtime_fabric_max_batch_bytes": 2048},
        {"runtime_fabric_max_pending_bytes": 1024, "runtime_fabric_max_event_bytes": 2048},
    ],
)
def test_runtime_fabric_settings_reject_incoherent_safety_bounds(overrides: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="Runtime Fabric"):
        Settings(_env_file=None, **overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"runtime_fabric_max_pending_events": 257},
        {"runtime_fabric_max_pending_bytes": 1024 * 1024 + 1},
    ],
)
def test_runtime_fabric_settings_cannot_exceed_persisted_cursor_bounds(
    overrides: dict[str, int],
) -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, **overrides)


def test_work_graph_defaults_to_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTHUB_WORK_GRAPH_ENABLED", raising=False)
    monkeypatch.delenv("AGENTHUB_WORK_GRAPH_SHADOW_ENABLED", raising=False)
    settings = Settings(_env_file=None)
    assert settings.work_graph_enabled is False
    assert settings.work_graph_shadow_enabled is False
    assert settings.work_graph_v2_api_enabled is False
    assert settings.work_graph_v2_canonical_writes_enabled is False
    assert settings.work_graph_v2_shadow_enabled is False
    assert settings.orchestration_v1_api_enabled is False
    assert settings.orchestration_v1_writes_enabled is False


def test_orchestration_writes_require_v1_api() -> None:
    with pytest.raises(ValueError, match="Orchestration V1 API"):
        Settings(
            _env_file=None,
            orchestration_v1_api_enabled=False,
            orchestration_v1_writes_enabled=True,
        )


def test_work_graph_canonical_writes_require_v2_api() -> None:
    with pytest.raises(ValueError, match="Work Graph V2 API"):
        Settings(
            _env_file=None,
            work_graph_v2_api_enabled=False,
            work_graph_v2_canonical_writes_enabled=True,
        )


def test_work_graph_v2_flags_drive_mixed_version_projection() -> None:
    settings = Settings(
        _env_file=None,
        work_graph_v2_api_enabled=True,
        work_graph_v2_canonical_writes_enabled=True,
        work_graph_v2_shadow_enabled=True,
    )
    assert settings.work_graph_canonical_projection_enabled is True
    assert settings.work_graph_shadow_projection_enabled is True


def test_work_graph_v2_rejects_incoherent_payload_bounds() -> None:
    with pytest.raises(ValueError, match="Work Graph V2"):
        Settings(
            _env_file=None,
            work_graph_v2_max_checkpoint_bytes=256 * 1024,
            work_graph_v2_max_handoff_bytes=128 * 1024,
        )

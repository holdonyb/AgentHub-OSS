"""One authenticated Worker capability gate for strict execution and preparation."""
from app.core.json import loads_json


STRICT_WORK_CAPABILITIES = (
    "work_execution_workspace_controls_v1",
    "work_execution_cancellation_v1",
    "work_execution_lease_watchdog_v1",
    "work_execution_process_containment_v1",
)


def supports_strict_work(worker, *, preparation: bool = False) -> bool:
    capabilities = loads_json(worker.capabilities_json, {}) if worker is not None else {}
    required = STRICT_WORK_CAPABILITIES + (("work_execution_preparation_v1",) if preparation else ())
    return isinstance(capabilities, dict) and all(capabilities.get(key) is True for key in required)

"""Audit payloads carry operational metadata, never provider error bodies."""
import re

_PRIVATE_KEYS = frozenset({"token", "access_token", "refresh_token", "authorization", "password", "api_key", "apikey",
    "secret", "secret_value", "data_base64", "prompt", "raw_prompt", "utterance", "transcript", "text",
    "message", "error", "error_text", "error_message", "exception", "traceback", "stdout", "stderr", "detail"})
_ERROR_METADATA = frozenset({"code", "kind", "status", "reason", "reason_code", "reason_codes", "worker_id",
    "session_id", "assist_session_id", "job_id", "task_id", "run_id", "step_id", "runtime_id", "lease_id", "transfer_id",
    "attempt", "attempt_number", "retry_count", "recovery_action", "grace_seconds", "active_job_count",
    "timeout_seconds", "provider", "backend", "count", "version", "diagnostics"})
_DIAGNOSTICS = frozenset({"source", "input_format", "asr_format", "mime_type", "input_bytes", "prepared_bytes",
    "duration_ms", "sample_rate", "channels", "peak", "rms", "gain_db", "boost_gain_db", "client_peak", "client_rms"})


def audit_payload(value, *, source_type: str, event_type: str, level: str):
    error = level in {"warning", "error", "critical"} or event_type.endswith((".failed", ".fail", ".error"))

    def clean(item, *, restricted=False, diagnostics=False):
        if isinstance(item, dict):
            result = {}
            for key, child in item.items():
                lowered = str(key).lower()
                if lowered in _PRIVATE_KEYS or any(word in lowered for word in ("password", "secret", "token")):
                    continue
                if restricted and lowered not in (_DIAGNOSTICS if diagnostics else _ERROR_METADATA):
                    continue
                if lowered in {"reason", "code", "reason_code"} and isinstance(child, str) and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", child):
                    continue
                result[key] = clean(child, restricted=restricted, diagnostics=lowered == "diagnostics")
            return result
        if isinstance(item, list):
            return [clean(child, restricted=restricted, diagnostics=diagnostics) for child in item[:128]]
        return item

    return clean(value, restricted=error)

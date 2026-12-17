"""Frozen verification criteria and bounded, non-executable wire reports."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any

CAPABILITY = "work_execution_verification_v1"
TRUSTED_CAPABILITY = "work_execution_project_tests_v1"
PROJECT_TESTS = frozenset({"pytest", "unittest", "npm_test", "npm_build", "npm_typecheck"})
PRESETS = PROJECT_TESTS | {"git_diff", "sensitive_paths", "python_syntax"}
CONTRACT_KIND = "automated_command"
COMMIT = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


def digest(value: object) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def normalize_contract(value: object, count: int = 64) -> dict[str, str]:
    """Only registered presets are accepted. No paths, command arguments or env."""
    if not isinstance(value, dict) or not 1 <= len(value) <= 16:
        raise ValueError("Invalid verification criteria")
    keys = {f"criterion-{i}" for i in range(1, count + 1)}
    for key, preset in value.items():
        if key not in keys or not isinstance(preset, str) or preset not in PRESETS:
            raise ValueError("Unknown verification criterion or preset")
    return dict(sorted(value.items()))


def automated_checks(criteria: list[dict]) -> dict[str, str]:
    checks = {c["key"]: c["check"] for c in criteria
              if isinstance(c, dict) and c.get("verification_contract") == CONTRACT_KIND}
    return normalize_contract(checks, len(criteria)) if checks else {}


def claim_signature(job: dict, token_hash: str) -> str:
    """Bind this claim and watchdog to the authenticated worker. Never persisted."""
    material = {key: job.get(key) for key in (
        "job_id", "kind", "worker_id", "target_session_id", "workspace_root", "backend",
        "payload", "work_lease",
    )}
    key = hmac.digest(bytes.fromhex(token_hash), b"agenthub/workspace-verify/claim/v1", "sha256")
    return hmac.digest(key, _canonical(material), "sha256").hex()


def validate_report(value: Any, spec: dict) -> dict:
    """Derive every verdict from the exact ordered set of checks in the frozen revision."""
    if not isinstance(value, dict) or set(value) != {"spec_sha256", "candidate", "results"}:
        raise ValueError("Invalid verification report")
    if value["spec_sha256"] != digest(spec):
        raise ValueError("Verification revision mismatch")
    candidate = value["candidate"]
    if not isinstance(candidate, str) or not COMMIT.fullmatch(candidate):
        raise ValueError("Invalid candidate revision")
    if spec.get("candidate") and spec["candidate"] != candidate:
        raise ValueError("Unexpected candidate revision")
    results = value["results"]
    expected = sorted(set(normalize_contract(spec["checks"]).values()))
    if not isinstance(results, list) or len(results) != len(expected):
        raise ValueError("Missing verification checks")
    verdicts = {}
    for preset, row in zip(expected, results):
        if not isinstance(row, dict) or set(row) != {
            "preset", "exit_code", "duration_ms", "output_sha256", "timed_out",
        } or row["preset"] != preset:
            raise ValueError("Unexpected verification check")
        if (type(row["exit_code"]) is not int or abs(row["exit_code"]) > 2**32
                or type(row["duration_ms"]) is not int or not 0 <= row["duration_ms"] <= 3_660_000
                or type(row["timed_out"]) is not bool
                or not isinstance(row["output_sha256"], str)
                or not re.fullmatch("[0-9a-f]{64}", row["output_sha256"])):
            raise ValueError("Invalid verification result")
        verdicts[preset] = row["exit_code"] == 0 and not row["timed_out"]
    return {**value, "base": spec["base"], "checks": spec["checks"],
            "passed": all(verdicts.values()), "verdicts": verdicts}

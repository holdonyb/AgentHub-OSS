from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agent_pool_service import AgentPoolService, resolve_profile_model
from app.core.audit import write_event
from app.core.config import get_settings
from app.core.job_blobs import (
    resolve_job_bodies_batch,
    resolve_job_payload_json,
    set_job_bodies,
    update_job_bodies,
)
from app.core.json import loads_json
from app.core.orchestration import (
    StepDependencyInput,
    StepReadinessInput,
    evaluate_run_readiness,
)
from app.core.resource_access import (
    capture_job_authorization, capture_run_control_authorization,
    load_delegated_actor, revalidate_job_authorization, revalidate_run_control_authorization,
    require_worker_access,
)
from app.core.session_state import set_session_status
from app.core.work_capabilities import supports_strict_work
from app.core.work_graph import (
    frozen_automated_checks,
    canonical_sha256,
    derive_attention,
    project_legacy_task_status,
    project_run_execution,
)
from app.models import (
    AgentGrant,
    AgentProfile,
    AgentSession,
    AgentTask,
    AgentTaskExecution,
    Job,
    RuntimeConversation,
    RuntimeInstance,
    WorkHandoff,
    WorkHandoffReceipt,
    WorkExecutionLink,
    WorkMutationReceipt,
    WorkRun,
    Space,
    WorkRunControl,
    WorkStep,
    WorkStepDependency,
    WorkStepLease,
    WorkTaskHead,
    WorkTaskRevision,
    Worker,
    WorkspaceBinding,
    new_id,
    utcnow,
)


class OrchestrationServiceError(ValueError):
    """Stable, tenant-scoped orchestration failure."""


def _workspace_execution_controls(provider: str, policy: object) -> dict[str, object]:
    if not isinstance(policy, dict) or policy.get("enforce_workspace_controls") is not True:
        return {}
    ceiling = policy.get("ceiling")
    if ceiling not in {"read_workspace", "write_workspace"}:
        raise OrchestrationServiceError("STEP_LEASE_AUTHORITY_UNSUPPORTED")
    base_provider = provider.strip().lower().split(":", 1)[0]
    if base_provider == "codex":
        return {
            "yolo": False, "approval_mode": "never",
            "sandbox_mode": "read-only" if ceiling == "read_workspace" else "workspace-write",
        }
    if base_provider in {"claude", "grok", "gemini", "agy", "qwen", "codebuddy", "workbuddy"}:
        return {
            "yolo": False, "interaction_bridge": "none",
            "permission_mode": "plan" if ceiling == "read_workspace" else "acceptEdits",
        }
    raise OrchestrationServiceError("STEP_LEASE_PROVIDER_CONTROLS_UNSUPPORTED")


def _run_checks(db, run):
    revision = db.get(WorkTaskRevision, run.task_revision_id)
    if not revision or revision.space_id != run.space_id or revision.criterion_digest != run.criterion_snapshot_digest:
        raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
    try:
        checks = frozen_automated_checks(revision, run.criterion_snapshot_digest)
    except ValueError as error:
        raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH") from error
    if checks and (run.task_revision_digest != revision.envelope_sha256 or revision.task_head_id != run.task_head_id):
        raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
    return checks


def _verification_checks(db, run: WorkRun, step: WorkStep) -> dict[str, str]:
    return _run_checks(db, run) if step.kind == "test" else {}


def _records_commit(db, run, step):
    return loads_json(step.authority_policy_json, {}).get("ceiling") == "write_workspace" and bool(_run_checks(db, run))


def _writer_spec(run, binding):
    return {"revision": run.task_revision_digest, "remote": binding.remote_fingerprint,
            "base": binding.observed_base_commit, "binding": binding.workspace_binding_id,
            "binding_version": binding.version}


def _supports_checks(worker: Worker | None, checks: dict[str, str]) -> bool:
    if not checks:
        return True
    from agenthub_protocol.verification import CAPABILITY, PROJECT_TESTS, TRUSTED_CAPABILITY
    caps = loads_json(worker.capabilities_json, {}) if worker else {}
    return bool(supports_strict_work(worker) and isinstance(caps, dict) and caps.get(CAPABILITY) is True
                and (not PROJECT_TESTS.intersection(checks.values()) or caps.get(TRUSTED_CAPABILITY) is True))


def _verification_spec(db, run, binding, checks):
    from app.workspace_verification import writer_commits
    return {
        "writers": writer_commits(db, run, binding.remote_fingerprint),
        "checks": checks, "base": binding.observed_base_commit,
        "remote": binding.remote_fingerprint, "binding": binding.workspace_binding_id,
        "binding_version": binding.version, "revision": run.task_revision_digest,
        "criteria": run.criterion_snapshot_digest,
    }


def _worker_supports_workspace_controls(worker: Worker | None) -> bool:
    return supports_strict_work(worker)


def _worker_supports_cancellation(worker: Worker | None) -> bool:
    return supports_strict_work(worker)


_CONTINUOUS_LINK_REASONS = {"continuous_dispatch", "continuous_retry"}


@dataclass(frozen=True)
class AcquireWorkStepLeaseCommand:
    mutation_id: str
    step_id: str
    expected_step_version: int
    attempt_number: int
    profile_id: str
    worker_id: str
    runtime_id: str
    runtime_generation: int
    role: str
    lease_ttl_seconds: int
    handoff_id: str | None = None
    observed_handoff_sha256: str | None = None

    def canonical_request(self) -> dict[str, object]:
        return {
            "schema": "orchestration.acquire-work-step-lease.v1",
            "step_id": self.step_id,
            "expected_step_version": self.expected_step_version,
            "attempt_number": self.attempt_number,
            "profile_id": self.profile_id,
            "worker_id": self.worker_id,
            "runtime_id": self.runtime_id,
            "runtime_generation": self.runtime_generation,
            "role": self.role,
            "lease_ttl_seconds": self.lease_ttl_seconds,
            "handoff_id": self.handoff_id,
            "observed_handoff_sha256": self.observed_handoff_sha256,
        }


@dataclass(frozen=True)
class RevokeWorkStepLeaseCommand:
    mutation_id: str
    expected_version: int
    reason: str

    def canonical_request(self, lease_id: str) -> dict[str, object]:
        return {
            "schema": "orchestration.revoke-work-step-lease.v1",
            "lease_id": lease_id,
            "expected_version": self.expected_version,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ReassignWorkStepLeaseCommand:
    mutation_id: str
    expected_version: int
    expected_step_version: int
    profile_id: str
    worker_id: str
    runtime_id: str
    runtime_generation: int
    role: str
    lease_ttl_seconds: int
    handoff_id: str
    observed_handoff_sha256: str
    reason: str

    def canonical_request(self, lease_id: str) -> dict[str, object]:
        return {
            "schema": "orchestration.reassign-work-step-lease.v1",
            "lease_id": lease_id,
            "expected_version": self.expected_version,
            "expected_step_version": self.expected_step_version,
            "profile_id": self.profile_id,
            "worker_id": self.worker_id,
            "runtime_id": self.runtime_id,
            "runtime_generation": self.runtime_generation,
            "role": self.role,
            "lease_ttl_seconds": self.lease_ttl_seconds,
            "handoff_id": self.handoff_id,
            "observed_handoff_sha256": self.observed_handoff_sha256,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class StartWorkRunControlCommand:
    mutation_id: str
    expected_run_version: int
    expected_version: int
    max_attempts: int | None = None
    max_cost_units: int | None = None

    def canonical_request(self, run_id: str) -> dict[str, object]:
        return {
            "schema": "orchestration.start-work-run.v1",
            "run_id": run_id,
            "expected_run_version": self.expected_run_version,
            "expected_version": self.expected_version,
            "max_attempts": self.max_attempts,
            "max_cost_units": self.max_cost_units,
        }


@dataclass(frozen=True)
class UpdateWorkRunBudgetCommand:
    mutation_id: str
    expected_version: int
    max_attempts: int
    max_cost_units: int
    reason: str

    def canonical_request(self, run_id: str) -> dict[str, object]:
        return {
            "schema": "orchestration.update-work-run-budget.v1",
            "run_id": run_id,
            "expected_version": self.expected_version,
            "max_attempts": self.max_attempts,
            "max_cost_units": self.max_cost_units,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class UpdateWorkRunControlCommand:
    mutation_id: str
    expected_version: int
    action: str
    reason: str

    def canonical_request(self, run_id: str) -> dict[str, object]:
        return {
            "schema": "orchestration.update-work-run-control.v1",
            "run_id": run_id,
            "expected_version": self.expected_version,
            "action": self.action,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DispatchWorkRunCommand:
    mutation_id: str
    expected_run_version: int
    expected_control_version: int
    max_steps: int
    lease_ttl_seconds: int

    def canonical_request(self, run_id: str) -> dict[str, object]:
        return {
            "schema": "orchestration.dispatch-work-run.v1",
            "run_id": run_id,
            "expected_run_version": self.expected_run_version,
            "expected_control_version": self.expected_control_version,
            "max_steps": self.max_steps,
            "lease_ttl_seconds": self.lease_ttl_seconds,
        }


@dataclass(frozen=True)
class WorkRunControlResult:
    control_id: str
    run_id: str
    state: str
    version: int
    max_attempts: int | None
    max_cost_units: int | None
    reserved_attempts: int
    reserved_cost_units: int
    budget_revision: int
    last_transition_reason: str | None
    started_at: str
    paused_at: str | None
    resumed_at: str | None
    cancelled_at: str | None

    def payload(self) -> dict[str, object]:
        return {"schema": "orchestration.run-control.v1", **self.__dict__}

    @classmethod
    def from_payload(cls, value: dict[str, object]) -> "WorkRunControlResult":
        body = dict(value)
        if body.pop("schema", None) != "orchestration.run-control.v1":
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_RECEIPT_INVALID")
        body.setdefault("max_attempts", None)
        body.setdefault("max_cost_units", None)
        body.setdefault("reserved_attempts", 0)
        body.setdefault("reserved_cost_units", 0)
        body.setdefault("budget_revision", 0)
        return cls(**body)  # type: ignore[arg-type]


@dataclass(frozen=True)
class WorkRunDispatchDecisionResult:
    step_id: str
    step_version: int
    role: str
    state: str
    selected_profile_id: str | None
    selected_worker_id: str | None
    selected_runtime_id: str | None
    selected_runtime_generation: int | None
    lease_id: str | None
    reason_codes: tuple[str, ...]

    selected_model: str | None = None

    def payload(self) -> dict[str, object]:
        return {
            **{k: v for k, v in self.__dict__.items() if k != 'selected_model' or v is not None},
            "reason_codes": list(self.reason_codes),
        }

    @classmethod
    def from_payload(
        cls, value: dict[str, object]
    ) -> "WorkRunDispatchDecisionResult":
        body = dict(value)
        reason_codes = body.get("reason_codes")
        if not isinstance(reason_codes, list) or not all(
            isinstance(item, str) for item in reason_codes
        ):
            raise OrchestrationServiceError("ORCHESTRATION_RUN_DISPATCH_RECEIPT_INVALID")
        body["reason_codes"] = tuple(reason_codes)
        return cls(**body)  # type: ignore[arg-type]


@dataclass(frozen=True)
class WorkRunDispatchResult:
    run_id: str
    run_version: int
    control_version: int
    state: str
    ready_step_count: int
    evaluated_step_count: int
    dispatched_count: int
    decisions: tuple[WorkRunDispatchDecisionResult, ...]

    def payload(self) -> dict[str, object]:
        return {
            "schema": "orchestration.run-dispatch.v1",
            "run_id": self.run_id,
            "run_version": self.run_version,
            "control_version": self.control_version,
            "state": self.state,
            "ready_step_count": self.ready_step_count,
            "evaluated_step_count": self.evaluated_step_count,
            "dispatched_count": self.dispatched_count,
            "decisions": [item.payload() for item in self.decisions],
        }

    @classmethod
    def from_payload(cls, value: dict[str, object]) -> "WorkRunDispatchResult":
        body = dict(value)
        if body.pop("schema", None) != "orchestration.run-dispatch.v1":
            raise OrchestrationServiceError("ORCHESTRATION_RUN_DISPATCH_RECEIPT_INVALID")
        decisions = body.get("decisions")
        if not isinstance(decisions, list) or not all(
            isinstance(item, dict) for item in decisions
        ):
            raise OrchestrationServiceError("ORCHESTRATION_RUN_DISPATCH_RECEIPT_INVALID")
        body["decisions"] = tuple(
            WorkRunDispatchDecisionResult.from_payload(item) for item in decisions
        )
        return cls(**body)  # type: ignore[arg-type]


@dataclass(frozen=True)
class WorkStepLeaseResult:
    lease_id: str
    run_id: str
    step_id: str
    attempt_number: int
    profile_id: str
    worker_id: str
    runtime_id: str
    runtime_generation: int
    role: str
    lease_epoch: int
    acquired_step_version: int
    resulting_step_version: int
    handoff_id: str | None
    budget_cost_units: int
    state: str
    terminal_reason: str | None
    version: int
    issued_at: str
    expires_at: str
    job_id: str | None = None
    execution_id: str | None = None
    execution_link_id: str | None = None
    session_id: str | None = None

    def payload(self) -> dict[str, object]:
        return {"schema": "orchestration.work-step-lease.v1", **self.__dict__}

    @classmethod
    def from_payload(cls, value: dict[str, object]) -> "WorkStepLeaseResult":
        body = dict(value)
        if body.pop("schema", None) != "orchestration.work-step-lease.v1":
            raise OrchestrationServiceError("STEP_LEASE_RECEIPT_INVALID")
        body.setdefault("budget_cost_units", 0)
        return cls(**body)  # type: ignore[arg-type]


@dataclass(frozen=True)
class WorkStepReadinessResult:
    step_id: str
    step_version: int
    execution_state: str
    status: str
    reason_codes: tuple[str, ...]
    blocking_step_ids: tuple[str, ...]

    def payload(self) -> dict[str, object]:
        return {
            "step_id": self.step_id,
            "step_version": self.step_version,
            "execution_state": self.execution_state,
            "status": self.status,
            "reason_codes": list(self.reason_codes),
            "blocking_step_ids": list(self.blocking_step_ids),
        }


@dataclass(frozen=True)
class WorkRunReadinessResult:
    run_id: str
    run_version: int
    run_state: str
    dispatchable: bool
    reason_codes: tuple[str, ...]
    ready_step_ids: tuple[str, ...]
    steps: tuple[WorkStepReadinessResult, ...]

    def payload(self) -> dict[str, object]:
        return {
            "schema": "orchestration.run-readiness.v1",
            "run_id": self.run_id,
            "run_version": self.run_version,
            "run_state": self.run_state,
            "dispatchable": self.dispatchable,
            "reason_codes": list(self.reason_codes),
            "ready_step_ids": list(self.ready_step_ids),
            "steps": [item.payload() for item in self.steps],
        }


_AUTHORITY_RANK = {
    "read_workspace": 10,
    "write_workspace": 20,
    "elevated": 30,
    "external_publish": 40,
}

_DEFAULT_STEP_ROLES = {
    "plan": "planner",
    "research": "planner",
    "implement": "implementer",
    "test": "verifier",
    "review": "reviewer",
    "release": "implementer",
    "custom": "implementer",
}


class WorkStepLeaseService:
    def __init__(self, db: Session):
        self.db = db
        self.settings = db.info.get("agenthub_settings") or get_settings()

    def get_run_control(
        self, *, space_id: str, run_id: str
    ) -> WorkRunControlResult:
        control = (
            self.db.query(WorkRunControl)
            .filter(
                WorkRunControl.space_id == space_id,
                WorkRunControl.run_id == run_id,
            )
            .one_or_none()
        )
        if control is None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_NOT_FOUND")
        return self._run_control_result(control)

    def start_run_control(
        self,
        *,
        space_id: str,
        actor_id: str,
        run_id: str,
        command: StartWorkRunControlCommand,
        commit: bool = True,
    ) -> WorkRunControlResult:
        if (
            command.max_attempts is not None
            and not 1 <= command.max_attempts <= 1_000_000
        ) or (
            command.max_cost_units is not None
            and not 0 <= command.max_cost_units <= 1_000_000_000_000_000
        ):
            raise OrchestrationServiceError("ORCHESTRATION_RUN_BUDGET_INVALID")
        request = command.canonical_request(run_id)
        replay = self._load_run_control_replay(
            space_id=space_id,
            actor_id=actor_id,
            mutation_id=command.mutation_id,
            operation="start_work_run_control",
            request=request,
        )
        if replay is not None:
            return WorkRunControlResult.from_payload(replay)
        if command.expected_version != 0:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_STALE_VERSION")
        run = (
            self.db.query(WorkRun)
            .filter(WorkRun.space_id == space_id, WorkRun.run_id == run_id)
            .with_for_update()
            .one_or_none()
        )
        if run is None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_FOUND")
        replay = self._load_run_control_replay(
            space_id=space_id,
            actor_id=actor_id,
            mutation_id=command.mutation_id,
            operation="start_work_run_control",
            request=request,
        )
        if replay is not None:
            return WorkRunControlResult.from_payload(replay)
        if run.version != command.expected_run_version:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_STALE_VERSION")
        if run.state != "active":
            raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_ACTIVE")
        existing = (
            self.db.query(WorkRunControl)
            .filter(
                WorkRunControl.space_id == space_id,
                WorkRunControl.run_id == run_id,
            )
            .one_or_none()
        )
        if existing is not None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_EXISTS")
        step_count = (
            self.db.query(func.count(WorkStep.step_id))
            .filter(
                WorkStep.space_id == space_id,
                WorkStep.run_id == run_id,
            )
            .scalar()
            or 0
        )
        max_attempts = command.max_attempts or max(8, int(step_count) * 3)
        max_cost_units = (
            command.max_cost_units
            if command.max_cost_units is not None
            else max_attempts * 1000
        )
        now = utcnow()
        control = WorkRunControl(
            control_id=new_id("wrc"),
            space_id=space_id,
            run_id=run_id,
            state="running",
            version=1,
            max_attempts=max_attempts,
            max_cost_units=max_cost_units,
            reserved_attempts=0,
            reserved_cost_units=0,
            budget_revision=0,
            last_transition_reason="operator_started",
            started_at=now,
            created_by_actor_id=actor_id,
            updated_by_actor_id=actor_id,
            created_at=now,
            updated_at=now,
        )
        try:
            self.db.add(control)
            self.db.flush()
            capture_run_control_authorization(
                self.db, control, load_delegated_actor(self.db, space_id, actor_id), run.project_id,
            )
            result = self._run_control_result(control)
            self._store_run_control_receipt(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation="start_work_run_control",
                request=request,
                result=result,
            )
            write_event(
                self.db,
                space_id=space_id,
                actor_type="user",
                actor_id=actor_id,
                source_type="work_run_control",
                source_id=control.control_id,
                event_type="orchestration.run.started",
                payload={
                    "run_id": run_id,
                    "version": control.version,
                    "max_attempts": control.max_attempts,
                    "max_cost_units": control.max_cost_units,
                },
            )
            if commit:
                self.db.commit()
        except IntegrityError as error:
            if not commit:
                raise
            self.db.rollback()
            replay = self._load_run_control_replay(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation="start_work_run_control",
                request=request,
            )
            if replay is not None:
                return WorkRunControlResult.from_payload(replay)
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_EXISTS") from error
        return result

    def update_run_control(
        self,
        *,
        space_id: str,
        actor_id: str,
        run_id: str,
        command: UpdateWorkRunControlCommand,
    ) -> WorkRunControlResult:
        request = command.canonical_request(run_id)
        operation = f"{command.action}_work_run_control"
        replay = self._load_run_control_replay(
            space_id=space_id,
            actor_id=actor_id,
            mutation_id=command.mutation_id,
            operation=operation,
            request=request,
        )
        if replay is not None:
            return WorkRunControlResult.from_payload(replay)
        control = (
            self.db.query(WorkRunControl)
            .filter(
                WorkRunControl.space_id == space_id,
                WorkRunControl.run_id == run_id,
            )
            .with_for_update()
            .one_or_none()
        )
        if control is None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_NOT_FOUND")
        replay = self._load_run_control_replay(
            space_id=space_id,
            actor_id=actor_id,
            mutation_id=command.mutation_id,
            operation=operation,
            request=request,
        )
        if replay is not None:
            return WorkRunControlResult.from_payload(replay)
        if control.version != command.expected_version:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_STALE_VERSION")
        allowed_source = {
            "pause": "running",
            "resume": "paused",
            "cancel": control.state if control.state in {"running", "paused"} else None,
        }.get(command.action)
        if allowed_source is None or control.state != allowed_source:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_STATE_INVALID")
        try:
            now = utcnow()
            changed = self.db.query(WorkRunControl).filter(
                WorkRunControl.control_id == control.control_id,
                WorkRunControl.version == command.expected_version,
                WorkRunControl.state == allowed_source,
            ).update({WorkRunControl.updated_at: now}, synchronize_session=False)
            if changed != 1:
                raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_STALE_VERSION")
            if command.action == "pause":
                control.state = "paused"
                control.paused_at = now
            elif command.action == "resume":
                control.state = "running"
                control.resumed_at = now
            else:
                self._cancel_run(
                    space_id=space_id,
                    run_id=run_id,
                    reason=command.reason,
                    at=now,
                )
                control.state = "cancelled"
                control.cancelled_at = now
            control.version += 1
            control.last_transition_reason = command.reason
            control.updated_by_actor_id = actor_id
            control.updated_at = now
            self.db.flush()
            if command.action == "resume":
                run = self.db.get(WorkRun, run_id)
                if run is None or run.space_id != space_id:
                    raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_FOUND")
                capture_run_control_authorization(
                    self.db, control, load_delegated_actor(self.db, space_id, actor_id),
                    run.project_id, replace=True,
                )
            result = self._run_control_result(control)
            self._store_run_control_receipt(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation=operation,
                request=request,
                result=result,
            )
            write_event(
                self.db,
                space_id=space_id,
                actor_type="user",
                actor_id=actor_id,
                source_type="work_run_control",
                source_id=control.control_id,
                event_type={
                    "pause": "orchestration.run.paused",
                    "resume": "orchestration.run.resumed",
                    "cancel": "orchestration.run.cancelled",
                }[command.action],
                payload={
                    "run_id": run_id,
                    "version": control.version,
                    "reason": command.reason,
                },
            )
            self.db.commit()
            return result
        except OrchestrationServiceError:
            self.db.rollback()
            replay = self._load_run_control_replay(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation=operation,
                request=request,
            )
            if replay is not None:
                return WorkRunControlResult.from_payload(replay)
            raise
        except IntegrityError as error:
            self.db.rollback()
            replay = self._load_run_control_replay(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation=operation,
                request=request,
            )
            if replay is not None:
                return WorkRunControlResult.from_payload(replay)
            raise OrchestrationServiceError(
                "ORCHESTRATION_RUN_CONTROL_STALE_VERSION"
            ) from error

    def update_run_budget(
        self,
        *,
        space_id: str,
        actor_id: str,
        run_id: str,
        command: UpdateWorkRunBudgetCommand,
    ) -> WorkRunControlResult:
        if (
            not 1 <= command.max_attempts <= 1_000_000
            or not 0 <= command.max_cost_units <= 1_000_000_000_000_000
            or not command.reason
            or len(command.reason) > 120
        ):
            raise OrchestrationServiceError("ORCHESTRATION_RUN_BUDGET_INVALID")
        operation = "update_work_run_budget"
        request = command.canonical_request(run_id)
        replay = self._load_run_control_replay(
            space_id=space_id,
            actor_id=actor_id,
            mutation_id=command.mutation_id,
            operation=operation,
            request=request,
        )
        if replay is not None:
            return WorkRunControlResult.from_payload(replay)
        control = (
            self.db.query(WorkRunControl)
            .filter(
                WorkRunControl.space_id == space_id,
                WorkRunControl.run_id == run_id,
            )
            .with_for_update()
            .one_or_none()
        )
        if control is None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_NOT_FOUND")
        replay = self._load_run_control_replay(
            space_id=space_id,
            actor_id=actor_id,
            mutation_id=command.mutation_id,
            operation=operation,
            request=request,
        )
        if replay is not None:
            return WorkRunControlResult.from_payload(replay)
        if control.version != command.expected_version:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_STALE_VERSION")
        if control.state == "cancelled":
            raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_ACTIVE")
        if (
            command.max_attempts < control.reserved_attempts
            or command.max_cost_units < control.reserved_cost_units
        ):
            raise OrchestrationServiceError("ORCHESTRATION_RUN_BUDGET_BELOW_RESERVED")

        now = utcnow()
        control.max_attempts = command.max_attempts
        control.max_cost_units = command.max_cost_units
        control.budget_revision += 1
        control.version += 1
        control.last_transition_reason = command.reason
        control.updated_by_actor_id = actor_id
        control.updated_at = now
        try:
            self.db.flush([control])
            result = self._run_control_result(control)
            self._store_run_control_receipt(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation=operation,
                request=request,
                result=result,
            )
            write_event(
                self.db,
                space_id=space_id,
                actor_type="user",
                actor_id=actor_id,
                source_type="work_run_control",
                source_id=control.control_id,
                event_type="orchestration.run.budget_updated",
                payload={
                    "run_id": run_id,
                    "version": control.version,
                    "budget_revision": control.budget_revision,
                    "max_attempts": control.max_attempts,
                    "max_cost_units": control.max_cost_units,
                    "reserved_attempts": control.reserved_attempts,
                    "reserved_cost_units": control.reserved_cost_units,
                    "reason": command.reason,
                },
            )
            self.db.commit()
            return result
        except OrchestrationServiceError:
            self.db.rollback()
            replay = self._load_run_control_replay(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation=operation,
                request=request,
            )
            if replay is not None:
                return WorkRunControlResult.from_payload(replay)
            raise
        except IntegrityError as error:
            self.db.rollback()
            replay = self._load_run_control_replay(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation=operation,
                request=request,
            )
            if replay is not None:
                return WorkRunControlResult.from_payload(replay)
            raise OrchestrationServiceError(
                "ORCHESTRATION_RUN_CONTROL_STALE_VERSION"
            ) from error

    def dispatch_run(
        self,
        *,
        space_id: str,
        actor_id: str,
        run_id: str,
        command: DispatchWorkRunCommand,
        record_idle: bool = True,
        continuous: bool = False,
        commit: bool = True,
    ) -> WorkRunDispatchResult:
        if not 1 <= command.max_steps <= 32:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_DISPATCH_LIMIT_INVALID")
        if not 1 <= command.lease_ttl_seconds <= 86_400:
            raise OrchestrationServiceError("STEP_LEASE_TTL_INVALID")
        request = command.canonical_request(run_id)
        operation = "dispatch_work_run"
        replay = self._load_run_control_replay(
            space_id=space_id,
            actor_id=actor_id,
            mutation_id=command.mutation_id,
            operation=operation,
            request=request,
        )
        if replay is not None:
            return WorkRunDispatchResult.from_payload(replay)

        control = (
            self.db.query(WorkRunControl)
            .filter(
                WorkRunControl.space_id == space_id,
                WorkRunControl.run_id == run_id,
            )
            .with_for_update()
            .one_or_none()
        )
        if control is None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_NOT_FOUND")
        replay = self._load_run_control_replay(
            space_id=space_id,
            actor_id=actor_id,
            mutation_id=command.mutation_id,
            operation=operation,
            request=request,
        )
        if replay is not None:
            return WorkRunDispatchResult.from_payload(replay)
        if control.version != command.expected_control_version:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_CONTROL_STALE_VERSION")
        if control.state == "paused":
            raise OrchestrationServiceError("ORCHESTRATION_RUN_PAUSED")
        if control.state != "running":
            raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_ACTIVE")
        try:
            revalidate_run_control_authorization(self.db, control)
        except HTTPException as error:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_AUTHORIZATION_REVOKED") from error

        run = (
            self.db.query(WorkRun)
            .filter(WorkRun.space_id == space_id, WorkRun.run_id == run_id)
            .with_for_update()
            .one_or_none()
        )
        if run is None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_FOUND")
        if run.version != command.expected_run_version:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_STALE_VERSION")
        if run.state != "active":
            raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_ACTIVE")

        self._materialize_expired_run(space_id=space_id, run_id=run_id)
        readiness = self._evaluate_run_readiness(space_id=space_id, run=run)
        selected_step_ids = readiness.ready_step_ids[: min(command.max_steps, 4)]
        steps: dict[str, WorkStep] = {}
        if selected_step_ids:
            steps = {
                step.step_id: step
                for step in self.db.query(WorkStep)
                .filter(
                    WorkStep.space_id == space_id,
                    WorkStep.run_id == run_id,
                    WorkStep.step_id.in_(selected_step_ids),
                )
                .all()
            }
        decisions: list[WorkRunDispatchDecisionResult] = []
        dispatched: list[WorkStepLease] = []
        try:
            for step_id in selected_step_ids:
                step = steps.get(step_id)
                if step is None:
                    raise OrchestrationServiceError(
                        "ORCHESTRATION_RUN_GRAPH_INVALID"
                    )
                role = _DEFAULT_STEP_ROLES.get(step.kind)
                if role is None:
                    raise OrchestrationServiceError(
                        "ORCHESTRATION_RUN_GRAPH_INVALID"
                    )
                source_lease = (
                    self.db.query(WorkStepLease)
                    .filter(
                        WorkStepLease.space_id == space_id,
                        WorkStepLease.step_id == step.step_id,
                    )
                    .order_by(WorkStepLease.attempt_number.desc())
                    .first()
                )
                assignment, reason_codes = self._resolve_automatic_assignment(
                    space_id=space_id,
                    actor_id=actor_id,
                    run=run,
                    step=step,
                    role=role,
                    run_control=control,
                    source_lease=source_lease,
                    require_cancellation=continuous,
                )
                if assignment is None:
                    if (
                        source_lease is not None
                        and "handoff_not_acknowledged" in reason_codes
                    ):
                        reason_codes = ("retry_requires_handoff",)
                    decisions.append(
                        self._dispatch_decision(
                            step=step,
                            role=role,
                            state="unassigned",
                            reason_codes=reason_codes,
                        )
                    )
                    continue
                acquire_command = AcquireWorkStepLeaseCommand(
                    mutation_id=f"{command.mutation_id}:{step.step_id}",
                    step_id=step.step_id,
                    expected_step_version=step.version,
                    attempt_number=(
                        source_lease.attempt_number + 1
                        if source_lease is not None
                        else 1
                    ),
                    profile_id=assignment["profile_id"],
                    worker_id=assignment["worker_id"],
                    runtime_id=assignment["runtime_id"],
                    runtime_generation=assignment["runtime_generation"],
                    role=role,
                    lease_ttl_seconds=command.lease_ttl_seconds,
                    handoff_id=(
                        str(assignment["handoff_id"])
                        if "handoff_id" in assignment
                        else None
                    ),
                    observed_handoff_sha256=(
                        str(assignment["handoff_sha256"])
                        if "handoff_sha256" in assignment
                        else None
                    ),
                )
                lease, _ = self._acquire_core(
                    space_id=space_id,
                    actor_id=actor_id,
                    command=acquire_command,
                    link_reason=(
                        ("continuous_retry" if source_lease is not None else "continuous_dispatch")
                        if continuous else
                        "automatic_retry"
                        if source_lease is not None
                        else "automatic_dispatch"
                    ),
                )
                dispatched.append(lease)
                decisions.append(
                    self._dispatch_decision(
                        step=step,
                        role=role,
                        state="dispatched",
                        assignment=assignment,
                        lease_id=lease.lease_id,
                    )
                )
                self._write_acquired_event(space_id, actor_id, lease)

            dispatched_count = len(dispatched)
            ready_count = len(readiness.ready_step_ids)
            evaluated_count = len(selected_step_ids)
            state = (
                "idle"
                if ready_count == 0
                else "blocked"
                if dispatched_count == 0
                else "dispatched"
                if dispatched_count == ready_count == evaluated_count
                else "partial"
            )
            result = WorkRunDispatchResult(
                run_id=run.run_id,
                run_version=run.version,
                control_version=control.version,
                state=state,
                ready_step_count=ready_count,
                evaluated_step_count=evaluated_count,
                dispatched_count=dispatched_count,
                decisions=tuple(decisions),
            )
            if not record_idle and not dispatched_count:
                # A periodic evaluation must not grow receipts/events forever.
                # Expired lease materialization is still durable.
                if commit:
                    self.db.commit()
                return result
            self._store_dispatch_receipt(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                request=request,
                result=result,
            )
            write_event(
                self.db,
                space_id=space_id,
                actor_type="user",
                actor_id=actor_id,
                source_type="work_run_control",
                source_id=control.control_id,
                event_type="orchestration.run.dispatch_evaluated",
                payload={
                    "run_id": run.run_id,
                    "state": state,
                    "ready_step_count": ready_count,
                    "evaluated_step_count": evaluated_count,
                    "dispatched_count": dispatched_count,
                    "step_ids": [item.step_id for item in decisions],
                },
            )
            if commit:
                self.db.commit()
            return result
        except OrchestrationServiceError:
            if not commit:
                raise
            self.db.rollback()
            replay = self._load_run_control_replay(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation=operation,
                request=request,
            )
            if replay is not None:
                return WorkRunDispatchResult.from_payload(replay)
            raise
        except IntegrityError as error:
            if not commit:
                raise
            self.db.rollback()
            replay = self._load_run_control_replay(
                space_id=space_id,
                actor_id=actor_id,
                mutation_id=command.mutation_id,
                operation=operation,
                request=request,
            )
            if replay is not None:
                return WorkRunDispatchResult.from_payload(replay)
            raise OrchestrationServiceError("ORCHESTRATION_RUN_DISPATCH_CONFLICT") from error

    def acquire(
        self,
        *,
        space_id: str,
        actor_id: str,
        command: AcquireWorkStepLeaseCommand,
    ) -> WorkStepLeaseResult:
        request = command.canonical_request()
        replay = self._load_replay(space_id, actor_id, command.mutation_id, request)
        if replay is not None:
            return WorkStepLeaseResult.from_payload(replay)

        if self._materialize_expired(
            space_id=space_id, step_id=command.step_id
        ):
            self.db.commit()

        try:
            lease, result = self._acquire_core(
                space_id=space_id, actor_id=actor_id, command=command
            )
            self._store_receipt(
                space_id,
                actor_id,
                command.mutation_id,
                "acquire_work_step_lease",
                request,
                result,
            )
            self._write_acquired_event(space_id, actor_id, lease)
            self.db.commit()
            return result
        except OrchestrationServiceError as error:
            self.db.rollback()
            if str(error) == "STEP_LEASE_ATTEMPT_EXISTS":
                replay = self._load_replay(
                    space_id, actor_id, command.mutation_id, request
                )
                if replay is not None:
                    return WorkStepLeaseResult.from_payload(replay)
            raise
        except IntegrityError as error:
            self.db.rollback()
            replay = self._load_replay(
                space_id, actor_id, command.mutation_id, request
            )
            if replay is not None:
                return WorkStepLeaseResult.from_payload(replay)
            existing = (
                self.db.query(WorkStepLease)
                .filter(
                    WorkStepLease.space_id == space_id,
                    WorkStepLease.step_id == command.step_id,
                    WorkStepLease.attempt_number == command.attempt_number,
                )
                .one_or_none()
            )
            if existing is not None:
                raise OrchestrationServiceError("STEP_LEASE_ATTEMPT_EXISTS") from error
            raise OrchestrationServiceError("STEP_LEASE_CONFLICT") from error

    def list_leases(
        self, *, space_id: str, step_id: str
    ) -> list[WorkStepLeaseResult]:
        step = (
            self.db.query(WorkStep)
            .filter(WorkStep.space_id == space_id, WorkStep.step_id == step_id)
            .one_or_none()
        )
        if step is None:
            raise OrchestrationServiceError("STEP_LEASE_STEP_NOT_FOUND")
        changed = self._materialize_expired(space_id=space_id, step_id=step_id)
        leases = (
            self.db.query(WorkStepLease)
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.step_id == step_id,
            )
            .order_by(WorkStepLease.attempt_number.asc())
            .all()
        )
        if changed:
            self.db.commit()
        return [self._result(lease) for lease in leases]

    def get_run_readiness(
        self, *, space_id: str, run_id: str
    ) -> WorkRunReadinessResult:
        run = (
            self.db.query(WorkRun)
            .filter(WorkRun.space_id == space_id, WorkRun.run_id == run_id)
            .one_or_none()
        )
        if run is None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_FOUND")
        changed = self._materialize_expired_run(space_id=space_id, run_id=run_id)
        if changed:
            self.db.commit()
        return self._evaluate_run_readiness(space_id=space_id, run=run)

    def preview_reassignment(
        self,
        *,
        space_id: str,
        viewer_user_id: str,
        lease_id: str,
        allowed_worker_ids: set[str] | None = None,
    ) -> dict[str, object]:
        source = self._require_lease(space_id, lease_id)
        if self._materialize_expired(space_id=space_id, step_id=source.step_id):
            self.db.commit()
            source = self._require_lease(space_id, lease_id)
        step = (
            self.db.query(WorkStep)
            .filter(
                WorkStep.space_id == space_id,
                WorkStep.step_id == source.step_id,
            )
            .one_or_none()
        )
        run = (
            self.db.query(WorkRun)
            .filter(
                WorkRun.space_id == space_id,
                WorkRun.run_id == source.run_id,
            )
            .one_or_none()
        )
        if step is None or run is None:
            raise OrchestrationServiceError("STEP_LEASE_STEP_NOT_FOUND")
        if allowed_worker_ids is None:
            from fastapi import HTTPException
            from app.core.resource_access import load_delegated_actor, visible_worker_ids

            try:
                actor = load_delegated_actor(self.db, space_id, viewer_user_id)
                allowed_worker_ids = set(visible_worker_ids(self.db, actor, "worker.execute"))
            except HTTPException:
                allowed_worker_ids = set()
        reachable_worker_ids = [
            worker_id
            for (worker_id,) in self.db.query(Worker.worker_id)
            .filter(Worker.space_id == space_id, Worker.status == "online")
            .order_by(Worker.worker_id.asc())
            .all()
            if worker_id in allowed_worker_ids
        ]
        explanation = AgentPoolService(self.db).explain_project_assignment(
            space_id=space_id,
            project_id=run.project_id,
            task_head_id=run.task_head_id,
            role=source.role,
            required_capabilities=loads_json(step.required_capabilities_json, []),
            reachable_worker_ids=reachable_worker_ids,
            preferred_providers=[],
            viewer_user_id=viewer_user_id,
            excluded_active_lease_id=source.lease_id,
        )
        profiles = {
            profile.profile_id: profile
            for profile in self.db.query(AgentProfile)
            .filter(AgentProfile.space_id == space_id)
            .all()
        }
        source_link = (
            self.db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.space_id == space_id,
                WorkExecutionLink.step_id == source.step_id,
                WorkExecutionLink.attempt_number == source.attempt_number,
            )
            .one_or_none()
        )
        handoffs = (
            self.db.query(WorkHandoff)
            .filter(
                WorkHandoff.space_id == space_id,
                WorkHandoff.step_id == source.step_id,
                WorkHandoff.run_id == source.run_id,
                WorkHandoff.step_version == step.version,
                WorkHandoff.execution_link_id
                == (source_link.execution_link_id if source_link is not None else ""),
            )
            .order_by(WorkHandoff.created_at.desc(), WorkHandoff.handoff_id.asc())
            .all()
        )
        accepted_receipts = {
            (
                receipt.handoff_id,
                receipt.receiver_worker_id,
                receipt.receiver_provider,
                receipt.receiver_runtime_id,
                receipt.receiver_runtime_generation,
                receipt.observed_envelope_sha256,
            )
            for receipt in self.db.query(WorkHandoffReceipt)
            .filter(
                WorkHandoffReceipt.space_id == space_id,
                WorkHandoffReceipt.handoff_id.in_(
                    [handoff.handoff_id for handoff in handoffs]
                ),
                WorkHandoffReceipt.decision == "accepted",
            )
            .all()
        } if handoffs else set()

        candidates: list[dict[str, object]] = []
        for explained in explanation.candidates:
            profile = profiles.get(explained.profile_id)
            reasons = list(explained.reason_codes)
            target_worker_id = explained.selected_worker_id
            runtime: RuntimeInstance | None = None
            conversation: RuntimeConversation | None = None
            session: AgentSession | None = None
            handoff: WorkHandoff | None = None
            if explained.eligible and profile is not None and target_worker_id is not None:
                bindings = (
                    self.db.query(WorkspaceBinding)
                    .filter(
                        WorkspaceBinding.space_id == space_id,
                        WorkspaceBinding.project_id == run.project_id,
                        WorkspaceBinding.worker_id == target_worker_id,
                        WorkspaceBinding.state == "active",
                    )
                    .order_by(WorkspaceBinding.workspace_binding_id.asc())
                    .all()
                )
                if not bindings:
                    reasons.append("workspace_unavailable")
                elif len(bindings) > 1:
                    reasons.append("workspace_ambiguous")
                else:
                    target = (
                        self.db.query(
                            RuntimeInstance,
                            RuntimeConversation,
                            AgentSession,
                        )
                        .join(
                            RuntimeConversation,
                            RuntimeConversation.conversation_id
                            == RuntimeInstance.conversation_id,
                        )
                        .join(
                            AgentSession,
                            (AgentSession.space_id == RuntimeConversation.space_id)
                            & (
                                AgentSession.session_id
                                == RuntimeConversation.compat_session_id
                            ),
                        )
                        .filter(
                            RuntimeInstance.space_id == space_id,
                            RuntimeInstance.owner_worker_id == target_worker_id,
                            RuntimeInstance.lifecycle_state == "active",
                            RuntimeInstance.generation
                            == RuntimeConversation.active_generation,
                            RuntimeConversation.provider == profile.provider,
                            AgentSession.worker_id == target_worker_id,
                            AgentSession.backend == profile.provider,
                            self._session_workspace_filter(space_id, target_worker_id, bindings[0].workspace_root),
                            AgentSession.archived_at.is_(None),
                        )
                        .order_by(
                            RuntimeInstance.last_seen_at.desc(),
                            RuntimeInstance.runtime_id.asc(),
                        )
                        .first()
                    )
                    if target is None:
                        reasons.append("runtime_unavailable")
                    else:
                        runtime, conversation, session = target
                        handoff = next(
                            (
                                item
                                for item in handoffs
                                if (
                                    item.handoff_id,
                                    target_worker_id,
                                    profile.provider,
                                    runtime.runtime_id,
                                    runtime.generation,
                                    item.envelope_sha256,
                                )
                                in accepted_receipts
                            ),
                            None,
                        )
                        if handoff is None:
                            reasons.append("handoff_not_acknowledged")
            eligible = (
                explained.eligible
                and source.state == "active"
                and profile is not None
                and target_worker_id is not None
                and runtime is not None
                and conversation is not None
                and session is not None
                and handoff is not None
                and not reasons
            )
            if source.state != "active" and "source_lease_inactive" not in reasons:
                reasons.append("source_lease_inactive")
            candidates.append(
                {
                    "profile_id": explained.profile_id,
                    "display_name": (
                        profile.display_name if profile is not None else explained.profile_id
                    ),
                    "provider": explained.provider,
                    "selected_model": explained.selected_model,
                    "eligible": eligible,
                    "score": explained.score,
                    "worker_id": target_worker_id,
                    "runtime_id": runtime.runtime_id if runtime is not None else None,
                    "runtime_generation": (
                        runtime.generation if runtime is not None else None
                    ),
                    "session_id": session.session_id if session is not None else None,
                    "authorization_scope": explained.authorization_scope,
                    "handoff_id": handoff.handoff_id if handoff is not None else None,
                    "handoff_sha256": (
                        handoff.envelope_sha256 if handoff is not None else None
                    ),
                    "reason_codes": reasons,
                }
            )
        selected = next((item for item in candidates if item["eligible"]), None)
        return {
            "schema": "orchestration.reassignment-preview.v1",
            "source_lease_id": source.lease_id,
            "source_lease_version": source.version,
            "step_id": step.step_id,
            "step_version": step.version,
            "next_attempt_number": source.attempt_number + 1,
            "role": source.role,
            "required_capabilities": loads_json(
                step.required_capabilities_json, []
            ),
            "selected_profile_id": (
                selected["profile_id"] if selected is not None else None
            ),
            "can_reassign": selected is not None,
            "impact": {
                "cancel_source_job": True,
                "preserve_work_step_identity": True,
                "create_attempt_number": source.attempt_number + 1,
                "requires_exact_handoff_ack": True,
            },
            "candidates": candidates,
        }

    def validate_job_lease(
        self,
        *,
        space_id: str,
        worker_id: str,
        job: Job,
    ) -> WorkStepLease | None:
        if job.kind == "workspace_prepare":
            worker = self.db.query(Worker).filter_by(space_id=space_id, worker_id=worker_id).one_or_none()
            if job.space_id != space_id or job.worker_id != worker_id:
                raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
            if not supports_strict_work(worker, preparation=True):
                raise OrchestrationServiceError("STEP_LEASE_WORKER_CONTROLS_UNSUPPORTED")
            return None
        payload = loads_json(resolve_job_payload_json(self.db, job), {})
        if not isinstance(payload, dict) or "work_execution" not in payload:
            if job.kind == "workspace_verify":
                raise OrchestrationServiceError("STEP_LEASE_JOB_ENVELOPE_INVALID")
            return None
        envelope = payload.get("work_execution")
        if not isinstance(envelope, dict) or envelope.get("schema") != (
            "orchestration.work-execution.v1"
        ):
            raise OrchestrationServiceError("STEP_LEASE_JOB_ENVELOPE_INVALID")
        lease_id = envelope.get("lease_id")
        if not isinstance(lease_id, str):
            raise OrchestrationServiceError("STEP_LEASE_JOB_ENVELOPE_INVALID")
        lease = self._require_lease(space_id, lease_id)
        self._materialize_expired(space_id=space_id, step_id=lease.step_id)
        exact = {
            "run_id": lease.run_id,
            "step_id": lease.step_id,
            "attempt_number": lease.attempt_number,
            "lease_epoch": lease.lease_epoch,
            "runtime_id": lease.runtime_id,
            "runtime_generation": lease.runtime_generation,
            "profile_id": lease.profile_id,
            "handoff_id": lease.handoff_id,
            "handoff_sha256": lease.handoff_sha256,
        }
        if (
            job.space_id != space_id
            or job.worker_id != worker_id
            or lease.worker_id != worker_id
            or any(envelope.get(key) != value for key, value in exact.items())
        ):
            raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
        if lease.state != "active" or lease.expires_at <= utcnow():
            raise OrchestrationServiceError("STEP_LEASE_INACTIVE")
        timeout = payload.get("timeout_seconds", self.settings.default_session_job_timeout_seconds)
        if job.claimed_at is not None and (
            type(timeout) is not int or timeout <= 0
            or job.claimed_at + timedelta(seconds=timeout) <= utcnow()
        ):
            raise OrchestrationServiceError("STEP_LEASE_JOB_TIMED_OUT")
        link = (
            self.db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.space_id == space_id,
                WorkExecutionLink.job_id == job.job_id,
                WorkExecutionLink.step_id == lease.step_id,
                WorkExecutionLink.attempt_number == lease.attempt_number,
                WorkExecutionLink.runtime_id == lease.runtime_id,
                WorkExecutionLink.runtime_generation == lease.runtime_generation,
            )
            .one_or_none()
        )
        if link is None:
            raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
        execution = (
            self.db.query(AgentTaskExecution)
            .filter(
                AgentTaskExecution.space_id == space_id,
                AgentTaskExecution.execution_id == link.execution_id,
                AgentTaskExecution.job_id == job.job_id,
                AgentTaskExecution.session_id == link.session_id,
            )
            .one_or_none()
        )
        if (
            execution is None
            or job.kind not in {"session_input", "workspace_verify"}
            or job.target_session_id != link.session_id
        ):
            raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
        runtime = (
            self.db.query(RuntimeInstance)
            .filter(
                RuntimeInstance.space_id == space_id,
                RuntimeInstance.runtime_id == lease.runtime_id,
            )
            .one_or_none()
        )
        conversation = (
            self.db.get(RuntimeConversation, runtime.conversation_id)
            if runtime is not None
            else None
        )
        if (
            runtime is None
            or runtime.lifecycle_state != "active"
            or runtime.owner_worker_id != worker_id
            or runtime.generation != lease.runtime_generation
            or conversation is None
            or conversation.space_id != space_id
            or conversation.active_generation != lease.runtime_generation
        ):
            raise OrchestrationServiceError("STEP_LEASE_RUNTIME_FENCED")
        profile = (
            self.db.query(AgentProfile)
            .filter(
                AgentProfile.space_id == space_id,
                AgentProfile.profile_id == lease.profile_id,
            )
            .one_or_none()
        )
        run = (
            self.db.query(WorkRun)
            .filter(WorkRun.space_id == space_id, WorkRun.run_id == lease.run_id)
            .one_or_none()
        )
        step = (
            self.db.query(WorkStep)
            .filter(WorkStep.space_id == space_id, WorkStep.step_id == lease.step_id)
            .one_or_none()
        )
        if (
            profile is None
            or profile.status != "ready"
            or job.backend != profile.provider
            or run is None
            or step is None
        ):
            raise OrchestrationServiceError("STEP_LEASE_AGENT_UNAVAILABLE")
        head = self.db.query(WorkTaskHead).filter(
            WorkTaskHead.space_id == space_id,
            WorkTaskHead.task_head_id == run.task_head_id,
            WorkTaskHead.current_run_id == run.run_id,
        ).one_or_none()
        latest_attempt = self.db.query(func.max(WorkExecutionLink.attempt_number)).filter(
            WorkExecutionLink.space_id == space_id,
            WorkExecutionLink.step_id == lease.step_id,
        ).scalar()
        if run.state != "active" or head is None:
            raise OrchestrationServiceError("STEP_LEASE_RUN_NOT_ACTIVE")
        if latest_attempt != lease.attempt_number or execution.task_id != run.task_id:
            raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
        policy = loads_json(step.authority_policy_json, {})
        expected_controls = _workspace_execution_controls(profile.provider, policy)
        worker = self.db.query(Worker).filter_by(space_id=space_id, worker_id=worker_id).one_or_none()
        if expected_controls and not _worker_supports_workspace_controls(worker):
            raise OrchestrationServiceError("STEP_LEASE_WORKER_CONTROLS_UNSUPPORTED")
        checks = _verification_checks(self.db, run, step)
        if bool(checks) != (job.kind == "workspace_verify"):
            raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
        keys = {"task_id", "controls", "work_execution", "timeout_seconds"}
        if checks:
            bindings = self.db.query(WorkspaceBinding).filter_by(
                space_id=space_id, project_id=run.project_id, worker_id=worker_id, state="active",
            ).all()
            if (not _supports_checks(worker, checks) or lease.role != "verifier"
                    or not expected_controls or policy.get("ceiling") != "read_workspace"
                    or envelope.get("require_cancellation") is not True
                    or len(bindings) != 1 or job.workspace_root != bindings[0].workspace_root
                    or payload.get("task_id") != run.task_id
                    or payload.get("verification") != _verification_spec(self.db, run, bindings[0], checks)):
                raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
            keys.add("verification")
        else:
            keys.update({"prompt", "title", "namespace", "start_mode"})
        if _records_commit(self.db, run, step):
            binding = self.db.query(WorkspaceBinding).filter_by(
                space_id=space_id, project_id=run.project_id, worker_id=worker_id, state="active",
            ).all()
            if (not _supports_checks(worker, {"criterion-1": "git_diff"}) or len(binding) != 1
                    or job.workspace_root != binding[0].workspace_root
                    or envelope.get("commit_required") != _writer_spec(run, binding[0])):
                raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
        elif "commit_required" in envelope:
            raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
        model = None if checks else resolve_profile_model(profile, lease.role)
        if not isinstance(payload.get("controls", {}), dict) or model != (payload.get("controls") or {}).get("model"):
            raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
        if expected_controls and (
            envelope.get("enforce_workspace_controls") is not True
            or envelope.get("authority_ceiling") != policy.get("ceiling")
            or payload.get("controls") != {**expected_controls, **({"model": model} if model else {})}
            or set(payload) - keys
        ):
            raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
        if link.link_reason in _CONTINUOUS_LINK_REASONS:
            if not expected_controls or envelope.get("require_cancellation") is not True:
                raise OrchestrationServiceError("STEP_LEASE_JOB_MISMATCH")
            if not _worker_supports_cancellation(self.db.query(Worker).filter(
                Worker.space_id == space_id, Worker.worker_id == worker_id,
            ).one_or_none()):
                raise OrchestrationServiceError("STEP_LEASE_WORKER_CANCELLATION_UNSUPPORTED")
        self._require_authorization(
            space_id=space_id,
            profile=profile,
            run=run,
            step=step,
            command=AcquireWorkStepLeaseCommand(
                mutation_id="validation-only",
                step_id=lease.step_id,
                expected_step_version=lease.resulting_step_version,
                attempt_number=lease.attempt_number,
                profile_id=lease.profile_id,
                worker_id=lease.worker_id,
                runtime_id=lease.runtime_id,
                runtime_generation=lease.runtime_generation,
                role=lease.role,
                lease_ttl_seconds=1,
                handoff_id=lease.handoff_id,
                observed_handoff_sha256=lease.handoff_sha256,
            ),
        )
        try:
            revalidate_job_authorization(self.db, job)
        except HTTPException as error:
            raise OrchestrationServiceError("STEP_LEASE_AUTHORIZATION_REVOKED") from error
        return lease

    def job_lease_watchdog(self, *, space_id: str, worker_id: str, job: Job) -> dict | None:
        """Server-owned claim/heartbeat metadata, never accepted from Job payload."""
        payload = loads_json(resolve_job_payload_json(self.db, job), {})
        envelope = payload.get("work_execution") if isinstance(payload, dict) else None
        if not isinstance(envelope, dict) or envelope.get("enforce_workspace_controls") is not True:
            return None
        lease = self.validate_job_lease(space_id=space_id, worker_id=worker_id, job=job)
        if lease is None or job.status != "running" or job.claimed_at is None:
            raise OrchestrationServiceError("STEP_LEASE_INACTIVE")
        timeout = payload.get("timeout_seconds", self.settings.default_session_job_timeout_seconds)
        if type(timeout) is not int or timeout <= 0:
            raise OrchestrationServiceError("STEP_LEASE_JOB_TIMED_OUT")
        expiry = min(lease.expires_at, job.claimed_at + timedelta(seconds=timeout))
        from app.organization_runtime import execution_deadline
        organization_deadline = execution_deadline(self.db, space_id, lease)
        if organization_deadline is not None:
            expiry = min(expiry, organization_deadline)
        now = utcnow()
        if expiry <= now:
            raise OrchestrationServiceError("STEP_LEASE_INACTIVE")
        return {
            "job_id": job.job_id, "lease_id": lease.lease_id,
            "lease_epoch": lease.lease_epoch, "attempt_number": lease.attempt_number,
            "runtime_id": lease.runtime_id, "runtime_generation": lease.runtime_generation,
            "lease_version": lease.version, "server_now": now.isoformat(),
            "expires_at": expiry.isoformat(),
        }

    def active_job_lease_watchdogs(self, *, space_id: str, worker_id: str, active_job_ids: list[str]) -> list[dict]:
        jobs = self.db.query(Job).filter(
            Job.space_id == space_id, Job.worker_id == worker_id,
            Job.job_id.in_(sorted(set(active_job_ids))[:64]), Job.status == "running",
        ).all()
        snapshots = []
        for job in jobs:
            try:
                snapshot = self.job_lease_watchdog(space_id=space_id, worker_id=worker_id, job=job)
            except OrchestrationServiceError:
                continue
            if snapshot is not None:
                snapshots.append(snapshot)
        return snapshots

    def cancelled_active_work_job_ids(
        self, *, space_id: str, worker_id: str, active_job_ids: list[str],
    ) -> list[str]:
        """Return stop requests only for this worker's canonical strict attempts."""
        reported = sorted(set(active_job_ids))[:64]
        if not reported:
            return []
        rows = self.db.query(Job, WorkStep).join(
            WorkExecutionLink,
            (WorkExecutionLink.job_id == Job.job_id) & (WorkExecutionLink.space_id == Job.space_id),
        ).join(WorkStep, (WorkStep.step_id == WorkExecutionLink.step_id) & (
            WorkStep.space_id == WorkExecutionLink.space_id
        )).filter(
            Job.space_id == space_id, Job.worker_id == worker_id, Job.job_id.in_(reported),
        ).all()
        cancelled: list[str] = []
        for job, step in rows:
            policy = loads_json(step.authority_policy_json, {})
            if not isinstance(policy, dict) or policy.get("enforce_workspace_controls") is not True:
                continue
            control = self.db.query(WorkRunControl).filter(
                WorkRunControl.space_id == space_id, WorkRunControl.run_id == step.run_id,
            ).one_or_none()
            stop = job.status != "running" or step.execution_state in {"cancelled", "failed", "succeeded"}
            stop = stop or (control is not None and control.state == "cancelled")
            if not stop:
                try:
                    stop = self.validate_job_lease(space_id=space_id, worker_id=worker_id, job=job) is None
                except OrchestrationServiceError:
                    stop = True
            if stop:
                cancelled.append(job.job_id)
        return sorted(set(cancelled))

    def renew_active_job_leases(
        self, *, space_id: str, worker_id: str, active_job_ids: list[str],
    ) -> int:
        """Extend only live reported attempts; a heartbeat never revives a fence."""
        now = utcnow()
        worker = self.db.query(Worker).filter(
            Worker.space_id == space_id, Worker.worker_id == worker_id,
        ).one_or_none()
        if (
            worker is None or worker.status != "online"
            or worker.last_heartbeat_at is None
            or worker.last_heartbeat_at <= now - timedelta(seconds=self.settings.heartbeat_offline_seconds)
        ):
            return 0
        # Runtime concurrency is capped at 32. Bound untrusted heartbeat work too.
        reported_ids = sorted(set(active_job_ids))[:64]
        if not reported_ids:
            return 0
        jobs = self.db.query(Job).filter(
            Job.space_id == space_id, Job.worker_id == worker_id,
            Job.job_id.in_(reported_ids), Job.status == "running",
            Job.claimed_at.is_not(None),
        ).all()
        resolved_bodies = resolve_job_bodies_batch(self.db, jobs)
        renewed = 0
        for job in jobs:
            raw_p = resolved_bodies.get(job.job_id, (job.payload_json, None, None))[0]
            payload = loads_json(raw_p, {})
            if not isinstance(payload, dict) or "work_execution" not in payload:
                continue
            try:
                lease = self.validate_job_lease(space_id=space_id, worker_id=worker_id, job=job)
            except OrchestrationServiceError:
                continue
            if lease is None:
                continue
            step = self.db.query(WorkStep).filter(
                WorkStep.space_id == space_id, WorkStep.step_id == lease.step_id,
            ).one()
            control = self.db.query(WorkRunControl).filter(
                WorkRunControl.space_id == space_id, WorkRunControl.run_id == lease.run_id,
            ).one_or_none()
            if step.execution_state not in {"queued", "running", "blocked"} or (
                control is not None and control.state == "cancelled"
            ):
                continue
            timeout = payload.get("timeout_seconds", self.settings.default_session_job_timeout_seconds)
            if type(timeout) is not int or timeout <= 0:
                continue
            assert job.claimed_at is not None
            deadline = job.claimed_at + timedelta(seconds=timeout)
            from app.organization_runtime import execution_deadline
            organization_deadline = execution_deadline(self.db, space_id, lease)
            if organization_deadline is not None:
                deadline = min(deadline, organization_deadline)
            expires_at = min(deadline, now + timedelta(seconds=max(300, worker.heartbeat_interval_seconds * 3)))
            if expires_at <= now or (
                expires_at <= lease.expires_at and lease.expires_at <= deadline
            ):
                continue
            # Compare the active version so a concurrent revocation cannot be
            # overwritten by a renewal computed from an older read.
            changed = self.db.query(WorkStepLease).filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.lease_id == lease.lease_id,
                WorkStepLease.state == "active", WorkStepLease.version == lease.version,
                WorkStepLease.expires_at > now,
            ).update({
                WorkStepLease.expires_at: expires_at,
                WorkStepLease.version: WorkStepLease.version + 1,
                WorkStepLease.updated_at: now,
            }, synchronize_session=False)
            if changed:
                self.db.expire(lease)
                renewed += 1
        self.db.flush()
        return renewed

    def release_job_lease(
        self,
        *,
        space_id: str,
        worker_id: str,
        job: Job,
        terminal_reason: str,
    ) -> WorkStepLease | None:
        lease = self.validate_job_lease(
            space_id=space_id, worker_id=worker_id, job=job
        )
        if lease is None:
            return None
        lease.state = "released"
        lease.terminal_reason = terminal_reason
        lease.version += 1
        lease.updated_at = utcnow()
        self.db.flush()
        return lease

    def fence_job_lease(
        self, *, space_id: str, job: Job, terminal_reason: str
    ) -> WorkStepLease | None:
        payload = loads_json(resolve_job_payload_json(self.db, job), {})
        envelope = payload.get("work_execution") if isinstance(payload, dict) else None
        lease_id = envelope.get("lease_id") if isinstance(envelope, dict) else None
        if not isinstance(lease_id, str):
            return None
        lease = (
            self.db.query(WorkStepLease)
            .join(
                WorkExecutionLink,
                (WorkExecutionLink.space_id == WorkStepLease.space_id)
                & (WorkExecutionLink.step_id == WorkStepLease.step_id)
                & (
                    WorkExecutionLink.attempt_number
                    == WorkStepLease.attempt_number
                ),
            )
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.lease_id == lease_id,
                WorkExecutionLink.job_id == job.job_id,
            )
            .one_or_none()
        )
        if lease is None or lease.state != "active":
            return lease
        lease.state = "revoked"
        lease.terminal_reason = terminal_reason[:120]
        lease.version += 1
        lease.updated_at = utcnow()
        step = (
            self.db.query(WorkStep)
            .filter(
                WorkStep.space_id == space_id,
                WorkStep.step_id == lease.step_id,
            )
            .one_or_none()
        )
        if step is not None and step.execution_state in {
            "not_started",
            "queued",
            "running",
        }:
            step.execution_state = "blocked"
            step.terminal_reason = terminal_reason[:120]
            step.version += 1
            step.updated_at = utcnow()
        self.db.flush()
        return lease

    def revoke(
        self,
        *,
        space_id: str,
        actor_id: str,
        lease_id: str,
        command: RevokeWorkStepLeaseCommand,
    ) -> WorkStepLeaseResult:
        request = command.canonical_request(lease_id)
        replay = self._load_replay(
            space_id,
            actor_id,
            command.mutation_id,
            request,
            operation="revoke_work_step_lease",
        )
        if replay is not None:
            return WorkStepLeaseResult.from_payload(replay)
        lease = self._require_lease(space_id, lease_id)
        if self._materialize_expired(space_id=space_id, step_id=lease.step_id):
            self.db.commit()
            lease = self._require_lease(space_id, lease_id)
        if lease.version != command.expected_version:
            raise OrchestrationServiceError("STEP_LEASE_STALE_LEASE_VERSION")
        if lease.state != "active":
            raise OrchestrationServiceError("STEP_LEASE_NOT_ACTIVE")
        now = utcnow()
        lease.state = "revoked"
        lease.terminal_reason = command.reason
        lease.version += 1
        lease.updated_at = now
        self.db.flush()
        result = self._result(lease)
        self._store_receipt(
            space_id,
            actor_id,
            command.mutation_id,
            "revoke_work_step_lease",
            request,
            result,
        )
        write_event(
            self.db,
            space_id=space_id,
            actor_type="user",
            actor_id=actor_id,
            source_type="work_step_lease",
            source_id=lease.lease_id,
            event_type="orchestration.step_lease.revoked",
            payload={"step_id": lease.step_id, "reason": command.reason},
        )
        self.db.commit()
        return result

    def reassign(
        self,
        *,
        space_id: str,
        actor_id: str,
        lease_id: str,
        command: ReassignWorkStepLeaseCommand,
    ) -> WorkStepLeaseResult:
        request = command.canonical_request(lease_id)
        replay = self._load_replay(
            space_id,
            actor_id,
            command.mutation_id,
            request,
            operation="reassign_work_step_lease",
        )
        if replay is not None:
            return WorkStepLeaseResult.from_payload(replay)
        source = self._require_lease(space_id, lease_id)
        if self._materialize_expired(space_id=space_id, step_id=source.step_id):
            self.db.commit()
            source = self._require_lease(space_id, lease_id)
        if source.version != command.expected_version:
            raise OrchestrationServiceError("STEP_LEASE_STALE_LEASE_VERSION")
        if source.state != "active":
            raise OrchestrationServiceError("STEP_LEASE_NOT_ACTIVE")

        now = utcnow()
        source.state = "revoked"
        source.terminal_reason = command.reason
        source.version += 1
        source.updated_at = now
        self.db.flush()
        self._cancel_superseded_execution(source=source, reason=command.reason, at=now)
        acquire_command = AcquireWorkStepLeaseCommand(
            mutation_id=command.mutation_id,
            step_id=source.step_id,
            expected_step_version=command.expected_step_version,
            attempt_number=source.attempt_number + 1,
            profile_id=command.profile_id,
            worker_id=command.worker_id,
            runtime_id=command.runtime_id,
            runtime_generation=command.runtime_generation,
            role=command.role,
            lease_ttl_seconds=command.lease_ttl_seconds,
            handoff_id=command.handoff_id,
            observed_handoff_sha256=command.observed_handoff_sha256,
        )
        replacement, result = self._acquire_core(
            space_id=space_id,
            actor_id=actor_id,
            command=acquire_command,
            link_reason="manual_reassignment",
        )
        self._store_receipt(
            space_id,
            actor_id,
            command.mutation_id,
            "reassign_work_step_lease",
            request,
            result,
        )
        write_event(
            self.db,
            space_id=space_id,
            actor_type="user",
            actor_id=actor_id,
            source_type="work_step_lease",
            source_id=source.lease_id,
            event_type="orchestration.step_lease.reassigned",
            payload={
                "step_id": source.step_id,
                "replacement_lease_id": replacement.lease_id,
                "replacement_attempt_number": replacement.attempt_number,
                "reason": command.reason,
            },
        )
        self._write_acquired_event(space_id, actor_id, replacement)
        self.db.commit()
        return result

    def _cancel_superseded_execution(
        self, *, source: WorkStepLease, reason: str, at: datetime
    ) -> None:
        link = (
            self.db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.space_id == source.space_id,
                WorkExecutionLink.step_id == source.step_id,
                WorkExecutionLink.attempt_number == source.attempt_number,
            )
            .one_or_none()
        )
        if link is None or link.job_id is None:
            return
        job = (
            self.db.query(Job)
            .filter(Job.space_id == source.space_id, Job.job_id == link.job_id)
            .with_for_update()
            .one_or_none()
        )
        if job is None or job.status not in {"queued", "running"}:
            return
        job.status = "cancelled"
        update_job_bodies(self.db, job, error_text=f"Superseded by Work Step reassignment: {reason}"[:500])
        job.completed_at = at
        job.updated_at = at
        execution = (
            self.db.query(AgentTaskExecution)
            .filter(
                AgentTaskExecution.space_id == source.space_id,
                AgentTaskExecution.job_id == job.job_id,
            )
            .one_or_none()
        )
        if execution is not None:
            execution.status = "cancelled"
            execution.updated_at = at
        self.db.flush()

    def _cancel_run(
        self, *, space_id: str, run_id: str, reason: str, at: datetime
    ) -> None:
        run = (
            self.db.query(WorkRun)
            .filter(WorkRun.space_id == space_id, WorkRun.run_id == run_id)
            .with_for_update()
            .one_or_none()
        )
        if run is None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_FOUND")
        if run.state != "active":
            raise OrchestrationServiceError("ORCHESTRATION_RUN_NOT_ACTIVE")

        leases = (
            self.db.query(WorkStepLease)
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.run_id == run_id,
                WorkStepLease.state == "active",
            )
            .with_for_update()
            .all()
        )
        for lease in leases:
            lease.state = "revoked"
            lease.terminal_reason = "run_cancelled"
            lease.version += 1
            lease.updated_at = at

        job_ids = [
            job_id
            for (job_id,) in self.db.query(WorkExecutionLink.job_id)
            .filter(
                WorkExecutionLink.space_id == space_id,
                WorkExecutionLink.run_id == run_id,
                WorkExecutionLink.job_id.is_not(None),
            )
            .all()
            if job_id is not None
        ]
        if job_ids:
            jobs = (
                self.db.query(Job)
                .filter(
                    Job.space_id == space_id,
                    Job.job_id.in_(job_ids),
                    Job.status.in_(("queued", "running")),
                )
                .with_for_update()
                .all()
            )
            cancelled_job_ids = [job.job_id for job in jobs]
            for job in jobs:
                job.status = "cancelled"
                update_job_bodies(self.db, job, error_text=f"Work Run cancelled: {reason}"[:500])
                job.completed_at = at
                job.updated_at = at
            if cancelled_job_ids:
                executions = (
                    self.db.query(AgentTaskExecution)
                    .filter(
                        AgentTaskExecution.space_id == space_id,
                        AgentTaskExecution.job_id.in_(cancelled_job_ids),
                    )
                    .all()
                )
                for execution in executions:
                    execution.status = "cancelled"
                    execution.updated_at = at

        steps = (
            self.db.query(WorkStep)
            .filter(
                WorkStep.space_id == space_id,
                WorkStep.run_id == run_id,
                WorkStep.execution_state.not_in(
                    ("succeeded", "failed", "cancelled")
                ),
            )
            .with_for_update()
            .all()
        )
        for step in steps:
            step.execution_state = "cancelled"
            step.terminal_reason = reason
            step.version += 1
            step.updated_at = at

        run.state = "cancelled"
        run.terminal_reason = reason
        run.terminal_at = at
        run.version += 1
        run.updated_at = at
        head = (
            self.db.query(WorkTaskHead)
            .filter(
                WorkTaskHead.space_id == space_id,
                WorkTaskHead.task_head_id == run.task_head_id,
                WorkTaskHead.current_run_id == run_id,
            )
            .with_for_update()
            .one_or_none()
        )
        if head is not None:
            head.execution_state = "cancelled"
            head.attention_state = "none"
            head.projection_revision += 1
            head.updated_at = at
            legacy = (
                self.db.query(AgentTask)
                .filter(
                    AgentTask.space_id == space_id,
                    AgentTask.task_id == run.task_id,
                )
                .one_or_none()
            )
            if legacy is not None:
                legacy.status = project_legacy_task_status(
                    head.lifecycle_state,
                    head.execution_state,
                    head.review_state,
                    head.attention_state,
                )
                legacy.updated_at = at
        self.db.flush()

    def _acquire_core(
        self,
        *,
        space_id: str,
        actor_id: str,
        command: AcquireWorkStepLeaseCommand,
        link_reason: str = "scheduler_assignment",
    ) -> tuple[WorkStepLease, WorkStepLeaseResult]:
        if not 1 <= command.lease_ttl_seconds <= 86_400:
            raise OrchestrationServiceError("STEP_LEASE_TTL_INVALID")

        step = (
            self.db.query(WorkStep)
            .filter(WorkStep.space_id == space_id, WorkStep.step_id == command.step_id)
            .with_for_update()
            .one_or_none()
        )
        if step is None:
            raise OrchestrationServiceError("STEP_LEASE_STEP_NOT_FOUND")
        self._materialize_expired(space_id=space_id, step_id=step.step_id)
        run = (
            self.db.query(WorkRun)
            .filter(WorkRun.space_id == space_id, WorkRun.run_id == step.run_id)
            .one_or_none()
        )
        if run is None or run.state != "active":
            raise OrchestrationServiceError("STEP_LEASE_RUN_NOT_ACTIVE")
        from app.organization_runtime import work_guard
        try:
            work_guard(self.db, space_id, run.task_head_id, profile_id=command.profile_id, role=command.role)
        except HTTPException as error:
            raise OrchestrationServiceError(error.detail.get("code", "ORGANIZATION_AUTHORIZATION_CHANGED")) from error
        run_control = (
            self.db.query(WorkRunControl)
            .filter(
                WorkRunControl.space_id == space_id,
                WorkRunControl.run_id == run.run_id,
            )
            .with_for_update()
            .one_or_none()
        )
        if run_control is not None and run_control.state == "paused":
            raise OrchestrationServiceError("ORCHESTRATION_RUN_PAUSED")
        if run_control is not None and run_control.state == "cancelled":
            raise OrchestrationServiceError("STEP_LEASE_RUN_NOT_ACTIVE")
        # Separate worker identities can point at nested directories on the same
        # machine. Serialize the short admission transaction across those rows,
        # not the work itself. SQLite already serializes the preceding writes.
        self.db.query(Space.space_id).filter(Space.space_id == space_id).with_for_update(key_share=True).one()
        if command.attempt_number < 1:
            raise OrchestrationServiceError("STEP_LEASE_ATTEMPT_INVALID")
        existing = (
            self.db.query(WorkStepLease)
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.step_id == step.step_id,
                WorkStepLease.attempt_number == command.attempt_number,
            )
            .one_or_none()
        )
        if existing is not None:
            raise OrchestrationServiceError("STEP_LEASE_ATTEMPT_EXISTS")
        if step.version != command.expected_step_version:
            raise OrchestrationServiceError("STEP_LEASE_STALE_VERSION")
        if step.execution_state not in {"not_started", "queued", "blocked"}:
            raise OrchestrationServiceError("STEP_LEASE_STEP_NOT_READY")
        readiness = self._evaluate_run_readiness(space_id=space_id, run=run)
        selected_readiness = next(
            (item for item in readiness.steps if item.step_id == step.step_id), None
        )
        if selected_readiness is None:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_GRAPH_INVALID")
        if selected_readiness.status != "ready":
            if selected_readiness.reason_codes and selected_readiness.reason_codes[0] in {
                "dependencies_incomplete",
                "dependency_failed",
            }:
                raise OrchestrationServiceError("STEP_LEASE_DEPENDENCIES_NOT_READY")
            raise OrchestrationServiceError("STEP_LEASE_STEP_NOT_READY")

        profile = (
            self.db.query(AgentProfile)
            .filter(
                AgentProfile.space_id == space_id,
                AgentProfile.profile_id == command.profile_id,
            )
            .one_or_none()
        )
        if profile is None or profile.status != "ready":
            raise OrchestrationServiceError("STEP_LEASE_AGENT_UNAVAILABLE")
        execution_controls = _workspace_execution_controls(profile.provider, loads_json(step.authority_policy_json, {}))
        profile_roles = set(loads_json(profile.allowed_roles_json, []))
        profile_capabilities = set(loads_json(profile.capabilities_json, []))
        required_capabilities = set(loads_json(step.required_capabilities_json, []))
        if command.role not in profile_roles or not required_capabilities.issubset(
            profile_capabilities
        ):
            raise OrchestrationServiceError("STEP_LEASE_AGENT_INCOMPATIBLE")

        worker = (
            self.db.query(Worker)
            .filter(Worker.space_id == space_id, Worker.worker_id == command.worker_id)
            .with_for_update()
            .one_or_none()
        )
        runtime = (
            self.db.query(RuntimeInstance)
            .filter(
                RuntimeInstance.space_id == space_id,
                RuntimeInstance.runtime_id == command.runtime_id,
            )
            .one_or_none()
        )
        if runtime is None:
            raise OrchestrationServiceError("STEP_LEASE_RUNTIME_FENCED")
        if worker is None or runtime.owner_worker_id != command.worker_id:
            raise OrchestrationServiceError("STEP_LEASE_WORKER_MISMATCH")
        checks = _verification_checks(self.db, run, step)
        if checks and (command.role != "verifier" or not _supports_checks(worker, checks)):
            raise OrchestrationServiceError("STEP_LEASE_VERIFICATION_UNSUPPORTED")
        if _records_commit(self.db, run, step) and not _supports_checks(worker, {"criterion-1": "git_diff"}):
            raise OrchestrationServiceError("STEP_LEASE_VERIFICATION_UNSUPPORTED")
        if execution_controls and not _worker_supports_workspace_controls(worker):
            raise OrchestrationServiceError("STEP_LEASE_WORKER_CONTROLS_UNSUPPORTED")
        if link_reason in _CONTINUOUS_LINK_REASONS and (
            not execution_controls or not _worker_supports_cancellation(worker)
        ):
            raise OrchestrationServiceError("STEP_LEASE_WORKER_CANCELLATION_UNSUPPORTED")
        if worker.status != "online":
            raise OrchestrationServiceError("STEP_LEASE_WORKER_UNAVAILABLE")
        selector = loads_json(profile.worker_selector_json, {})
        selected_workers = set(selector.get("worker_ids", [])) if isinstance(selector, dict) else set()
        if selected_workers and command.worker_id not in selected_workers:
            raise OrchestrationServiceError("STEP_LEASE_WORKER_MISMATCH")
        conversation = self.db.get(RuntimeConversation, runtime.conversation_id)
        if (
            runtime.lifecycle_state != "active"
            or runtime.generation != command.runtime_generation
            or conversation is None
            or conversation.space_id != space_id
            or conversation.active_generation != command.runtime_generation
        ):
            raise OrchestrationServiceError("STEP_LEASE_RUNTIME_FENCED")
        if conversation.provider != profile.provider:
            raise OrchestrationServiceError("STEP_LEASE_AGENT_INCOMPATIBLE")

        self._require_authorization(
            space_id=space_id,
            profile=profile,
            run=run,
            command=command,
            step=step,
        )
        active_count = (
            self.db.query(func.count(WorkStepLease.lease_id))
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.profile_id == profile.profile_id,
                WorkStepLease.state == "active",
                WorkStepLease.expires_at > utcnow(),
            )
            .scalar()
            or 0
        )
        if active_count >= profile.max_concurrency:
            raise OrchestrationServiceError("STEP_LEASE_CAPACITY_EXHAUSTED")
        self._require_handoff(
            space_id, command, step, receiver_provider=profile.provider
        )
        budget_cost_units = self._reserve_run_budget(
            control=run_control,
            profile=profile,
            actor_id=actor_id,
        )

        blocker = self._parallel_blocker(run, step)
        if blocker:
            raise OrchestrationServiceError("STEP_LEASE_" + blocker.upper())
        if command.worker_id in self._busy_workers(space_id, run.project_id):
            raise OrchestrationServiceError("STEP_LEASE_WORKSPACE_BUSY")

        previous_epoch = (
            self.db.query(func.max(WorkStepLease.lease_epoch))
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.step_id == step.step_id,
            )
            .scalar()
            or 0
        )
        now = utcnow()
        acquired_version = step.version
        step.execution_state = "queued"
        step.version += 1
        step.updated_at = now
        lease = WorkStepLease(
            lease_id=new_id("wsl"),
            space_id=space_id,
            run_id=run.run_id,
            step_id=step.step_id,
            attempt_number=command.attempt_number,
            profile_id=profile.profile_id,
            worker_id=worker.worker_id,
            runtime_id=runtime.runtime_id,
            runtime_generation=runtime.generation,
            role=command.role,
            lease_epoch=previous_epoch + 1,
            acquired_step_version=acquired_version,
            resulting_step_version=step.version,
            handoff_id=command.handoff_id,
            handoff_sha256=command.observed_handoff_sha256,
            budget_cost_units=budget_cost_units,
            state="active",
            version=1,
            issued_at=now,
            expires_at=now + timedelta(seconds=command.lease_ttl_seconds),
            updated_at=now,
        )
        self.db.add(lease)
        self.db.flush()
        from app.organization_runtime import reserve_attempt
        try:
            reserve_attempt(self.db, space_id, run.task_head_id, lease, profile.profile_id)
        except HTTPException as error:
            raise OrchestrationServiceError(error.detail.get("code", "ORGANIZATION_ADMISSION_DENIED")) from error
        self._create_execution(
            space_id=space_id,
            actor_id=actor_id,
            run=run,
            step=step,
            lease=lease,
            profile=profile,
            conversation=conversation,
            link_reason=link_reason,
        )
        result = self._result(lease)
        return lease, result

    def _evaluate_run_readiness(
        self, *, space_id: str, run: WorkRun
    ) -> WorkRunReadinessResult:
        steps = (
            self.db.query(WorkStep)
            .filter(WorkStep.space_id == space_id, WorkStep.run_id == run.run_id)
            .order_by(WorkStep.sequence_hint.asc(), WorkStep.step_id.asc())
            .all()
        )
        dependencies = (
            self.db.query(WorkStepDependency)
            .filter(
                WorkStepDependency.space_id == space_id,
                WorkStepDependency.run_id == run.run_id,
            )
            .order_by(
                WorkStepDependency.prerequisite_step_id.asc(),
                WorkStepDependency.dependent_step_id.asc(),
            )
            .all()
        )
        active_lease_step_ids = {
            step_id
            for (step_id,) in self.db.query(WorkStepLease.step_id)
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.run_id == run.run_id,
                WorkStepLease.state == "active",
                WorkStepLease.expires_at > utcnow(),
            )
            .all()
        }
        active_job_step_ids = {
            step_id
            for (step_id,) in self.db.query(WorkExecutionLink.step_id)
            .join(Job, Job.job_id == WorkExecutionLink.job_id)
            .filter(
                WorkExecutionLink.space_id == space_id,
                WorkExecutionLink.run_id == run.run_id,
                Job.space_id == space_id,
                Job.status.in_(("queued", "running")),
            )
            .all()
        }
        active_execution_step_ids = active_lease_step_ids | active_job_step_ids
        try:
            explanation = evaluate_run_readiness(
                run_state=run.state,
                steps=[
                    StepReadinessInput(
                        step_id=item.step_id,
                        sequence_hint=item.sequence_hint,
                        execution_state=(
                            "blocked"
                            if item.execution_state == "queued"
                            and item.step_id not in active_execution_step_ids
                            else item.execution_state
                        ),
                    )
                    for item in steps
                ],
                dependencies=[
                    StepDependencyInput(
                        prerequisite_step_id=item.prerequisite_step_id,
                        dependent_step_id=item.dependent_step_id,
                    )
                    for item in dependencies
                ],
            )
        except ValueError as error:
            raise OrchestrationServiceError("ORCHESTRATION_RUN_GRAPH_INVALID") from error
        step_by_id = {item.step_id: item for item in steps}
        return WorkRunReadinessResult(
            run_id=run.run_id,
            run_version=run.version,
            run_state=explanation.run_state,
            dispatchable=explanation.dispatchable,
            reason_codes=explanation.reason_codes,
            ready_step_ids=explanation.ready_step_ids,
            steps=tuple(
                WorkStepReadinessResult(
                    step_id=item.step_id,
                    step_version=step_by_id[item.step_id].version,
                    execution_state=step_by_id[item.step_id].execution_state,
                    status=item.status,
                    reason_codes=(
                        ("orphaned_queue_recovery",)
                        if step_by_id[item.step_id].execution_state == "queued"
                        and item.status == "ready"
                        else item.reason_codes
                    ),
                    blocking_step_ids=item.blocking_step_ids,
                )
                for item in explanation.steps
            ),
        )

    def _parallel_blocker(self, run: WorkRun, step: WorkStep) -> str | None:
        active = self.db.query(WorkStep).join(
            WorkStepLease, WorkStepLease.step_id == WorkStep.step_id,
        ).filter(
            WorkStepLease.space_id == run.space_id, WorkStepLease.run_id == run.run_id,
            WorkStepLease.state == "active", WorkStepLease.expires_at > utcnow(),
        ).all()
        if not active:
            return None
        if len(active) >= 4:
            return "parallel_limit"
        if (not _run_checks(self.db, run)
                or any(s.kind not in {"implement", "plan", "research", "review"}
                       or loads_json(s.authority_policy_json, {}).get("enforce_workspace_controls") is not True
                       for s in [step, *active])):
            return "serial_execution_required"
        return None

    def _busy_workers(self, space_id: str, project_id: str) -> set[str]:
        # Compare path components on the same host, including distinct worker
        # identities. A second lease for the same directory must wait.
        import posixpath

        def path(root, system):
            value = posixpath.normpath(root.replace("\\", "/")).rstrip("/") + "/"
            return value.casefold() if system.lower().startswith("win") else value

        active = self.db.query(Worker, Job.workspace_root).join(
            WorkStepLease, WorkStepLease.worker_id == Worker.worker_id,
        ).join(WorkExecutionLink, and_(
            WorkExecutionLink.step_id == WorkStepLease.step_id,
            WorkExecutionLink.attempt_number == WorkStepLease.attempt_number,
        )).join(Job, Job.job_id == WorkExecutionLink.job_id).filter(
            Worker.space_id == space_id, WorkStepLease.space_id == space_id,
            WorkExecutionLink.space_id == space_id, Job.space_id == space_id,
            WorkStepLease.state == "active", WorkStepLease.expires_at > utcnow(),
        ).all()
        if not active:
            return set()
        bindings = self.db.query(Worker, WorkspaceBinding.workspace_root).join(
            WorkspaceBinding, WorkspaceBinding.worker_id == Worker.worker_id,
        ).filter(Worker.space_id == space_id, WorkspaceBinding.space_id == space_id,
                 WorkspaceBinding.project_id == project_id, WorkspaceBinding.state == "active").all()
        busy = set()
        for worker, root in bindings:
            target = path(root or "/", worker.os)
            for other, current in active:
                if (worker.worker_id != other.worker_id
                        and worker.machine_name.strip().casefold() != other.machine_name.strip().casefold()):
                    continue
                existing = path(current or "/", worker.os)
                if not current or not root or target.startswith(existing) or existing.startswith(target):
                    busy.add(worker.worker_id)
                    break
        return busy

    def _resolve_automatic_assignment(
        self,
        *,
        space_id: str,
        actor_id: str,
        run: WorkRun,
        step: WorkStep,
        role: str,
        run_control: WorkRunControl | None = None,
        source_lease: WorkStepLease | None = None,
        require_cancellation: bool = False,
    ) -> tuple[dict[str, str | int] | None, tuple[str, ...]]:
        if (
            run_control is not None
            and run_control.max_attempts is not None
            and run_control.reserved_attempts >= run_control.max_attempts
        ):
            return None, ("budget_exhausted",)
        blocker = self._parallel_blocker(run, step)
        if blocker:
            return None, (blocker,)
        busy_workers = self._busy_workers(space_id, run.project_id)
        reachable_workers = (
            self.db.query(Worker)
            .filter(Worker.space_id == space_id, Worker.status == "online")
            .order_by(Worker.worker_id.asc())
            .all()
        )
        policy = loads_json(step.authority_policy_json, {})
        strict_controls = isinstance(policy, dict) and policy.get("enforce_workspace_controls") is True
        if require_cancellation and not strict_controls:
            return None, ("workspace_controls_required",)
        unsupported_workers = strict_controls and any(
            not _worker_supports_workspace_controls(worker) for worker in reachable_workers
        )
        actor = load_delegated_actor(self.db, space_id, actor_id)
        authorized_worker_ids: set[str] = set()
        for worker in reachable_workers:
            try:
                require_worker_access(self.db, actor, worker.worker_id, "worker.execute")
            except HTTPException:
                continue
            if require_cancellation and (
                worker.last_heartbeat_at is None
                or worker.last_heartbeat_at <= utcnow() - timedelta(seconds=self.settings.heartbeat_offline_seconds)
            ):
                continue
            authorized_worker_ids.add(worker.worker_id)
        checks = _verification_checks(self.db, run, step)
        if _records_commit(self.db, run, step):
            checks = {"criterion-1": "git_diff"}
        if checks and not any(_supports_checks(w, checks) for w in reachable_workers
                              if w.worker_id in authorized_worker_ids):
            return None, ("verification_unsupported",)
        reachable_worker_ids = [
            worker.worker_id for worker in reachable_workers
            if (not strict_controls or _worker_supports_workspace_controls(worker))
            and (not require_cancellation or _worker_supports_cancellation(worker))
            and worker.worker_id in authorized_worker_ids
            and _supports_checks(worker, checks)
            and worker.worker_id not in busy_workers
        ]
        if not reachable_worker_ids and authorized_worker_ids and authorized_worker_ids <= busy_workers:
            return None, ("workspace_busy",)
        explanation = AgentPoolService(self.db).explain_project_assignment(
            space_id=space_id,
            project_id=run.project_id,
            task_head_id=run.task_head_id,
            role=role,
            required_capabilities=loads_json(step.required_capabilities_json, []),
            reachable_worker_ids=reachable_worker_ids,
            preferred_providers=[],
            viewer_user_id=actor_id,
        )
        profiles = {
            profile.profile_id: profile
            for profile in self.db.query(AgentProfile)
            .filter(AgentProfile.space_id == space_id)
            .all()
        }
        rejected_reasons: list[str] = ["worker_controls_unsupported"] if unsupported_workers else []
        if busy_workers & authorized_worker_ids:
            rejected_reasons.insert(0, "workspace_busy")
        if require_cancellation and any(not _worker_supports_cancellation(worker) for worker in reachable_workers):
            rejected_reasons.append("worker_cancellation_unsupported")

        def reject(reason: str) -> None:
            if reason not in rejected_reasons:
                rejected_reasons.append(reason)

        from app.organization_runtime import review_exclusions
        excluded_profiles, excluded_runtimes = review_exclusions(self.db, space_id, run.task_head_id, run.run_id) if role == "reviewer" else (set(), set())
        for explained in explanation.candidates:
            for reason in explained.reason_codes:
                reject(reason)
            if not explained.eligible or explained.selected_worker_id is None:
                continue
            if explained.profile_id in excluded_profiles:
                reject("organization_independent_review_required")
                continue
            profile = profiles.get(explained.profile_id)
            if profile is None:
                reject("profile_unavailable")
                continue
            from app.organization_runtime import work_guard
            try:
                work_guard(self.db, space_id, run.task_head_id, profile_id=profile.profile_id, role=role)
            except HTTPException as error:
                reject(str(error.detail.get("code", "organization_unavailable")))
                continue
            try:
                _workspace_execution_controls(profile.provider, loads_json(step.authority_policy_json, {}))
            except OrchestrationServiceError:
                reject("provider_controls_unsupported")
                continue
            if (
                run_control is not None
                and run_control.max_cost_units is not None
                and run_control.reserved_cost_units + profile.cost_priority
                > run_control.max_cost_units
            ):
                reject("budget_cost_exceeded")
                continue
            worker_id = explained.selected_worker_id
            bindings = (
                self.db.query(WorkspaceBinding)
                .filter(
                    WorkspaceBinding.space_id == space_id,
                    WorkspaceBinding.project_id == run.project_id,
                    WorkspaceBinding.worker_id == worker_id,
                    WorkspaceBinding.state == "active",
                )
                .order_by(WorkspaceBinding.workspace_binding_id.asc())
                .all()
            )
            if not bindings:
                reject("workspace_unavailable")
                continue
            if len(bindings) > 1:
                reject("workspace_ambiguous")
                continue
            target = (
                self.db.query(RuntimeInstance, RuntimeConversation, AgentSession)
                .join(
                    RuntimeConversation,
                    RuntimeConversation.conversation_id
                    == RuntimeInstance.conversation_id,
                )
                .join(
                    AgentSession,
                    (AgentSession.space_id == RuntimeConversation.space_id)
                    & (AgentSession.session_id == RuntimeConversation.compat_session_id),
                )
                .filter(
                    RuntimeInstance.space_id == space_id,
                    RuntimeInstance.runtime_id.not_in(excluded_runtimes),
                    RuntimeInstance.owner_worker_id == worker_id,
                    RuntimeInstance.lifecycle_state == "active",
                    RuntimeInstance.generation == RuntimeConversation.active_generation,
                    RuntimeConversation.provider == profile.provider,
                    AgentSession.worker_id == worker_id,
                    AgentSession.backend == profile.provider,
                    self._session_workspace_filter(space_id, worker_id, bindings[0].workspace_root),
                    AgentSession.archived_at.is_(None),
                )
                .order_by(
                    RuntimeInstance.last_seen_at.desc(),
                    RuntimeInstance.runtime_id.asc(),
                )
                .first()
            )
            if target is None:
                reject("runtime_unavailable")
                continue
            runtime, _, _ = target
            authorization_command = AcquireWorkStepLeaseCommand(
                mutation_id="automatic-assignment-validation",
                step_id=step.step_id,
                expected_step_version=step.version,
                attempt_number=1,
                profile_id=profile.profile_id,
                worker_id=worker_id,
                runtime_id=runtime.runtime_id,
                runtime_generation=runtime.generation,
                role=role,
                lease_ttl_seconds=1,
            )
            try:
                self._require_authorization(
                    space_id=space_id,
                    profile=profile,
                    run=run,
                    step=step,
                    command=authorization_command,
                )
            except OrchestrationServiceError as error:
                if str(error) != "STEP_LEASE_AGENT_NOT_AUTHORIZED":
                    raise
                reject("authority_exceeded")
                continue
            assignment: dict[str, str | int] = {
                "profile_id": profile.profile_id,
                "worker_id": worker_id,
                "runtime_id": runtime.runtime_id,
                "runtime_generation": runtime.generation,
            }
            if explained.selected_model and not (checks and step.kind == "test"):
                assignment["model"] = explained.selected_model
            if source_lease is not None:
                handoff = self._accepted_handoff_for_receiver(
                    space_id=space_id,
                    step=step,
                    source_lease=source_lease,
                    role=role,
                    worker_id=worker_id,
                    provider=profile.provider,
                    runtime=runtime,
                )
                if handoff is None:
                    reject("handoff_not_acknowledged")
                    continue
                assignment["handoff_id"] = handoff.handoff_id
                assignment["handoff_sha256"] = handoff.envelope_sha256
            return assignment, ()
        if "budget_cost_exceeded" in rejected_reasons:
            return None, ("budget_exhausted",)
        if "workspace_busy" in rejected_reasons:
            return None, tuple(rejected_reasons)
        return None, tuple(["no_eligible_agent", *rejected_reasons])

    def _accepted_handoff_for_receiver(
        self,
        *,
        space_id: str,
        step: WorkStep,
        source_lease: WorkStepLease,
        role: str,
        worker_id: str,
        provider: str,
        runtime: RuntimeInstance,
    ) -> WorkHandoff | None:
        version_is_recoverable = (
            step.version == source_lease.resulting_step_version
            or (
                source_lease.state in {"expired", "revoked"}
                and step.execution_state == "blocked"
                and step.terminal_reason == source_lease.terminal_reason
                and step.version == source_lease.resulting_step_version + 1
            )
        )
        if not version_is_recoverable:
            return None
        source_link = (
            self.db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.space_id == space_id,
                WorkExecutionLink.step_id == step.step_id,
                WorkExecutionLink.attempt_number == source_lease.attempt_number,
            )
            .one_or_none()
        )
        if source_link is None:
            return None
        handoffs = (
            self.db.query(WorkHandoff)
            .filter(
                WorkHandoff.space_id == space_id,
                WorkHandoff.run_id == step.run_id,
                WorkHandoff.step_id == step.step_id,
                WorkHandoff.execution_link_id == source_link.execution_link_id,
                WorkHandoff.step_version == source_lease.resulting_step_version,
                WorkHandoff.requested_role == role,
            )
            .order_by(WorkHandoff.created_at.desc(), WorkHandoff.handoff_id.asc())
            .all()
        )
        expected_capabilities = set(loads_json(step.required_capabilities_json, []))
        expected_authority = loads_json(step.authority_policy_json, {})
        for handoff in handoffs:
            if (
                set(loads_json(handoff.required_capabilities_json, []))
                != expected_capabilities
                or loads_json(handoff.authority_policy_json, {})
                != expected_authority
            ):
                continue
            receipt = (
                self.db.query(WorkHandoffReceipt.handoff_receipt_id)
                .filter(
                    WorkHandoffReceipt.space_id == space_id,
                    WorkHandoffReceipt.handoff_id == handoff.handoff_id,
                    WorkHandoffReceipt.receiver_worker_id == worker_id,
                    WorkHandoffReceipt.receiver_provider == provider,
                    WorkHandoffReceipt.receiver_runtime_id == runtime.runtime_id,
                    WorkHandoffReceipt.receiver_runtime_generation
                    == runtime.generation,
                    WorkHandoffReceipt.observed_envelope_sha256
                    == handoff.envelope_sha256,
                    WorkHandoffReceipt.decision == "accepted",
                )
                .one_or_none()
            )
            if receipt is not None:
                return handoff
        return None

    @staticmethod
    def _dispatch_decision(
        *,
        step: WorkStep,
        role: str,
        state: str,
        reason_codes: tuple[str, ...] = (),
        assignment: dict[str, str | int] | None = None,
        lease_id: str | None = None,
    ) -> WorkRunDispatchDecisionResult:
        assignment = assignment or {}
        runtime_generation = assignment.get("runtime_generation")
        return WorkRunDispatchDecisionResult(
            step_id=step.step_id,
            step_version=step.version,
            role=role,
            state=state,
            selected_profile_id=(
                str(assignment["profile_id"]) if "profile_id" in assignment else None
            ),
            selected_worker_id=(
                str(assignment["worker_id"]) if "worker_id" in assignment else None
            ),
            selected_runtime_id=(
                str(assignment["runtime_id"]) if "runtime_id" in assignment else None
            ),
            selected_runtime_generation=(
                int(runtime_generation) if runtime_generation is not None else None
            ),
            selected_model=str(assignment["model"]) if "model" in assignment else None,
            lease_id=lease_id,
            reason_codes=reason_codes,
        )

    def _session_workspace_filter(self, space_id: str, worker_id: str, root: str):
        worker = self.db.query(Worker).filter(
            Worker.space_id == space_id, Worker.worker_id == worker_id,
        ).one_or_none()
        normalized = root.replace("\\", "/").rstrip("/")
        session_root = func.rtrim(func.replace(AgentSession.workspace_root, "\\", "/"), "/")
        if worker is not None and worker.os.lower().startswith("win"):
            return func.lower(session_root) == normalized.lower()
        return session_root == normalized

    def _create_execution(
        self,
        *,
        space_id: str,
        actor_id: str,
        run: WorkRun,
        step: WorkStep,
        lease: WorkStepLease,
        profile: AgentProfile,
        conversation: RuntimeConversation,
        link_reason: str,
    ) -> WorkExecutionLink:
        task = (
            self.db.query(AgentTask)
            .filter(AgentTask.space_id == space_id, AgentTask.task_id == run.task_id)
            .with_for_update()
            .one_or_none()
        )
        if task is None:
            raise OrchestrationServiceError("STEP_LEASE_TASK_NOT_FOUND")
        revision = (
            self.db.query(WorkTaskRevision)
            .filter(
                WorkTaskRevision.space_id == space_id,
                WorkTaskRevision.task_revision_id == run.task_revision_id,
            )
            .one_or_none()
        )
        if revision is None:
            raise OrchestrationServiceError("STEP_LEASE_TASK_NOT_FOUND")
        bindings = (
            self.db.query(WorkspaceBinding)
            .filter(
                WorkspaceBinding.space_id == space_id,
                WorkspaceBinding.project_id == run.project_id,
                WorkspaceBinding.worker_id == lease.worker_id,
                WorkspaceBinding.state == "active",
            )
            .order_by(WorkspaceBinding.workspace_binding_id.asc())
            .all()
        )
        if not bindings:
            raise OrchestrationServiceError("STEP_LEASE_WORKSPACE_UNAVAILABLE")
        if len(bindings) != 1:
            raise OrchestrationServiceError("STEP_LEASE_WORKSPACE_AMBIGUOUS")
        binding = bindings[0]
        session = (
            self.db.query(AgentSession)
            .filter(
                AgentSession.space_id == space_id,
                AgentSession.session_id == conversation.compat_session_id,
                AgentSession.worker_id == lease.worker_id,
                AgentSession.backend == profile.provider,
                self._session_workspace_filter(space_id, lease.worker_id, binding.workspace_root),
                AgentSession.archived_at.is_(None),
            )
            .one_or_none()
        )
        if session is None:
            raise OrchestrationServiceError("STEP_LEASE_SESSION_UNAVAILABLE")

        task_attempt = (
            self.db.query(func.max(AgentTaskExecution.attempt_number))
            .filter(
                AgentTaskExecution.space_id == space_id,
                AgentTaskExecution.task_id == task.task_id,
            )
            .scalar()
            or 0
        ) + 1
        criteria = loads_json(revision.acceptance_criteria_json, [])
        criterion_lines = []
        for index, criterion in enumerate(criteria):
            if not isinstance(criterion, dict):
                continue
            key = str(criterion.get("key") or f"criterion-{index + 1}")
            text = str(
                criterion.get("text")
                or criterion.get("title")
                or criterion.get("description")
                or key
            )
            criterion_lines.append(f"- [{key}] {text}")
        prompt = (
            "You are executing an AgentHub Work Contract, not a chat request.\n\n"
            f"# Work: {revision.canonical_title}\n\n"
            f"## Goal\n{revision.canonical_brief_markdown}\n\n"
            f"## Current Step: {step.title}\n"
            f"Role: {lease.role}\n"
            f"Objective: {step.objective_markdown}\n\n"
            "## Acceptance criteria\n"
            + ("\n".join(criterion_lines) or "- Produce verifiable evidence for this Step.")
            + "\n\n## Continuity\n"
            + (
                f"Resume from acknowledged Handoff {lease.handoff_id} "
                f"({lease.handoff_sha256}).\n"
                if lease.handoff_id
                else "This is the first Attempt for this Step.\n"
            )
            + "Record checkpoints when continuity changes. Return evidence tied to the acceptance criteria."
        )
        execution_envelope = {
            "schema": "orchestration.work-execution.v1",
            "run_id": run.run_id,
            "step_id": step.step_id,
            "attempt_number": lease.attempt_number,
            "lease_id": lease.lease_id,
            "lease_epoch": lease.lease_epoch,
            "runtime_id": lease.runtime_id,
            "runtime_generation": lease.runtime_generation,
            "profile_id": profile.profile_id,
            "handoff_id": lease.handoff_id,
            "handoff_sha256": lease.handoff_sha256,
        }
        from app.organization_runtime import execution_context
        prompt += execution_context(self.db, space_id, run.task_head_id)
        policy = loads_json(step.authority_policy_json, {})
        execution_controls = _workspace_execution_controls(profile.provider, policy)
        checks = _verification_checks(self.db, run, step)
        if execution_controls:
            execution_envelope.update({
                "enforce_workspace_controls": True,
                "authority_ceiling": policy["ceiling"],
            })
        if _records_commit(self.db, run, step):
            execution_envelope["commit_required"] = _writer_spec(run, binding)
            prompt += ("\nCommit your changes on the assigned local branch and leave the workspace clean. "
                       "The worker records the Git commit for verification. Do not push or publish.")
        if checks or link_reason in _CONTINUOUS_LINK_REASONS:
            execution_envelope["require_cancellation"] = True
        from app.organization_runtime import execution_timeout
        selected_model = None if checks else resolve_profile_model(profile, lease.role)
        if selected_model:
            execution_controls = {**execution_controls, "model": selected_model}
        job_payload = {
            "task_id": task.task_id, "controls": execution_controls, "work_execution": execution_envelope,
            "timeout_seconds": execution_timeout(self.db, space_id, run.task_head_id,
                                                  self.settings.default_session_job_timeout_seconds),
        }
        if checks:
            job_payload["verification"] = _verification_spec(self.db, run, binding, checks)
        else:
            job_payload.update(prompt=prompt, title=step.title, namespace=task.namespace or "default",
                               start_mode="resume")
        job = Job(
            space_id=space_id,
            kind="workspace_verify" if checks else "session_input",
            target_session_id=session.session_id,
            worker_id=lease.worker_id,
            backend=profile.provider,
            workspace_root=session.workspace_root,
            namespace=task.namespace or "default",
            priority=task.priority,
            status="queued",
            created_by=actor_id,
        )
        set_job_bodies(
            self.db,
            job,
            payload_json=json.dumps(
                job_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        self.db.add(job)
        self.db.flush()
        capture_job_authorization(
            self.db, job, load_delegated_actor(self.db, space_id, actor_id), project_id=run.project_id,
        )
        execution = AgentTaskExecution(
            space_id=space_id,
            task_id=task.task_id,
            job_id=job.job_id,
            session_id=session.session_id,
            attempt_number=task_attempt,
            kind=job.kind,
            status=job.status,
        )
        self.db.add(execution)
        self.db.flush()
        predecessor = (
            self.db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.space_id == space_id,
                WorkExecutionLink.step_id == step.step_id,
                WorkExecutionLink.attempt_number == lease.attempt_number - 1,
            )
            .one_or_none()
            if lease.attempt_number > 1
            else None
        )
        if lease.attempt_number > 1 and predecessor is None:
            raise OrchestrationServiceError("STEP_LEASE_ATTEMPT_PREDECESSOR_MISSING")
        link = WorkExecutionLink(
            execution_link_id=new_id("wel"),
            space_id=space_id,
            run_id=run.run_id,
            step_id=step.step_id,
            attempt_number=lease.attempt_number,
            execution_id=execution.execution_id,
            job_id=job.job_id,
            session_id=session.session_id,
            runtime_id=lease.runtime_id,
            runtime_generation=lease.runtime_generation,
            predecessor_execution_link_id=(
                predecessor.execution_link_id if predecessor is not None else None
            ),
            supersession_reason=(
                "manual_reassignment" if predecessor is not None else None
            ),
            link_reason=link_reason,
        )
        self.db.add(link)
        task.status = "queued"
        task.target_worker_id = lease.worker_id
        task.backend = profile.provider
        task.workspace_root = binding.workspace_root
        task.latest_job_id = job.job_id
        task.latest_session_id = session.session_id
        task.updated_at = utcnow()
        if not checks:
            set_session_status(session, "queued", source="orchestration")
            session.updated_at = utcnow()
        self.db.flush()
        return link

    def _write_acquired_event(
        self, space_id: str, actor_id: str, lease: WorkStepLease
    ) -> None:
        write_event(
            self.db,
            space_id=space_id,
            actor_type="user",
            actor_id=actor_id,
            source_type="work_step_lease",
            source_id=lease.lease_id,
            event_type="orchestration.step_lease.acquired",
            payload={
                "step_id": lease.step_id,
                "attempt_number": lease.attempt_number,
                "profile_id": lease.profile_id,
                "worker_id": lease.worker_id,
                "runtime_id": lease.runtime_id,
                "runtime_generation": lease.runtime_generation,
                "lease_epoch": lease.lease_epoch,
                "budget_cost_units": lease.budget_cost_units,
            },
        )

    def _require_lease(self, space_id: str, lease_id: str) -> WorkStepLease:
        lease = (
            self.db.query(WorkStepLease)
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.lease_id == lease_id,
            )
            .one_or_none()
        )
        if lease is None:
            raise OrchestrationServiceError("STEP_LEASE_NOT_FOUND")
        return lease

    def _materialize_expired_run(self, *, space_id: str, run_id: str) -> bool:
        now = utcnow()
        step_ids = [
            step_id
            for (step_id,) in self.db.query(WorkStepLease.step_id)
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.run_id == run_id,
                WorkStepLease.state == "active",
                WorkStepLease.expires_at <= now,
            )
            .distinct()
            .order_by(WorkStepLease.step_id.asc())
            .all()
        ]
        changed = False
        for step_id in step_ids:
            changed = self._materialize_expired(
                space_id=space_id, step_id=step_id, at=now
            ) or changed
        return changed

    def _materialize_expired(
        self, *, space_id: str, step_id: str, at: datetime | None = None
    ) -> bool:
        now = at or utcnow()
        step = (
            self.db.query(WorkStep)
            .filter(WorkStep.space_id == space_id, WorkStep.step_id == step_id)
            .with_for_update()
            .one_or_none()
        )
        if step is None:
            return False
        expired = (
            self.db.query(WorkStepLease)
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.step_id == step_id,
                WorkStepLease.state == "active",
                WorkStepLease.expires_at <= now,
            )
            .with_for_update()
            .all()
        )
        if not expired:
            return False

        attempt_numbers = [lease.attempt_number for lease in expired]
        links = (
            self.db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.space_id == space_id,
                WorkExecutionLink.step_id == step_id,
                WorkExecutionLink.attempt_number.in_(attempt_numbers),
            )
            .all()
        )
        job_ids = [link.job_id for link in links if link.job_id is not None]
        jobs = (
            self.db.query(Job)
            .filter(Job.space_id == space_id, Job.job_id.in_(job_ids))
            .with_for_update()
            .all()
            if job_ids
            else []
        )
        job_by_id = {job.job_id: job for job in jobs}
        link_by_attempt = {link.attempt_number: link for link in links}
        executions = (
            self.db.query(AgentTaskExecution)
            .filter(
                AgentTaskExecution.space_id == space_id,
                AgentTaskExecution.job_id.in_(job_ids),
            )
            .all()
            if job_ids
            else []
        )
        timed_out_job_ids: set[str] = set()
        for lease in expired:
            lease.state = "expired"
            lease.terminal_reason = "lease_expired"
            lease.version += 1
            lease.updated_at = now
            link = link_by_attempt.get(lease.attempt_number)
            job = (
                job_by_id.get(link.job_id)
                if link is not None and link.job_id
                else None
            )
            if job is not None and job.status in {"queued", "running"}:
                job.status = "failed"
                update_job_bodies(self.db, job, error_text="Work Step lease expired before completion")
                job.completed_at = now
                job.updated_at = now
                timed_out_job_ids.add(job.job_id)
            write_event(
                self.db,
                space_id=space_id,
                actor_type="system",
                actor_id="orchestration-timeout",
                source_type="work_step_lease",
                source_id=lease.lease_id,
                event_type="orchestration.step_lease.expired",
                level="warning",
                payload={
                    "run_id": lease.run_id,
                    "step_id": lease.step_id,
                    "attempt_number": lease.attempt_number,
                    "job_id": link.job_id if link is not None else None,
                    "reason": "lease_expired",
                },
            )
        for execution in executions:
            if (
                execution.job_id in timed_out_job_ids
                and execution.status in {"queued", "running"}
            ):
                execution.status = "failed"
                execution.updated_at = now
        for job in jobs:
            if (
                job.job_id not in timed_out_job_ids
                or job.target_session_id is None
                or job.kind != "session_input"
            ):
                continue
            session = (
                self.db.query(AgentSession)
                .filter(
                    AgentSession.space_id == space_id,
                    AgentSession.session_id == job.target_session_id,
                )
                .one_or_none()
            )
            if session is not None:
                set_session_status(
                    session, "failed", source="orchestration_timeout", at=now
                )
                session.updated_at = now

        step_changed = step.execution_state in {"not_started", "queued", "running"}
        if step_changed:
            step.execution_state = "blocked"
            step.terminal_reason = "lease_expired"
            step.version += 1
            step.updated_at = now
            self.db.flush([step])
            run = (
                self.db.query(WorkRun)
                .filter(WorkRun.space_id == space_id, WorkRun.run_id == step.run_id)
                .one_or_none()
            )
            head = (
                self.db.query(WorkTaskHead)
                .filter(
                    WorkTaskHead.space_id == space_id,
                    WorkTaskHead.task_head_id == run.task_head_id,
                    WorkTaskHead.current_run_id == run.run_id,
                )
                .with_for_update()
                .one_or_none()
                if run is not None
                else None
            )
            if head is not None:
                states = tuple(
                    state
                    for (state,) in self.db.query(WorkStep.execution_state)
                    .filter(
                        WorkStep.space_id == space_id,
                        WorkStep.run_id == step.run_id,
                    )
                    .all()
                )
                head.execution_state = project_run_execution(states)
                head.attention_state = derive_attention(head.review_state, states)
                head.projection_revision += 1
                head.updated_at = now
                legacy = (
                    self.db.query(AgentTask)
                    .filter(
                        AgentTask.space_id == space_id,
                        AgentTask.task_id == run.task_id,
                    )
                    .one_or_none()
                )
                if legacy is not None:
                    legacy.status = project_legacy_task_status(
                        head.lifecycle_state,
                        head.execution_state,
                        head.review_state,
                        head.attention_state,
                    )
                    legacy.updated_at = now
        self.db.flush()
        return True

    def _reserve_run_budget(
        self,
        *,
        control: WorkRunControl | None,
        profile: AgentProfile,
        actor_id: str,
    ) -> int:
        if control is None:
            return 0
        cost_units = profile.cost_priority
        now = utcnow()
        updated = (
            self.db.query(WorkRunControl)
            .filter(
                WorkRunControl.control_id == control.control_id,
                WorkRunControl.space_id == control.space_id,
                or_(
                    WorkRunControl.max_attempts.is_(None),
                    WorkRunControl.reserved_attempts < WorkRunControl.max_attempts,
                ),
                or_(
                    WorkRunControl.max_cost_units.is_(None),
                    WorkRunControl.reserved_cost_units + cost_units
                    <= WorkRunControl.max_cost_units,
                ),
            )
            .update(
                {
                    WorkRunControl.reserved_attempts:
                        WorkRunControl.reserved_attempts + 1,
                    WorkRunControl.reserved_cost_units:
                        WorkRunControl.reserved_cost_units + cost_units,
                    WorkRunControl.budget_revision:
                        WorkRunControl.budget_revision + 1,
                    WorkRunControl.updated_by_actor_id: actor_id,
                    WorkRunControl.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        if updated != 1:
            raise OrchestrationServiceError("STEP_LEASE_BUDGET_EXCEEDED")
        self.db.expire(control)
        self.db.flush()
        return cost_units

    def _require_authorization(
        self,
        *,
        space_id: str,
        profile: AgentProfile,
        run: WorkRun,
        step: WorkStep,
        command: AcquireWorkStepLeaseCommand,
    ) -> None:
        if profile.owner_type == "space":
            return
        now = utcnow()
        grants = (
            self.db.query(AgentGrant)
            .filter(
                AgentGrant.space_id == space_id,
                AgentGrant.profile_id == profile.profile_id,
                AgentGrant.project_id == run.project_id,
                AgentGrant.state == "active",
            )
            .all()
        )
        required_authority = loads_json(step.authority_policy_json, {}).get(
            "ceiling", "read_workspace"
        )
        for grant in grants:
            scope_matches = grant.scope_type == "project" or (
                grant.scope_type == "work" and grant.task_head_id == run.task_head_id
            )
            if (
                scope_matches
                and (grant.expires_at is None or grant.expires_at > now)
                and command.role in set(loads_json(grant.allowed_roles_json, []))
                and _AUTHORITY_RANK.get(grant.authority_ceiling, -1)
                >= _AUTHORITY_RANK.get(required_authority, 10)
            ):
                return
        raise OrchestrationServiceError("STEP_LEASE_AGENT_NOT_AUTHORIZED")

    def _require_handoff(
        self,
        space_id: str,
        command: AcquireWorkStepLeaseCommand,
        step: WorkStep,
        *,
        receiver_provider: str,
    ) -> None:
        if command.handoff_id is None:
            if command.attempt_number > 1:
                raise OrchestrationServiceError("STEP_LEASE_HANDOFF_REQUIRED")
            return
        handoff = (
            self.db.query(WorkHandoff)
            .filter(
                WorkHandoff.space_id == space_id,
                WorkHandoff.handoff_id == command.handoff_id,
                WorkHandoff.run_id == step.run_id,
                WorkHandoff.step_id == step.step_id,
            )
            .one_or_none()
        )
        if (
            handoff is None
            or command.observed_handoff_sha256 != handoff.envelope_sha256
        ):
            raise OrchestrationServiceError("STEP_LEASE_HANDOFF_DIGEST_MISMATCH")
        source_link = (
            self.db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.space_id == space_id,
                WorkExecutionLink.execution_link_id == handoff.execution_link_id,
                WorkExecutionLink.step_id == step.step_id,
                WorkExecutionLink.attempt_number == command.attempt_number - 1,
            )
            .one_or_none()
        )
        source_lease = (
            self.db.query(WorkStepLease)
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.step_id == step.step_id,
                WorkStepLease.attempt_number == command.attempt_number - 1,
            )
            .one_or_none()
        )
        source_step_version = (
            source_lease.resulting_step_version
            if source_lease is not None
            else command.expected_step_version
        )
        recovered_after_terminal_attempt = (
            source_lease is not None
            and source_lease.state in {"expired", "revoked"}
            and step.execution_state == "blocked"
            and step.terminal_reason == source_lease.terminal_reason
            and command.expected_step_version == source_step_version + 1
        )
        handoff_capabilities = set(
            loads_json(handoff.required_capabilities_json, [])
        )
        step_capabilities = set(loads_json(step.required_capabilities_json, []))
        if (
            source_link is None
            or handoff.step_version != source_step_version
            or not (
                command.expected_step_version == source_step_version
                or recovered_after_terminal_attempt
            )
            or handoff.requested_role != command.role
            or handoff_capabilities != step_capabilities
            or loads_json(handoff.authority_policy_json, {})
            != loads_json(step.authority_policy_json, {})
        ):
            raise OrchestrationServiceError("STEP_LEASE_HANDOFF_POLICY_MISMATCH")
        receipt = (
            self.db.query(WorkHandoffReceipt)
            .filter(
                WorkHandoffReceipt.space_id == space_id,
                WorkHandoffReceipt.handoff_id == handoff.handoff_id,
                WorkHandoffReceipt.receiver_worker_id == command.worker_id,
                WorkHandoffReceipt.receiver_runtime_id == command.runtime_id,
                WorkHandoffReceipt.receiver_runtime_generation
                == command.runtime_generation,
                WorkHandoffReceipt.receiver_provider == receiver_provider,
                WorkHandoffReceipt.observed_envelope_sha256 == handoff.envelope_sha256,
                WorkHandoffReceipt.decision == "accepted",
            )
            .one_or_none()
        )
        if receipt is None:
            raise OrchestrationServiceError("STEP_LEASE_HANDOFF_NOT_ACKNOWLEDGED")

    def _result(self, lease: WorkStepLease) -> WorkStepLeaseResult:
        link = (
            self.db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.space_id == lease.space_id,
                WorkExecutionLink.step_id == lease.step_id,
                WorkExecutionLink.attempt_number == lease.attempt_number,
            )
            .one_or_none()
        )
        return WorkStepLeaseResult(
            lease_id=lease.lease_id,
            run_id=lease.run_id,
            step_id=lease.step_id,
            attempt_number=lease.attempt_number,
            profile_id=lease.profile_id,
            worker_id=lease.worker_id,
            runtime_id=lease.runtime_id,
            runtime_generation=lease.runtime_generation,
            role=lease.role,
            lease_epoch=lease.lease_epoch,
            acquired_step_version=lease.acquired_step_version,
            resulting_step_version=lease.resulting_step_version,
            handoff_id=lease.handoff_id,
            budget_cost_units=lease.budget_cost_units,
            state=lease.state,
            terminal_reason=lease.terminal_reason,
            version=lease.version,
            issued_at=lease.issued_at.isoformat(),
            expires_at=lease.expires_at.isoformat(),
            job_id=link.job_id if link is not None else None,
            execution_id=link.execution_id if link is not None else None,
            execution_link_id=(link.execution_link_id if link is not None else None),
            session_id=link.session_id if link is not None else None,
        )

    def _load_replay(
        self,
        space_id: str,
        actor_id: str,
        mutation_id: str,
        request: dict[str, object],
        operation: str = "acquire_work_step_lease",
    ) -> dict[str, object] | None:
        receipt = (
            self.db.query(WorkMutationReceipt)
            .filter(
                WorkMutationReceipt.space_id == space_id,
                WorkMutationReceipt.mutation_id == mutation_id,
            )
            .one_or_none()
        )
        if receipt is None:
            return None
        if (
            receipt.actor_class != "user"
            or receipt.actor_id != actor_id
            or receipt.operation != operation
            or receipt.request_sha256 != canonical_sha256(request)
        ):
            raise OrchestrationServiceError("ORCHESTRATION_MUTATION_ID_REUSED")
        value = json.loads(receipt.response_json)
        if not isinstance(value, dict):
            raise OrchestrationServiceError("STEP_LEASE_RECEIPT_INVALID")
        return value

    def _load_run_control_replay(
        self,
        *,
        space_id: str,
        actor_id: str,
        mutation_id: str,
        operation: str,
        request: dict[str, object],
    ) -> dict[str, object] | None:
        receipt = (
            self.db.query(WorkMutationReceipt)
            .filter(
                WorkMutationReceipt.space_id == space_id,
                WorkMutationReceipt.mutation_id == mutation_id,
            )
            .one_or_none()
        )
        if receipt is None:
            return None
        if (
            receipt.actor_class != "user"
            or receipt.actor_id != actor_id
            or receipt.operation != operation
            or receipt.request_sha256 != canonical_sha256(request)
        ):
            raise OrchestrationServiceError("ORCHESTRATION_MUTATION_ID_REUSED")
        value = json.loads(receipt.response_json)
        if not isinstance(value, dict):
            raise OrchestrationServiceError(
                "ORCHESTRATION_RUN_CONTROL_RECEIPT_INVALID"
            )
        return value

    def _store_run_control_receipt(
        self,
        *,
        space_id: str,
        actor_id: str,
        mutation_id: str,
        operation: str,
        request: dict[str, object],
        result: WorkRunControlResult,
    ) -> None:
        response_json = json.dumps(
            result.payload(), sort_keys=True, separators=(",", ":")
        )
        self.db.add(
            WorkMutationReceipt(
                receipt_id=new_id("wmr"),
                space_id=space_id,
                mutation_id=mutation_id,
                actor_class="user",
                actor_id=actor_id,
                operation=operation,
                request_sha256=canonical_sha256(request),
                response_json=response_json,
                response_bytes=len(response_json.encode("utf-8")),
                http_status=200,
                target_type="work_run_control",
                target_id=result.control_id,
                target_version=result.version,
            )
        )
        self.db.flush()

    def _store_dispatch_receipt(
        self,
        *,
        space_id: str,
        actor_id: str,
        mutation_id: str,
        request: dict[str, object],
        result: WorkRunDispatchResult,
    ) -> None:
        response_json = json.dumps(
            result.payload(), sort_keys=True, separators=(",", ":")
        )
        if len(response_json.encode("utf-8")) > 64 * 1024:
            raise OrchestrationServiceError(
                "ORCHESTRATION_RUN_DISPATCH_RECEIPT_TOO_LARGE"
            )
        self.db.add(
            WorkMutationReceipt(
                receipt_id=new_id("wmr"),
                space_id=space_id,
                mutation_id=mutation_id,
                actor_class="user",
                actor_id=actor_id,
                operation="dispatch_work_run",
                request_sha256=canonical_sha256(request),
                response_json=response_json,
                response_bytes=len(response_json.encode("utf-8")),
                http_status=200,
                target_type="work_run",
                target_id=result.run_id,
                target_version=result.run_version,
            )
        )
        self.db.flush()

    @staticmethod
    def _run_control_result(control: WorkRunControl) -> WorkRunControlResult:
        return WorkRunControlResult(
            control_id=control.control_id,
            run_id=control.run_id,
            state=control.state,
            version=control.version,
            max_attempts=control.max_attempts,
            max_cost_units=control.max_cost_units,
            reserved_attempts=control.reserved_attempts,
            reserved_cost_units=control.reserved_cost_units,
            budget_revision=control.budget_revision,
            last_transition_reason=control.last_transition_reason,
            started_at=control.started_at.isoformat(),
            paused_at=control.paused_at.isoformat() if control.paused_at else None,
            resumed_at=control.resumed_at.isoformat() if control.resumed_at else None,
            cancelled_at=(
                control.cancelled_at.isoformat() if control.cancelled_at else None
            ),
        )

    def _store_receipt(
        self,
        space_id: str,
        actor_id: str,
        mutation_id: str,
        operation: str,
        request: dict[str, object],
        result: WorkStepLeaseResult,
    ) -> None:
        response_json = json.dumps(result.payload(), sort_keys=True, separators=(",", ":"))
        self.db.add(
            WorkMutationReceipt(
                receipt_id=new_id("wmr"),
                space_id=space_id,
                mutation_id=mutation_id,
                actor_class="user",
                actor_id=actor_id,
                operation=operation,
                request_sha256=canonical_sha256(request),
                response_json=response_json,
                response_bytes=len(response_json.encode("utf-8")),
                http_status=200,
                target_type="work_step_lease",
                target_id=result.lease_id,
                target_version=result.version,
            )
        )
        self.db.flush()


__all__ = [
    "AcquireWorkStepLeaseCommand",
    "DispatchWorkRunCommand",
    "OrchestrationServiceError",
    "ReassignWorkStepLeaseCommand",
    "RevokeWorkStepLeaseCommand",
    "StartWorkRunControlCommand",
    "UpdateWorkRunBudgetCommand",
    "UpdateWorkRunControlCommand",
    "WorkRunControlResult",
    "WorkRunDispatchDecisionResult",
    "WorkRunDispatchResult",
    "WorkRunReadinessResult",
    "WorkStepLeaseResult",
    "WorkStepLeaseService",
    "WorkStepReadinessResult",
]

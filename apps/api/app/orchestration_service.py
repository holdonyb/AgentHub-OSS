from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.audit import write_event
from app.core.json import loads_json
from app.core.work_graph import canonical_sha256
from app.models import (
    AgentGrant,
    AgentProfile,
    RuntimeConversation,
    RuntimeInstance,
    WorkHandoff,
    WorkHandoffReceipt,
    WorkExecutionLink,
    WorkMutationReceipt,
    WorkRun,
    WorkStep,
    WorkStepLease,
    Worker,
    new_id,
    utcnow,
)


class OrchestrationServiceError(ValueError):
    """Stable, tenant-scoped orchestration failure."""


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
    state: str
    terminal_reason: str | None
    version: int
    issued_at: str
    expires_at: str

    def payload(self) -> dict[str, object]:
        return {"schema": "orchestration.work-step-lease.v1", **self.__dict__}

    @classmethod
    def from_payload(cls, value: dict[str, object]) -> "WorkStepLeaseResult":
        body = dict(value)
        if body.pop("schema", None) != "orchestration.work-step-lease.v1":
            raise OrchestrationServiceError("STEP_LEASE_RECEIPT_INVALID")
        return cls(**body)  # type: ignore[arg-type]


_AUTHORITY_RANK = {
    "read_workspace": 10,
    "write_workspace": 20,
    "elevated": 30,
    "external_publish": 40,
}


class WorkStepLeaseService:
    def __init__(self, db: Session):
        self.db = db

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

        lease, result = self._acquire_core(space_id=space_id, command=command)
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
        self._materialize_expired(space_id=space_id, step_id=lease.step_id)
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
        self._materialize_expired(space_id=space_id, step_id=source.step_id)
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
            space_id=space_id, command=acquire_command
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

    def _acquire_core(
        self, *, space_id: str, command: AcquireWorkStepLeaseCommand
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
        if step.version != command.expected_step_version:
            raise OrchestrationServiceError("STEP_LEASE_STALE_VERSION")
        if step.execution_state not in {"not_started", "queued", "blocked"}:
            raise OrchestrationServiceError("STEP_LEASE_STEP_NOT_READY")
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
            state="active",
            version=1,
            issued_at=now,
            expires_at=now + timedelta(seconds=command.lease_ttl_seconds),
            updated_at=now,
        )
        self.db.add(lease)
        self.db.flush()
        result = self._result(lease)
        return lease, result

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

    def _materialize_expired(self, *, space_id: str, step_id: str) -> bool:
        now = utcnow()
        expired = (
            self.db.query(WorkStepLease)
            .filter(
                WorkStepLease.space_id == space_id,
                WorkStepLease.step_id == step_id,
                WorkStepLease.state == "active",
                WorkStepLease.expires_at <= now,
            )
            .all()
        )
        for lease in expired:
            lease.state = "expired"
            lease.terminal_reason = "lease_expired"
            lease.version += 1
            lease.updated_at = now
        if expired:
            self.db.flush()
        return bool(expired)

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
        handoff_capabilities = set(
            loads_json(handoff.required_capabilities_json, [])
        )
        step_capabilities = set(loads_json(step.required_capabilities_json, []))
        if (
            source_link is None
            or handoff.step_version != command.expected_step_version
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

    @staticmethod
    def _result(lease: WorkStepLease) -> WorkStepLeaseResult:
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
            state=lease.state,
            terminal_reason=lease.terminal_reason,
            version=lease.version,
            issued_at=lease.issued_at.isoformat(),
            expires_at=lease.expires_at.isoformat(),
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
    "OrchestrationServiceError",
    "ReassignWorkStepLeaseCommand",
    "RevokeWorkStepLeaseCommand",
    "WorkStepLeaseResult",
    "WorkStepLeaseService",
]

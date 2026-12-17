from __future__ import annotations

import re
from datetime import datetime
from hashlib import sha256
from typing import Literal

from sqlalchemy.orm import Session, object_session

from app.core.job_blobs import resolve_job_payload_json, resolve_job_result_text
from app.core.work_graph import (
    canonical_sha256,
    derive_attention,
    project_legacy_task_status,
    project_run_execution,
)
from app.core.json import loads_json
from app.models import (
    AgentArtifact,
    AgentTask,
    AgentTaskExecution,
    Job,
    WorkExecutionLink,
    WorkRun,
    WorkShadowComparison,
    WorkStep,
    WorkTaskHead,
    WorkTaskRevision,
)
from app.work_graph_service import (
    AttachArtifactEvidenceCommand,
    TransitionLinkedStepCommand,
    WorkGraphActor,
    WorkGraphService,
)

TaskJobState = Literal["running", "succeeded", "failed", "cancelled"]

_CREATED_SESSION_MARKER = re.compile(
    r"\Acreated_session_id=(?P<session_id>[^\s\r\n]+)(?:\r?\n|\Z)"
)
_PROTECTED_TASK_STATUSES = frozenset({"accepted", "rejected", "archived", "cancelled"})
_TASK_STATUS_BY_JOB_STATE: dict[TaskJobState, str] = {
    "running": "working",
    "succeeded": "ready_to_review",
    "failed": "failed",
    "cancelled": "cancelled",
}


def report_artifact_content(detail_text: str) -> str:
    match = _CREATED_SESSION_MARKER.match(detail_text)
    if match is None:
        return detail_text
    return detail_text[match.end() :].lstrip("\r\n")


def _task_id_from_job(job: Job, db: Session | None = None) -> str:
    sess = db if db is not None else object_session(job)
    raw_p = resolve_job_payload_json(sess, job) if sess is not None else job.payload_json
    payload = loads_json(raw_p, {})
    return str(payload.get("task_id") or "").strip() if isinstance(payload, dict) else ""


def _created_session_id(job: Job, detail_text: str) -> str | None:
    if job.kind != "session_start":
        return None
    match = _CREATED_SESSION_MARKER.match(detail_text)
    return match.group("session_id") if match is not None else None


def _task_execution_for_job(
    db: Session,
    job: Job,
    task_id: str,
) -> AgentTaskExecution | None:
    return (
        db.query(AgentTaskExecution)
        .filter(
            AgentTaskExecution.space_id == job.space_id,
            AgentTaskExecution.task_id == task_id,
            AgentTaskExecution.job_id == job.job_id,
        )
        .one_or_none()
    )


def _ensure_terminal_artifact(
    db: Session,
    job: Job,
    task: AgentTask,
    *,
    state: TaskJobState,
    detail_text: str,
) -> AgentArtifact | None:
    if state == "running":
        return
    artifact_key = f"{job.job_id}:{state}".encode("utf-8")
    artifact_id = f"art_{sha256(artifact_key).hexdigest()[:32]}"
    existing = db.query(AgentArtifact).filter(
        AgentArtifact.space_id == job.space_id,
        AgentArtifact.task_id == task.task_id,
        AgentArtifact.artifact_id == artifact_id,
    ).one_or_none()
    if existing is not None:
        return existing
    if state == "succeeded":
        title = "交付报告"
        content = report_artifact_content(detail_text) or "任务已完成，但没有返回文本报告。"
        created_by = "agent"
        kind = "report"
    elif state == "cancelled":
        title = "取消日志"
        content = detail_text or "任务已取消，但没有提供取消原因。"
        created_by = "system"
        kind = "log"
    else:
        title = "失败日志"
        content = detail_text or "任务失败，但没有返回错误信息。"
        created_by = "system"
        kind = "log"
    artifact = AgentArtifact(
        artifact_id=artifact_id,
        space_id=job.space_id,
        task_id=task.task_id,
        kind=kind,
        title=title,
        content_markdown=content,
        mime_type="text/markdown",
        created_by=created_by,
    )
    db.add(artifact)
    return artifact


def _attach_terminal_work_evidence(
    db: Session, job: Job, link: WorkExecutionLink,
    artifact: AgentArtifact | None, *, state: TaskJobState, detail_text: str,
) -> None:
    """Bind real terminal bytes to the fenced attempt without verifying its claims."""
    payload = loads_json(resolve_job_payload_json(db, job), {})
    reported_content = report_artifact_content(detail_text).strip()
    if (
        state != "succeeded" or job.kind != "session_input"
        or artifact is None or not job.worker_id
        or not isinstance(payload, dict) or payload.get("dry_run")
        or not isinstance(payload.get("work_execution"), dict)
        or not reported_content
        or reported_content == "已送达后端 CLI，等待 transcript 同步"
        or reported_content.startswith("dry_run:")
    ):
        return
    content = artifact.content_markdown.encode("utf-8")
    # Oversized/empty reports remain legacy artifacts, but cannot become delivery
    # evidence that the bounded content reader cannot actually inspect.
    if not content or len(content) > 1024 * 1024:
        return
    run = db.query(WorkRun).filter(
        WorkRun.space_id == job.space_id, WorkRun.run_id == link.run_id,
    ).one()
    revision = db.query(WorkTaskRevision).filter(
        WorkTaskRevision.space_id == job.space_id,
        WorkTaskRevision.task_revision_id == run.task_revision_id,
    ).one()
    criteria = loads_json(revision.acceptance_criteria_json, [])
    criterion_keys = tuple(sorted(
        {item["key"] for item in criteria if isinstance(item, dict) and item.get("key")
         and item.get("verification_contract") != "automated_command"},
        key=lambda value: value.encode("utf-8"),
    ))
    db.flush()
    WorkGraphService(db).attach_artifact_evidence(
        WorkGraphActor(space_id=str(job.space_id), actor_class="worker", actor_id=job.worker_id),
        AttachArtifactEvidenceCommand(
            mutation_id="terminal_evidence_" + sha256(
                f"{job.job_id}:{link.execution_link_id}".encode("utf-8")
            ).hexdigest(),
            artifact_id=artifact.artifact_id, run_id=link.run_id,
            step_id=link.step_id, checkpoint_id=None,
            execution_link_id=link.execution_link_id, runtime_id=link.runtime_id,
            runtime_generation=link.runtime_generation, content_kind="report",
            source_kind="inline", mime_type=artifact.mime_type,
            byte_size=len(content), sha256=sha256(content).hexdigest(),
            criterion_keys=criterion_keys,
        ),
    )


def project_task_job_lifecycle(
    db: Session,
    job: Job,
    *,
    state: TaskJobState,
    at: datetime,
    detail_text: str = "",
    work_graph_enabled: bool = False,
    work_graph_shadow_enabled: bool = False,
) -> bool:
    """Project a job transition onto its linked Workbench task, if any."""
    task_id = _task_id_from_job(job, db=db)
    if not task_id:
        return False
    task = (
        db.query(AgentTask)
        .filter(AgentTask.space_id == job.space_id, AgentTask.task_id == task_id)
        .one_or_none()
    )
    if task is None:
        return False

    if work_graph_shadow_enabled:
        _record_work_graph_shadow(db, job, task, state=state, at=at)

    if state == "succeeded":
        session_id = _created_session_id(job, detail_text)
        if session_id is not None:
            job.target_session_id = session_id

    graph_head = (
        db.query(WorkTaskHead)
        .filter(
            WorkTaskHead.space_id == job.space_id,
            WorkTaskHead.task_id == task.task_id,
        )
        .one_or_none()
        if work_graph_enabled
        else None
    )
    if graph_head is not None:
        execution = _task_execution_for_job(db, job, task.task_id)
        if execution is not None and job.target_session_id:
            execution.session_id = job.target_session_id
        link = (
            db.query(WorkExecutionLink)
            .filter(
                WorkExecutionLink.space_id == job.space_id,
                WorkExecutionLink.job_id == job.job_id,
            )
            .one_or_none()
        )
        if link is None or execution is None:
            _ensure_terminal_artifact(db, job, task, state=state, detail_text=detail_text)
            return True
        if link.execution_id != execution.execution_id or link.run_id != graph_head.current_run_id:
            return True
        step = (
            db.query(WorkStep)
            .filter(
                WorkStep.space_id == job.space_id,
                WorkStep.step_id == link.step_id,
                WorkStep.run_id == link.run_id,
            )
            .one_or_none()
        )
        if step is None:
            return True
        payload = loads_json(resolve_job_payload_json(db, job), {})
        if state == "succeeded" and isinstance(payload, dict) and "work_execution" in payload:
            persisted_result = resolve_job_result_text(db, job) or ""
            if (
                job.status != "succeeded" or job.completed_at is None
                or detail_text != persisted_result
            ):
                return True
            # Lifecycle calls recheck the server-owned claim/complete fence before
            # adding evidence, including when called outside the HTTP adapter.
            from app.orchestration_service import WorkStepLeaseService

            WorkStepLeaseService(db).validate_job_lease(
                space_id=str(job.space_id), worker_id=job.worker_id or "", job=job,
            )
        mutation_material = (
            f"{job.space_id}:{job.job_id}:{execution.execution_id}:"
            f"{state}:{at.isoformat()}"
        )
        WorkGraphService(db).transition_linked_step(
            WorkGraphActor(
                space_id=str(job.space_id),
                actor_class="compat_adapter",
                actor_id=job.worker_id or "server",
            ),
            TransitionLinkedStepCommand(
                mutation_id="compat_" + sha256(mutation_material.encode("utf-8")).hexdigest(),
                execution_id=execution.execution_id,
                expected_step_version=step.version,
                state=state,
                runtime_id=link.runtime_id,
                runtime_generation=link.runtime_generation,
            ),
        )
        if job.kind == "workspace_verify":
            # The validated report already owns the only automated decisions.
            return True
        artifact = _ensure_terminal_artifact(
            db, job, task, state=state, detail_text=detail_text,
        )
        _attach_terminal_work_evidence(
            db, job, link, artifact, state=state, detail_text=detail_text,
        )
        return True

    execution = _task_execution_for_job(db, job, task.task_id)
    if execution is not None:
        execution.status = state
        if job.target_session_id:
            execution.session_id = job.target_session_id
        execution.updated_at = at

    _ensure_terminal_artifact(
        db,
        job,
        task,
        state=state,
        detail_text=detail_text,
    )

    is_current_attempt = task.latest_job_id == job.job_id
    if is_current_attempt and task.status not in _PROTECTED_TASK_STATUSES:
        task.status = _TASK_STATUS_BY_JOB_STATE[state]
        if job.target_session_id:
            task.latest_session_id = job.target_session_id
        task.updated_at = at
    return True


def _record_work_graph_shadow(
    db: Session,
    job: Job,
    task: AgentTask,
    *,
    state: TaskJobState,
    at: datetime,
) -> None:
    head = (
        db.query(WorkTaskHead)
        .filter(
            WorkTaskHead.space_id == job.space_id,
            WorkTaskHead.task_id == task.task_id,
        )
        .one_or_none()
    )
    source_status = (
        task.status
        if task.status in _PROTECTED_TASK_STATUSES
        else _TASK_STATUS_BY_JOB_STATE[state]
    )
    canonical_status = project_legacy_task_status(
        head.lifecycle_state,
        head.execution_state,
        head.review_state,
        head.attention_state,
    ) if head is not None else source_status
    classification = "unknown"
    link = (
        db.query(WorkExecutionLink)
        .filter(
            WorkExecutionLink.space_id == job.space_id,
            WorkExecutionLink.job_id == job.job_id,
        )
        .one_or_none()
        if head is not None
        else None
    )
    if head is not None and link is not None and head.current_run_id == link.run_id:
        steps = (
            db.query(WorkStep)
            .filter(
                WorkStep.space_id == job.space_id,
                WorkStep.run_id == link.run_id,
            )
            .all()
        )
        states = tuple(state if step.step_id == link.step_id else step.execution_state for step in steps)
        projected_execution = project_run_execution(states)
        projected_attention = derive_attention(head.review_state, states)
        canonical_status = project_legacy_task_status(
            head.lifecycle_state,
            projected_execution,
            head.review_state,
            projected_attention,
        )
        if source_status == canonical_status:
            classification = "match"
        elif task.status in _PROTECTED_TASK_STATUSES:
            classification = "expected_divergence"
        else:
            classification = "contradiction"
    mutation_material = f"{job.space_id}:{job.job_id}:{state}:{at.isoformat()}"
    source_mutation_id = "shadow_" + sha256(mutation_material.encode("utf-8")).hexdigest()
    if (
        db.query(WorkShadowComparison.shadow_comparison_id)
        .filter(
            WorkShadowComparison.space_id == job.space_id,
            WorkShadowComparison.source_mutation_id == source_mutation_id,
            WorkShadowComparison.task_id == task.task_id,
            WorkShadowComparison.classifier_version == 1,
        )
        .first()
        is not None
    ):
        return
    db.add(
        WorkShadowComparison(
            shadow_comparison_id="wsc_" + sha256(source_mutation_id.encode("utf-8")).hexdigest()[:32],
            space_id=str(job.space_id), source_mutation_id=source_mutation_id,
            task_id=task.task_id, classifier_name="work-projection-v1",
            classifier_version=1, source_status=source_status,
            canonical_status=canonical_status,
            source_sha256=canonical_sha256({"task_id": task.task_id, "status": source_status}),
            canonical_sha256=canonical_sha256({"task_id": task.task_id, "status": canonical_status}),
            classification=classification,
        )
    )

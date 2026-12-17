"""Project a validated worker report into the existing Work Graph transaction."""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from agenthub_protocol.verification import COMMIT, digest, validate_report
from app.core.work_graph import frozen_automated_checks
from app.core.job_blobs import resolve_job_payload_json, resolve_job_result_text
from app.core.resource_access import revalidate_job_authorization
from app.models import (
    AgentArtifact, Job, WorkArtifactEvidence, WorkExecutionLink, WorkStep, WorkTaskRevision, WorkspaceBinding,
)
from app.work_graph_service import (
    AttachArtifactEvidenceCommand,
    VerifyArtifactEvidenceCommand,
    WorkGraphActor,
    WorkGraphService,
    WorkGraphServiceError,
)


def _writer_artifact(job_id: str) -> str:
    return "art_" + digest(["writer", job_id])[:32]


def record_commit(db, job, spec, result_text):
    data = json.loads(result_text)
    if (not isinstance(data, dict) or set(data) != {"head", "report"}
            or not isinstance(data["head"], str) or not COMMIT.fullmatch(data["head"])
            or not isinstance(data["report"], str) or data["head"] == spec["base"]):
        raise ValueError("Invalid writer revision")
    link = db.scalar(select(WorkExecutionLink).where(
        WorkExecutionLink.space_id == job.space_id, WorkExecutionLink.job_id == job.job_id,
    ))
    if link is None:
        raise ValueError("Writer lacks execution identity")
    content = json.dumps({"head": data["head"], **spec}, sort_keys=True, separators=(",", ":"))
    artifact = AgentArtifact(
        artifact_id=_writer_artifact(job.job_id), space_id=job.space_id,
        task_id=json.loads(resolve_job_payload_json(db, job))["task_id"],
        kind="git_commit", title="Git · " + data["head"][:12], content_markdown=content,
        mime_type="text/markdown", created_by="worker",
    )
    db.add(artifact)
    db.flush()
    WorkGraphService(db).attach_artifact_evidence(
        WorkGraphActor(job.space_id, "worker", job.worker_id),
        AttachArtifactEvidenceCommand(
            mutation_id="auto_" + digest(["record", job.job_id]), artifact_id=artifact.artifact_id,
            run_id=link.run_id, step_id=link.step_id, checkpoint_id=None,
            execution_link_id=link.execution_link_id, runtime_id=link.runtime_id,
            runtime_generation=link.runtime_generation, content_kind="git_commit", source_kind="inline",
            mime_type="text/markdown", byte_size=len(content.encode()),
            sha256=hashlib.sha256(content.encode()).hexdigest(), criterion_keys=(),
        ),
    )
    return data["report"]


def writer_commits(db, run, remote, *, revalidate=False):
    from app.orchestration_service import OrchestrationServiceError
    writers = {s.step_id for s in db.query(WorkStep).filter_by(space_id=run.space_id, run_id=run.run_id)
               if json.loads(s.authority_policy_json).get("ceiling") == "write_workspace"}
    if not writers:
        return []
    rows = db.query(WorkExecutionLink, Job, WorkArtifactEvidence, AgentArtifact).join(
        Job, Job.job_id == WorkExecutionLink.job_id,
    ).join(WorkArtifactEvidence, WorkArtifactEvidence.execution_link_id == WorkExecutionLink.execution_link_id
    ).join(AgentArtifact, AgentArtifact.artifact_id == WorkArtifactEvidence.artifact_id).filter(
        WorkExecutionLink.run_id == run.run_id, WorkExecutionLink.space_id == run.space_id,
        WorkExecutionLink.step_id.in_(writers), Job.space_id == run.space_id, Job.status == "succeeded",
        AgentArtifact.space_id == run.space_id, WorkArtifactEvidence.space_id == run.space_id,
        WorkArtifactEvidence.content_kind == "git_commit",
    ).order_by(WorkExecutionLink.attempt_number.desc())
    commits = {}
    for link, job, evidence, artifact in rows:
        content = artifact.content_markdown or ""
        if (artifact.artifact_id != _writer_artifact(job.job_id)
                or hashlib.sha256(content.encode()).hexdigest() != evidence.sha256):
            raise OrchestrationServiceError("STEP_LEASE_WRITER_COMMIT_INVALID")
        record = json.loads(content)
        if (record.get("remote") != remote or record.get("revision") != run.task_revision_digest
                or not COMMIT.fullmatch(record.get("head", ""))):
            raise OrchestrationServiceError("STEP_LEASE_WRITER_COMMIT_INVALID")
        if link.step_id in commits:
            continue
        if revalidate:
            revalidate_job_authorization(db, job)
            binding = db.get(WorkspaceBinding, record["binding"])
            if (binding is None or binding.state != "active" or binding.space_id != run.space_id
                    or binding.project_id != run.project_id or binding.worker_id != job.worker_id
                    or binding.version != record["binding_version"] or binding.remote_fingerprint != remote
                    or binding.observed_base_commit != record["base"]):
                raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        commits[link.step_id] = record["head"]
    if writers != commits.keys():
        raise OrchestrationServiceError("STEP_LEASE_WRITER_COMMIT_MISSING")
    return sorted(set(commits.values()))


def finalize_verification_result(db: Session, job: Job, result_text: str) -> dict:
    # Called only after lease, actor, binding and grant revalidation. The job is
    # still running so the same execution fence applies to artifact attachment.
    if len(result_text) > 32_768 or job.kind != "workspace_verify" or job.status != "running":
        raise ValueError("Invalid verification result")
    link = db.scalar(select(WorkExecutionLink).where(
        WorkExecutionLink.space_id == job.space_id, WorkExecutionLink.job_id == job.job_id,
    ))
    if link is None or not job.worker_id:
        raise ValueError("Missing verification execution")
    spec = json.loads(resolve_job_payload_json(db, job))["verification"]
    report = validate_report(json.loads(result_text), spec)
    report.update(job_id=job.job_id, worker_id=job.worker_id, run_id=link.run_id,
                  attempt=link.attempt_number, revision=spec["revision"], binding=spec["binding"])
    content = _verification_markdown(report, spec)
    artifact = AgentArtifact(
        artifact_id="art_" + digest(["verification", job.job_id])[:32],
        space_id=job.space_id, task_id=json.loads(resolve_job_payload_json(db, job))["task_id"],
        kind="verification", title="自动验证报告", content_markdown=content,
        mime_type="text/markdown", created_by="worker",
    )
    db.add(artifact)
    db.flush()
    graph = WorkGraphService(db)
    evidence = graph.attach_artifact_evidence(
        WorkGraphActor(str(job.space_id), "worker", job.worker_id),
        AttachArtifactEvidenceCommand(
            mutation_id="auto_" + digest(["attach", job.job_id]),
            artifact_id=artifact.artifact_id, run_id=link.run_id, step_id=link.step_id,
            checkpoint_id=None, execution_link_id=link.execution_link_id,
            runtime_id=link.runtime_id, runtime_generation=link.runtime_generation,
            content_kind="verification", source_kind="inline", mime_type="text/markdown",
            byte_size=len(content.encode("utf-8")), sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            criterion_keys=tuple(spec["checks"]),
        ),
    )
    for key, preset in spec["checks"].items():
        passed = report["verdicts"][preset]
        graph.verify_artifact_evidence(
            WorkGraphActor(str(job.space_id), "server", job.job_id),
            VerifyArtifactEvidenceCommand(
                mutation_id="auto_" + digest(["decide", job.job_id, key]),
                artifact_evidence_id=evidence.artifact_evidence_id, criterion_key=key,
                predecessor_artifact_verification_id=None, sequence=1,
                decision="criterion_verified" if passed else "rejected",
                reason_classification="automated_check_passed" if passed else "automated_check_failed",
            ),
        )
    return {**report, "artifact_evidence_id": evidence.artifact_evidence_id}


def _verification_markdown(report: dict, spec: dict) -> str:
    return "# Verification\n\n" + "\n".join([
        f"- Base · {spec['base']}", f"- Candidate · {report['candidate']}",
        f"- Task revision · {spec['revision']}", f"- Checks · {report['spec_sha256']}",
        "", "| Check | Result | Exit | ms | Output SHA-256 |", "|---|---|---|---|---|",
        *(f"| {row['preset']} | "
          f"{'timeout' if row['timed_out'] else 'passed' if row['exit_code'] == 0 else 'failed'} | "
          f"{row['exit_code']} | {row['duration_ms']} | {row['output_sha256']} |"
          for row in report["results"]),
    ])


def approved_merge_manifest(db: Session, space_id: str, task_head_id: str) -> dict:
    run, approval, evidence = WorkGraphService(db).approved_merge_snapshot(space_id, task_head_id)
    revision = db.get(WorkTaskRevision, run.task_revision_id)
    checks = frozen_automated_checks(revision, run.criterion_snapshot_digest)
    if not checks:
        raise WorkGraphServiceError("WORK_GRAPH_MERGE_CHECKS_REQUIRED")
    for item in evidence:
        if item.content_kind != "verification" or not item.execution_link_id:
            continue
        link = db.get(WorkExecutionLink, item.execution_link_id)
        if not link or link.space_id != space_id or link.run_id != run.run_id or not link.job_id:
            continue
        job = db.scalar(select(Job).where(Job.job_id == link.job_id, Job.space_id == space_id))
        if not job or job.kind != "workspace_verify" or job.status != "succeeded":
            continue
        if item.artifact_id != "art_" + digest(["verification", job.job_id])[:32]:
            continue
        revalidate_job_authorization(db, job)
        spec = json.loads(resolve_job_payload_json(db, job))["verification"]
        binding = db.get(WorkspaceBinding, spec["binding"])
        stored = json.loads(resolve_job_result_text(db, job) or "{}")
        report = validate_report({k: stored[k] for k in ("candidate", "spec_sha256", "results")}, spec)
        if (not binding or binding.space_id != space_id or binding.project_id != run.project_id
                or binding.worker_id != job.worker_id or binding.state != "active"
                or binding.version != spec["binding_version"] or binding.remote_fingerprint != spec["remote"]
                or spec["revision"] != run.task_revision_digest or spec["checks"] != checks
                or spec["criteria"] != run.criterion_snapshot_digest or spec["base"] != binding.observed_base_commit
                or spec["writers"] != writer_commits(db, run, spec["remote"], revalidate=True)
                or not report["passed"] or stored["artifact_evidence_id"] != item.artifact_evidence_id
                or hashlib.sha256(_verification_markdown(report, spec).encode()).hexdigest() != item.sha256):
            raise WorkGraphServiceError("WORK_GRAPH_REVIEW_TARGET_STALE")
        return {
            "task_head_id": task_head_id, "run_id": run.run_id, "approval_id": approval.review_decision_id,
            "artifact_set_digest": approval.artifact_set_digest, "revision": run.task_revision_digest,
            "checks": checks, "base": spec["base"], "candidate": report["candidate"],
            "writers": spec["writers"], "remote": spec["remote"],
        }
    raise WorkGraphServiceError("WORK_GRAPH_ARTIFACT_UNVERIFIED")

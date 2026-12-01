from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app.core.config import Settings
from app.core.work_dispatch import run_work_dispatch_tick
from app.models import (
    Job, SpaceMembership, WorkExecutionLink, WorkMutationReceipt, WorkRunControl,
    WorkStep, WorkStepDependency, Worker,
    utcnow,
)
from app.orchestration_service import (
    OrchestrationServiceError, StartWorkRunControlCommand, WorkStepLeaseService,
)
from test_work_execution_delivery import _complete
from test_work_step_leases import lease_session_factory  # noqa: F401


def _app(factory, monkeypatch, *, enabled=True, attempts=5):
    settings = Settings(
        _env_file=None, orchestration_v1_api_enabled=True,
        orchestration_v1_writes_enabled=True, orchestration_v1_scheduler_enabled=enabled,
    )
    with factory() as db:
        worker = db.query(Worker).filter(Worker.worker_id == "worker-a").one()
        worker.last_heartbeat_at = utcnow()
        worker.capabilities_json = json.dumps({
            "work_execution_workspace_controls_v1": True, "work_execution_cancellation_v1": True,
            "work_execution_lease_watchdog_v1": True,
            "work_execution_process_containment_v1": True,
        })
        db.get(WorkStep, "wst-lease").authority_policy_json = json.dumps({
            "ceiling": "write_workspace", "enforce_workspace_controls": True,
        })
        db.commit()
    return SimpleNamespace(state=SimpleNamespace(settings=settings, SessionLocal=factory))


def _start(db, attempts=5):
    return WorkStepLeaseService(db).start_run_control(
        space_id="spc-lease", actor_id="usr-owner", run_id="wrn-lease",
        command=StartWorkRunControlCommand(
            mutation_id="start-continuous", expected_run_version=1,
            expected_version=0,
            max_attempts=attempts, max_cost_units=100,
        ),
    )


def test_continuous_dispatch_requires_opt_in_and_explicit_start(lease_session_factory, monkeypatch):
    app = _app(lease_session_factory, monkeypatch, enabled=False)
    assert run_work_dispatch_tick(app) == 0
    app.state.settings.orchestration_v1_scheduler_enabled = True
    assert run_work_dispatch_tick(app) == 0
    with lease_session_factory() as db:
        _start(db)
    assert run_work_dispatch_tick(app) == 1
    with lease_session_factory() as db:
        count = db.query(WorkMutationReceipt).count()
        job = db.query(Job).one()
        assert json.loads(job.payload_json)["work_execution"]["require_cancellation"] is True
        assert db.query(WorkExecutionLink).one().link_reason == "continuous_dispatch"
    assert run_work_dispatch_tick(app) == 0
    with lease_session_factory() as db:
        assert db.query(Job).count() == 1
        assert db.query(WorkMutationReceipt).count() == count


@pytest.mark.parametrize("stop", ["paused", "cancelled", "revoked_member", "revoked_project", "legacy_worker", "no_watchdog", "no_containment", "disabled"])
def test_continuous_dispatch_respects_fences(lease_session_factory, monkeypatch, stop):
    app = _app(lease_session_factory, monkeypatch)
    with lease_session_factory() as db:
        _start(db)
        if stop in {"paused", "cancelled"}:
            db.query(WorkRunControl).one().state = stop
        elif stop == "revoked_member":
            db.query(SpaceMembership).delete()
        elif stop == "legacy_worker":
            db.query(Worker).one().capabilities_json = '{"work_execution_workspace_controls_v1":true}'
        elif stop == "no_watchdog":
            db.query(Worker).one().capabilities_json = '{"work_execution_workspace_controls_v1":true,"work_execution_cancellation_v1":true}'
        elif stop == "no_containment":
            capabilities = json.loads(db.query(Worker).one().capabilities_json)
            capabilities.pop("work_execution_process_containment_v1")
            db.query(Worker).one().capabilities_json = json.dumps(capabilities)
        db.commit()
    if stop == "disabled":
        app.state.settings.orchestration_v1_scheduler_enabled = False
    if stop == "revoked_project":
        import app.core.resource_access as access
        def denied(*args):
            raise HTTPException(403)
        monkeypatch.setattr(access, "require_project_access", denied)
    assert run_work_dispatch_tick(app) == 0
    with lease_session_factory() as db:
        assert db.query(Job).count() == 0


@pytest.mark.parametrize("attempts,expected", [(1, 0), (2, 1)])
def test_continuous_dispatch_advances_dependencies_within_budget(lease_session_factory, monkeypatch, attempts, expected):
    from app.models import utcnow
    from app.task_lifecycle import project_task_job_lifecycle
    app = _app(lease_session_factory, monkeypatch)
    with lease_session_factory() as db:
        first = db.get(WorkStep, "wst-lease")
        second = WorkStep(
            step_id="wst-next", space_id=first.space_id, run_id=first.run_id,
            key="next", kind="implement", title="Next", objective_markdown="Next safe step",
            sequence_hint=1, required_capabilities_json=first.required_capabilities_json,
            authority_policy_json=first.authority_policy_json, execution_state="not_started",
        )
        db.add(second)
        db.flush()
        db.add(WorkStepDependency(
            space_id=first.space_id, run_id=first.run_id,
            prerequisite_step_id=first.step_id, dependent_step_id=second.step_id,
        ))
        db.commit()
        _start(db, attempts)
    assert run_work_dispatch_tick(app) == 1
    assert run_work_dispatch_tick(app) == 0
    with lease_session_factory() as db:
        job = db.query(Job).one()
        job.status = "running"
        job.claimed_at = utcnow()
        project_task_job_lifecycle(db, job, state="running", at=job.claimed_at, work_graph_enabled=True)
        db.commit()
        _complete(db, job, "First step delivery")
    assert run_work_dispatch_tick(app) == expected
    with lease_session_factory() as db:
        assert db.query(Job).count() == 1 + expected


def test_continuous_claim_cannot_downgrade_cancellation(lease_session_factory, monkeypatch):
    app = _app(lease_session_factory, monkeypatch)
    with lease_session_factory() as db:
        _start(db)
    assert run_work_dispatch_tick(app) == 1
    with lease_session_factory() as db:
        job = db.query(Job).one()
        payload = json.loads(job.payload_json)
        payload["work_execution"].pop("require_cancellation")
        job.payload_json = json.dumps(payload)
        db.commit()
        with pytest.raises(OrchestrationServiceError, match="JOB_MISMATCH"):
            WorkStepLeaseService(db).validate_job_lease(space_id="spc-lease", worker_id="worker-a", job=job)


def test_explicit_versioned_resume_redelegates_without_changing_creator(lease_session_factory, monkeypatch):
    from app.core.resource_access import grant_project_creator, grant_worker_creator
    from app.models import ProjectGrant, WorkProject
    from app.orchestration_service import UpdateWorkRunControlCommand
    app = _app(lease_session_factory, monkeypatch)
    with lease_session_factory() as db:
        _start(db)
        db.query(ProjectGrant).filter_by(user_id="usr-owner").one().version += 1
        db.add(SpaceMembership(space_id="spc-lease", user_id="usr-private", role="operator"))
        db.flush()
        grant_project_creator(db, db.get(WorkProject, "wpr-lease"), "usr-private")
        grant_worker_creator(db, db.query(Worker).one(), "usr-private")
        db.commit()
    assert run_work_dispatch_tick(app) == 0  # Reauthorization alone never revives the old control.
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.update_run_control(space_id="spc-lease", actor_id="usr-owner", run_id="wrn-lease",
            command=UpdateWorkRunControlCommand("pause-for-resume", 1, "pause", "Explicit pause"))
        service.update_run_control(space_id="spc-lease", actor_id="usr-private", run_id="wrn-lease",
            command=UpdateWorkRunControlCommand("resume-new-principal", 2, "resume", "Explicit resume with current access"))
        assert db.query(WorkRunControl).one().created_by_actor_id == "usr-owner"
    assert run_work_dispatch_tick(app) == 1
    with lease_session_factory() as db:
        assert db.query(Job).one().created_by == "usr-private"

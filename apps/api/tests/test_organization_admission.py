from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.core.config import Settings
from app.core.json import dumps_json
from app.core.privacy_controls import MODEL_CONTEXT_KEY, policy_scope
from app.core.resource_access import load_delegated_actor
from app.core.settings_store import set_setting
from app.models import AgentGrant, Job, WorkStepLease, utcnow
from app.organization_models import (OrganizationAttempt, OrganizationMandate, OrganizationObjective,
    OrganizationResponsibility, OrganizationSettings, OrganizationWorkLink, OrganizationAssignment)
from app.organization_runtime import mandate_authorization
from app.orchestration_service import OrchestrationServiceError, WorkStepLeaseService
from test_work_step_leases import lease_session_factory, _command  # noqa: F401


@pytest.fixture
def organization_lease(lease_session_factory, monkeypatch):
    monkeypatch.setattr('app.organization_runtime.get_settings', lambda: Settings(_env_file=None, organization_enabled=True))
    with lease_session_factory() as db:
        actor = load_delegated_actor(db, 'spc-lease', 'usr-owner')
        for kind, identifier in [('user', 'usr-owner'), ('project', 'wpr-lease')]:
            set_setting(db, scope_type='model_context_' + kind, scope_id=policy_scope(actor, kind, identifier),
                key=MODEL_CONTEXT_KEY, value={'allow_model_send': True, 'version': 1})
        db.add(AgentGrant(space_id='spc-lease', profile_id='apf-space-codex', project_id='wpr-lease', scope_type='project',
            scope_key='project:wpr-lease', allowed_roles_json='["implementer"]', authority_ceiling='write_workspace', created_by='usr-owner'))
        db.add(OrganizationSettings(space_id='spc-lease', state='running', max_attempts=1, max_concurrency=1))
        goal = OrganizationObjective(id='org-goal', space_id='spc-lease', title='Deliver', description='', criteria_json='["Tests pass"]',
            project_ids_json='["wpr-lease"]', max_attempts=1, created_by='usr-owner')
        role = OrganizationResponsibility(id='org-role', space_id='spc-lease', title='Engineer', description='',
            project_ids_json='["wpr-lease"]', created_by='usr-owner')
        db.add_all([goal, role]); db.flush()
        db.add(OrganizationAssignment(space_id='spc-lease', responsibility_id=role.id, user_id='usr-owner', state='active',
            responsibility_version=1, checkpoint='', authorization_json='{}', created_by='usr-owner'))
        db.flush()
        auth = OrganizationMandate(id='org-auth', space_id='spc-lease', objective_id=goal.id, responsibility_id=role.id,
            project_ids_json='["wpr-lease"]', profile_ids_json='["apf-space-codex"]', authority='write_workspace',
            authorization_json=dumps_json(mandate_authorization(db, actor, goal, role, ['wpr-lease'], ['apf-space-codex'])),
            expires_at=utcnow() + timedelta(hours=1), max_attempts=1, max_concurrency=1, timeout_seconds=600, created_by='usr-owner')
        db.add(auth); db.flush()
        db.add(OrganizationWorkLink(space_id='spc-lease', objective_id=goal.id, objective_version=1,
            responsibility_id=role.id, responsibility_version=1, task_head_id='wth-lease', mandate_id=auth.id,
            mandate_version=1, trigger_key='original', created_by='usr-owner'))
        db.commit()
    return lease_session_factory


def test_real_scheduler_acquire_reserves_organization_attempt_once(organization_lease):
    with organization_lease() as db:
        service = WorkStepLeaseService(db)
        created = service.acquire(space_id='spc-lease', actor_id='usr-owner', command=_command())
        assert service.acquire(space_id='spc-lease', actor_id='usr-owner', command=_command()) == created
        assert db.query(OrganizationAttempt).count() == 1
        assert db.query(Job).count() == 1
        assert '"timeout_seconds":600' in db.query(Job).one().payload_json.replace(' ', '')


def test_active_manager_round_uses_the_same_concurrency_slot_as_work(organization_lease):
    from app.assistant_models import AssistantThread, AssistantTurn
    from app.organization_models import OrganizationSignal
    with organization_lease() as db:
        for model in (OrganizationSettings, OrganizationObjective, OrganizationMandate):
            db.query(model).one().max_attempts = 10
        thread = AssistantThread(space_id='spc-lease', actor_id='usr-owner', title='Organization manager')
        db.add(thread); db.flush()
        turn = AssistantTurn(thread_id=thread.thread_id, request_key='manager', request_sha256='a' * 64,
            text='Read objective', reading_json='null', target_json='{}', status='processing',
            lease_token='synthetic', lease_until=utcnow() + timedelta(minutes=2))
        db.add(turn); db.flush()
        db.add(OrganizationSignal(space_id='spc-lease', objective_id='org-goal', mandate_id='org-auth',
            source_key=turn.turn_id, source_version=10, state='manager_active', note='manager_inference', created_by='usr-owner'))
        db.commit()
        with pytest.raises((OrchestrationServiceError, HTTPException), match='CONCURRENCY'):
            WorkStepLeaseService(db).acquire(space_id='spc-lease', actor_id='usr-owner', command=_command())
        db.rollback()
        assert db.query(Job).count() == db.query(OrganizationAttempt).count() == 0


def test_exhausted_shared_budget_rolls_back_lease_and_job(organization_lease):
    with organization_lease() as db:
        # Reserve the last attempt against a real terminal lease, then try another dispatch.
        WorkStepLeaseService(db).acquire(space_id='spc-lease', actor_id='usr-owner', command=_command())
        lease = db.query(WorkStepLease).one(); lease.state = 'released'
        from app.models import WorkStep
        step = db.get(WorkStep, 'wst-lease'); step.execution_state = 'not_started'; step.version += 1
        db.commit()
        from app.organization_runtime import reserve_attempt
        candidate = WorkStepLease(lease_id='new-uncommitted', space_id='spc-lease', run_id=lease.run_id,
            step_id=lease.step_id, attempt_number=2, profile_id=lease.profile_id, worker_id=lease.worker_id,
            runtime_id=lease.runtime_id, runtime_generation=lease.runtime_generation, role=lease.role,
            lease_epoch=2, acquired_step_version=step.version, resulting_step_version=step.version + 1,
            state='active', version=1, issued_at=utcnow(), expires_at=utcnow()+timedelta(minutes=5))
        from fastapi import HTTPException
        with pytest.raises(HTTPException, match='BUDGET_EXHAUSTED'):
            reserve_attempt(db, 'spc-lease', 'wth-lease', candidate, lease.profile_id)
        db.rollback()
        assert db.query(OrganizationAttempt).count() == 1
        assert db.query(Job).count() == 1


def test_renewal_never_extends_past_absolute_authorization_deadline(organization_lease, monkeypatch):
    with organization_lease() as db:
        service = WorkStepLeaseService(db)
        result = service.acquire(space_id='spc-lease', actor_id='usr-owner', command=_command())
        lease = db.get(WorkStepLease, result.lease_id)
        now = utcnow()
        authorization = db.get(OrganizationMandate, 'org-auth')
        authorization.expires_at = now + timedelta(seconds=60)
        lease.expires_at = now + timedelta(seconds=55)
        job = db.query(Job).one(); job.status = 'running'; job.claimed_at = now + timedelta(seconds=30)
        from app.models import Worker
        db.scalar(select(Worker).where(Worker.worker_id == 'worker-a')).last_heartbeat_at = now + timedelta(seconds=50)
        db.commit()
        monkeypatch.setattr('app.orchestration_service.utcnow', lambda: now + timedelta(seconds=50))
        assert service.renew_active_job_leases(space_id='spc-lease', worker_id='worker-a', active_job_ids=[job.job_id]) == 1
        db.refresh(lease)
        assert lease.expires_at == authorization.expires_at


def test_automatic_review_chooses_other_profile_and_runtime(organization_lease):
    from app.models import AgentProfile, AgentSession, RuntimeConversation, RuntimeInstance, WorkStep, WorkRun, WorkStepDependency
    from app.organization_runtime import mandate_authorization
    with organization_lease() as db:
        db.get(OrganizationSettings, 'spc-lease').max_attempts = 10
        goal = db.get(OrganizationObjective, 'org-goal'); goal.max_attempts = 10
        authorization = db.get(OrganizationMandate, 'org-auth'); authorization.max_attempts = 10
        original = db.get(AgentProfile, 'apf-space-codex')
        original.allowed_roles_json = '["implementer","reviewer"]'
        reviewer = AgentProfile(profile_id='reviewer', space_id='spc-lease', display_name='Independent review', owner_type='space',
            provider='codex', worker_selector_json=original.worker_selector_json, capabilities_json=original.capabilities_json,
            allowed_roles_json='["reviewer"]', max_concurrency=1, cost_priority=20, status='ready', created_by='usr-owner')
        db.add(reviewer); db.flush()
        db.add(AgentGrant(space_id='spc-lease', profile_id='reviewer', project_id='wpr-lease', scope_type='project',
            scope_key='project:wpr-lease', allowed_roles_json='["reviewer"]', authority_ceiling='read_workspace', created_by='usr-owner'))
        authorization.profile_ids_json = '["apf-space-codex","reviewer"]'
        def clone(model, identifier, changes, identity):
            source = db.scalar(select(model).where(getattr(model, identity) == identifier))
            values = {c.name: getattr(source, c.name) for c in model.__table__.columns if not c.primary_key or c.name in changes}
            values.update(changes)
            db.add(model(**values)); db.flush()
        clone(AgentSession, 'session-lease', {'session_id': 'session-review', 'runtime_session_ref': 'review-conversation'}, 'session_id')
        clone(RuntimeConversation, 'cnv-lease', {'conversation_id': 'cnv-review', 'provider_conversation_ref': 'review-conversation', 'compat_session_id': 'session-review'}, 'conversation_id')
        clone(RuntimeInstance, 'rtm-lease', {'runtime_id': 'rtm-review', 'conversation_id': 'cnv-review'}, 'runtime_id')
        role = db.get(OrganizationResponsibility, 'org-role')
        actor = load_delegated_actor(db, 'spc-lease', 'usr-owner')
        db.flush()
        authorization.authorization_json = dumps_json(mandate_authorization(db, actor, goal, role, ['wpr-lease'], ['apf-space-codex', 'reviewer']))
        db.commit()
        service = WorkStepLeaseService(db)
        implementation = service.acquire(space_id='spc-lease', actor_id='usr-owner', command=_command())
        db.get(WorkStepLease, implementation.lease_id).state = 'released'
        db.get(WorkStep, 'wst-lease').execution_state = 'succeeded'
        review = WorkStep(step_id='review-step', space_id='spc-lease', run_id='wrn-lease', key='review', kind='review',
            title='Review', objective_markdown='Verify acceptance', sequence_hint=1, required_capabilities_json='["code"]',
            authority_policy_json='{"ceiling":"read_workspace"}')
        db.add(review); db.flush()
        db.add(WorkStepDependency(space_id='spc-lease', run_id='wrn-lease', prerequisite_step_id='wst-lease', dependent_step_id='review-step'))
        db.commit()
        selected, reasons = service._resolve_automatic_assignment(space_id='spc-lease', actor_id='usr-owner',
            run=db.get(WorkRun, 'wrn-lease'), step=review, role='reviewer')
        assert selected is not None, reasons
        assert selected['profile_id'] == 'reviewer' and selected['runtime_id'] == 'rtm-review'

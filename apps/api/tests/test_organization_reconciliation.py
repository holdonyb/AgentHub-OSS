import pytest
from sqlalchemy import select

from app.models import WorkStep, WorkTaskHead
from app.organization_models import OrganizationSignal, OrganizationWorkLink
from app.organization_runtime import run_organization_tick
from test_organization import team  # noqa: F401
from test_organization_runtime import runtime, dispatched  # noqa: F401


def test_unknown_execution_failure_waits_for_reconciliation_without_repeating_work(runtime):
    team, _, _, _ = runtime
    first = dispatched(runtime)
    app = team[0][0].app
    with app.state.SessionLocal() as db:
        db.get(WorkTaskHead, first["task_head_id"]).execution_state = "failed"
        db.commit()
    assert run_organization_tick(app) == 0
    assert run_organization_tick(app) == 0
    with app.state.SessionLocal() as db:
        assert db.query(OrganizationWorkLink).count() == 1
        signal = db.query(OrganizationSignal).one()
        assert signal.state == "attention" and signal.note == "execution_needs_reconciliation"


@pytest.mark.parametrize("policy", ["{}", "[]", '{"ceiling":"admin"}', "invalid-json", "changed-run"])
def test_repair_without_pinned_authority_waits_for_reconciliation(runtime, policy):
    team, _, _, _ = runtime
    first = dispatched(runtime)
    app = team[0][0].app
    with app.state.SessionLocal() as db:
        head = db.get(WorkTaskHead, first["task_head_id"])
        head.review_state = "rejected"
        if policy == "changed-run":
            db.get(OrganizationWorkLink, first["id"]).run_id = None
        else:
            step = db.scalar(select(WorkStep).where(WorkStep.run_id == first["run_id"], WorkStep.key == "execute"))
            step.authority_policy_json = policy
        db.commit()
    assert run_organization_tick(app) == 0
    assert run_organization_tick(app) == 0
    with app.state.SessionLocal() as db:
        assert db.query(OrganizationWorkLink).count() == 1
        signal = db.query(OrganizationSignal).one()
        assert signal.state == "attention" and signal.note == "repair_authority_needs_reconciliation"


def test_feedback_survives_missing_authority_and_repairs_once_after_reconciliation(runtime):
    people, _, _, _ = runtime
    first = dispatched(runtime)
    app = people[0][0].app
    feedback_note = "请补充遗漏的接口检查。"
    with app.state.SessionLocal() as db:
        link = db.get(OrganizationWorkLink, first["id"])
        head = db.get(WorkTaskHead, link.task_head_id)
        head.execution_state, head.review_state = "succeeded", "accepted"
        db.add(OrganizationSignal(space_id=link.space_id, objective_id=link.objective_id,
            task_head_id=head.task_head_id, source_key="member-feedback", source_version=head.version,
            state="feedback", note=feedback_note, created_by=link.created_by))
        step = db.scalar(select(WorkStep).where(WorkStep.run_id == first["run_id"], WorkStep.key == "execute"))
        original_policy = step.authority_policy_json
        step.authority_policy_json = "{}"
        db.commit()
    assert run_organization_tick(app) == 0
    assert run_organization_tick(app) == 0
    with app.state.SessionLocal() as db:
        feedback = db.query(OrganizationSignal).filter_by(source_key="member-feedback").one()
        assert feedback.state == "feedback" and feedback.note == feedback_note
        assert db.query(OrganizationSignal).filter_by(state="attention").count() == 1
        step = db.scalar(select(WorkStep).where(WorkStep.run_id == first["run_id"], WorkStep.key == "execute"))
        step.authority_policy_json = original_policy
        db.commit()
    assert run_organization_tick(app) == 1
    assert run_organization_tick(app) == 0
    with app.state.SessionLocal() as db:
        assert db.query(OrganizationWorkLink).count() == 2
        feedback = db.query(OrganizationSignal).filter_by(source_key="member-feedback").one()
        assert feedback.state == "queued" and feedback.note == feedback_note
        assert db.query(OrganizationSignal).filter_by(state="attention").count() == 0

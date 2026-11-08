from app.models import WorkTaskHead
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

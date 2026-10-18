"""Scope provider timeline sequence identity to its owning Space."""
from alembic import op
from app.core.timeline_schema import downgrade_timeline_scope, upgrade_timeline_scope

revision = "0018_timeline_space_scope"
down_revision = "0017_run_budget_v1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    upgrade_timeline_scope(op.get_bind())


def downgrade() -> None:
    downgrade_timeline_scope(op.get_bind())

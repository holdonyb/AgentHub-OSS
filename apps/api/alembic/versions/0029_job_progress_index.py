"""Bound command receipt reads to progress events instead of all Space events."""
from alembic import op
import sqlalchemy as sa

revision = "0029_job_progress_index"
down_revision = "0028_organization"
branch_labels = None
depends_on = None


def upgrade():
    if not any(index["name"] == "ix_events_job_progress" for index in sa.inspect(op.get_bind()).get_indexes("events")):
        predicate = sa.text("source_type = 'job' AND event_type = 'job.progress'")
        op.create_index("ix_events_job_progress", "events", ["space_id", "source_id", "created_at"],
                        sqlite_where=predicate, postgresql_where=predicate)


def downgrade():
    op.drop_index("ix_events_job_progress", table_name="events")

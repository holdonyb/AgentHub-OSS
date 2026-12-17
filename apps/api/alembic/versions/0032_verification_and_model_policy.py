"""Server-authorized verification jobs and role-aware model policies.

Revision ID: 0032_verification_and_model_policy
Revises: 0031_phase2_changelog_and_job_blobs
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0032_verification_and_model_policy"
down_revision = "0031_phase2_changelog_and_job_blobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("agent_profiles"):
        columns = {column["name"]: column for column in inspector.get_columns("agent_profiles")}
        if "model_policy_json" in columns:
            policy = columns["model_policy_json"]
            if policy["nullable"] or not isinstance(policy["type"], sa.Text):
                raise RuntimeError("agent_profiles.model_policy_json must be non-null text")
        else:
            op.add_column(
                "agent_profiles",
                sa.Column(
                    "model_policy_json",
                    sa.Text(),
                    nullable=False,
                    server_default="{}",
                ),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("agent_profiles"):
        columns = {column["name"] for column in inspector.get_columns("agent_profiles")}
        if "model_policy_json" in columns:
            with op.batch_alter_table("agent_profiles") as batch:
                batch.drop_column("model_policy_json")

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
        if "model_policy_json" not in columns:
            return
        sqlite = bind.dialect.name == "sqlite"
        if sqlite and not bind.connection.driver_connection.in_transaction:
            bind.exec_driver_sql("BEGIN IMMEDIATE")
        elif bind.dialect.name == "postgresql":
            bind.exec_driver_sql("LOCK TABLE agent_profiles IN ACCESS EXCLUSIVE MODE")
        if bind.exec_driver_sql(
            "SELECT 1 FROM agent_profiles WHERE model_policy_json IS NULL OR trim(model_policy_json) <> '{}' LIMIT 1"
        ).first():
            raise RuntimeError("refuses to downgrade configured agent model policies")
        if not sqlite:
            op.drop_column("agent_profiles", "model_policy_json")
            return

        # Alembic replaces this table and renames its private copy back to the
        # original name. Rewriting references in every changelog trigger during
        # that rename is both unnecessary and extremely costly on SQLite.
        if bind.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE "
            "(type = 'trigger' AND lower(tbl_name) = 'agent_profiles') OR "
            "(type IN ('trigger', 'view', 'index') AND instr(lower(sql), 'model_policy_json') > 0) OR "
            "(type IN ('trigger', 'view') AND instr(lower(sql), '_alembic_tmp_agent_profiles') > 0) LIMIT 1"
        ).first():
            raise RuntimeError("refuses to rebuild agent_profiles with dependent custom schema")
        # Older SQLite versions already use this behaviour and return no row.
        pragma = bind.exec_driver_sql("PRAGMA legacy_alter_table")
        change = pragma.returns_rows and pragma.scalar() == 0
        if change:
            bind.exec_driver_sql("PRAGMA legacy_alter_table = ON")
        try:
            with op.batch_alter_table("agent_profiles") as batch:
                batch.drop_column("model_policy_json")
        finally:
            if change:
                bind.exec_driver_sql("PRAGMA legacy_alter_table = OFF")

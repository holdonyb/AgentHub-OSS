"""Add fenced Work Step leases for deterministic orchestration.

Revision ID: 0015_work_step_leases_v1
Revises: 0014_agent_pool_v1
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0015_work_step_leases_v1"
down_revision = "0014_agent_pool_v1"
branch_labels = None
depends_on = None


_TABLE = "work_step_leases"
_COLUMNS = {
    "lease_id",
    "space_id",
    "run_id",
    "step_id",
    "attempt_number",
    "profile_id",
    "worker_id",
    "runtime_id",
    "runtime_generation",
    "role",
    "lease_epoch",
    "acquired_step_version",
    "resulting_step_version",
    "handoff_id",
    "handoff_sha256",
    "state",
    "terminal_reason",
    "version",
    "issued_at",
    "expires_at",
    "updated_at",
}
_CHECKS = {
    "ck_work_step_leases_attempt",
    "ck_work_step_leases_epoch",
    "ck_work_step_leases_generation",
    "ck_work_step_leases_version",
    "ck_work_step_leases_state",
    "ck_work_step_leases_handoff",
}
_SUCCESSOR_COLUMNS = {"budget_cost_units"}
_SUCCESSOR_CHECKS = {"ck_work_step_leases_budget_cost"}
_INDEXES = {
    "uq_work_step_leases_space_lease": (("space_id", "lease_id"), True),
    "uq_work_step_leases_attempt": (
        ("space_id", "step_id", "attempt_number"),
        True,
    ),
    "uq_work_step_leases_epoch": (
        ("space_id", "step_id", "lease_epoch"),
        True,
    ),
    "ix_work_step_leases_profile_active": (
        ("space_id", "profile_id", "state", "expires_at"),
        False,
    ),
    "ix_work_step_leases_space_id": (("space_id",), False),
}


def _adopt_existing_schema() -> bool:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return False
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    checks = {
        check.get("name") for check in inspector.get_check_constraints(_TABLE)
    }
    indexes = {
        index["name"]: (
            tuple(index.get("column_names") or ()), bool(index.get("unique"))
        )
        for index in inspector.get_indexes(_TABLE)
    }
    schema_matches = (frozenset(columns), frozenset(checks)) in {
        (frozenset(_COLUMNS), frozenset(_CHECKS)),
        (
            frozenset(_COLUMNS | _SUCCESSOR_COLUMNS),
            frozenset(_CHECKS | _SUCCESSOR_CHECKS),
        ),
    }
    if not schema_matches or indexes != _INDEXES:
        raise RuntimeError("refused incompatible Work Step Lease schema")
    return True


def upgrade() -> None:
    if _adopt_existing_schema():
        return
    op.create_table(
        _TABLE,
        sa.Column("lease_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("step_id", sa.String(64), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("profile_id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(160), nullable=False),
        sa.Column("runtime_id", sa.String(64), nullable=False),
        sa.Column("runtime_generation", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("lease_epoch", sa.Integer(), nullable=False),
        sa.Column("acquired_step_version", sa.Integer(), nullable=False),
        sa.Column("resulting_step_version", sa.Integer(), nullable=False),
        sa.Column("handoff_id", sa.String(64), nullable=True),
        sa.Column("handoff_sha256", sa.String(64), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, server_default="active"),
        sa.Column("terminal_reason", sa.String(120), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("issued_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "attempt_number >= 1", name="ck_work_step_leases_attempt"
        ),
        sa.CheckConstraint("lease_epoch >= 1", name="ck_work_step_leases_epoch"),
        sa.CheckConstraint(
            "runtime_generation >= 1", name="ck_work_step_leases_generation"
        ),
        sa.CheckConstraint("version >= 1", name="ck_work_step_leases_version"),
        sa.CheckConstraint(
            "state IN ('active', 'released', 'expired', 'revoked')",
            name="ck_work_step_leases_state",
        ),
        sa.CheckConstraint(
            "(handoff_id IS NULL AND handoff_sha256 IS NULL) OR "
            "(handoff_id IS NOT NULL AND length(handoff_sha256) = 64)",
            name="ck_work_step_leases_handoff",
        ),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.ForeignKeyConstraint(["runtime_id"], ["runtime_instances.runtime_id"]),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id"],
            ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"],
            name="fk_work_step_leases_step",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "profile_id"],
            ["agent_profiles.space_id", "agent_profiles.profile_id"],
            name="fk_work_step_leases_profile",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_work_step_leases_worker",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "handoff_id"],
            ["work_handoffs.space_id", "work_handoffs.handoff_id"],
            name="fk_work_step_leases_handoff",
        ),
    )
    for index_name, (columns, unique) in _INDEXES.items():
        op.create_index(index_name, _TABLE, list(columns), unique=unique)


def downgrade() -> None:
    bind = op.get_bind()

    def refuse_populated() -> None:
        if not _adopt_existing_schema():
            raise RuntimeError("Work Step Lease downgrade requires the complete schema")
        if bind.execute(sa.text(f'SELECT 1 FROM "{_TABLE}" LIMIT 1')).first():
            raise RuntimeError("refuses to downgrade non-empty Work Step Lease schema")

    if bind.dialect.name == "sqlite":
        if bind.in_transaction():
            bind.commit()
        try:
            bind.exec_driver_sql("BEGIN EXCLUSIVE")
        except Exception as exc:
            raise RuntimeError(
                "refuses to downgrade without SQLite exclusive maintenance lock"
            ) from exc
        refuse_populated()
    elif bind.dialect.name == "postgresql":
        bind.exec_driver_sql(f'LOCK TABLE "{_TABLE}" IN ACCESS EXCLUSIVE MODE')
        refuse_populated()
    else:
        refuse_populated()

    op.drop_table(_TABLE)

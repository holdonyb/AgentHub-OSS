"""Add persistent Run scheduling controls.

Revision ID: 0016_work_run_controls_v1
Revises: 0015_work_step_leases_v1
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0016_work_run_controls_v1"
down_revision = "0015_work_step_leases_v1"
branch_labels = None
depends_on = None


_TABLE = "work_run_controls"
_COLUMNS = {
    "control_id",
    "space_id",
    "run_id",
    "state",
    "version",
    "last_transition_reason",
    "started_at",
    "paused_at",
    "resumed_at",
    "cancelled_at",
    "created_by_actor_id",
    "updated_by_actor_id",
    "created_at",
    "updated_at",
}
_CHECKS = {
    "ck_work_run_controls_version",
    "ck_work_run_controls_state",
}
_SUCCESSOR_COLUMNS = {
    "max_attempts",
    "max_cost_units",
    "reserved_attempts",
    "reserved_cost_units",
    "budget_revision",
}
_SUCCESSOR_CHECKS = {
    "ck_work_run_controls_max_attempts",
    "ck_work_run_controls_max_cost_units",
    "ck_work_run_controls_budget_counters",
    "ck_work_run_controls_attempt_budget",
    "ck_work_run_controls_cost_budget",
}
_INDEXES = {
    "uq_work_run_controls_space_control": (("space_id", "control_id"), True),
    "uq_work_run_controls_space_run": (("space_id", "run_id"), True),
    "ix_work_run_controls_space_id": (("space_id",), False),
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
        raise RuntimeError("refused incompatible Work Run Control schema")
    return True


def upgrade() -> None:
    if _adopt_existing_schema():
        return
    op.create_table(
        _TABLE,
        sa.Column("control_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="running"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_transition_reason", sa.String(120), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("paused_at", sa.DateTime(), nullable=True),
        sa.Column("resumed_at", sa.DateTime(), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_actor_id", sa.String(160), nullable=False),
        sa.Column("updated_by_actor_id", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("version >= 1", name="ck_work_run_controls_version"),
        sa.CheckConstraint(
            "state IN ('running', 'paused', 'cancelled')",
            name="ck_work_run_controls_state",
        ),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id"],
            ["work_runs.space_id", "work_runs.run_id"],
            name="fk_work_run_controls_run",
        ),
    )
    for index_name, (columns, unique) in _INDEXES.items():
        op.create_index(index_name, _TABLE, list(columns), unique=unique)


def downgrade() -> None:
    bind = op.get_bind()

    def refuse_populated() -> None:
        if not _adopt_existing_schema():
            raise RuntimeError("Work Run Control downgrade requires the complete schema")
        if bind.execute(sa.text(f'SELECT 1 FROM "{_TABLE}" LIMIT 1')).first():
            raise RuntimeError("refuses to downgrade non-empty Work Run Control schema")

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

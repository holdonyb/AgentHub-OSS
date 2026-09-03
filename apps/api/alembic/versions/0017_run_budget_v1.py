"""Add bounded, auditable Run dispatch budgets.

Revision ID: 0017_run_budget_v1
Revises: 0016_work_run_controls_v1
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0017_run_budget_v1"
down_revision = "0016_work_run_controls_v1"
branch_labels = None
depends_on = None


_CONTROL_TABLE = "work_run_controls"
_LEASE_TABLE = "work_step_leases"
_CONTROL_COLUMNS = {
    "max_attempts",
    "max_cost_units",
    "reserved_attempts",
    "reserved_cost_units",
    "budget_revision",
}
_LEASE_COLUMNS = {"budget_cost_units"}
_CONTROL_CHECKS = {
    "ck_work_run_controls_max_attempts",
    "ck_work_run_controls_max_cost_units",
    "ck_work_run_controls_budget_counters",
    "ck_work_run_controls_attempt_budget",
    "ck_work_run_controls_cost_budget",
}
_LEASE_CHECKS = {"ck_work_step_leases_budget_cost"}


def _state() -> tuple[set[str], set[str], set[str], set[str]]:
    inspector = sa.inspect(op.get_bind())
    control_columns = {
        item["name"] for item in inspector.get_columns(_CONTROL_TABLE)
    }
    lease_columns = {item["name"] for item in inspector.get_columns(_LEASE_TABLE)}
    control_checks = {
        item.get("name")
        for item in inspector.get_check_constraints(_CONTROL_TABLE)
        if item.get("name")
    }
    lease_checks = {
        item.get("name")
        for item in inspector.get_check_constraints(_LEASE_TABLE)
        if item.get("name")
    }
    return control_columns, lease_columns, control_checks, lease_checks


def _already_upgraded() -> bool:
    control_columns, lease_columns, control_checks, lease_checks = _state()
    all_present = (
        _CONTROL_COLUMNS <= control_columns
        and _LEASE_COLUMNS <= lease_columns
        and _CONTROL_CHECKS <= control_checks
        and _LEASE_CHECKS <= lease_checks
    )
    any_present = bool(
        (_CONTROL_COLUMNS & control_columns)
        or (_LEASE_COLUMNS & lease_columns)
        or (_CONTROL_CHECKS & control_checks)
        or (_LEASE_CHECKS & lease_checks)
    )
    if any_present and not all_present:
        raise RuntimeError("refused incompatible Run budget schema")
    return all_present


def upgrade() -> None:
    if _already_upgraded():
        return

    with op.batch_alter_table(_CONTROL_TABLE) as batch:
        batch.add_column(sa.Column("max_attempts", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("max_cost_units", sa.Integer(), nullable=True))
        batch.add_column(
            sa.Column(
                "reserved_attempts",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )
        batch.add_column(
            sa.Column(
                "reserved_cost_units",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )
        batch.add_column(
            sa.Column(
                "budget_revision", sa.Integer(), nullable=False, server_default="0"
            )
        )
    with op.batch_alter_table(_LEASE_TABLE) as batch:
        batch.add_column(
            sa.Column(
                "budget_cost_units", sa.Integer(), nullable=False, server_default="0"
            )
        )

    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            UPDATE work_step_leases
            SET budget_cost_units = COALESCE(
                (
                    SELECT agent_profiles.cost_priority
                    FROM agent_profiles
                    WHERE agent_profiles.space_id = work_step_leases.space_id
                      AND agent_profiles.profile_id = work_step_leases.profile_id
                ),
                0
            )
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE work_run_controls
            SET reserved_attempts = (
                    SELECT COUNT(*)
                    FROM work_step_leases
                    WHERE work_step_leases.space_id = work_run_controls.space_id
                      AND work_step_leases.run_id = work_run_controls.run_id
                ),
                reserved_cost_units = COALESCE(
                    (
                        SELECT SUM(work_step_leases.budget_cost_units)
                        FROM work_step_leases
                        WHERE work_step_leases.space_id = work_run_controls.space_id
                          AND work_step_leases.run_id = work_run_controls.run_id
                    ),
                    0
                ),
                budget_revision = (
                    SELECT COUNT(*)
                    FROM work_step_leases
                    WHERE work_step_leases.space_id = work_run_controls.space_id
                      AND work_step_leases.run_id = work_run_controls.run_id
                )
            """
        )
    )

    with op.batch_alter_table(_CONTROL_TABLE) as batch:
        batch.create_check_constraint(
            "ck_work_run_controls_max_attempts",
            "max_attempts IS NULL OR max_attempts >= 1",
        )
        batch.create_check_constraint(
            "ck_work_run_controls_max_cost_units",
            "max_cost_units IS NULL OR max_cost_units >= 0",
        )
        batch.create_check_constraint(
            "ck_work_run_controls_budget_counters",
            "reserved_attempts >= 0 AND reserved_cost_units >= 0 AND budget_revision >= 0",
        )
        batch.create_check_constraint(
            "ck_work_run_controls_attempt_budget",
            "max_attempts IS NULL OR reserved_attempts <= max_attempts",
        )
        batch.create_check_constraint(
            "ck_work_run_controls_cost_budget",
            "max_cost_units IS NULL OR reserved_cost_units <= max_cost_units",
        )
    with op.batch_alter_table(_LEASE_TABLE) as batch:
        batch.create_check_constraint(
            "ck_work_step_leases_budget_cost", "budget_cost_units >= 0"
        )


def downgrade() -> None:
    if not _already_upgraded():
        raise RuntimeError("Run budget downgrade requires the complete schema")
    bind = op.get_bind()
    materialized = bind.execute(
        sa.text(
            """
            SELECT 1
            FROM work_run_controls
            WHERE max_attempts IS NOT NULL
               OR max_cost_units IS NOT NULL
               OR reserved_attempts <> 0
               OR reserved_cost_units <> 0
               OR budget_revision <> 0
            LIMIT 1
            """
        )
    ).first()
    lease_cost = bind.execute(
        sa.text(
            "SELECT 1 FROM work_step_leases WHERE budget_cost_units <> 0 LIMIT 1"
        )
    ).first()
    if materialized or lease_cost:
        raise RuntimeError("refuses to downgrade materialized Run budget data")

    with op.batch_alter_table(_LEASE_TABLE) as batch:
        batch.drop_constraint("ck_work_step_leases_budget_cost", type_="check")
        batch.drop_column("budget_cost_units")
    with op.batch_alter_table(_CONTROL_TABLE) as batch:
        batch.drop_constraint("ck_work_run_controls_cost_budget", type_="check")
        batch.drop_constraint("ck_work_run_controls_attempt_budget", type_="check")
        batch.drop_constraint("ck_work_run_controls_budget_counters", type_="check")
        batch.drop_constraint("ck_work_run_controls_max_cost_units", type_="check")
        batch.drop_constraint("ck_work_run_controls_max_attempts", type_="check")
        batch.drop_column("budget_revision")
        batch.drop_column("reserved_cost_units")
        batch.drop_column("reserved_attempts")
        batch.drop_column("max_cost_units")
        batch.drop_column("max_attempts")

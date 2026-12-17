"""Add tenant-scoped Agent Pool authorization primitives.

Revision ID: 0014_agent_pool_v1
Revises: 0013_workspace_snapshots_v1
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0014_agent_pool_v1"
down_revision = "0013_workspace_snapshots_v1"
branch_labels = None
depends_on = None


_TABLES = {"project_grants", "agent_profiles", "agent_grants"}
_COLUMNS = {
    "project_grants": {
        "project_grant_id", "space_id", "project_id", "user_id",
        "capabilities_json", "version", "state", "created_by", "created_at",
        "updated_at", "revoked_at",
    },
    "agent_profiles": {
        "profile_id", "space_id", "display_name", "owner_type", "owner_user_id",
        "provider", "worker_selector_json", "capabilities_json", "allowed_roles_json",
        "max_concurrency", "cost_priority", "status", "version", "created_by",
        "created_at", "updated_at",
    },
    "agent_grants": {
        "grant_id", "space_id", "profile_id", "scope_type", "scope_key",
        "project_id", "task_head_id", "allowed_roles_json", "authority_ceiling",
        "version", "state", "created_by", "created_at", "updated_at", "expires_at",
        "revoked_at",
    },
}
_CHECKS = {
    "project_grants": {"ck_project_grants_version", "ck_project_grants_state"},
    "agent_profiles": {
        "ck_agent_profiles_version", "ck_agent_profiles_concurrency",
        "ck_agent_profiles_cost_priority", "ck_agent_profiles_owner_type",
        "ck_agent_profiles_owner_identity", "ck_agent_profiles_provider",
        "ck_agent_profiles_status",
    },
    "agent_grants": {
        "ck_agent_grants_version", "ck_agent_grants_state",
        "ck_agent_grants_authority", "ck_agent_grants_scope",
    },
}
_INDEXES = {
    "project_grants": {
        "uq_project_grants_space_grant": (("space_id", "project_grant_id"), True),
        "uq_project_grants_subject": (("space_id", "project_id", "user_id"), True),
        "ix_project_grants_space_id": (("space_id",), False),
        "ix_project_grants_user_id": (("user_id",), False),
    },
    "agent_profiles": {
        "uq_agent_profiles_space_profile": (("space_id", "profile_id"), True),
        "ix_agent_profiles_pool": (("space_id", "status", "provider"), False),
        "ix_agent_profiles_space_id": (("space_id",), False),
        "ix_agent_profiles_owner_user_id": (("owner_user_id",), False),
    },
    "agent_grants": {
        "uq_agent_grants_space_grant": (("space_id", "grant_id"), True),
        "uq_agent_grants_scope": (("space_id", "profile_id", "scope_key"), True),
        "ix_agent_grants_authorization": (
            ("space_id", "project_id", "task_head_id", "state"), False
        ),
        "ix_agent_grants_space_id": (("space_id",), False),
    },
}


def _adopt_existing_schema() -> bool:
    inspector = sa.inspect(op.get_bind())
    present = _TABLES & set(inspector.get_table_names())
    if not present:
        return False
    if present != _TABLES:
        raise RuntimeError("refused partial Agent Pool schema")
    for table_name in sorted(_TABLES):
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        checks = {check.get("name") for check in inspector.get_check_constraints(table_name)}
        indexes = {
            index["name"]: (
                tuple(index.get("column_names") or ()), bool(index.get("unique"))
            )
            for index in inspector.get_indexes(table_name)
        }
        expected_columns = _COLUMNS[table_name]
        # A later additive policy column may already exist when a compatibility
        # bootstrap replays this migration against a database at a newer head.
        if table_name == "agent_profiles" and "model_policy_json" in columns:
            expected_columns = expected_columns | {"model_policy_json"}
        if (
            columns != expected_columns
            or checks != _CHECKS[table_name]
            or indexes != _INDEXES[table_name]
        ):
            raise RuntimeError(f"refused incompatible Agent Pool schema: {table_name}")
    return True


def upgrade() -> None:
    if _adopt_existing_schema():
        return
    op.create_table(
        "project_grants",
        sa.Column("project_grant_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), nullable=False),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("capabilities_json", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("state", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_by", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("version >= 1", name="ck_project_grants_version"),
        sa.CheckConstraint(
            "state IN ('active', 'revoked')", name="ck_project_grants_state"
        ),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_project_grants_project",
        ),
    )
    op.create_index(
        "uq_project_grants_space_grant",
        "project_grants",
        ["space_id", "project_grant_id"],
        unique=True,
    )
    op.create_index(
        "uq_project_grants_subject",
        "project_grants",
        ["space_id", "project_id", "user_id"],
        unique=True,
    )
    op.create_index(
        "ix_project_grants_space_id", "project_grants", ["space_id"]
    )
    op.create_index("ix_project_grants_user_id", "project_grants", ["user_id"])

    op.create_table(
        "agent_profiles",
        sa.Column("profile_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(240), nullable=False),
        sa.Column("owner_type", sa.String(16), nullable=False),
        sa.Column("owner_user_id", sa.String(64), nullable=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("worker_selector_json", sa.Text(), nullable=False),
        sa.Column("capabilities_json", sa.Text(), nullable=False),
        sa.Column("allowed_roles_json", sa.Text(), nullable=False),
        sa.Column("max_concurrency", sa.Integer(), nullable=False),
        sa.Column("cost_priority", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_by", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("version >= 1", name="ck_agent_profiles_version"),
        sa.CheckConstraint(
            "max_concurrency >= 1 AND max_concurrency <= 100",
            name="ck_agent_profiles_concurrency",
        ),
        sa.CheckConstraint(
            "cost_priority >= 0 AND cost_priority <= 1000",
            name="ck_agent_profiles_cost_priority",
        ),
        sa.CheckConstraint(
            "owner_type IN ('space', 'user')", name="ck_agent_profiles_owner_type"
        ),
        sa.CheckConstraint(
            "(owner_type = 'user' AND owner_user_id IS NOT NULL) OR "
            "(owner_type = 'space' AND owner_user_id IS NULL)",
            name="ck_agent_profiles_owner_identity",
        ),
        sa.CheckConstraint(
            "provider IN ('codex', 'claude', 'opencode')",
            name="ck_agent_profiles_provider",
        ),
        sa.CheckConstraint(
            "status IN ('ready', 'paused', 'offline', 'disabled')",
            name="ck_agent_profiles_status",
        ),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"]),
    )
    op.create_index(
        "uq_agent_profiles_space_profile",
        "agent_profiles",
        ["space_id", "profile_id"],
        unique=True,
    )
    op.create_index(
        "ix_agent_profiles_pool",
        "agent_profiles",
        ["space_id", "status", "provider"],
    )
    op.create_index("ix_agent_profiles_space_id", "agent_profiles", ["space_id"])
    op.create_index(
        "ix_agent_profiles_owner_user_id", "agent_profiles", ["owner_user_id"]
    )

    op.create_table(
        "agent_grants",
        sa.Column("grant_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), nullable=False),
        sa.Column("profile_id", sa.String(64), nullable=False),
        sa.Column("scope_type", sa.String(16), nullable=False),
        sa.Column("scope_key", sa.String(160), nullable=False),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("task_head_id", sa.String(64), nullable=True),
        sa.Column("allowed_roles_json", sa.Text(), nullable=False),
        sa.Column("authority_ceiling", sa.String(32), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("state", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_by", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("version >= 1", name="ck_agent_grants_version"),
        sa.CheckConstraint(
            "state IN ('active', 'revoked')", name="ck_agent_grants_state"
        ),
        sa.CheckConstraint(
            "authority_ceiling IN ('read_workspace', 'write_workspace', 'elevated', 'external_publish')",
            name="ck_agent_grants_authority",
        ),
        sa.CheckConstraint(
            "(scope_type = 'project' AND task_head_id IS NULL) OR "
            "(scope_type = 'work' AND task_head_id IS NOT NULL)",
            name="ck_agent_grants_scope",
        ),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.ForeignKeyConstraint(
            ["space_id", "profile_id"],
            ["agent_profiles.space_id", "agent_profiles.profile_id"],
            name="fk_agent_grants_profile",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_agent_grants_project",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "task_head_id"],
            ["work_task_heads.space_id", "work_task_heads.task_head_id"],
            name="fk_agent_grants_work",
        ),
    )
    op.create_index(
        "uq_agent_grants_space_grant",
        "agent_grants",
        ["space_id", "grant_id"],
        unique=True,
    )
    op.create_index(
        "uq_agent_grants_scope",
        "agent_grants",
        ["space_id", "profile_id", "scope_key"],
        unique=True,
    )
    op.create_index(
        "ix_agent_grants_authorization",
        "agent_grants",
        ["space_id", "project_id", "task_head_id", "state"],
    )
    op.create_index("ix_agent_grants_space_id", "agent_grants", ["space_id"])


def downgrade() -> None:
    bind = op.get_bind()

    def refuse_populated() -> None:
        if not _adopt_existing_schema():
            raise RuntimeError("Agent Pool downgrade requires the complete schema")
        populated = [
            table_name
            for table_name in sorted(_TABLES)
            if bind.execute(sa.text(f'SELECT 1 FROM "{table_name}" LIMIT 1')).first()
            is not None
        ]
        if populated:
            raise RuntimeError(
                "refuses to downgrade non-empty Agent Pool schema; populated tables: "
                + ", ".join(populated)
            )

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
        bind.exec_driver_sql(
            'LOCK TABLE "agent_grants", "agent_profiles", "project_grants" '
            "IN ACCESS EXCLUSIVE MODE"
        )
        refuse_populated()
    else:
        refuse_populated()

    op.drop_table("agent_grants")
    op.drop_table("agent_profiles")
    op.drop_table("project_grants")

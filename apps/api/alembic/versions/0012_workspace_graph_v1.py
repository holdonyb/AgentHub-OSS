"""add tenant-scoped repository, workspace, and immutable file identity

Revision ID: 0012_workspace_graph_v1
Revises: 0011_work_graph_v2_compat
Create Date: 2026-09-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0012_workspace_graph_v1"
down_revision = "0011_work_graph_v2_compat"
branch_labels = None
depends_on = None


WORKSPACE_TABLES = {"repository_refs", "workspace_bindings", "file_refs"}
REQUIRED_SCHEMA = {
    "repository_refs": {
        "columns": {
            "repository_ref_id", "space_id", "project_id", "vcs_kind",
            "remote_fingerprint", "base_commit", "version", "created_by_actor_class",
            "created_by_actor_id", "created_at",
        },
        "indexes": {
            "ix_repository_refs_space_id", "uq_repository_refs_space_ref",
            "uq_repository_refs_space_project_ref", "uq_repository_refs_identity",
        },
        "checks": {
            "ck_repository_refs_version", "ck_repository_refs_vcs_kind",
            "ck_repository_refs_remote_fingerprint", "ck_repository_refs_base_commit",
        },
    },
    "workspace_bindings": {
        "columns": {
            "workspace_binding_id", "space_id", "project_id", "repository_ref_id",
            "worker_id", "workspace_root", "workspace_root_key", "remote_fingerprint",
            "observed_base_commit", "state", "version", "created_by_actor_class",
            "created_by_actor_id", "created_at", "updated_at",
        },
        "indexes": {
            "ix_workspace_bindings_space_id", "uq_workspace_bindings_space_binding",
            "uq_workspace_bindings_repository_binding",
            "uq_workspace_bindings_worker_root",
        },
        "checks": {
            "ck_workspace_bindings_version", "ck_workspace_bindings_state",
            "ck_workspace_bindings_remote_fingerprint",
            "ck_workspace_bindings_root_key", "ck_workspace_bindings_base_commit",
        },
    },
    "file_refs": {
        "columns": {
            "file_ref_id", "space_id", "project_id", "repository_ref_id",
            "workspace_binding_id", "worker_id", "relative_path",
            "relative_path_sha256", "captured_base_commit", "sha256", "byte_size",
            "producer_kind", "producer_id", "version", "captured_at",
        },
        "indexes": {
            "ix_file_refs_space_id", "uq_file_refs_space_ref",
            "ix_file_refs_project_path",
        },
        "checks": {
            "ck_file_refs_immutable_version", "ck_file_refs_byte_size",
            "ck_file_refs_sha256", "ck_file_refs_path_sha256",
            "ck_file_refs_base_commit", "ck_file_refs_producer_kind",
        },
    },
}


def _adopt_existing_schema() -> bool:
    inspector = sa.inspect(op.get_bind())
    existing = WORKSPACE_TABLES & set(inspector.get_table_names())
    if not existing:
        return False
    if existing != WORKSPACE_TABLES:
        raise RuntimeError("workspace graph migration found a partial existing schema")
    for table_name, expected in REQUIRED_SCHEMA.items():
        columns = {item["name"] for item in inspector.get_columns(table_name)}
        indexes = {item["name"] for item in inspector.get_indexes(table_name)}
        checks = {
            item.get("name") for item in inspector.get_check_constraints(table_name)
        }
        if (
            columns != expected["columns"]
            or indexes != expected["indexes"]
            or checks != expected["checks"]
        ):
            raise RuntimeError(
                f"workspace graph migration refused schema drift in {table_name}"
            )
    return True


def upgrade() -> None:
    if _adopt_existing_schema():
        return
    op.create_table(
        "repository_refs",
        sa.Column("repository_ref_id", sa.String(64), primary_key=True),
        sa.Column(
            "space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False
        ),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("vcs_kind", sa.String(16), nullable=False),
        sa.Column("remote_fingerprint", sa.String(64), nullable=False),
        sa.Column("base_commit", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by_actor_class", sa.String(32), nullable=False),
        sa.Column("created_by_actor_id", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("version >= 1", name="ck_repository_refs_version"),
        sa.CheckConstraint("vcs_kind = 'git'", name="ck_repository_refs_vcs_kind"),
        sa.CheckConstraint(
            "length(remote_fingerprint) = 64",
            name="ck_repository_refs_remote_fingerprint",
        ),
        sa.CheckConstraint(
            "length(base_commit) IN (40, 64)",
            name="ck_repository_refs_base_commit",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_repository_refs_project",
        ),
    )
    op.create_index(
        "ix_repository_refs_space_id", "repository_refs", ["space_id"]
    )
    op.create_index(
        "uq_repository_refs_space_ref",
        "repository_refs",
        ["space_id", "repository_ref_id"],
        unique=True,
    )
    op.create_index(
        "uq_repository_refs_space_project_ref",
        "repository_refs",
        ["space_id", "project_id", "repository_ref_id"],
        unique=True,
    )
    op.create_index(
        "uq_repository_refs_identity",
        "repository_refs",
        ["space_id", "project_id", "remote_fingerprint", "base_commit"],
        unique=True,
    )

    op.create_table(
        "workspace_bindings",
        sa.Column("workspace_binding_id", sa.String(64), primary_key=True),
        sa.Column(
            "space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False
        ),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("repository_ref_id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(160), nullable=False),
        sa.Column("workspace_root", sa.Text(), nullable=False),
        sa.Column("workspace_root_key", sa.String(64), nullable=False),
        sa.Column("remote_fingerprint", sa.String(64), nullable=False),
        sa.Column("observed_base_commit", sa.String(64), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by_actor_class", sa.String(32), nullable=False),
        sa.Column("created_by_actor_id", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("version >= 1", name="ck_workspace_bindings_version"),
        sa.CheckConstraint(
            "state IN ('active', 'disabled')", name="ck_workspace_bindings_state"
        ),
        sa.CheckConstraint(
            "length(remote_fingerprint) = 64",
            name="ck_workspace_bindings_remote_fingerprint",
        ),
        sa.CheckConstraint(
            "length(workspace_root_key) = 64",
            name="ck_workspace_bindings_root_key",
        ),
        sa.CheckConstraint(
            "length(observed_base_commit) IN (40, 64)",
            name="ck_workspace_bindings_base_commit",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_workspace_bindings_project",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id"],
            [
                "repository_refs.space_id",
                "repository_refs.project_id",
                "repository_refs.repository_ref_id",
            ],
            name="fk_workspace_bindings_repository",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_workspace_bindings_worker",
        ),
    )
    op.create_index(
        "ix_workspace_bindings_space_id", "workspace_bindings", ["space_id"]
    )
    op.create_index(
        "uq_workspace_bindings_space_binding",
        "workspace_bindings",
        ["space_id", "workspace_binding_id"],
        unique=True,
    )
    op.create_index(
        "uq_workspace_bindings_repository_binding",
        "workspace_bindings",
        ["space_id", "project_id", "repository_ref_id", "workspace_binding_id"],
        unique=True,
    )
    op.create_index(
        "uq_workspace_bindings_worker_root",
        "workspace_bindings",
        ["space_id", "worker_id", "workspace_root_key"],
        unique=True,
    )

    op.create_table(
        "file_refs",
        sa.Column("file_ref_id", sa.String(64), primary_key=True),
        sa.Column(
            "space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False
        ),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("repository_ref_id", sa.String(64), nullable=False),
        sa.Column("workspace_binding_id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(160), nullable=False),
        sa.Column("relative_path", sa.Text(), nullable=False),
        sa.Column("relative_path_sha256", sa.String(64), nullable=False),
        sa.Column("captured_base_commit", sa.String(64), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("producer_kind", sa.String(32), nullable=False),
        sa.Column("producer_id", sa.String(160), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("captured_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("version = 1", name="ck_file_refs_immutable_version"),
        sa.CheckConstraint("byte_size >= 0", name="ck_file_refs_byte_size"),
        sa.CheckConstraint("length(sha256) = 64", name="ck_file_refs_sha256"),
        sa.CheckConstraint(
            "length(relative_path_sha256) = 64", name="ck_file_refs_path_sha256"
        ),
        sa.CheckConstraint(
            "length(captured_base_commit) IN (40, 64)",
            name="ck_file_refs_base_commit",
        ),
        sa.CheckConstraint(
            "producer_kind IN ('worker_capture', 'attempt', 'transfer')",
            name="ck_file_refs_producer_kind",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_file_refs_project",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id"],
            [
                "repository_refs.space_id",
                "repository_refs.project_id",
                "repository_refs.repository_ref_id",
            ],
            name="fk_file_refs_repository",
        ),
        sa.ForeignKeyConstraint(
            [
                "space_id",
                "project_id",
                "repository_ref_id",
                "workspace_binding_id",
            ],
            [
                "workspace_bindings.space_id",
                "workspace_bindings.project_id",
                "workspace_bindings.repository_ref_id",
                "workspace_bindings.workspace_binding_id",
            ],
            name="fk_file_refs_workspace_binding",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_file_refs_worker",
        ),
    )
    op.create_index("ix_file_refs_space_id", "file_refs", ["space_id"])
    op.create_index(
        "uq_file_refs_space_ref",
        "file_refs",
        ["space_id", "file_ref_id"],
        unique=True,
    )
    op.create_index(
        "ix_file_refs_project_path",
        "file_refs",
        ["space_id", "project_id", "relative_path_sha256"],
    )


def downgrade() -> None:
    bind = op.get_bind()

    def refuse_populated() -> None:
        if not _adopt_existing_schema():
            raise RuntimeError("workspace graph downgrade requires the complete schema")
        populated = [
            table_name
            for table_name in sorted(WORKSPACE_TABLES)
            if bind.execute(
                sa.text(f'SELECT 1 FROM "{table_name}" LIMIT 1')
            ).first()
            is not None
        ]
        if populated:
            raise RuntimeError(
                "refuses to downgrade non-empty Workspace Graph schema; populated tables: "
                + ", ".join(populated)
            )

    if bind.dialect.name == "sqlite":
        # SQLite DDL is non-transactional in this Alembic environment. Establish
        # the maintenance fence before the first DROP, then let on_version_apply
        # commit the revision boundary before 0011 starts its own fenced rebuild.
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
        for table_name in sorted(WORKSPACE_TABLES):
            bind.exec_driver_sql(f'LOCK TABLE "{table_name}" IN ACCESS EXCLUSIVE MODE')
        refuse_populated()
    else:
        refuse_populated()

    op.drop_table("file_refs")
    op.drop_table("workspace_bindings")
    op.drop_table("repository_refs")

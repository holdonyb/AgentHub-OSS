"""Persist elastic per-user cloud execution leases."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0033_cloud_runtime_leases"
down_revision = "0032_verification_and_model_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table_exists = inspector.has_table("cloud_runtime_leases")
    expected_columns = {
        "id", "space_id", "user_id", "profile", "provider", "provider_instance_name",
        "provider_instance_url", "zone", "machine_type", "worker_id", "backend",
        "lifecycle_state", "provider_state", "last_activity_at", "idle_deadline",
        "retention_deadline", "provisioned_at", "stopped_at", "deleted_at", "last_error",
        "operation_id", "created_at", "updated_at",
    }
    if table_exists:
        actual_columns = {column["name"] for column in inspector.get_columns("cloud_runtime_leases")}
        missing = expected_columns - actual_columns
        if missing:
            raise RuntimeError(f"incomplete cloud runtime lease schema: {sorted(missing)}")
    else:
        op.create_table(
        "cloud_runtime_leases",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("profile", sa.String(64), nullable=False, server_default="default"),
        sa.Column("provider", sa.String(32), nullable=False, server_default="gcp"),
        sa.Column("provider_instance_name", sa.String(63), nullable=False),
        sa.Column("provider_instance_url", sa.Text(), nullable=True),
        sa.Column("zone", sa.String(80), nullable=False),
        sa.Column("machine_type", sa.String(120), nullable=False),
        sa.Column("worker_id", sa.String(160), nullable=False),
        sa.Column("backend", sa.String(64), nullable=False),
        sa.Column("lifecycle_state", sa.String(24), nullable=False, server_default="requested"),
        sa.Column("provider_state", sa.String(32), nullable=True),
        sa.Column("last_activity_at", sa.DateTime(), nullable=False),
        sa.Column("idle_deadline", sa.DateTime(), nullable=True),
        sa.Column("retention_deadline", sa.DateTime(), nullable=True),
        sa.Column("provisioned_at", sa.DateTime(), nullable=True),
        sa.Column("stopped_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("operation_id", sa.String(160), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("space_id", "user_id", "profile", name="uq_cloud_runtime_space_user_profile"),
        sa.UniqueConstraint("provider_instance_name", name="uq_cloud_runtime_provider_instance"),
        )
    existing_indexes = {index["name"] for index in inspector.get_indexes("cloud_runtime_leases")} if table_exists else set()
    indexes = {
        "ix_cloud_runtime_leases_space_id": ["space_id"],
        "ix_cloud_runtime_leases_user_id": ["user_id"],
        "ix_cloud_runtime_leases_last_activity_at": ["last_activity_at"],
        "ix_cloud_runtime_leases_idle_deadline": ["idle_deadline"],
        "ix_cloud_runtime_leases_retention_deadline": ["retention_deadline"],
        "ix_cloud_runtime_space_state": ["space_id", "lifecycle_state", "updated_at"],
        "ix_cloud_runtime_reaper": ["lifecycle_state", "last_activity_at", "retention_deadline"],
    }
    for name, columns in indexes.items():
        if name not in existing_indexes:
            op.create_index(name, "cloud_runtime_leases", columns)


def downgrade() -> None:
    bind = op.get_bind()
    # Keep the last lease check and destructive DDL in one write transaction.
    # Losing a provider identifier can strand a stopped VM and its disk.
    if bind.dialect.name == "sqlite" and not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")
    elif bind.dialect.name == "postgresql":
        bind.exec_driver_sql("LOCK TABLE cloud_runtime_leases IN ACCESS EXCLUSIVE MODE")
    if bind.execute(sa.text("SELECT 1 FROM cloud_runtime_leases LIMIT 1")).first():
        raise RuntimeError(
            "refuses to downgrade while cloud runtime leases exist; "
            "keep the reaper active and preserve the lease and reclamation history"
        )
    op.drop_index("ix_cloud_runtime_reaper", table_name="cloud_runtime_leases")
    op.drop_index("ix_cloud_runtime_space_state", table_name="cloud_runtime_leases")
    op.drop_index("ix_cloud_runtime_leases_retention_deadline", table_name="cloud_runtime_leases")
    op.drop_index("ix_cloud_runtime_leases_idle_deadline", table_name="cloud_runtime_leases")
    op.drop_index("ix_cloud_runtime_leases_last_activity_at", table_name="cloud_runtime_leases")
    op.drop_index("ix_cloud_runtime_leases_user_id", table_name="cloud_runtime_leases")
    op.drop_index("ix_cloud_runtime_leases_space_id", table_name="cloud_runtime_leases")
    op.drop_table("cloud_runtime_leases")

"""Phase 2 incremental space changelog, watermarks, 42 source triggers, and job_blobs cold split.

Revision ID: 0031_phase2_changelog_and_job_blobs
Revises: 0030_open_adapters_and_subagents
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from app.core.phase2_ddl import (
    ensure_sync_system_settings,
    install_phase2_triggers,
    uninstall_phase2_triggers,
)


revision = "0031_phase2_changelog_and_job_blobs"
down_revision = "0030_open_adapters_and_subagents"
branch_labels = None
depends_on = None

SEQ_BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("agent_sessions"):
        session_indexes = {idx["name"] for idx in inspector.get_indexes("agent_sessions")}
        if "ix_agent_sessions_space_updated_sid" not in session_indexes:
            op.create_index(
                "ix_agent_sessions_space_updated_sid",
                "agent_sessions",
                ["space_id", "updated_at", "session_id"],
            )

    inspector = sa.inspect(bind)
    if inspector.has_table("jobs"):
        job_cols = {col["name"] for col in inspector.get_columns("jobs")}
        if "cold_mask" not in job_cols:
            op.add_column(
                "jobs",
                sa.Column("cold_mask", sa.Integer(), nullable=False, server_default="0"),
            )
        if "body_version" not in job_cols:
            op.add_column(
                "jobs",
                sa.Column("body_version", sa.Integer(), nullable=False, server_default="1"),
            )
        if "logical_revision" not in job_cols:
            op.add_column(
                "jobs",
                sa.Column("logical_revision", sa.Integer(), nullable=False, server_default="1"),
            )

    inspector = sa.inspect(bind)
    if not inspector.has_table("job_blobs"):
        op.create_table(
            "job_blobs",
            sa.Column(
                "job_id",
                sa.String(64),
                sa.ForeignKey("jobs.job_id", ondelete="CASCADE", onupdate="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column("space_id", sa.Text(), nullable=True),
            sa.Column("payload_json", sa.Text(), nullable=True),
            sa.Column("result_text", sa.Text(), nullable=True),
            sa.Column("error_text", sa.Text(), nullable=True),
            sa.Column("byte_length", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
    inspector = sa.inspect(bind)
    blob_indexes = {idx["name"] for idx in inspector.get_indexes("job_blobs")}
    if "ix_job_blobs_space_id" not in blob_indexes:
        op.create_index("ix_job_blobs_space_id", "job_blobs", ["space_id"])

    # Zero-FK publication tables (space_acl_state, space_changelog, space_pruned_scope_watermarks)
    inspector = sa.inspect(bind)
    if not inspector.has_table("space_acl_state"):
        op.create_table(
            "space_acl_state",
            sa.Column("space_id", sa.Text(), primary_key=True, nullable=False),
            sa.Column("acl_epoch", SEQ_BIGINT, nullable=False, server_default="1"),
            sa.Column("head_seq", SEQ_BIGINT, nullable=False, server_default="0"),
            sa.Column("pruned_through_seq", SEQ_BIGINT, nullable=False, server_default="0"),
            sa.Column("watermark_gc_floor_seq", SEQ_BIGINT, nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )

    inspector = sa.inspect(bind)
    if not inspector.has_table("space_changelog"):
        op.create_table(
            "space_changelog",
            sa.Column("seq", SEQ_BIGINT, primary_key=True, autoincrement=True, nullable=False),
            sa.Column("space_id", sa.Text(), nullable=False),
            sa.Column("entity_type", sa.String(32), nullable=False),
            sa.Column("entity_id", sa.Text(), nullable=False),
            sa.Column("session_id", sa.Text(), nullable=True),
            sa.Column("recipient_user_id", sa.Text(), nullable=True),
            sa.Column("worker_id", sa.Text(), nullable=True),
            sa.Column("aux_scope_id", sa.Text(), nullable=True),
            sa.Column("scope_kind", sa.String(36), nullable=False),
            sa.Column("scope_json", sa.Text(), nullable=False),
            sa.Column("op", sa.String(24), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sqlite_autoincrement=True,
        )
    inspector = sa.inspect(bind)
    cl_indexes = {idx["name"] for idx in inspector.get_indexes("space_changelog")}
    if "ix_space_changelog_space_seq" not in cl_indexes:
        op.create_index("ix_space_changelog_space_seq", "space_changelog", ["space_id", "seq"])
    if "ix_space_changelog_created_at" not in cl_indexes:
        op.create_index("ix_space_changelog_created_at", "space_changelog", ["created_at"])

    inspector = sa.inspect(bind)
    if not inspector.has_table("space_pruned_scope_watermarks"):
        op.create_table(
            "space_pruned_scope_watermarks",
            sa.Column("space_id", sa.Text(), primary_key=True, nullable=False),
            sa.Column("scope_kind", sa.String(40), primary_key=True, nullable=False),
            sa.Column("scope_key", sa.String(64), primary_key=True, nullable=False),
            sa.Column("scope_json", sa.Text(), nullable=False),
            sa.Column("max_pruned_seq", SEQ_BIGINT, nullable=False),
            sa.Column("pruned_at", sa.DateTime(), nullable=False),
        )
    inspector = sa.inspect(bind)
    wm_indexes = {idx["name"] for idx in inspector.get_indexes("space_pruned_scope_watermarks")}
    if "ix_space_pruned_wm_space_seq" not in wm_indexes:
        op.create_index(
            "ix_space_pruned_wm_space_seq",
            "space_pruned_scope_watermarks",
            ["space_id", "max_pruned_seq"],
        )
    if "ix_space_pruned_wm_pruned_at" not in wm_indexes:
        op.create_index(
            "ix_space_pruned_wm_pruned_at",
            "space_pruned_scope_watermarks",
            ["pruned_at"],
        )

    install_phase2_triggers(bind)
    ensure_sync_system_settings(bind)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if bind.dialect.name == "postgresql":
        existing_lockable = [
            tbl
            for tbl in (
                "jobs",
                "job_blobs",
                "space_acl_state",
                "space_changelog",
                "space_pruned_scope_watermarks",
            )
            if inspector.has_table(tbl)
        ]
        if existing_lockable:
            bind.execute(
                sa.text(f"LOCK TABLE {', '.join(existing_lockable)} IN ACCESS EXCLUSIVE MODE")
            )
    elif inspector.has_table("spaces"):
        bind.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))

    if inspector.has_table("jobs"):
        job_cols = {col["name"] for col in inspector.get_columns("jobs")}
        if "cold_mask" in job_cols:
            has_cold = bind.execute(
                sa.text("SELECT 1 FROM jobs WHERE cold_mask <> 0 LIMIT 1")
            ).first()
            if has_cold is not None:
                raise RuntimeError(
                    "Cannot downgrade 0031: cold job bodies still exist; run inline_all_cold_job_blobs first"
                )
    if inspector.has_table("job_blobs"):
        has_blob = bind.execute(sa.text("SELECT 1 FROM job_blobs LIMIT 1")).first()
        if has_blob is not None:
            raise RuntimeError(
                "Cannot downgrade 0031: job_blobs is non-empty; run inline_all_cold_job_blobs first"
            )

    uninstall_phase2_triggers(bind)

    inspector = sa.inspect(bind)
    for tbl_name in (
        "space_pruned_scope_watermarks",
        "space_changelog",
        "space_acl_state",
        "job_blobs",
    ):
        if inspector.has_table(tbl_name):
            op.drop_table(tbl_name)

    inspector = sa.inspect(bind)
    if inspector.has_table("agent_sessions"):
        session_indexes = {idx["name"] for idx in inspector.get_indexes("agent_sessions")}
        if "ix_agent_sessions_space_updated_sid" in session_indexes:
            op.drop_index("ix_agent_sessions_space_updated_sid", table_name="agent_sessions")

    inspector = sa.inspect(bind)
    if inspector.has_table("jobs"):
        job_cols = {col["name"] for col in inspector.get_columns("jobs")}
        drop_cols = [
            col_name
            for col_name in ("logical_revision", "body_version", "cold_mask")
            if col_name in job_cols
        ]
        if drop_cols:
            with op.batch_alter_table("jobs") as batch:
                for col_name in drop_cols:
                    batch.drop_column(col_name)

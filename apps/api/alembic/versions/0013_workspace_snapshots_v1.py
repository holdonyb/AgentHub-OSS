"""add hash-bound cross-worker workspace snapshots

Revision ID: 0013_workspace_snapshots_v1
Revises: 0012_workspace_graph_v1
Create Date: 2026-09-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0013_workspace_snapshots_v1"
down_revision = "0012_workspace_graph_v1"
branch_labels = None
depends_on = None


SNAPSHOT_TABLES = {"workspace_snapshots", "workspace_snapshot_receipts"}
REQUIRED_SCHEMA = {
    "workspace_snapshots": {
        "columns": {
            "snapshot_id", "space_id", "project_id", "repository_ref_id",
            "source_workspace_binding_id", "source_worker_id", "run_id", "step_id",
            "source_execution_link_id", "handoff_id", "remote_fingerprint",
            "base_commit", "head_commit", "manifest_json", "manifest_sha256",
            "object_count", "total_size_bytes", "version", "created_at",
        },
        "indexes": {
            "ix_workspace_snapshots_space_id", "uq_workspace_snapshots_space_snapshot",
            "uq_workspace_snapshots_handoff",
        },
        "checks": {
            "ck_workspace_snapshots_immutable_version",
            "ck_workspace_snapshots_object_count",
            "ck_workspace_snapshots_total_size",
            "ck_workspace_snapshots_remote_fingerprint",
            "ck_workspace_snapshots_base_commit",
            "ck_workspace_snapshots_head_commit",
            "ck_workspace_snapshots_manifest_sha256",
        },
    },
    "workspace_snapshot_receipts": {
        "columns": {
            "workspace_snapshot_receipt_id", "space_id", "snapshot_id", "handoff_id",
            "project_id", "repository_ref_id", "receiver_workspace_binding_id",
            "receiver_worker_id", "mutation_id", "observed_manifest_sha256",
            "receiver_base_commit", "decision", "reason_classification", "created_at",
        },
        "indexes": {
            "ix_workspace_snapshot_receipts_space_id",
            "uq_workspace_snapshot_receipts_space_receipt",
            "uq_workspace_snapshot_receipts_receiver",
        },
        "checks": {
            "ck_workspace_snapshot_receipts_decision",
            "ck_workspace_snapshot_receipts_manifest_sha256",
            "ck_workspace_snapshot_receipts_base_commit",
        },
    },
}

COLUMN_SHAPES = {
    "workspace_snapshots": {
        **{name: ("string", 64, False) for name in {
            "snapshot_id", "space_id", "project_id", "repository_ref_id",
            "source_workspace_binding_id", "run_id", "step_id",
            "source_execution_link_id", "handoff_id", "remote_fingerprint",
            "base_commit", "head_commit", "manifest_sha256",
        }},
        "source_worker_id": ("string", 160, False),
        "manifest_json": ("text", None, False),
        "object_count": ("integer", None, False),
        "total_size_bytes": ("integer", None, False),
        "version": ("integer", None, False),
        "created_at": ("datetime", None, False),
    },
    "workspace_snapshot_receipts": {
        **{name: ("string", 64, False) for name in {
            "workspace_snapshot_receipt_id", "space_id", "snapshot_id",
            "handoff_id", "project_id", "repository_ref_id",
            "receiver_workspace_binding_id", "observed_manifest_sha256",
            "receiver_base_commit",
        }},
        "receiver_worker_id": ("string", 160, False),
        "mutation_id": ("string", 128, False),
        "decision": ("string", 16, False),
        "reason_classification": ("string", 120, False),
        "created_at": ("datetime", None, False),
    },
}

PRIMARY_KEYS = {
    "workspace_snapshots": ("snapshot_id",),
    "workspace_snapshot_receipts": ("workspace_snapshot_receipt_id",),
}

FOREIGN_KEYS = {
    "workspace_snapshots": {
        (("space_id",), "spaces", ("space_id",)),
        (("space_id", "project_id", "repository_ref_id"), "repository_refs", ("space_id", "project_id", "repository_ref_id")),
        (("space_id", "project_id", "repository_ref_id", "source_workspace_binding_id"), "workspace_bindings", ("space_id", "project_id", "repository_ref_id", "workspace_binding_id")),
        (("space_id", "source_worker_id"), "workers", ("space_id", "worker_id")),
        (("space_id", "run_id", "step_id", "source_execution_link_id"), "work_execution_links", ("space_id", "run_id", "step_id", "execution_link_id")),
        (("space_id", "handoff_id"), "work_handoffs", ("space_id", "handoff_id")),
    },
    "workspace_snapshot_receipts": {
        (("space_id",), "spaces", ("space_id",)),
        (("space_id", "snapshot_id"), "workspace_snapshots", ("space_id", "snapshot_id")),
        (("space_id", "handoff_id"), "work_handoffs", ("space_id", "handoff_id")),
        (("space_id", "project_id", "repository_ref_id", "receiver_workspace_binding_id"), "workspace_bindings", ("space_id", "project_id", "repository_ref_id", "workspace_binding_id")),
        (("space_id", "receiver_worker_id"), "workers", ("space_id", "worker_id")),
    },
}

INDEX_SHAPES = {
    "workspace_snapshots": {
        ("ix_workspace_snapshots_space_id", ("space_id",), False),
        ("uq_workspace_snapshots_space_snapshot", ("space_id", "snapshot_id"), True),
        ("uq_workspace_snapshots_handoff", ("space_id", "handoff_id"), True),
    },
    "workspace_snapshot_receipts": {
        ("ix_workspace_snapshot_receipts_space_id", ("space_id",), False),
        ("uq_workspace_snapshot_receipts_space_receipt", ("space_id", "workspace_snapshot_receipt_id"), True),
        ("uq_workspace_snapshot_receipts_receiver", ("space_id", "snapshot_id", "receiver_worker_id"), True),
    },
}

CHECK_SHAPES = {
    "sqlite": {
        "workspace_snapshots": {
            "ck_workspace_snapshots_base_commit": "length(base_commit) IN (40, 64)",
            "ck_workspace_snapshots_head_commit": "length(head_commit) IN (40, 64)",
            "ck_workspace_snapshots_immutable_version": "version = 1",
            "ck_workspace_snapshots_manifest_sha256": "length(manifest_sha256) = 64",
            "ck_workspace_snapshots_object_count": "object_count >= 1",
            "ck_workspace_snapshots_remote_fingerprint": "length(remote_fingerprint) = 64",
            "ck_workspace_snapshots_total_size": "total_size_bytes >= 0",
        },
        "workspace_snapshot_receipts": {
            "ck_workspace_snapshot_receipts_base_commit": "length(receiver_base_commit) IN (40, 64)",
            "ck_workspace_snapshot_receipts_decision": "decision IN ('accepted', 'rejected')",
            "ck_workspace_snapshot_receipts_manifest_sha256": "length(observed_manifest_sha256) = 64",
        },
    },
    "postgresql": {
        "workspace_snapshots": {
            "ck_workspace_snapshots_base_commit": "length(base_commit::text) = ANY (ARRAY[40, 64])",
            "ck_workspace_snapshots_head_commit": "length(head_commit::text) = ANY (ARRAY[40, 64])",
            "ck_workspace_snapshots_immutable_version": "version = 1",
            "ck_workspace_snapshots_manifest_sha256": "length(manifest_sha256::text) = 64",
            "ck_workspace_snapshots_object_count": "object_count >= 1",
            "ck_workspace_snapshots_remote_fingerprint": "length(remote_fingerprint::text) = 64",
            "ck_workspace_snapshots_total_size": "total_size_bytes >= 0",
        },
        "workspace_snapshot_receipts": {
            "ck_workspace_snapshot_receipts_base_commit": "length(receiver_base_commit::text) = ANY (ARRAY[40, 64])",
            "ck_workspace_snapshot_receipts_decision": "decision::text = ANY (ARRAY['accepted'::character varying, 'rejected'::character varying]::text[])",
            "ck_workspace_snapshot_receipts_manifest_sha256": "length(observed_manifest_sha256::text) = 64",
        },
    },
}


def _column_shape(column: dict[str, object]) -> tuple[str, int | None, bool]:
    column_type = column["type"]
    if isinstance(column_type, sa.Text):
        family, length = "text", None
    elif isinstance(column_type, sa.String):
        family, length = "string", column_type.length
    elif isinstance(column_type, sa.Integer):
        family, length = "integer", None
    elif isinstance(column_type, sa.DateTime):
        family, length = "datetime", None
    else:
        family, length = type(column_type).__name__.lower(), None
    return family, length, bool(column.get("nullable"))


def _adopt_existing_schema() -> bool:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = SNAPSHOT_TABLES & set(inspector.get_table_names())
    if not existing:
        return False
    if existing != SNAPSHOT_TABLES:
        raise RuntimeError("workspace snapshot migration found a partial existing schema")
    for table_name, expected in REQUIRED_SCHEMA.items():
        columns = {item["name"] for item in inspector.get_columns(table_name)}
        reflected_indexes = inspector.get_indexes(table_name)
        indexes = {item["name"] for item in reflected_indexes}
        index_shapes = {
            (
                item["name"],
                tuple(item.get("column_names") or ()),
                bool(item.get("unique")),
            )
            for item in reflected_indexes
        }
        reflected_checks = inspector.get_check_constraints(table_name)
        checks = {
            item.get("name") for item in reflected_checks
        }
        check_shapes = {
            item.get("name"): " ".join(str(item.get("sqltext") or "").split())
            for item in reflected_checks
        }
        column_shapes = {
            item["name"]: _column_shape(item)
            for item in inspector.get_columns(table_name)
        }
        primary_key = tuple(
            inspector.get_pk_constraint(table_name).get("constrained_columns") or ()
        )
        foreign_keys = {
            (
                tuple(item.get("constrained_columns") or ()),
                item.get("referred_table"),
                tuple(item.get("referred_columns") or ()),
            )
            for item in inspector.get_foreign_keys(table_name)
        }
        if (
            columns != expected["columns"]
            or indexes != expected["indexes"]
            or checks != expected["checks"]
            or index_shapes != INDEX_SHAPES[table_name]
            or check_shapes
            != CHECK_SHAPES.get(bind.dialect.name, {}).get(table_name)
            or column_shapes != COLUMN_SHAPES[table_name]
            or primary_key != PRIMARY_KEYS[table_name]
            or foreign_keys != FOREIGN_KEYS[table_name]
        ):
            raise RuntimeError(
                f"workspace snapshot migration refused schema drift in {table_name}"
            )
    return True


def upgrade() -> None:
    if _adopt_existing_schema():
        return
    op.create_table(
        "workspace_snapshots",
        sa.Column("snapshot_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("repository_ref_id", sa.String(64), nullable=False),
        sa.Column("source_workspace_binding_id", sa.String(64), nullable=False),
        sa.Column("source_worker_id", sa.String(160), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("step_id", sa.String(64), nullable=False),
        sa.Column("source_execution_link_id", sa.String(64), nullable=False),
        sa.Column("handoff_id", sa.String(64), nullable=False),
        sa.Column("remote_fingerprint", sa.String(64), nullable=False),
        sa.Column("base_commit", sa.String(64), nullable=False),
        sa.Column("head_commit", sa.String(64), nullable=False),
        sa.Column("manifest_json", sa.Text(), nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("object_count", sa.Integer(), nullable=False),
        sa.Column("total_size_bytes", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("version = 1", name="ck_workspace_snapshots_immutable_version"),
        sa.CheckConstraint("object_count >= 1", name="ck_workspace_snapshots_object_count"),
        sa.CheckConstraint("total_size_bytes >= 0", name="ck_workspace_snapshots_total_size"),
        sa.CheckConstraint("length(remote_fingerprint) = 64", name="ck_workspace_snapshots_remote_fingerprint"),
        sa.CheckConstraint("length(base_commit) IN (40, 64)", name="ck_workspace_snapshots_base_commit"),
        sa.CheckConstraint("length(head_commit) IN (40, 64)", name="ck_workspace_snapshots_head_commit"),
        sa.CheckConstraint("length(manifest_sha256) = 64", name="ck_workspace_snapshots_manifest_sha256"),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id"],
            ["repository_refs.space_id", "repository_refs.project_id", "repository_refs.repository_ref_id"],
            name="fk_workspace_snapshots_repository",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id", "source_workspace_binding_id"],
            ["workspace_bindings.space_id", "workspace_bindings.project_id", "workspace_bindings.repository_ref_id", "workspace_bindings.workspace_binding_id"],
            name="fk_workspace_snapshots_source_binding",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "source_worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_workspace_snapshots_source_worker",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "run_id", "step_id", "source_execution_link_id"],
            ["work_execution_links.space_id", "work_execution_links.run_id", "work_execution_links.step_id", "work_execution_links.execution_link_id"],
            name="fk_workspace_snapshots_execution_link",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "handoff_id"],
            ["work_handoffs.space_id", "work_handoffs.handoff_id"],
            name="fk_workspace_snapshots_handoff",
        ),
    )
    op.create_index("ix_workspace_snapshots_space_id", "workspace_snapshots", ["space_id"])
    op.create_index(
        "uq_workspace_snapshots_space_snapshot",
        "workspace_snapshots",
        ["space_id", "snapshot_id"],
        unique=True,
    )
    op.create_index(
        "uq_workspace_snapshots_handoff",
        "workspace_snapshots",
        ["space_id", "handoff_id"],
        unique=True,
    )

    op.create_table(
        "workspace_snapshot_receipts",
        sa.Column("workspace_snapshot_receipt_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("snapshot_id", sa.String(64), nullable=False),
        sa.Column("handoff_id", sa.String(64), nullable=False),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("repository_ref_id", sa.String(64), nullable=False),
        sa.Column("receiver_workspace_binding_id", sa.String(64), nullable=False),
        sa.Column("receiver_worker_id", sa.String(160), nullable=False),
        sa.Column("mutation_id", sa.String(128), nullable=False),
        sa.Column("observed_manifest_sha256", sa.String(64), nullable=False),
        sa.Column("receiver_base_commit", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("reason_classification", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("decision IN ('accepted', 'rejected')", name="ck_workspace_snapshot_receipts_decision"),
        sa.CheckConstraint("length(observed_manifest_sha256) = 64", name="ck_workspace_snapshot_receipts_manifest_sha256"),
        sa.CheckConstraint("length(receiver_base_commit) IN (40, 64)", name="ck_workspace_snapshot_receipts_base_commit"),
        sa.ForeignKeyConstraint(
            ["space_id", "snapshot_id"],
            ["workspace_snapshots.space_id", "workspace_snapshots.snapshot_id"],
            name="fk_workspace_snapshot_receipts_snapshot",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "handoff_id"],
            ["work_handoffs.space_id", "work_handoffs.handoff_id"],
            name="fk_workspace_snapshot_receipts_handoff",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id", "receiver_workspace_binding_id"],
            ["workspace_bindings.space_id", "workspace_bindings.project_id", "workspace_bindings.repository_ref_id", "workspace_bindings.workspace_binding_id"],
            name="fk_workspace_snapshot_receipts_binding",
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "receiver_worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_workspace_snapshot_receipts_worker",
        ),
    )
    op.create_index(
        "ix_workspace_snapshot_receipts_space_id",
        "workspace_snapshot_receipts",
        ["space_id"],
    )
    op.create_index(
        "uq_workspace_snapshot_receipts_space_receipt",
        "workspace_snapshot_receipts",
        ["space_id", "workspace_snapshot_receipt_id"],
        unique=True,
    )
    op.create_index(
        "uq_workspace_snapshot_receipts_receiver",
        "workspace_snapshot_receipts",
        ["space_id", "snapshot_id", "receiver_worker_id"],
        unique=True,
    )


def downgrade() -> None:
    bind = op.get_bind()

    def refuse_populated() -> None:
        if not _adopt_existing_schema():
            raise RuntimeError("workspace snapshot downgrade requires the complete schema")
        populated = [
            table_name
            for table_name in sorted(SNAPSHOT_TABLES)
            if bind.execute(sa.text(f'SELECT 1 FROM "{table_name}" LIMIT 1')).first()
            is not None
        ]
        if populated:
            raise RuntimeError(
                "refuses to downgrade non-empty Workspace Snapshot schema; populated tables: "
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
            'LOCK TABLE "workspace_snapshots", "workspace_snapshot_receipts" '
            'IN ACCESS EXCLUSIVE MODE'
        )
        refuse_populated()
    else:
        refuse_populated()

    op.drop_table("workspace_snapshot_receipts")
    op.drop_table("workspace_snapshots")

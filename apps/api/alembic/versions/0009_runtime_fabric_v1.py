"""additive Runtime Fabric v1 ledger and projection

Revision ID: 0009_runtime_fabric_v1
Revises: 0008_file_transfers
Create Date: 2026-08-12
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0009_runtime_fabric_v1"
down_revision = "0008_file_transfers"
branch_labels = None
depends_on = None


RUNTIME_TABLES = {
    "runtime_capabilities",
    "runtime_conversations",
    "runtime_events",
    "runtime_instances",
    "runtime_projections",
    "runtime_stream_cursors",
    "runtime_writer_leases",
}
REQUIRED_SCHEMA = {
    "runtime_conversations": (
        {
            "conversation_id",
            "space_id",
            "provider",
            "provider_scope_ref",
            "provider_conversation_ref",
            "compat_session_id",
            "active_generation",
            "projection_revision",
            "created_at",
            "updated_at",
        },
        {
            "ix_runtime_conversations_space_id",
            "uq_runtime_conversations_compat_session",
            "uq_runtime_conversations_provider_identity",
        },
    ),
    "runtime_instances": (
        {
            "runtime_id",
            "space_id",
            "conversation_id",
            "generation",
            "owner_worker_id",
            "provider_runtime_ref",
            "adapter_name",
            "adapter_version",
            "protocol_version",
            "lifecycle_state",
            "started_at",
            "last_seen_at",
            "ended_at",
            "fenced_at",
            "terminal_reason",
            "fence_reason",
        },
        {
            "ix_runtime_instances_owner_lifecycle",
            "ix_runtime_instances_space_id",
            "uq_runtime_instances_active_conversation",
            "uq_runtime_instances_generation",
        },
    ),
    "runtime_writer_leases": (
        {
            "lease_id",
            "space_id",
            "conversation_id",
            "runtime_id",
            "generation",
            "owner_worker_id",
            "owner_producer_epoch",
            "lease_revision",
            "token_hash",
            "issued_at",
            "renew_by",
            "expires_at",
            "revoked_at",
            "revocation_reason",
        },
        {
            "ix_runtime_writer_leases_space_id",
            "ix_runtime_writer_leases_space_runtime_generation",
            "uq_runtime_writer_leases_active_runtime",
            "uq_runtime_writer_leases_token_hash",
        },
    ),
    "runtime_events": (
        {
            "runtime_event_id",
            "producer_event_id",
            "space_id",
            "conversation_id",
            "runtime_id",
            "generation",
            "producer_epoch",
            "stream_id",
            "producer_seq",
            "provider_event_id",
            "event_type",
            "source",
            "payload_schema",
            "provider_at",
            "observed_at",
            "received_at",
            "expires_at",
            "payload_json",
            "payload_sha256",
            "payload_bytes",
            "fold_status",
            "projection_revision_applied",
        },
        {
            "ix_runtime_events_conversation_received",
            "ix_runtime_events_space_id",
            "ix_runtime_events_stream_fold",
            "ix_runtime_events_type_received",
            "uq_runtime_events_producer_event",
            "uq_runtime_events_provider_event",
            "uq_runtime_events_stream_sequence",
        },
    ),
    "runtime_stream_cursors": (
        {
            "cursor_id",
            "space_id",
            "runtime_id",
            "producer_epoch",
            "stream_id",
            "acked_through",
            "highest_seen",
            "pending_count",
            "pending_bytes",
            "cursor_revision",
            "source_cursor_digest",
            "created_at",
            "updated_at",
        },
        {
            "ix_runtime_stream_cursors_space_id",
            "ix_runtime_stream_cursors_space_runtime",
            "uq_runtime_stream_cursors_stream",
        },
    ),
    "runtime_projections": (
        {
            "conversation_id",
            "space_id",
            "runtime_id",
            "generation",
            "revision",
            "control_state",
            "control_event_id",
            "control_source",
            "control_observed_at",
            "control_valid_until",
            "execution_state",
            "execution_event_id",
            "execution_source",
            "execution_observed_at",
            "execution_valid_until",
            "attention_kind_state",
            "attention_kind_event_id",
            "attention_kind_source",
            "attention_kind_observed_at",
            "attention_kind_valid_until",
            "attention_ack_state",
            "attention_ack_event_id",
            "attention_ack_source",
            "attention_ack_observed_at",
            "attention_ack_valid_until",
            "attention_request_id",
            "connectivity_state",
            "connectivity_event_id",
            "connectivity_source",
            "connectivity_observed_at",
            "connectivity_valid_until",
            "health_state",
            "health_event_id",
            "health_source",
            "health_observed_at",
            "health_valid_until",
            "next_expiry_at",
            "created_at",
            "updated_at",
        },
        {
            "ix_runtime_projections_attention",
            "ix_runtime_projections_connectivity",
            "ix_runtime_projections_execution",
            "ix_runtime_projections_next_expiry",
            "ix_runtime_projections_space_id",
        },
    ),
    "runtime_capabilities": (
        {
            "space_id",
            "runtime_id",
            "generation",
            "capability_key",
            "value_json",
            "value_type",
            "availability",
            "winning_event_id",
            "winning_source",
            "observed_at",
            "valid_until",
            "updated_at",
        },
        {
            "ix_runtime_capabilities_key_availability_expiry",
            "ix_runtime_capabilities_runtime",
            "ix_runtime_capabilities_space_id",
        },
    ),
}


def _compatibility_bootstrap_already_created_schema() -> bool:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())
    present = existing & RUNTIME_TABLES
    if not present:
        return False
    if present != RUNTIME_TABLES:
        missing = ", ".join(sorted(RUNTIME_TABLES - present))
        raise RuntimeError(f"partial Runtime Fabric schema exists; missing tables: {missing}")
    for table_name, (required_columns, required_indexes) in REQUIRED_SCHEMA.items():
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        indexes = {index["name"] for index in inspector.get_indexes(table_name)}
        missing_columns = required_columns - columns
        missing_indexes = required_indexes - indexes
        if missing_columns or missing_indexes:
            details = ", ".join(
                [
                    *(f"column:{name}" for name in sorted(missing_columns)),
                    *(f"index:{name}" for name in sorted(missing_indexes)),
                ]
            )
            raise RuntimeError(
                f"incompatible Runtime Fabric schema for {table_name}; missing {details}"
            )
    return True


def upgrade() -> None:
    if _compatibility_bootstrap_already_created_schema():
        return

    op.create_table(
        "runtime_conversations",
        sa.Column("conversation_id", sa.String(length=64), nullable=False),
        sa.Column("space_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_scope_ref", sa.String(length=180), nullable=False),
        sa.Column("provider_conversation_ref", sa.String(length=320), nullable=False),
        sa.Column("compat_session_id", sa.String(length=180), nullable=False),
        sa.Column("active_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("projection_revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("active_generation >= 0", name="ck_runtime_conversations_generation"),
        sa.CheckConstraint(
            "projection_revision >= 0",
            name="ck_runtime_conversations_projection_revision",
        ),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.PrimaryKeyConstraint("conversation_id"),
    )
    op.create_index(
        "ix_runtime_conversations_space_id",
        "runtime_conversations",
        ["space_id"],
    )
    op.create_index(
        "uq_runtime_conversations_provider_identity",
        "runtime_conversations",
        ["space_id", "provider", "provider_scope_ref", "provider_conversation_ref"],
        unique=True,
    )
    op.create_index(
        "uq_runtime_conversations_compat_session",
        "runtime_conversations",
        ["space_id", "compat_session_id"],
        unique=True,
    )

    op.create_table(
        "runtime_instances",
        sa.Column("runtime_id", sa.String(length=64), nullable=False),
        sa.Column("space_id", sa.String(length=64), nullable=False),
        sa.Column("conversation_id", sa.String(length=64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("owner_worker_id", sa.String(length=160), nullable=False),
        sa.Column("provider_runtime_ref", sa.String(length=320), nullable=True),
        sa.Column("adapter_name", sa.String(length=80), nullable=False),
        sa.Column("adapter_version", sa.String(length=64), nullable=False),
        sa.Column("protocol_version", sa.String(length=32), nullable=False),
        sa.Column("lifecycle_state", sa.String(length=16), nullable=False, server_default="active"),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("fenced_at", sa.DateTime(), nullable=True),
        sa.Column("terminal_reason", sa.String(length=64), nullable=True),
        sa.Column("fence_reason", sa.String(length=64), nullable=True),
        sa.CheckConstraint("generation >= 1", name="ck_runtime_instances_generation"),
        sa.CheckConstraint(
            "lifecycle_state IN ('active', 'terminal', 'fenced')",
            name="ck_runtime_instances_lifecycle_state",
        ),
        sa.ForeignKeyConstraint(["conversation_id"], ["runtime_conversations.conversation_id"]),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.PrimaryKeyConstraint("runtime_id"),
    )
    op.create_index("ix_runtime_instances_space_id", "runtime_instances", ["space_id"])
    op.create_index(
        "uq_runtime_instances_generation",
        "runtime_instances",
        ["space_id", "conversation_id", "generation"],
        unique=True,
    )
    op.create_index(
        "uq_runtime_instances_active_conversation",
        "runtime_instances",
        ["space_id", "conversation_id"],
        unique=True,
        sqlite_where=sa.text("lifecycle_state = 'active'"),
        postgresql_where=sa.text("lifecycle_state = 'active'"),
    )
    op.create_index(
        "ix_runtime_instances_owner_lifecycle",
        "runtime_instances",
        ["space_id", "owner_worker_id", "lifecycle_state", "last_seen_at"],
    )

    op.create_table(
        "runtime_writer_leases",
        sa.Column("lease_id", sa.String(length=64), nullable=False),
        sa.Column("space_id", sa.String(length=64), nullable=False),
        sa.Column("conversation_id", sa.String(length=64), nullable=False),
        sa.Column("runtime_id", sa.String(length=64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("owner_worker_id", sa.String(length=160), nullable=False),
        sa.Column("owner_producer_epoch", sa.String(length=64), nullable=False),
        sa.Column("lease_revision", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("issued_at", sa.DateTime(), nullable=False),
        sa.Column("renew_by", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("revocation_reason", sa.String(length=64), nullable=True),
        sa.CheckConstraint("generation >= 1", name="ck_runtime_writer_leases_generation"),
        sa.CheckConstraint("lease_revision >= 1", name="ck_runtime_writer_leases_revision"),
        sa.ForeignKeyConstraint(["conversation_id"], ["runtime_conversations.conversation_id"]),
        sa.ForeignKeyConstraint(["runtime_id"], ["runtime_instances.runtime_id"]),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.PrimaryKeyConstraint("lease_id"),
    )
    op.create_index("ix_runtime_writer_leases_space_id", "runtime_writer_leases", ["space_id"])
    op.create_index(
        "uq_runtime_writer_leases_token_hash",
        "runtime_writer_leases",
        ["token_hash"],
        unique=True,
    )
    op.create_index(
        "uq_runtime_writer_leases_active_runtime",
        "runtime_writer_leases",
        ["space_id", "runtime_id"],
        unique=True,
        sqlite_where=sa.text("revoked_at IS NULL"),
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "ix_runtime_writer_leases_space_runtime_generation",
        "runtime_writer_leases",
        ["space_id", "runtime_id", "generation"],
    )

    op.create_table(
        "runtime_events",
        sa.Column("runtime_event_id", sa.String(length=64), nullable=False),
        sa.Column("producer_event_id", sa.String(length=128), nullable=False),
        sa.Column("space_id", sa.String(length=64), nullable=False),
        sa.Column("conversation_id", sa.String(length=64), nullable=False),
        sa.Column("runtime_id", sa.String(length=64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("producer_epoch", sa.String(length=64), nullable=False),
        sa.Column("stream_id", sa.String(length=80), nullable=False),
        sa.Column("producer_seq", sa.Integer(), nullable=False),
        sa.Column("provider_event_id", sa.String(length=320), nullable=True),
        sa.Column("event_type", sa.String(length=120), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("payload_schema", sa.String(length=120), nullable=False),
        sa.Column("provider_at", sa.DateTime(), nullable=True),
        sa.Column("observed_at", sa.DateTime(), nullable=True),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("payload_bytes", sa.Integer(), nullable=False),
        sa.Column("fold_status", sa.String(length=32), nullable=False),
        sa.Column("projection_revision_applied", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "producer_seq >= 1 AND payload_bytes >= 0",
            name="ck_runtime_events_sequence_payload",
        ),
        sa.CheckConstraint(
            "fold_status IN ('pending_gap', 'folded', 'no_projection_change')",
            name="ck_runtime_events_fold_status",
        ),
        sa.ForeignKeyConstraint(["conversation_id"], ["runtime_conversations.conversation_id"]),
        sa.ForeignKeyConstraint(["runtime_id"], ["runtime_instances.runtime_id"]),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.PrimaryKeyConstraint("runtime_event_id"),
    )
    op.create_index("ix_runtime_events_space_id", "runtime_events", ["space_id"])
    op.create_index(
        "uq_runtime_events_stream_sequence",
        "runtime_events",
        ["space_id", "runtime_id", "producer_epoch", "stream_id", "producer_seq"],
        unique=True,
    )
    op.create_index(
        "uq_runtime_events_producer_event",
        "runtime_events",
        ["space_id", "runtime_id", "producer_event_id"],
        unique=True,
    )
    op.create_index(
        "uq_runtime_events_provider_event",
        "runtime_events",
        ["space_id", "conversation_id", "provider_event_id"],
        unique=True,
        sqlite_where=sa.text("provider_event_id IS NOT NULL"),
        postgresql_where=sa.text("provider_event_id IS NOT NULL"),
    )
    op.create_index(
        "ix_runtime_events_conversation_received",
        "runtime_events",
        ["space_id", "conversation_id", "received_at", "runtime_event_id"],
    )
    op.create_index(
        "ix_runtime_events_stream_fold",
        "runtime_events",
        ["space_id", "runtime_id", "producer_epoch", "stream_id", "fold_status", "producer_seq"],
    )
    op.create_index(
        "ix_runtime_events_type_received",
        "runtime_events",
        ["space_id", "event_type", "received_at"],
    )

    op.create_table(
        "runtime_stream_cursors",
        sa.Column("cursor_id", sa.String(length=64), nullable=False),
        sa.Column("space_id", sa.String(length=64), nullable=False),
        sa.Column("runtime_id", sa.String(length=64), nullable=False),
        sa.Column("producer_epoch", sa.String(length=64), nullable=False),
        sa.Column("stream_id", sa.String(length=80), nullable=False),
        sa.Column("acked_through", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("highest_seen", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pending_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pending_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cursor_revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source_cursor_digest", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "acked_through >= 0 AND highest_seen >= 0 AND acked_through <= highest_seen",
            name="ck_runtime_stream_cursors_sequence",
        ),
        sa.CheckConstraint(
            "pending_count >= 0 AND pending_count <= 256",
            name="ck_runtime_stream_cursors_pending_count",
        ),
        sa.CheckConstraint(
            "pending_bytes >= 0 AND pending_bytes <= 1048576",
            name="ck_runtime_stream_cursors_pending_bytes",
        ),
        sa.CheckConstraint("cursor_revision >= 0", name="ck_runtime_stream_cursors_revision"),
        sa.ForeignKeyConstraint(["runtime_id"], ["runtime_instances.runtime_id"]),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.PrimaryKeyConstraint("cursor_id"),
    )
    op.create_index("ix_runtime_stream_cursors_space_id", "runtime_stream_cursors", ["space_id"])
    op.create_index(
        "uq_runtime_stream_cursors_stream",
        "runtime_stream_cursors",
        ["space_id", "runtime_id", "producer_epoch", "stream_id"],
        unique=True,
    )
    op.create_index(
        "ix_runtime_stream_cursors_space_runtime",
        "runtime_stream_cursors",
        ["space_id", "runtime_id"],
    )

    projection_columns = [
        sa.Column("conversation_id", sa.String(length=64), nullable=False),
        sa.Column("space_id", sa.String(length=64), nullable=False),
        sa.Column("runtime_id", sa.String(length=64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
    ]
    defaults = {
        "control": "none",
        "execution": "unknown",
        "attention_kind": "none",
        "attention_ack": "none",
        "connectivity": "unknown",
        "health": "unknown",
    }
    for field, default in defaults.items():
        projection_columns.extend(
            [
                sa.Column(f"{field}_state", sa.String(length=32), nullable=False, server_default=default),
                sa.Column(f"{field}_event_id", sa.String(length=64), nullable=True),
                sa.Column(f"{field}_source", sa.String(length=64), nullable=True),
                sa.Column(f"{field}_observed_at", sa.DateTime(), nullable=True),
                sa.Column(f"{field}_valid_until", sa.DateTime(), nullable=True),
            ]
        )
    projection_columns.extend(
        [
            sa.Column("attention_request_id", sa.String(length=160), nullable=True),
            sa.Column("next_expiry_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.CheckConstraint("generation >= 1", name="ck_runtime_projections_generation"),
            sa.CheckConstraint("revision >= 0", name="ck_runtime_projections_revision"),
            sa.ForeignKeyConstraint(["conversation_id"], ["runtime_conversations.conversation_id"]),
            sa.ForeignKeyConstraint(["runtime_id"], ["runtime_instances.runtime_id"]),
            sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
            sa.PrimaryKeyConstraint("conversation_id"),
        ]
    )
    op.create_table("runtime_projections", *projection_columns)
    op.create_index("ix_runtime_projections_space_id", "runtime_projections", ["space_id"])
    op.create_index(
        "ix_runtime_projections_attention",
        "runtime_projections",
        ["space_id", "attention_kind_state", "attention_ack_state", "updated_at"],
    )
    op.create_index(
        "ix_runtime_projections_execution",
        "runtime_projections",
        ["space_id", "execution_state", "updated_at"],
    )
    op.create_index(
        "ix_runtime_projections_connectivity",
        "runtime_projections",
        ["space_id", "connectivity_state", "updated_at"],
    )
    op.create_index(
        "ix_runtime_projections_next_expiry",
        "runtime_projections",
        ["next_expiry_at"],
    )

    op.create_table(
        "runtime_capabilities",
        sa.Column("space_id", sa.String(length=64), nullable=False),
        sa.Column("runtime_id", sa.String(length=64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("capability_key", sa.String(length=120), nullable=False),
        sa.Column("value_json", sa.Text(), nullable=False),
        sa.Column("value_type", sa.String(length=32), nullable=False),
        sa.Column("availability", sa.String(length=16), nullable=False),
        sa.Column("winning_event_id", sa.String(length=64), nullable=False),
        sa.Column("winning_source", sa.String(length=64), nullable=False),
        sa.Column("observed_at", sa.DateTime(), nullable=True),
        sa.Column("valid_until", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("generation >= 1", name="ck_runtime_capabilities_generation"),
        sa.CheckConstraint(
            "availability IN ('known', 'unavailable', 'unknown')",
            name="ck_runtime_capabilities_availability",
        ),
        sa.ForeignKeyConstraint(["runtime_id"], ["runtime_instances.runtime_id"]),
        sa.ForeignKeyConstraint(["space_id"], ["spaces.space_id"]),
        sa.PrimaryKeyConstraint("space_id", "runtime_id", "generation", "capability_key"),
    )
    op.create_index("ix_runtime_capabilities_space_id", "runtime_capabilities", ["space_id"])
    op.create_index(
        "ix_runtime_capabilities_key_availability_expiry",
        "runtime_capabilities",
        ["space_id", "capability_key", "availability", "valid_until"],
    )
    op.create_index(
        "ix_runtime_capabilities_runtime",
        "runtime_capabilities",
        ["space_id", "runtime_id", "generation"],
    )


def downgrade() -> None:
    op.drop_table("runtime_capabilities")
    op.drop_table("runtime_projections")
    op.drop_table("runtime_stream_cursors")
    op.drop_table("runtime_events")
    op.drop_table("runtime_writer_leases")
    op.drop_table("runtime_instances")
    op.drop_table("runtime_conversations")

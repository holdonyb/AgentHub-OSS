from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, deferred, mapped_column, relationship

from app.core.database import Base

SEQ_BIGINT = BigInteger().with_variant(Integer, "sqlite")


def utcnow() -> datetime:
    return datetime.utcnow()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("usr"))
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="viewer")
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    tokens: Mapped[list["AccessToken"]] = relationship(back_populates="user")
    memberships: Mapped[list["SpaceMembership"]] = relationship(back_populates="user")


class Space(Base):
    __tablename__ = "spaces"

    space_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("spc"))
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    slug: Mapped[str] = mapped_column(String(160), unique=True, index=True, nullable=False)
    mode: Mapped[str] = mapped_column(String(32), default="private", nullable=False)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    memberships: Mapped[list["SpaceMembership"]] = relationship(back_populates="space")


class SpaceMembership(Base):
    __tablename__ = "space_memberships"
    __table_args__ = (UniqueConstraint("space_id", "user_id", name="uq_space_membership_space_user"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("spm"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="viewer")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    space: Mapped[Space] = relationship(back_populates="memberships")
    user: Mapped[User] = relationship(back_populates="memberships")


class SettingEntry(Base):
    __tablename__ = "setting_entries"
    __table_args__ = (UniqueConstraint("scope_type", "scope_id", "key", name="uq_setting_scope_key"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("set"))
    scope_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    scope_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    key: Mapped[str] = mapped_column(String(120), nullable=False)
    value_json: Mapped[str] = mapped_column(Text, default="null", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkerEnrollment(Base):
    __tablename__ = "worker_enrollments"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wen"))
    enrollment_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("wen"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SessionToken(Base):
    __tablename__ = "session_tokens"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("st"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    csrf_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    step_up_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Invite(Base):
    __tablename__ = "invites"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("inv"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    email: Mapped[str] = mapped_column(String(320), index=True, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AccessToken(Base):
    __tablename__ = "access_tokens"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("tok"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    scopes_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped[User] = relationship(back_populates="tokens")


class Worker(Base):
    __tablename__ = "workers"
    __table_args__ = (UniqueConstraint("space_id", "worker_id", name="uq_workers_space_worker_id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wrk"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    worker_id: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    machine_name: Mapped[str] = mapped_column(String(240), nullable=False)
    os: Mapped[str] = mapped_column(String(64), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    connection_mode: Mapped[str] = mapped_column(String(32), default="private", nullable=False)
    transport_state: Mapped[str] = mapped_column(String(64), default="polling", nullable=False)
    worker_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reachable_backends_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    workspace_roots_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    capabilities_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    max_concurrent_jobs: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    job_poll_interval_seconds: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    heartbeat_interval_seconds: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="registered", nullable=False)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class CloudRuntimeLease(Base):
    """A user-scoped lease for an elastic execution VM.

    This is deliberately separate from ``RuntimeInstance``. RuntimeInstance is
    the protocol session lifecycle, while this row owns the cloud machine and
    its cost/reclamation policy.
    """

    __tablename__ = "cloud_runtime_leases"
    __table_args__ = (
        UniqueConstraint("space_id", "user_id", "profile", name="uq_cloud_runtime_space_user_profile"),
        UniqueConstraint("provider_instance_name", name="uq_cloud_runtime_provider_instance"),
        Index("ix_cloud_runtime_space_state", "space_id", "lifecycle_state", "updated_at"),
        Index("ix_cloud_runtime_reaper", "lifecycle_state", "last_activity_at", "retention_deadline"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("cld"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    profile: Mapped[str] = mapped_column(String(64), default="default", nullable=False)
    provider: Mapped[str] = mapped_column(String(32), default="gcp", nullable=False)
    provider_instance_name: Mapped[str] = mapped_column(String(63), nullable=False)
    provider_instance_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    zone: Mapped[str] = mapped_column(String(80), nullable=False)
    machine_type: Mapped[str] = mapped_column(String(120), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    backend: Mapped[str] = mapped_column(String(64), nullable=False)
    lifecycle_state: Mapped[str] = mapped_column(String(24), default="requested", nullable=False)
    provider_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False, index=True)
    idle_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    retention_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    provisioned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    operation_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AgentSession(Base):
    __tablename__ = "agent_sessions"
    __table_args__ = (
        UniqueConstraint("space_id", "session_id", name="uq_agent_sessions_space_session_id"),
        Index("ix_agent_sessions_space_parent", "space_id", "parent_session_id"),
        Index("ix_agent_sessions_space_updated_sid", "space_id", "updated_at", "session_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ses"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    session_id: Mapped[str] = mapped_column(String(180), index=True, nullable=False)
    backend: Mapped[str] = mapped_column(String(64), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    workspace_root: Mapped[str] = mapped_column(Text, nullable=False)
    project_name: Mapped[str] = mapped_column(String(240), nullable=False)
    namespace: Mapped[str] = mapped_column(String(120), default="default", nullable=False)
    mode: Mapped[str] = mapped_column(String(64), default="handoff_required", nullable=False)
    runtime_session_ref: Mapped[str] = mapped_column(String(240), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="ready", nullable=False)
    session_role: Mapped[str] = mapped_column(
        String(16), default="primary", server_default="primary", nullable=False, index=True
    )
    parent_session_id: Mapped[str | None] = mapped_column(String(180), nullable=True, index=True)
    subagent_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_status: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    execution_status_source: Mapped[str] = mapped_column(String(32), default="legacy", nullable=False)
    execution_status_seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    execution_status_observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attention_status: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    attention_reason: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    attention_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    attention_changed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    title: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    display_title: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    custom_title: Mapped[str | None] = mapped_column(String(240), nullable=True)
    heuristic_title: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    llm_title: Mapped[str | None] = mapped_column(String(240), nullable=True)
    activity_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    last_message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    last_role: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    controls_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    runtime_metadata_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class NotificationRecord(Base):
    __tablename__ = "notification_records"
    __table_args__ = (
        Index(
            "uq_notification_recipient_transition",
            "space_id",
            "recipient_user_id",
            "transition_key",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ntf"))
    notification_id: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, default=lambda: new_id("ntf")
    )
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    recipient_user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    transition_key: Mapped[str] = mapped_column(String(240), nullable=False)
    notification_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str] = mapped_column(String(180), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(180), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    body: Mapped[str] = mapped_column(Text, default="", nullable=False)
    severity: Mapped[str] = mapped_column(String(16), default="info", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class PushDevice(Base):
    __tablename__ = "push_devices"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("pde"))
    device_id: Mapped[str] = mapped_column(String(160), unique=True, index=True, nullable=False)
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    transport: Mapped[str] = mapped_column(String(16), default="expo", nullable=False)
    push_token: Mapped[str] = mapped_column(Text, nullable=False)
    app_version: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class NotificationDelivery(Base):
    __tablename__ = "notification_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "notification_record_id",
            "push_device_id",
            name="uq_notification_delivery_record_device",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ndl"))
    delivery_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("ndl"))
    notification_record_id: Mapped[str] = mapped_column(
        ForeignKey("notification_records.id"), nullable=False, index=True
    )
    push_device_id: Mapped[str] = mapped_column(ForeignKey("push_devices.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), default="queued", nullable=False, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    receipt_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    receipt_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    provider_ticket_id: Mapped[str | None] = mapped_column(String(240), nullable=True, index=True)
    provider_receipt_id: Mapped[str | None] = mapped_column(String(240), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    ticketed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AgentTask(Base):
    __tablename__ = "agent_tasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("atk"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    task_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("tsk"))
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    brief_markdown: Mapped[str] = mapped_column(Text, default="", nullable=False)
    success_criteria_markdown: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="draft", index=True, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    target_worker_id: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    backend: Mapped[str | None] = mapped_column(String(64), nullable=True)
    workspace_root: Mapped[str | None] = mapped_column(Text, nullable=True)
    namespace: Mapped[str] = mapped_column(String(120), default="default", nullable=False)
    latest_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    latest_session_id: Mapped[str | None] = mapped_column(String(180), nullable=True, index=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AgentTaskExecution(Base):
    __tablename__ = "agent_task_executions"
    __table_args__ = (
        UniqueConstraint(
            "space_id",
            "task_id",
            "attempt_number",
            name="uq_agent_task_executions_space_task_attempt",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ate"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    execution_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("tex"))
    task_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    session_id: Mapped[str | None] = mapped_column(String(180), nullable=True, index=True)
    attempt_number: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    kind: Mapped[str] = mapped_column(String(80), default="session_start", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AgentArtifact(Base):
    __tablename__ = "agent_artifacts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("art"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    artifact_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("art"))
    task_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(40), default="report", index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    path: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_by: Mapped[str] = mapped_column(String(32), default="system", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AgentTimeline(Base):
    __tablename__ = "agent_timeline"
    __table_args__ = (UniqueConstraint("space_id", "session_id", "seq", name="uq_agent_timeline_space_session_seq"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("tli"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    session_id: Mapped[str] = mapped_column(String(180), index=True, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    item_type: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    tool_call_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    tool_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False, index=True)


class AgentPermission(Base):
    __tablename__ = "agent_permissions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("prm"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    permission_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("prm"))
    session_id: Mapped[str] = mapped_column(String(180), index=True, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    backend: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    detail_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    actions_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True, nullable=False)
    response_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ProviderSnapshot(Base):
    __tablename__ = "provider_snapshots"
    __table_args__ = (UniqueConstraint("space_id", "worker_id", "backend", name="uq_provider_snapshot_space_worker_backend"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("prv"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    worker_id: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    backend: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="unavailable", nullable=False)
    models_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    modes_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    features_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    diagnostics_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_file_body_retention", "kind", "body_pruned_at", "completed_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("job"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    job_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("job"))
    kind: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    target_session_id: Mapped[str | None] = mapped_column(String(180), nullable=True, index=True)
    worker_id: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    backend: Mapped[str | None] = mapped_column(String(64), nullable=True)
    workspace_root: Mapped[str | None] = mapped_column(Text, nullable=True)
    namespace: Mapped[str] = mapped_column(String(120), default="default", nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    result_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    body_pruned_at: Mapped[datetime | None] = deferred(mapped_column(DateTime, nullable=True))
    cold_mask: Mapped[int] = deferred(mapped_column(Integer, default=0, server_default="0", nullable=False))
    body_version: Mapped[int] = deferred(mapped_column(Integer, default=1, server_default="1", nullable=False))
    logical_revision: Mapped[int] = deferred(mapped_column(Integer, default=1, server_default="1", nullable=False))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class JobBlob(Base):
    __tablename__ = "job_blobs"

    job_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("jobs.job_id", ondelete="CASCADE", onupdate="CASCADE"),
        primary_key=True,
    )
    space_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    byte_length: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class SpaceAclState(Base):
    __tablename__ = "space_acl_state"

    space_id: Mapped[str] = mapped_column(Text, primary_key=True)
    acl_epoch: Mapped[int] = mapped_column(SEQ_BIGINT, default=1, server_default="1", nullable=False)
    head_seq: Mapped[int] = mapped_column(SEQ_BIGINT, default=0, server_default="0", nullable=False)
    pruned_through_seq: Mapped[int] = mapped_column(SEQ_BIGINT, default=0, server_default="0", nullable=False)
    watermark_gc_floor_seq: Mapped[int] = mapped_column(SEQ_BIGINT, default=0, server_default="0", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class SpaceChangelog(Base):
    __tablename__ = "space_changelog"
    __table_args__ = (
        Index("ix_space_changelog_space_seq", "space_id", "seq"),
        Index("ix_space_changelog_created_at", "created_at"),
        {"sqlite_autoincrement": True},
    )

    seq: Mapped[int] = mapped_column(SEQ_BIGINT, primary_key=True, autoincrement=True)
    space_id: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    recipient_user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    worker_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    aux_scope_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    scope_kind: Mapped[str] = mapped_column(String(36), nullable=False)
    scope_json: Mapped[str] = mapped_column(Text, nullable=False)
    op: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class SpacePrunedScopeWatermark(Base):
    __tablename__ = "space_pruned_scope_watermarks"
    __table_args__ = (
        Index("ix_space_pruned_wm_space_seq", "space_id", "max_pruned_seq"),
        Index("ix_space_pruned_wm_pruned_at", "pruned_at"),
    )

    space_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scope_kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_json: Mapped[str] = mapped_column(Text, nullable=False)
    max_pruned_seq: Mapped[int] = mapped_column(SEQ_BIGINT, nullable=False)
    pruned_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class FileTransfer(Base):
    __tablename__ = "file_transfers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("xfr"))
    transfer_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("xfr"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    worker_id: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    workspace_root: Mapped[str] = mapped_column(Text, nullable=False)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    direction: Mapped[str] = mapped_column(String(24), default="download", nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    filename: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    content_type: Mapped[str] = mapped_column(String(160), default="application/octet-stream", nullable=False)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    source_modified_at: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    overwrite: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    temp_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_space_created_at", "space_id", text("created_at DESC")),
        Index("ix_events_job_progress", "space_id", "source_id", "created_at",
              sqlite_where=text("source_type = 'job' AND event_type = 'job.progress'"),
              postgresql_where=text("source_type = 'job' AND event_type = 'job.progress'")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("evt"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("evt"))
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_id: Mapped[str] = mapped_column(String(180), nullable=False)
    event_type: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    level: Mapped[str] = mapped_column(String(32), default="info", nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class RuntimeConversation(Base):
    __tablename__ = "runtime_conversations"
    __table_args__ = (
        CheckConstraint("active_generation >= 0", name="ck_runtime_conversations_generation"),
        CheckConstraint(
            "projection_revision >= 0",
            name="ck_runtime_conversations_projection_revision",
        ),
        Index(
            "uq_runtime_conversations_provider_identity",
            "space_id",
            "provider",
            "provider_scope_ref",
            "provider_conversation_ref",
            unique=True,
        ),
        Index(
            "uq_runtime_conversations_compat_session",
            "space_id",
            "compat_session_id",
            unique=True,
        ),
    )

    conversation_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("cnv")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_scope_ref: Mapped[str] = mapped_column(String(180), nullable=False)
    provider_conversation_ref: Mapped[str] = mapped_column(String(320), nullable=False)
    compat_session_id: Mapped[str] = mapped_column(String(180), nullable=False)
    active_generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    projection_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class RuntimeInstance(Base):
    __tablename__ = "runtime_instances"
    __table_args__ = (
        CheckConstraint("generation >= 1", name="ck_runtime_instances_generation"),
        CheckConstraint(
            "lifecycle_state IN ('active', 'terminal', 'fenced')",
            name="ck_runtime_instances_lifecycle_state",
        ),
        Index(
            "uq_runtime_instances_generation",
            "space_id",
            "conversation_id",
            "generation",
            unique=True,
        ),
        Index(
            "uq_runtime_instances_active_conversation",
            "space_id",
            "conversation_id",
            unique=True,
            sqlite_where=text("lifecycle_state = 'active'"),
            postgresql_where=text("lifecycle_state = 'active'"),
        ),
        Index(
            "ix_runtime_instances_owner_lifecycle",
            "space_id",
            "owner_worker_id",
            "lifecycle_state",
            "last_seen_at",
        ),
    )

    runtime_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("rtm")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_conversations.conversation_id"), nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    owner_worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    provider_runtime_ref: Mapped[str | None] = mapped_column(String(320), nullable=True)
    adapter_name: Mapped[str] = mapped_column(String(80), nullable=False)
    adapter_version: Mapped[str] = mapped_column(String(64), nullable=False)
    protocol_version: Mapped[str] = mapped_column(String(32), nullable=False)
    lifecycle_state: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fenced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    terminal_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fence_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


class RuntimeWriterLease(Base):
    __tablename__ = "runtime_writer_leases"
    __table_args__ = (
        CheckConstraint("generation >= 1", name="ck_runtime_writer_leases_generation"),
        CheckConstraint("lease_revision >= 1", name="ck_runtime_writer_leases_revision"),
        Index("uq_runtime_writer_leases_token_hash", "token_hash", unique=True),
        Index(
            "uq_runtime_writer_leases_active_runtime",
            "space_id",
            "runtime_id",
            unique=True,
            sqlite_where=text("revoked_at IS NULL"),
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "ix_runtime_writer_leases_space_runtime_generation",
            "space_id",
            "runtime_id",
            "generation",
        ),
    )

    lease_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("rwl")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_conversations.conversation_id"), nullable=False
    )
    runtime_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_instances.runtime_id"), nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    owner_worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    owner_producer_epoch: Mapped[str] = mapped_column(String(64), nullable=False)
    lease_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    open_idempotency_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    renew_by: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revocation_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


class RuntimeEventRecord(Base):
    __tablename__ = "runtime_events"
    __table_args__ = (
        CheckConstraint(
            "producer_seq >= 1 AND payload_bytes >= 0",
            name="ck_runtime_events_sequence_payload",
        ),
        CheckConstraint(
            "fold_status IN ('pending_gap', 'folded', 'no_projection_change')",
            name="ck_runtime_events_fold_status",
        ),
        Index(
            "uq_runtime_events_stream_sequence",
            "space_id",
            "runtime_id",
            "producer_epoch",
            "stream_id",
            "producer_seq",
            unique=True,
        ),
        Index(
            "uq_runtime_events_producer_event",
            "space_id",
            "runtime_id",
            "producer_event_id",
            unique=True,
        ),
        Index(
            "uq_runtime_events_provider_event",
            "space_id",
            "conversation_id",
            "provider_event_id",
            unique=True,
            sqlite_where=text("provider_event_id IS NOT NULL"),
            postgresql_where=text("provider_event_id IS NOT NULL"),
        ),
        Index(
            "ix_runtime_events_conversation_received",
            "space_id",
            "conversation_id",
            "received_at",
            "runtime_event_id",
        ),
        Index(
            "ix_runtime_events_stream_fold",
            "space_id",
            "runtime_id",
            "producer_epoch",
            "stream_id",
            "fold_status",
            "producer_seq",
        ),
        Index(
            "ix_runtime_events_type_received",
            "space_id",
            "event_type",
            "received_at",
        ),
    )

    runtime_event_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("rte")
    )
    producer_event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_conversations.conversation_id"), nullable=False
    )
    runtime_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_instances.runtime_id"), nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    producer_epoch: Mapped[str] = mapped_column(String(64), nullable=False)
    stream_id: Mapped[str] = mapped_column(String(80), nullable=False)
    producer_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    provider_event_id: Mapped[str | None] = mapped_column(String(320), nullable=True)
    event_type: Mapped[str] = mapped_column(String(120), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_schema: Mapped[str] = mapped_column(String(120), nullable=False)
    provider_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    clock_skewed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    fold_status: Mapped[str] = mapped_column(String(32), nullable=False)
    projection_revision_applied: Mapped[int | None] = mapped_column(Integer, nullable=True)


class RuntimeStreamCursor(Base):
    __tablename__ = "runtime_stream_cursors"
    __table_args__ = (
        CheckConstraint(
            "acked_through >= 0 AND highest_seen >= 0 AND acked_through <= highest_seen",
            name="ck_runtime_stream_cursors_sequence",
        ),
        CheckConstraint(
            "pending_count >= 0 AND pending_count <= 256",
            name="ck_runtime_stream_cursors_pending_count",
        ),
        CheckConstraint(
            "pending_bytes >= 0 AND pending_bytes <= 1048576",
            name="ck_runtime_stream_cursors_pending_bytes",
        ),
        CheckConstraint(
            "cursor_revision >= 0",
            name="ck_runtime_stream_cursors_revision",
        ),
        Index(
            "uq_runtime_stream_cursors_stream",
            "space_id",
            "runtime_id",
            "producer_epoch",
            "stream_id",
            unique=True,
        ),
        Index(
            "ix_runtime_stream_cursors_space_runtime",
            "space_id",
            "runtime_id",
        ),
    )

    cursor_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("rsc")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    runtime_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_instances.runtime_id"), nullable=False
    )
    producer_epoch: Mapped[str] = mapped_column(String(64), nullable=False)
    stream_id: Mapped[str] = mapped_column(String(80), nullable=False)
    acked_through: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    highest_seen: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pending_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pending_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cursor_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    source_cursor_digest: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class RuntimeProjectionRecord(Base):
    __tablename__ = "runtime_projections"
    __table_args__ = (
        CheckConstraint("generation >= 1", name="ck_runtime_projections_generation"),
        CheckConstraint("revision >= 0", name="ck_runtime_projections_revision"),
        Index(
            "ix_runtime_projections_attention",
            "space_id",
            "attention_kind_state",
            "attention_ack_state",
            "updated_at",
        ),
        Index(
            "ix_runtime_projections_execution",
            "space_id",
            "execution_state",
            "updated_at",
        ),
        Index(
            "ix_runtime_projections_connectivity",
            "space_id",
            "connectivity_state",
            "updated_at",
        ),
        Index("ix_runtime_projections_next_expiry", "next_expiry_at"),
    )

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_conversations.conversation_id"), primary_key=True
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    runtime_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_instances.runtime_id"), nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    control_state: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    control_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    control_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    control_observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    control_valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    execution_state: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    execution_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    execution_valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attention_kind_state: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    attention_kind_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attention_kind_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attention_kind_observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attention_kind_valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attention_ack_state: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    attention_ack_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attention_ack_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attention_ack_observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attention_ack_valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attention_request_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    connectivity_state: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    connectivity_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    connectivity_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    connectivity_observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    connectivity_valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    health_state: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    health_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    health_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    health_observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    health_valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_expiry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class RuntimeCapability(Base):
    __tablename__ = "runtime_capabilities"
    __table_args__ = (
        CheckConstraint("generation >= 1", name="ck_runtime_capabilities_generation"),
        CheckConstraint(
            "availability IN ('known', 'unavailable', 'unknown')",
            name="ck_runtime_capabilities_availability",
        ),
        Index(
            "ix_runtime_capabilities_key_availability_expiry",
            "space_id",
            "capability_key",
            "availability",
            "valid_until",
        ),
        Index(
            "ix_runtime_capabilities_runtime",
            "space_id",
            "runtime_id",
            "generation",
        ),
    )

    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), primary_key=True, nullable=False, index=True
    )
    runtime_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_instances.runtime_id"), primary_key=True, nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=False)
    capability_key: Mapped[str] = mapped_column(String(120), primary_key=True, nullable=False)
    value_json: Mapped[str] = mapped_column(Text, nullable=False)
    value_type: Mapped[str] = mapped_column(String(32), nullable=False)
    availability: Mapped[str] = mapped_column(String(16), nullable=False)
    winning_event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    winning_source: Mapped[str] = mapped_column(String(64), nullable=False)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class Memory(Base):
    __tablename__ = "memories"
    __table_args__ = (UniqueConstraint("space_id", "namespace", "observation", "source", name="uq_memory_entry"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("mem"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    namespace: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    observation: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(240), nullable=False)
    project_name: Mapped[str | None] = mapped_column(String(240), nullable=True)
    backend: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AgentSecret(Base):
    __tablename__ = "agent_secrets"
    __table_args__ = (
        UniqueConstraint("space_id", "namespace", "environment", "name", name="uq_agent_secret_scope_name"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("sec"))
    secret_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("sec"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    namespace: Mapped[str] = mapped_column(String(120), default="default", nullable=False, index=True)
    environment: Mapped[str] = mapped_column(String(80), default="default", nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    value_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    value_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Schedule(Base):
    __tablename__ = "schedules"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("sch"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
    schedule_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: new_id("sch"))
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    job_kind: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)
    interval_seconds: Mapped[int] = mapped_column(Integer, default=300, nullable=False)
    target_worker_id: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    backend: Mapped[str | None] = mapped_column(String(64), nullable=True)
    namespace: Mapped[str] = mapped_column(String(120), default="default", nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkProject(Base):
    __tablename__ = "work_projects"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_work_projects_version"),
        CheckConstraint("graph_version >= 1", name="ck_work_projects_graph_version"),
        Index("uq_work_projects_space_project", "space_id", "project_id", unique=True),
    )

    project_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wpr"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(240), nullable=False)
    description_markdown: Mapped[str] = mapped_column(Text, default="", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"), nullable=False)
    graph_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_by: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RepositoryRef(Base):
    __tablename__ = "repository_refs"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_repository_refs_version"),
        CheckConstraint("vcs_kind = 'git'", name="ck_repository_refs_vcs_kind"),
        CheckConstraint(
            "length(remote_fingerprint) = 64",
            name="ck_repository_refs_remote_fingerprint",
        ),
        CheckConstraint(
            "length(base_commit) IN (40, 64)",
            name="ck_repository_refs_base_commit",
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_repository_refs_project",
        ),
        Index(
            "uq_repository_refs_space_ref",
            "space_id",
            "repository_ref_id",
            unique=True,
        ),
        Index(
            "uq_repository_refs_space_project_ref",
            "space_id",
            "project_id",
            "repository_ref_id",
            unique=True,
        ),
        Index(
            "uq_repository_refs_identity",
            "space_id",
            "project_id",
            "remote_fingerprint",
            "base_commit",
            unique=True,
        ),
    )

    repository_ref_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("rrf")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    vcs_kind: Mapped[str] = mapped_column(String(16), default="git", nullable=False)
    remote_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    base_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_by_actor_class: Mapped[str] = mapped_column(String(32), nullable=False)
    created_by_actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkspaceBinding(Base):
    __tablename__ = "workspace_bindings"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_workspace_bindings_version"),
        CheckConstraint(
            "state IN ('active', 'disabled')", name="ck_workspace_bindings_state"
        ),
        CheckConstraint(
            "length(remote_fingerprint) = 64",
            name="ck_workspace_bindings_remote_fingerprint",
        ),
        CheckConstraint(
            "length(workspace_root_key) = 64",
            name="ck_workspace_bindings_root_key",
        ),
        CheckConstraint(
            "length(observed_base_commit) IN (40, 64)",
            name="ck_workspace_bindings_base_commit",
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_workspace_bindings_project",
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id"],
            [
                "repository_refs.space_id",
                "repository_refs.project_id",
                "repository_refs.repository_ref_id",
            ],
            name="fk_workspace_bindings_repository",
        ),
        ForeignKeyConstraint(
            ["space_id", "worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_workspace_bindings_worker",
        ),
        Index(
            "uq_workspace_bindings_space_binding",
            "space_id",
            "workspace_binding_id",
            unique=True,
        ),
        Index(
            "uq_workspace_bindings_repository_binding",
            "space_id",
            "project_id",
            "repository_ref_id",
            "workspace_binding_id",
            unique=True,
        ),
        Index(
            "uq_workspace_bindings_worker_root",
            "space_id",
            "worker_id",
            "workspace_root_key",
            unique=True,
        ),
    )

    workspace_binding_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("wbd")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    repository_ref_id: Mapped[str] = mapped_column(String(64), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    workspace_root: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_root_key: Mapped[str] = mapped_column(String(64), nullable=False)
    remote_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    observed_base_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(24), default="active", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_by_actor_class: Mapped[str] = mapped_column(String(32), nullable=False)
    created_by_actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class FileRef(Base):
    __tablename__ = "file_refs"
    __table_args__ = (
        CheckConstraint("version = 1", name="ck_file_refs_immutable_version"),
        CheckConstraint("byte_size >= 0", name="ck_file_refs_byte_size"),
        CheckConstraint("length(sha256) = 64", name="ck_file_refs_sha256"),
        CheckConstraint(
            "length(relative_path_sha256) = 64", name="ck_file_refs_path_sha256"
        ),
        CheckConstraint(
            "length(captured_base_commit) IN (40, 64)",
            name="ck_file_refs_base_commit",
        ),
        CheckConstraint(
            "producer_kind IN ('worker_capture', 'attempt', 'transfer')",
            name="ck_file_refs_producer_kind",
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_file_refs_project",
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id"],
            [
                "repository_refs.space_id",
                "repository_refs.project_id",
                "repository_refs.repository_ref_id",
            ],
            name="fk_file_refs_repository",
        ),
        ForeignKeyConstraint(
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
        ForeignKeyConstraint(
            ["space_id", "worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_file_refs_worker",
        ),
        Index("uq_file_refs_space_ref", "space_id", "file_ref_id", unique=True),
        Index(
            "ix_file_refs_project_path",
            "space_id",
            "project_id",
            "relative_path_sha256",
        ),
    )

    file_ref_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("frf")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    repository_ref_id: Mapped[str] = mapped_column(String(64), nullable=False)
    workspace_binding_id: Mapped[str] = mapped_column(String(64), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    relative_path_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    captured_base_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    producer_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    producer_id: Mapped[str] = mapped_column(String(160), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkspaceSnapshot(Base):
    __tablename__ = "workspace_snapshots"
    __table_args__ = (
        CheckConstraint("version = 1", name="ck_workspace_snapshots_immutable_version"),
        CheckConstraint("object_count >= 1", name="ck_workspace_snapshots_object_count"),
        CheckConstraint("total_size_bytes >= 0", name="ck_workspace_snapshots_total_size"),
        CheckConstraint("length(remote_fingerprint) = 64", name="ck_workspace_snapshots_remote_fingerprint"),
        CheckConstraint("length(base_commit) IN (40, 64)", name="ck_workspace_snapshots_base_commit"),
        CheckConstraint("length(head_commit) IN (40, 64)", name="ck_workspace_snapshots_head_commit"),
        CheckConstraint("length(manifest_sha256) = 64", name="ck_workspace_snapshots_manifest_sha256"),
        ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id"],
            ["repository_refs.space_id", "repository_refs.project_id", "repository_refs.repository_ref_id"],
            name="fk_workspace_snapshots_repository",
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id", "source_workspace_binding_id"],
            ["workspace_bindings.space_id", "workspace_bindings.project_id", "workspace_bindings.repository_ref_id", "workspace_bindings.workspace_binding_id"],
            name="fk_workspace_snapshots_source_binding",
        ),
        ForeignKeyConstraint(
            ["space_id", "source_worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_workspace_snapshots_source_worker",
        ),
        ForeignKeyConstraint(
            ["space_id", "run_id", "step_id", "source_execution_link_id"],
            ["work_execution_links.space_id", "work_execution_links.run_id", "work_execution_links.step_id", "work_execution_links.execution_link_id"],
            name="fk_workspace_snapshots_execution_link",
        ),
        ForeignKeyConstraint(
            ["space_id", "handoff_id"],
            ["work_handoffs.space_id", "work_handoffs.handoff_id"],
            name="fk_workspace_snapshots_handoff",
        ),
        Index("uq_workspace_snapshots_space_snapshot", "space_id", "snapshot_id", unique=True),
        Index("uq_workspace_snapshots_handoff", "space_id", "handoff_id", unique=True),
    )

    snapshot_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wss"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    repository_ref_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_workspace_binding_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_execution_link_id: Mapped[str] = mapped_column(String(64), nullable=False)
    handoff_id: Mapped[str] = mapped_column(String(64), nullable=False)
    remote_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    base_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    head_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest_json: Mapped[str] = mapped_column(Text, nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    object_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkspaceSnapshotReceipt(Base):
    __tablename__ = "workspace_snapshot_receipts"
    __table_args__ = (
        CheckConstraint("decision IN ('accepted', 'rejected')", name="ck_workspace_snapshot_receipts_decision"),
        CheckConstraint("length(observed_manifest_sha256) = 64", name="ck_workspace_snapshot_receipts_manifest_sha256"),
        CheckConstraint("length(receiver_base_commit) IN (40, 64)", name="ck_workspace_snapshot_receipts_base_commit"),
        ForeignKeyConstraint(
            ["space_id", "snapshot_id"],
            ["workspace_snapshots.space_id", "workspace_snapshots.snapshot_id"],
            name="fk_workspace_snapshot_receipts_snapshot",
        ),
        ForeignKeyConstraint(
            ["space_id", "handoff_id"],
            ["work_handoffs.space_id", "work_handoffs.handoff_id"],
            name="fk_workspace_snapshot_receipts_handoff",
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id", "repository_ref_id", "receiver_workspace_binding_id"],
            ["workspace_bindings.space_id", "workspace_bindings.project_id", "workspace_bindings.repository_ref_id", "workspace_bindings.workspace_binding_id"],
            name="fk_workspace_snapshot_receipts_binding",
        ),
        ForeignKeyConstraint(
            ["space_id", "receiver_worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_workspace_snapshot_receipts_worker",
        ),
        Index("uq_workspace_snapshot_receipts_space_receipt", "space_id", "workspace_snapshot_receipt_id", unique=True),
        Index("uq_workspace_snapshot_receipts_receiver", "space_id", "snapshot_id", "receiver_worker_id", unique=True),
    )

    workspace_snapshot_receipt_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("wsr")
    )
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    snapshot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    handoff_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    repository_ref_id: Mapped[str] = mapped_column(String(64), nullable=False)
    receiver_workspace_binding_id: Mapped[str] = mapped_column(String(64), nullable=False)
    receiver_worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    mutation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    observed_manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    receiver_base_commit: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_classification: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkTaskHead(Base):
    __tablename__ = "work_task_heads"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_work_task_heads_version"),
        CheckConstraint("projection_revision >= 1", name="ck_work_task_heads_projection_revision"),
        CheckConstraint("lifecycle_state IN ('active', 'archived')", name="ck_work_task_heads_lifecycle"),
        CheckConstraint(
            "execution_state IN ('not_started', 'queued', 'running', 'blocked', 'succeeded', 'failed', 'cancelled')",
            name="ck_work_task_heads_execution",
        ),
        CheckConstraint(
            "review_state IN ('not_requested', 'pending', 'changes_requested', 'accepted', 'rejected')",
            name="ck_work_task_heads_review",
        ),
        CheckConstraint(
            "attention_state IN ('none', 'blocked', 'approval_required', 'review_required')",
            name="ck_work_task_heads_attention",
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id"], ["work_projects.space_id", "work_projects.project_id"],
            name="fk_work_task_heads_project",
        ),
        ForeignKeyConstraint(
            ["space_id", "current_task_revision_id"],
            ["work_task_revisions.space_id", "work_task_revisions.task_revision_id"],
            name="fk_work_task_heads_current_revision",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["space_id", "current_run_id"], ["work_runs.space_id", "work_runs.run_id"],
            name="fk_work_task_heads_current_run", use_alter=True,
        ),
        ForeignKeyConstraint(
            ["space_id", "latest_review_decision_id"],
            ["work_review_decisions.space_id", "work_review_decisions.review_decision_id"],
            name="fk_work_task_heads_latest_review", use_alter=True,
        ),
        Index("uq_work_task_heads_space_head", "space_id", "task_head_id", unique=True),
        Index("uq_work_task_heads_space_task", "space_id", "task_id", unique=True),
        Index("ix_work_task_heads_project", "space_id", "project_id"),
    )

    task_head_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wth"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    projection_revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    lifecycle_state: Mapped[str] = mapped_column(String(24), default="active", nullable=False)
    execution_state: Mapped[str] = mapped_column(String(24), default="not_started", nullable=False)
    review_state: Mapped[str] = mapped_column(String(24), default="not_requested", nullable=False)
    attention_state: Mapped[str] = mapped_column(String(24), default="none", nullable=False)
    current_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    latest_review_decision_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    current_task_revision_id: Mapped[str] = mapped_column(String(64), nullable=False)
    compat_source_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    compat_projected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkTaskRevision(Base):
    __tablename__ = "work_task_revisions"
    __table_args__ = (
        CheckConstraint("revision_number >= 1", name="ck_work_task_revisions_number"),
        CheckConstraint("criterion_schema_version >= 1", name="ck_work_task_revisions_criterion_schema"),
        CheckConstraint("length(criterion_digest) = 64", name="ck_work_task_revisions_criterion_digest"),
        CheckConstraint("length(envelope_sha256) = 64", name="ck_work_task_revisions_envelope_sha256"),
        CheckConstraint(
            "source_classification IN ('created', 'adopted', 'edited', 'reconciled')",
            name="ck_work_task_revisions_source",
        ),
        ForeignKeyConstraint(["space_id", "task_head_id"], ["work_task_heads.space_id", "work_task_heads.task_head_id"], name="fk_work_task_revisions_head"),
        ForeignKeyConstraint(["space_id", "project_id"], ["work_projects.space_id", "work_projects.project_id"], name="fk_work_task_revisions_project"),
        ForeignKeyConstraint(
            ["space_id", "predecessor_task_revision_id"],
            ["work_task_revisions.space_id", "work_task_revisions.task_revision_id"],
            name="fk_work_task_revisions_predecessor",
            use_alter=True,
        ),
        Index("uq_work_task_revisions_space_revision", "space_id", "task_revision_id", unique=True),
        Index("uq_work_task_revisions_head_number", "space_id", "task_head_id", "revision_number", unique=True),
    )

    task_revision_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wtr"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    task_head_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    predecessor_task_revision_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    canonical_title: Mapped[str] = mapped_column(String(240), nullable=False)
    canonical_brief_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    acceptance_criteria_json: Mapped[str] = mapped_column(Text, nullable=False)
    criterion_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    criterion_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    envelope_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_classification: Mapped[str] = mapped_column(String(32), nullable=False)
    created_by_actor_class: Mapped[str] = mapped_column(String(32), nullable=False)
    created_by_actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkTaskRelation(Base):
    __tablename__ = "work_task_relations"
    __table_args__ = (
        CheckConstraint("kind IN ('parent', 'blocks', 'related')", name="ck_work_task_relations_kind"),
        CheckConstraint("source_task_head_id <> target_task_head_id", name="ck_work_task_relations_not_self"),
        ForeignKeyConstraint(["space_id", "project_id"], ["work_projects.space_id", "work_projects.project_id"], name="fk_work_task_relations_project"),
        ForeignKeyConstraint(["space_id", "source_task_head_id"], ["work_task_heads.space_id", "work_task_heads.task_head_id"], name="fk_work_task_relations_source"),
        ForeignKeyConstraint(["space_id", "target_task_head_id"], ["work_task_heads.space_id", "work_task_heads.task_head_id"], name="fk_work_task_relations_target"),
        Index("uq_work_task_relations_space_relation", "space_id", "relation_id", unique=True),
        Index("uq_work_task_relations_logical", "space_id", "project_id", "kind", "source_task_head_id", "target_task_head_id", unique=True),
        Index(
            "uq_work_task_relations_parent", "space_id", "project_id", "target_task_head_id",
            unique=True, sqlite_where=text("kind = 'parent'"), postgresql_where=text("kind = 'parent'"),
        ),
    )

    relation_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wrl"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_task_head_id: Mapped[str] = mapped_column(String(64), nullable=False)
    target_task_head_id: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkRun(Base):
    __tablename__ = "work_runs"
    __table_args__ = (
        CheckConstraint("based_on_task_version >= 1", name="ck_work_runs_task_version"),
        CheckConstraint("revision >= 1", name="ck_work_runs_revision"),
        CheckConstraint("version >= 1", name="ck_work_runs_version"),
        CheckConstraint("topology_revision >= 0", name="ck_work_runs_topology_revision"),
        CheckConstraint("length(task_revision_digest) = 64", name="ck_work_runs_task_revision_digest"),
        CheckConstraint("length(criterion_snapshot_digest) = 64", name="ck_work_runs_criterion_digest"),
        CheckConstraint("state IN ('draft', 'active', 'succeeded', 'failed', 'cancelled', 'superseded')", name="ck_work_runs_state"),
        ForeignKeyConstraint(["space_id", "project_id"], ["work_projects.space_id", "work_projects.project_id"], name="fk_work_runs_project"),
        ForeignKeyConstraint(["space_id", "task_head_id"], ["work_task_heads.space_id", "work_task_heads.task_head_id"], name="fk_work_runs_head"),
        ForeignKeyConstraint(["space_id", "task_revision_id"], ["work_task_revisions.space_id", "work_task_revisions.task_revision_id"], name="fk_work_runs_task_revision"),
        ForeignKeyConstraint(["space_id", "predecessor_run_id"], ["work_runs.space_id", "work_runs.run_id"], name="fk_work_runs_predecessor", use_alter=True),
        Index("uq_work_runs_space_run", "space_id", "run_id", unique=True),
        Index("uq_work_runs_task_revision", "space_id", "task_head_id", "revision", unique=True),
        Index(
            "uq_work_runs_active_task", "space_id", "task_head_id", unique=True,
            sqlite_where=text("state = 'active'"), postgresql_where=text("state = 'active'"),
        ),
    )

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wrn"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_head_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    based_on_task_version: Mapped[int] = mapped_column(Integer, nullable=False)
    task_revision_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_revision_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    criterion_snapshot_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    predecessor_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    topology_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    state: Mapped[str] = mapped_column(String(24), default="draft", nullable=False)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    terminal_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkRunControl(Base):
    __tablename__ = "work_run_controls"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_work_run_controls_version"),
        CheckConstraint(
            "max_attempts IS NULL OR max_attempts >= 1",
            name="ck_work_run_controls_max_attempts",
        ),
        CheckConstraint(
            "max_cost_units IS NULL OR max_cost_units >= 0",
            name="ck_work_run_controls_max_cost_units",
        ),
        CheckConstraint(
            "reserved_attempts >= 0 AND reserved_cost_units >= 0 AND budget_revision >= 0",
            name="ck_work_run_controls_budget_counters",
        ),
        CheckConstraint(
            "max_attempts IS NULL OR reserved_attempts <= max_attempts",
            name="ck_work_run_controls_attempt_budget",
        ),
        CheckConstraint(
            "max_cost_units IS NULL OR reserved_cost_units <= max_cost_units",
            name="ck_work_run_controls_cost_budget",
        ),
        CheckConstraint(
            "state IN ('running', 'paused', 'cancelled')",
            name="ck_work_run_controls_state",
        ),
        ForeignKeyConstraint(
            ["space_id", "run_id"],
            ["work_runs.space_id", "work_runs.run_id"],
            name="fk_work_run_controls_run",
        ),
        Index(
            "uq_work_run_controls_space_control",
            "space_id",
            "control_id",
            unique=True,
        ),
        Index(
            "uq_work_run_controls_space_run",
            "space_id",
            "run_id",
            unique=True,
        ),
    )

    control_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("wrc")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    max_attempts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_cost_units: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reserved_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    reserved_cost_units: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    budget_revision: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    last_transition_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by_actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    updated_by_actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkStep(Base):
    __tablename__ = "work_steps"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_work_steps_version"),
        CheckConstraint("sequence_hint >= 0", name="ck_work_steps_sequence_hint"),
        CheckConstraint("kind IN ('plan', 'research', 'implement', 'test', 'review', 'release', 'custom')", name="ck_work_steps_kind"),
        CheckConstraint("(kind = 'custom' AND custom_subtype IS NOT NULL) OR (kind <> 'custom' AND custom_subtype IS NULL)", name="ck_work_steps_custom_subtype"),
        CheckConstraint("execution_state IN ('not_started', 'queued', 'running', 'blocked', 'succeeded', 'failed', 'cancelled')", name="ck_work_steps_execution"),
        ForeignKeyConstraint(["space_id", "run_id"], ["work_runs.space_id", "work_runs.run_id"], name="fk_work_steps_run"),
        Index("uq_work_steps_space_step", "space_id", "step_id", unique=True),
        Index("uq_work_steps_run_step", "space_id", "run_id", "step_id", unique=True),
        Index("uq_work_steps_run_key", "space_id", "run_id", "key", unique=True),
        Index("ix_work_steps_run_sequence", "space_id", "run_id", "sequence_hint"),
    )

    step_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wst"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    key: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    custom_subtype: Mapped[str | None] = mapped_column(String(120), nullable=True)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    objective_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    sequence_hint: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    execution_state: Mapped[str] = mapped_column(String(24), default="not_started", nullable=False)
    terminal_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    required_capabilities_json: Mapped[str] = mapped_column(Text, nullable=False)
    authority_policy_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkStepDependency(Base):
    __tablename__ = "work_step_dependencies"
    __table_args__ = (
        CheckConstraint("prerequisite_step_id <> dependent_step_id", name="ck_work_step_dependencies_not_self"),
        ForeignKeyConstraint(["space_id", "run_id"], ["work_runs.space_id", "work_runs.run_id"], name="fk_work_step_dependencies_run"),
        ForeignKeyConstraint(["space_id", "run_id", "prerequisite_step_id"], ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"], name="fk_work_step_dependencies_prerequisite"),
        ForeignKeyConstraint(["space_id", "run_id", "dependent_step_id"], ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"], name="fk_work_step_dependencies_dependent"),
        Index("uq_work_step_dependencies_space_dependency", "space_id", "step_dependency_id", unique=True),
        Index("uq_work_step_dependencies_edge", "space_id", "run_id", "prerequisite_step_id", "dependent_step_id", unique=True),
    )

    step_dependency_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wsd"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    prerequisite_step_id: Mapped[str] = mapped_column(String(64), nullable=False)
    dependent_step_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkExecutionLink(Base):
    __tablename__ = "work_execution_links"
    __table_args__ = (
        CheckConstraint("attempt_number >= 1", name="ck_work_execution_links_attempt"),
        CheckConstraint("execution_id IS NOT NULL OR job_id IS NOT NULL", name="ck_work_execution_links_identity"),
        CheckConstraint("(runtime_id IS NULL AND runtime_generation IS NULL) OR (runtime_id IS NOT NULL AND runtime_generation >= 1)", name="ck_work_execution_links_runtime_identity"),
        ForeignKeyConstraint(["space_id", "run_id"], ["work_runs.space_id", "work_runs.run_id"], name="fk_work_execution_links_run"),
        ForeignKeyConstraint(["space_id", "run_id", "step_id"], ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"], name="fk_work_execution_links_step"),
        ForeignKeyConstraint(["space_id", "predecessor_execution_link_id"], ["work_execution_links.space_id", "work_execution_links.execution_link_id"], name="fk_work_execution_links_predecessor", use_alter=True),
        Index("uq_work_execution_links_space_link", "space_id", "execution_link_id", unique=True),
        Index("uq_work_execution_links_run_step_link", "space_id", "run_id", "step_id", "execution_link_id", unique=True),
        Index("uq_work_execution_links_step_attempt", "space_id", "step_id", "attempt_number", unique=True),
        Index(
            "uq_work_execution_links_execution_attempt", "space_id", "execution_id",
            unique=True, sqlite_where=text("execution_id IS NOT NULL"), postgresql_where=text("execution_id IS NOT NULL"),
        ),
        Index(
            "uq_work_execution_links_job", "space_id", "job_id",
            unique=True, sqlite_where=text("job_id IS NOT NULL"), postgresql_where=text("job_id IS NOT NULL"),
        ),
    )

    execution_link_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wel"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_id: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    execution_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(180), nullable=True)
    runtime_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    runtime_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    predecessor_execution_link_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    supersession_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    linked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    link_reason: Mapped[str] = mapped_column(String(120), nullable=False)


class WorkCheckpoint(Base):
    __tablename__ = "work_checkpoints"
    __table_args__ = (
        CheckConstraint("task_version >= 1 AND run_version >= 1 AND step_version >= 1", name="ck_work_checkpoints_versions"),
        CheckConstraint("execution_link_id IS NOT NULL OR execution_id IS NOT NULL OR runtime_id IS NOT NULL", name="ck_work_checkpoints_producer_identity"),
        CheckConstraint("(runtime_id IS NULL AND runtime_generation IS NULL) OR (runtime_id IS NOT NULL AND runtime_generation >= 1)", name="ck_work_checkpoints_runtime_identity"),
        CheckConstraint("length(envelope_sha256) = 64", name="ck_work_checkpoints_envelope_sha256"),
        ForeignKeyConstraint(["space_id", "task_head_id"], ["work_task_heads.space_id", "work_task_heads.task_head_id"], name="fk_work_checkpoints_head"),
        ForeignKeyConstraint(["space_id", "run_id"], ["work_runs.space_id", "work_runs.run_id"], name="fk_work_checkpoints_run"),
        ForeignKeyConstraint(["space_id", "run_id", "step_id"], ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"], name="fk_work_checkpoints_step"),
        ForeignKeyConstraint(["space_id", "predecessor_checkpoint_id"], ["work_checkpoints.space_id", "work_checkpoints.checkpoint_id"], name="fk_work_checkpoints_predecessor", use_alter=True),
        ForeignKeyConstraint(["space_id", "run_id", "step_id", "execution_link_id"], ["work_execution_links.space_id", "work_execution_links.run_id", "work_execution_links.step_id", "work_execution_links.execution_link_id"], name="fk_work_checkpoints_execution_link"),
        Index("uq_work_checkpoints_space_checkpoint", "space_id", "checkpoint_id", unique=True),
        Index("uq_work_checkpoints_run_step_checkpoint", "space_id", "run_id", "step_id", "checkpoint_id", unique=True),
        Index("ix_work_checkpoints_step_created", "space_id", "step_id", "created_at"),
    )

    checkpoint_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wcp"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    task_head_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_version: Mapped[int] = mapped_column(Integer, nullable=False)
    run_version: Mapped[int] = mapped_column(Integer, nullable=False)
    step_version: Mapped[int] = mapped_column(Integer, nullable=False)
    predecessor_checkpoint_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_link_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    runtime_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    runtime_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    state_json: Mapped[str] = mapped_column(Text, nullable=False)
    payload_schema: Mapped[str] = mapped_column(String(120), nullable=False)
    envelope_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkHandoff(Base):
    __tablename__ = "work_handoffs"
    __table_args__ = (
        CheckConstraint("task_version >= 1 AND run_version >= 1 AND step_version >= 1", name="ck_work_handoffs_versions"),
        CheckConstraint("execution_link_id IS NOT NULL OR runtime_id IS NOT NULL", name="ck_work_handoffs_producer_identity"),
        CheckConstraint("(runtime_id IS NULL AND runtime_generation IS NULL) OR (runtime_id IS NOT NULL AND runtime_generation >= 1)", name="ck_work_handoffs_runtime_identity"),
        CheckConstraint("length(envelope_sha256) = 64", name="ck_work_handoffs_envelope_sha256"),
        ForeignKeyConstraint(["space_id", "task_head_id"], ["work_task_heads.space_id", "work_task_heads.task_head_id"], name="fk_work_handoffs_head"),
        ForeignKeyConstraint(["space_id", "run_id"], ["work_runs.space_id", "work_runs.run_id"], name="fk_work_handoffs_run"),
        ForeignKeyConstraint(["space_id", "run_id", "step_id"], ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"], name="fk_work_handoffs_step"),
        ForeignKeyConstraint(["space_id", "run_id", "step_id", "source_checkpoint_id"], ["work_checkpoints.space_id", "work_checkpoints.run_id", "work_checkpoints.step_id", "work_checkpoints.checkpoint_id"], name="fk_work_handoffs_checkpoint"),
        ForeignKeyConstraint(["space_id", "run_id", "step_id", "execution_link_id"], ["work_execution_links.space_id", "work_execution_links.run_id", "work_execution_links.step_id", "work_execution_links.execution_link_id"], name="fk_work_handoffs_execution_link"),
        Index("uq_work_handoffs_space_handoff", "space_id", "handoff_id", unique=True),
        Index("ix_work_handoffs_step_created", "space_id", "step_id", "created_at"),
    )

    handoff_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("who"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    task_head_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_version: Mapped[int] = mapped_column(Integer, nullable=False)
    run_version: Mapped[int] = mapped_column(Integer, nullable=False)
    step_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_checkpoint_id: Mapped[str] = mapped_column(String(64), nullable=False)
    execution_link_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    runtime_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    runtime_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    objective_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    constraints_json: Mapped[str] = mapped_column(Text, nullable=False)
    acceptance_criteria_json: Mapped[str] = mapped_column(Text, nullable=False)
    unresolved_risks_json: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_refs_json: Mapped[str] = mapped_column(Text, nullable=False)
    checkpoint_refs_json: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_context_json: Mapped[str] = mapped_column(Text, nullable=False)
    requested_role: Mapped[str] = mapped_column(String(120), nullable=False)
    authority_policy_json: Mapped[str] = mapped_column(Text, nullable=False)
    required_capabilities_json: Mapped[str] = mapped_column(Text, nullable=False)
    receiver_worker_selector: Mapped[str | None] = mapped_column(String(160), nullable=True)
    receiver_provider_selector: Mapped[str | None] = mapped_column(String(64), nullable=True)
    receiver_runtime_selector: Mapped[str | None] = mapped_column(String(160), nullable=True)
    envelope_schema: Mapped[str] = mapped_column(String(120), nullable=False)
    envelope_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkHandoffReceipt(Base):
    __tablename__ = "work_handoff_receipts"
    __table_args__ = (
        CheckConstraint("receiver_runtime_generation IS NULL OR receiver_runtime_generation >= 1", name="ck_work_handoff_receipts_runtime_generation"),
        CheckConstraint("length(observed_envelope_sha256) = 64", name="ck_work_handoff_receipts_envelope_sha256"),
        CheckConstraint("decision IN ('accepted', 'rejected')", name="ck_work_handoff_receipts_decision"),
        ForeignKeyConstraint(["space_id", "handoff_id"], ["work_handoffs.space_id", "work_handoffs.handoff_id"], name="fk_work_handoff_receipts_handoff"),
        Index("uq_work_handoff_receipts_space_receipt", "space_id", "handoff_receipt_id", unique=True),
        Index("uq_work_handoff_receipts_receiver_mutation", "space_id", "handoff_id", "receiver_worker_id", "mutation_id", unique=True),
    )

    handoff_receipt_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("whr"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    handoff_id: Mapped[str] = mapped_column(String(64), nullable=False)
    receiver_worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    receiver_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    receiver_runtime_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    receiver_runtime_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mutation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    observed_envelope_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_classification: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkReviewDecision(Base):
    __tablename__ = "work_review_decisions"
    __table_args__ = (
        CheckConstraint("decision IN ('propose_completion', 'request_changes', 'accept', 'reject')", name="ck_work_review_decisions_decision"),
        CheckConstraint("task_version >= 1 AND run_revision >= 1", name="ck_work_review_decisions_versions"),
        CheckConstraint("length(task_revision_digest) = 64", name="ck_work_review_decisions_task_digest"),
        CheckConstraint("length(criterion_snapshot_digest) = 64", name="ck_work_review_decisions_criterion_digest"),
        CheckConstraint("length(artifact_set_digest) = 64", name="ck_work_review_decisions_artifact_digest"),
        ForeignKeyConstraint(["space_id", "task_head_id"], ["work_task_heads.space_id", "work_task_heads.task_head_id"], name="fk_work_review_decisions_head"),
        ForeignKeyConstraint(["space_id", "run_id"], ["work_runs.space_id", "work_runs.run_id"], name="fk_work_review_decisions_run"),
        ForeignKeyConstraint(["space_id", "proposal_id"], ["work_review_decisions.space_id", "work_review_decisions.review_decision_id"], name="fk_work_review_decisions_proposal", use_alter=True),
        ForeignKeyConstraint(["space_id", "predecessor_review_decision_id"], ["work_review_decisions.space_id", "work_review_decisions.review_decision_id"], name="fk_work_review_decisions_predecessor", use_alter=True),
        ForeignKeyConstraint(["space_id", "task_revision_id"], ["work_task_revisions.space_id", "work_task_revisions.task_revision_id"], name="fk_work_review_decisions_task_revision"),
        Index("uq_work_review_decisions_space_decision", "space_id", "review_decision_id", unique=True),
        Index("ix_work_review_decisions_task_created", "space_id", "task_head_id", "created_at"),
    )

    review_decision_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wrd"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    task_head_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    proposal_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    predecessor_review_decision_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    task_version: Mapped[int] = mapped_column(Integer, nullable=False)
    run_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    task_revision_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_revision_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    criterion_snapshot_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    artifact_evidence_ids_json: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_set_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    note_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    reviewer_actor_class: Mapped[str] = mapped_column(String(32), nullable=False)
    reviewer_actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkArtifactEvidence(Base):
    __tablename__ = "work_artifact_evidence"
    __table_args__ = (
        CheckConstraint("byte_size >= 0", name="ck_work_artifact_evidence_byte_size"),
        CheckConstraint("length(sha256) = 64", name="ck_work_artifact_evidence_sha256"),
        CheckConstraint("length(criterion_snapshot_digest) = 64", name="ck_work_artifact_evidence_criterion_digest"),
        CheckConstraint("execution_link_id IS NOT NULL OR execution_id IS NOT NULL OR runtime_id IS NOT NULL", name="ck_work_artifact_evidence_producer_identity"),
        CheckConstraint("(runtime_id IS NULL AND runtime_generation IS NULL) OR (runtime_id IS NOT NULL AND runtime_generation >= 1)", name="ck_work_artifact_evidence_runtime_identity"),
        ForeignKeyConstraint(["space_id", "task_head_id"], ["work_task_heads.space_id", "work_task_heads.task_head_id"], name="fk_work_artifact_evidence_head"),
        ForeignKeyConstraint(["space_id", "run_id"], ["work_runs.space_id", "work_runs.run_id"], name="fk_work_artifact_evidence_run"),
        ForeignKeyConstraint(["space_id", "run_id", "step_id"], ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"], name="fk_work_artifact_evidence_step"),
        ForeignKeyConstraint(["space_id", "run_id", "step_id", "checkpoint_id"], ["work_checkpoints.space_id", "work_checkpoints.run_id", "work_checkpoints.step_id", "work_checkpoints.checkpoint_id"], name="fk_work_artifact_evidence_checkpoint"),
        ForeignKeyConstraint(["space_id", "run_id", "step_id", "execution_link_id"], ["work_execution_links.space_id", "work_execution_links.run_id", "work_execution_links.step_id", "work_execution_links.execution_link_id"], name="fk_work_artifact_evidence_execution_link"),
        Index("uq_work_artifact_evidence_space_evidence", "space_id", "artifact_evidence_id", unique=True),
        Index("uq_work_artifact_evidence_artifact", "space_id", "artifact_id", unique=True),
        Index("ix_work_artifact_evidence_run_created", "space_id", "run_id", "created_at"),
    )

    artifact_evidence_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wae"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    artifact_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_head_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_id: Mapped[str] = mapped_column(String(64), nullable=False)
    checkpoint_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_link_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    runtime_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    runtime_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(160), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    hash_verified_at_creation: Mapped[bool] = mapped_column(Boolean, nullable=False)
    criterion_snapshot_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    criterion_keys_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkArtifactVerification(Base):
    __tablename__ = "work_artifact_verifications"
    __table_args__ = (
        CheckConstraint("sequence >= 1", name="ck_work_artifact_verifications_sequence"),
        CheckConstraint("length(artifact_sha256) = 64", name="ck_work_artifact_verifications_artifact_sha256"),
        CheckConstraint("length(criterion_snapshot_digest) = 64", name="ck_work_artifact_verifications_criterion_digest"),
        CheckConstraint("decision IN ('criterion_verified', 'rejected')", name="ck_work_artifact_verifications_decision"),
        ForeignKeyConstraint(["space_id", "artifact_evidence_id"], ["work_artifact_evidence.space_id", "work_artifact_evidence.artifact_evidence_id"], name="fk_work_artifact_verifications_evidence"),
        ForeignKeyConstraint(["space_id", "predecessor_artifact_verification_id"], ["work_artifact_verifications.space_id", "work_artifact_verifications.artifact_verification_id"], name="fk_work_artifact_verifications_predecessor", use_alter=True),
        Index("uq_work_artifact_verifications_space_verification", "space_id", "artifact_verification_id", unique=True),
        Index("uq_work_artifact_verifications_sequence", "space_id", "artifact_evidence_id", "criterion_key", "sequence", unique=True),
    )

    artifact_verification_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wav"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    artifact_evidence_id: Mapped[str] = mapped_column(String(64), nullable=False)
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    criterion_snapshot_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    criterion_key: Mapped[str] = mapped_column(String(120), nullable=False)
    predecessor_artifact_verification_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    verifier_actor_class: Mapped[str] = mapped_column(String(32), nullable=False)
    verifier_actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    reason_classification: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkMutationReceipt(Base):
    __tablename__ = "work_mutation_receipts"
    __table_args__ = (
        CheckConstraint("length(request_sha256) = 64", name="ck_work_mutation_receipts_request_sha256"),
        CheckConstraint("response_bytes >= 0 AND response_bytes <= 65536", name="ck_work_mutation_receipts_response_bytes"),
        CheckConstraint("http_status >= 100 AND http_status <= 599", name="ck_work_mutation_receipts_http_status"),
        CheckConstraint("target_version IS NULL OR target_version >= 0", name="ck_work_mutation_receipts_target_version"),
        Index("uq_work_mutation_receipts_space_receipt", "space_id", "receipt_id", unique=True),
        Index("uq_work_mutation_receipts_space_mutation", "space_id", "mutation_id", unique=True),
        Index("ix_work_mutation_receipts_target", "space_id", "target_type", "target_id"),
    )

    receipt_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wmr"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    mutation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_class: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    operation: Mapped[str] = mapped_column(String(120), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    response_json: Mapped[str] = mapped_column(Text, nullable=False)
    response_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    http_status: Mapped[int] = mapped_column(Integer, nullable=False)
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[str] = mapped_column(String(128), nullable=False)
    target_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class ProjectGrant(Base):
    __tablename__ = "project_grants"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_project_grants_version"),
        CheckConstraint(
            "state IN ('active', 'revoked')", name="ck_project_grants_state"
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_project_grants_project",
        ),
        Index(
            "uq_project_grants_space_grant",
            "space_id",
            "project_grant_id",
            unique=True,
        ),
        Index(
            "uq_project_grants_subject",
            "space_id",
            "project_id",
            "user_id",
            unique=True,
        ),
    )

    project_grant_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("pgr")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), nullable=False, index=True
    )
    capabilities_json: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    created_by: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AgentProfile(Base):
    __tablename__ = "agent_profiles"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_agent_profiles_version"),
        CheckConstraint(
            "max_concurrency >= 1 AND max_concurrency <= 100",
            name="ck_agent_profiles_concurrency",
        ),
        CheckConstraint(
            "cost_priority >= 0 AND cost_priority <= 1000",
            name="ck_agent_profiles_cost_priority",
        ),
        CheckConstraint(
            "owner_type IN ('space', 'user')", name="ck_agent_profiles_owner_type"
        ),
        CheckConstraint(
            "(owner_type = 'user' AND owner_user_id IS NOT NULL) OR "
            "(owner_type = 'space' AND owner_user_id IS NULL)",
            name="ck_agent_profiles_owner_identity",
        ),
        CheckConstraint(
            "length(trim(provider)) > 0",
            name="ck_agent_profiles_provider",
        ),
        CheckConstraint(
            "status IN ('ready', 'paused', 'offline', 'disabled')",
            name="ck_agent_profiles_status",
        ),
        Index(
            "uq_agent_profiles_space_profile",
            "space_id",
            "profile_id",
            unique=True,
        ),
        Index(
            "ix_agent_profiles_pool",
            "space_id",
            "status",
            "provider",
        ),
    )

    profile_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("apf")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    display_name: Mapped[str] = mapped_column(String(240), nullable=False)
    owner_type: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    worker_selector_json: Mapped[str] = mapped_column(Text, nullable=False)
    capabilities_json: Mapped[str] = mapped_column(Text, nullable=False)
    allowed_roles_json: Mapped[str] = mapped_column(Text, nullable=False)
    model_policy_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}", nullable=False)
    max_concurrency: Mapped[int] = mapped_column(Integer, nullable=False)
    cost_priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_by: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class AgentGrant(Base):
    __tablename__ = "agent_grants"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_agent_grants_version"),
        CheckConstraint(
            "state IN ('active', 'revoked')", name="ck_agent_grants_state"
        ),
        CheckConstraint(
            "authority_ceiling IN ('read_workspace', 'write_workspace', 'elevated', 'external_publish')",
            name="ck_agent_grants_authority",
        ),
        CheckConstraint(
            "(scope_type = 'project' AND task_head_id IS NULL) OR "
            "(scope_type = 'work' AND task_head_id IS NOT NULL)",
            name="ck_agent_grants_scope",
        ),
        ForeignKeyConstraint(
            ["space_id", "profile_id"],
            ["agent_profiles.space_id", "agent_profiles.profile_id"],
            name="fk_agent_grants_profile",
        ),
        ForeignKeyConstraint(
            ["space_id", "project_id"],
            ["work_projects.space_id", "work_projects.project_id"],
            name="fk_agent_grants_project",
        ),
        ForeignKeyConstraint(
            ["space_id", "task_head_id"],
            ["work_task_heads.space_id", "work_task_heads.task_head_id"],
            name="fk_agent_grants_work",
        ),
        Index(
            "uq_agent_grants_space_grant", "space_id", "grant_id", unique=True
        ),
        Index(
            "uq_agent_grants_scope",
            "space_id",
            "profile_id",
            "scope_key",
            unique=True,
        ),
        Index(
            "ix_agent_grants_authorization",
            "space_id",
            "project_id",
            "task_head_id",
            "state",
        ),
    )

    grant_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("agr")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    profile_id: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(160), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_head_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    allowed_roles_json: Mapped[str] = mapped_column(Text, nullable=False)
    authority_ceiling: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    created_by: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WorkStepLease(Base):
    __tablename__ = "work_step_leases"
    __table_args__ = (
        CheckConstraint("attempt_number >= 1", name="ck_work_step_leases_attempt"),
        CheckConstraint("lease_epoch >= 1", name="ck_work_step_leases_epoch"),
        CheckConstraint("runtime_generation >= 1", name="ck_work_step_leases_generation"),
        CheckConstraint("version >= 1", name="ck_work_step_leases_version"),
        CheckConstraint(
            "budget_cost_units >= 0", name="ck_work_step_leases_budget_cost"
        ),
        CheckConstraint(
            "state IN ('active', 'released', 'expired', 'revoked')",
            name="ck_work_step_leases_state",
        ),
        CheckConstraint(
            "(handoff_id IS NULL AND handoff_sha256 IS NULL) OR "
            "(handoff_id IS NOT NULL AND length(handoff_sha256) = 64)",
            name="ck_work_step_leases_handoff",
        ),
        ForeignKeyConstraint(
            ["space_id", "run_id", "step_id"],
            ["work_steps.space_id", "work_steps.run_id", "work_steps.step_id"],
            name="fk_work_step_leases_step",
        ),
        ForeignKeyConstraint(
            ["space_id", "profile_id"],
            ["agent_profiles.space_id", "agent_profiles.profile_id"],
            name="fk_work_step_leases_profile",
        ),
        ForeignKeyConstraint(
            ["space_id", "worker_id"],
            ["workers.space_id", "workers.worker_id"],
            name="fk_work_step_leases_worker",
        ),
        ForeignKeyConstraint(
            ["space_id", "handoff_id"],
            ["work_handoffs.space_id", "work_handoffs.handoff_id"],
            name="fk_work_step_leases_handoff",
        ),
        Index(
            "uq_work_step_leases_space_lease", "space_id", "lease_id", unique=True
        ),
        Index(
            "uq_work_step_leases_attempt",
            "space_id",
            "step_id",
            "attempt_number",
            unique=True,
        ),
        Index(
            "uq_work_step_leases_epoch",
            "space_id",
            "step_id",
            "lease_epoch",
            unique=True,
        ),
        Index(
            "ix_work_step_leases_profile_active",
            "space_id",
            "profile_id",
            "state",
            "expires_at",
        ),
    )

    lease_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("wsl")
    )
    space_id: Mapped[str] = mapped_column(
        ForeignKey("spaces.space_id"), nullable=False, index=True
    )
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_id: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    profile_id: Mapped[str] = mapped_column(String(64), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    runtime_id: Mapped[str] = mapped_column(
        ForeignKey("runtime_instances.runtime_id"), nullable=False
    )
    runtime_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    lease_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    acquired_step_version: Mapped[int] = mapped_column(Integer, nullable=False)
    resulting_step_version: Mapped[int] = mapped_column(Integer, nullable=False)
    handoff_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    handoff_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    budget_cost_units: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    state: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    terminal_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkAdoptionRun(Base):
    __tablename__ = "work_adoption_runs"
    __table_args__ = (
        CheckConstraint("selection_schema_version >= 1", name="ck_work_adoption_runs_selection_schema"),
        CheckConstraint("classifier_version >= 1", name="ck_work_adoption_runs_classifier_version"),
        CheckConstraint("version >= 1", name="ck_work_adoption_runs_version"),
        CheckConstraint("length(selection_sha256) = 64", name="ck_work_adoption_runs_selection_sha256"),
        CheckConstraint("length(classifier_sha256) = 64", name="ck_work_adoption_runs_classifier_sha256"),
        CheckConstraint("state IN ('pending', 'running', 'completed', 'failed', 'cancelled')", name="ck_work_adoption_runs_state"),
        CheckConstraint(
            "selected_count >= 0 AND processed_count >= 0 AND adopted_count >= 0 AND no_op_count >= 0 AND reconciled_count >= 0 AND quarantined_count >= 0",
            name="ck_work_adoption_runs_counters",
        ),
        ForeignKeyConstraint(["space_id", "project_id"], ["work_projects.space_id", "work_projects.project_id"], name="fk_work_adoption_runs_project"),
        Index("uq_work_adoption_runs_space_run", "space_id", "adoption_run_id", unique=True),
        Index("ix_work_adoption_runs_state", "space_id", "state", "updated_at"),
    )

    adoption_run_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("war"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    selection_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    selection_json: Mapped[str] = mapped_column(Text, nullable=False)
    selection_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    classifier_name: Mapped[str] = mapped_column(String(120), nullable=False)
    classifier_version: Mapped[int] = mapped_column(Integer, nullable=False)
    classifier_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    cursor_after_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    selected_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    processed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    adopted_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    no_op_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reconciled_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quarantined_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WorkAdoptionItem(Base):
    __tablename__ = "work_adoption_items"
    __table_args__ = (
        CheckConstraint("adoption_revision >= 1", name="ck_work_adoption_items_revision"),
        CheckConstraint("length(source_sha256) = 64", name="ck_work_adoption_items_source_sha256"),
        CheckConstraint("outcome IN ('adopted', 'no_op', 'reconciled', 'quarantined')", name="ck_work_adoption_items_outcome"),
        ForeignKeyConstraint(["space_id", "adoption_run_id"], ["work_adoption_runs.space_id", "work_adoption_runs.adoption_run_id"], name="fk_work_adoption_items_run"),
        ForeignKeyConstraint(["space_id", "predecessor_adoption_item_id"], ["work_adoption_items.space_id", "work_adoption_items.adoption_item_id"], name="fk_work_adoption_items_predecessor", use_alter=True),
        ForeignKeyConstraint(["space_id", "task_head_id"], ["work_task_heads.space_id", "work_task_heads.task_head_id"], name="fk_work_adoption_items_head"),
        Index("uq_work_adoption_items_space_item", "space_id", "adoption_item_id", unique=True),
        Index("uq_work_adoption_items_source_revision", "space_id", "adoption_run_id", "source_task_id", "adoption_revision", unique=True),
    )

    adoption_item_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wai"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    adoption_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    adoption_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    predecessor_adoption_item_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_head_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    classification_code: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkShadowComparison(Base):
    __tablename__ = "work_shadow_comparisons"
    __table_args__ = (
        CheckConstraint("classifier_version >= 1", name="ck_work_shadow_comparisons_classifier_version"),
        CheckConstraint("length(source_sha256) = 64", name="ck_work_shadow_comparisons_source_sha256"),
        CheckConstraint("length(canonical_sha256) = 64", name="ck_work_shadow_comparisons_canonical_sha256"),
        CheckConstraint("(source_mutation_id IS NOT NULL AND source_audit_id IS NULL) OR (source_mutation_id IS NULL AND source_audit_id IS NOT NULL)", name="ck_work_shadow_comparisons_source_identity"),
        CheckConstraint("classification IN ('match', 'expected_divergence', 'unknown', 'contradiction')", name="ck_work_shadow_comparisons_classification"),
        Index("uq_work_shadow_comparisons_space_comparison", "space_id", "shadow_comparison_id", unique=True),
        Index("uq_work_shadow_comparisons_mutation_observation", "space_id", "source_mutation_id", "task_id", "classifier_version", unique=True, sqlite_where=text("source_mutation_id IS NOT NULL"), postgresql_where=text("source_mutation_id IS NOT NULL")),
        Index("uq_work_shadow_comparisons_audit_observation", "space_id", "source_audit_id", "task_id", "classifier_version", unique=True, sqlite_where=text("source_audit_id IS NOT NULL"), postgresql_where=text("source_audit_id IS NOT NULL")),
        Index("ix_work_shadow_comparisons_task_created", "space_id", "task_id", "created_at"),
    )

    shadow_comparison_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wsc"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    source_mutation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_audit_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    classifier_name: Mapped[str] = mapped_column(String(120), nullable=False)
    classifier_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_status: Mapped[str] = mapped_column(String(32), nullable=False)
    canonical_status: Mapped[str] = mapped_column(String(32), nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    classification: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WorkerGrant(Base):
    __tablename__ = "worker_grants"
    __table_args__ = (
        UniqueConstraint("space_id", "worker_id", "user_id", name="uq_worker_grants_subject"),
        ForeignKeyConstraint(["space_id", "worker_id"], ["workers.space_id", "workers.worker_id"], name="fk_worker_grants_worker"),
        CheckConstraint("version >= 1", name="ck_worker_grants_version"),
        CheckConstraint("state IN ('active', 'revoked')", name="ck_worker_grants_state"),
    )

    worker_grant_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("wgr"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    capabilities_json: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ResourceAccessBootstrap(Base):
    __tablename__ = "resource_access_bootstraps"
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), primary_key=True)
    legacy_owner_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class ResourceAccessDelegation(Base):
    __tablename__ = "resource_access_delegations"
    __table_args__ = (UniqueConstraint("space_id", "resource_type", "resource_id", name="uq_resource_access_delegation"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("rad"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    context_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class ResourceAccessReceipt(Base):
    __tablename__ = "resource_access_receipts"
    __table_args__ = (UniqueConstraint("space_id", "mutation_id", name="uq_resource_access_receipt"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("rar"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    mutation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    response_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class RemoteAssistSession(Base):
    __tablename__ = "remote_assist_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("ras"))
    assist_session_id: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, default=lambda: new_id("ras"), nullable=False
    )
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), index=True, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    initiator_user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    approved_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    grant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    grant_version: Mapped[int] = mapped_column(Integer, nullable=False)
    clipboard_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    linked_session_id: Mapped[str | None] = mapped_column(String(180), nullable=True)
    reason: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    stop_reason: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True, nullable=False)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RemoteAssistTicket(Base):
    __tablename__ = "remote_assist_tickets"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("rat"))
    ticket_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    assist_session_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    space_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(160), nullable=False)
    client_mode: Mapped[str] = mapped_column(String(32), default="viewer", nullable=False)
    grant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    grant_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# Register the isolated voice protocol tables for bootstrap/reset and migrations.
from app.voice_action_models import VoiceActionContext, VoiceActionPreview  # noqa: E402,F401
from app.external import models as _external_models  # noqa: E402,F401
from app.privacy_deletion_models import SessionPrivacyTombstone  # noqa: E402,F401
from app.assistant_models import AssistantThread, AssistantTurn, AssistantReference  # noqa: E402,F401
from app.assistant_execution_models import AssistantExecution  # noqa: E402,F401
from app.companion_models import AssistantCompanion, AssistantThreadCompanion, AssistantContextSnapshot  # noqa: E402,F401
from app.assistant_work_models import AssistantWorkScope, AssistantWorkLink  # noqa: E402,F401
from app.shared_skill_models import SharedSkill, SharedSkillRevision, CompanionSkill  # noqa: E402,F401
from app import organization_models as _organization_models  # noqa: E402,F401
from app.hosted_models import HostedAccount, HostedEmailChallenge, HostedUsageLedger  # noqa: E402,F401

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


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


class AgentSession(Base):
    __tablename__ = "agent_sessions"
    __table_args__ = (UniqueConstraint("space_id", "session_id", name="uq_agent_sessions_space_session_id"),)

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
        UniqueConstraint(
            "space_id",
            "recipient_user_id",
            "transition_key",
            name="uq_notification_recipient_transition",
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
    __table_args__ = (UniqueConstraint("session_id", "seq", name="uq_agent_timeline_session_seq"),)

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
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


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

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("evt"))
    space_id: Mapped[str | None] = mapped_column(ForeignKey("spaces.space_id"), nullable=True, index=True)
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
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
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

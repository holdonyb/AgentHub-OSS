"""Account-private manager conversations and durable, fenced turn receipts."""
from datetime import datetime
from uuid import uuid4

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AssistantThread(Base):
    __tablename__ = "assistant_threads"
    __table_args__ = (Index("ix_assistant_threads_owner", "space_id", "actor_id", "updated_at"),)
    thread_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: "ast_" + uuid4().hex)
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    title: Mapped[str] = mapped_column(String(160), default="管家对话", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class AssistantTurn(Base):
    __tablename__ = "assistant_turns"
    __table_args__ = (UniqueConstraint("thread_id", "request_key", name="uq_assistant_turn_request"),
                     Index("ix_assistant_turns_thread_created", "thread_id", "created_at"))
    turn_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: "atu_" + uuid4().hex)
    thread_id: Mapped[str] = mapped_column(ForeignKey("assistant_threads.thread_id"), nullable=False)
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="processing", nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, default="", nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    reading_json: Mapped[str] = mapped_column(Text, default="null", nullable=False)
    target_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    tool_log_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_token: Mapped[str] = mapped_column(String(64), nullable=False)
    lease_until: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class AssistantReference(Base):
    __tablename__ = "assistant_references"
    __table_args__ = (UniqueConstraint("turn_id", "resource_type", "resource_id", name="uq_assistant_reference"),
                     Index("ix_assistant_reference_source", "resource_type", "resource_id"))
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: "arf_" + uuid4().hex)
    turn_id: Mapped[str] = mapped_column(ForeignKey("assistant_turns.turn_id"), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(24), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(180), nullable=False)
    authorization_json: Mapped[str] = mapped_column(Text, nullable=False)

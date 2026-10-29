"""Private companion preferences and per-turn context revisions."""
from datetime import datetime
from uuid import uuid4

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AssistantCompanion(Base):
    __tablename__ = "assistant_companions"
    __table_args__ = (Index("ix_assistant_companion_owner", "space_id", "actor_id"),)
    companion_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: "acp_" + uuid4().hex)
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    instructions: Mapped[str] = mapped_column(Text, default="", nullable=False)
    memory: Mapped[str] = mapped_column(Text, default="", nullable=False)
    projects_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    runtime_json: Mapped[str] = mapped_column(Text, default="null", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class AssistantThreadCompanion(Base):
    __tablename__ = "assistant_thread_companions"
    thread_id: Mapped[str] = mapped_column(ForeignKey("assistant_threads.thread_id"), primary_key=True)
    companion_id: Mapped[str] = mapped_column(ForeignKey("assistant_companions.companion_id"), nullable=False)


class AssistantContextSnapshot(Base):
    __tablename__ = "assistant_context_snapshots"
    turn_id: Mapped[str] = mapped_column(ForeignKey("assistant_turns.turn_id"), primary_key=True)
    companion_id: Mapped[str] = mapped_column(ForeignKey("assistant_companions.companion_id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    context_json: Mapped[str] = mapped_column(Text, nullable=False)

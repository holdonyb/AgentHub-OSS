"""Explicit per-request project authority and links to the canonical work graph."""
from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class AssistantWorkScope(Base):
    __tablename__ = "assistant_work_scopes"
    turn_id: Mapped[str] = mapped_column(ForeignKey("assistant_turns.turn_id"), primary_key=True)
    context_json: Mapped[str] = mapped_column(Text, nullable=False)


class AssistantWorkLink(Base):
    __tablename__ = "assistant_work_links"
    turn_id: Mapped[str] = mapped_column(ForeignKey("assistant_turns.turn_id"), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("work_projects.project_id"), primary_key=True)
    task_head_id: Mapped[str] = mapped_column(ForeignKey("work_task_heads.task_head_id"), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)

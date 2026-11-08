"""Versioned instructions, with immutable project scope and explicit revocation."""
from datetime import datetime
from uuid import uuid4
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class SharedSkill(Base):
    __tablename__ = "shared_skills"
    __table_args__ = (Index("ix_shared_skills_space", "space_id"),)
    skill_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: "skl_" + uuid4().hex)
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("work_projects.project_id"), nullable=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    active_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    latest_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    access_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)


class SharedSkillRevision(Base):
    __tablename__ = "shared_skill_revisions"
    skill_id: Mapped[str] = mapped_column(ForeignKey("shared_skills.skill_id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)


class CompanionSkill(Base):
    __tablename__ = "companion_skills"
    companion_id: Mapped[str] = mapped_column(ForeignKey("assistant_companions.companion_id"), primary_key=True)
    skill_id: Mapped[str] = mapped_column(ForeignKey("shared_skills.skill_id"), primary_key=True)

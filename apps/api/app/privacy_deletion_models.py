"""Durable metadata-only fences for explicitly deleted session content."""
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class SessionPrivacyTombstone(Base):
    __tablename__ = "session_privacy_tombstones"
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(180), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(160), nullable=False)
    deleted_by: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    deleted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    mutation_id: Mapped[str] = mapped_column(String(128), nullable=False)

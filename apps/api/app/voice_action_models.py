"""Private, expiring voice plans. Audit receipts never contain their content."""
from datetime import datetime
from uuid import uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class VoiceActionContext(Base):
    __tablename__ = "voice_action_contexts"
    __table_args__ = (
        UniqueConstraint("space_id", "actor_id", "context_id", name="uq_voice_context_subject"),
        CheckConstraint("target_revision >= 1", name="ck_voice_context_revision"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: "vac_" + uuid4().hex)
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    context_id: Mapped[str] = mapped_column(String(128), nullable=False)
    target_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(180), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class VoiceActionPreview(Base):
    __tablename__ = "voice_action_previews"
    preview_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: "vap_" + uuid4().hex)
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    context_id: Mapped[str] = mapped_column(String(128), nullable=False)
    target_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    target_json: Mapped[str] = mapped_column(Text, nullable=False)
    authorization_json: Mapped[str] = mapped_column(Text, nullable=False)
    actions_json: Mapped[str] = mapped_column(Text, nullable=False)
    confirmation_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    committed_mutation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)

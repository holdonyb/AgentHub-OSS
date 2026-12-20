"""Hosted sign-up and usage records.

These tables are additive. A self-hosted installation creates them empty and
never reads them, so switching hosted mode on or off requires no data change.
"""
from datetime import datetime
from uuid import uuid4

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class HostedAccount(Base):
    """A self-registered account and personal Space. Only confirmed mailboxes have a verification date."""

    __tablename__ = "hosted_accounts"
    __table_args__ = (
        UniqueConstraint("space_id", name="uq_hosted_accounts_space"),
        UniqueConstraint("email_key", name="uq_hosted_accounts_email_key"),
    )

    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.id"), primary_key=True)
    space_id: Mapped[str] = mapped_column(String(64), ForeignKey("spaces.space_id"), nullable=False)
    email_key: Mapped[str] = mapped_column(String(320), nullable=False)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Keyed source fingerprint for short-lived username sign-up throttling.
    requester_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class HostedEmailChallenge(Base):
    """One emailed sign-up code. Only keyed hashes of the code and requester are stored."""

    __tablename__ = "hosted_email_challenges"
    __table_args__ = (
        Index("ix_hosted_email_challenges_email_created", "email", "created_at"),
        Index("ix_hosted_email_challenges_requester_created", "requester_hash", "created_at"),
        Index("ix_hosted_email_challenges_created_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: "hec_" + uuid4().hex)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    requester_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    delivery: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class HostedUsageLedger(Base):
    """One row per accepted hosted cloud turn.

    Accounting is written once. The claim timestamp holds a machine slot.
    Provider continuation metadata is transient and never serialized to clients.
    """

    __tablename__ = "hosted_usage_ledger"
    __table_args__ = (
        UniqueConstraint("turn_id", name="uq_hosted_usage_ledger_turn"),
        Index("ix_hosted_usage_ledger_member", "period", "space_id", "user_id"),
        Index("ix_hosted_usage_ledger_account", "period", "user_id"),
        Index("ix_hosted_usage_ledger_claim", "machine_claimed_at"),
        Index("ix_hosted_usage_ledger_space_created", "space_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: "hul_" + uuid4().hex)
    turn_id: Mapped[str] = mapped_column(String(128), nullable=False)
    space_id: Mapped[str] = mapped_column(String(64), ForeignKey("spaces.space_id"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.id"), nullable=False)
    profile: Mapped[str] = mapped_column(String(64), nullable=False)
    backend: Mapped[str] = mapped_column(String(64), nullable=False)
    period: Mapped[str] = mapped_column(String(16), nullable=False)
    units: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    machine_claimed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    continuation_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

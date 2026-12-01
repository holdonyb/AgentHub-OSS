from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models import new_id, utcnow


class ExternalClient(Base):
    __tablename__ = "external_oauth_clients"
    client_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("xcl"))
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    redirect_uris_json: Mapped[str] = mapped_column(Text, nullable=False)
    allowed_actions_json: Mapped[str] = mapped_column(Text, nullable=False)
    resource: Mapped[str] = mapped_column(String(2048), nullable=False)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


class ExternalGrant(Base):
    __tablename__ = "external_oauth_grants"
    grant_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("xgr"))
    client_id: Mapped[str] = mapped_column(ForeignKey("external_oauth_clients.client_id"), nullable=False, index=True)
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    resource: Mapped[str] = mapped_column(String(2048), nullable=False)
    scopes_json: Mapped[str] = mapped_column(Text, nullable=False)
    project_permissions_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


class ExternalAuthorizationRequest(Base):
    __tablename__ = "external_oauth_requests"
    request_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("xar"))
    client_id: Mapped[str] = mapped_column(ForeignKey("external_oauth_clients.client_id"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    session_token_id: Mapped[str] = mapped_column(String(64), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String(2048), nullable=False)
    resource: Mapped[str] = mapped_column(String(2048), nullable=False)
    state: Mapped[str] = mapped_column(String(2048), nullable=False)
    code_challenge: Mapped[str] = mapped_column(String(128), nullable=False)
    scopes_json: Mapped[str] = mapped_column(Text, nullable=False)
    choices_json: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consented_at: Mapped[datetime | None] = mapped_column(DateTime)
    grant_id: Mapped[str | None] = mapped_column(ForeignKey("external_oauth_grants.grant_id"))
    code_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    code_expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)


class ExternalTokenFamily(Base):
    __tablename__ = "external_oauth_families"
    family_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("xfm"))
    grant_id: Mapped[str] = mapped_column(ForeignKey("external_oauth_grants.grant_id"), nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


class ExternalAccessToken(Base):
    __tablename__ = "external_oauth_access_tokens"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    family_id: Mapped[str] = mapped_column(ForeignKey("external_oauth_families.family_id"), nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ExternalRefreshToken(Base):
    __tablename__ = "external_oauth_refresh_tokens"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    family_id: Mapped[str] = mapped_column(ForeignKey("external_oauth_families.family_id"), nullable=False, index=True)
    parent_hash: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)


class ExternalOperation(Base):
    __tablename__ = "external_operations"
    __table_args__ = (UniqueConstraint("client_id", "user_id", "space_id", "request_key", name="uq_external_operation_request"),)
    operation_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("xop"))
    client_id: Mapped[str] = mapped_column(ForeignKey("external_oauth_clients.client_id"), nullable=False)
    grant_id: Mapped[str] = mapped_column(ForeignKey("external_oauth_grants.grant_id"), nullable=False)
    family_id: Mapped[str] = mapped_column(ForeignKey("external_oauth_families.family_id"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    space_id: Mapped[str] = mapped_column(ForeignKey("spaces.space_id"), nullable=False)
    project_id: Mapped[str] = mapped_column(ForeignKey("work_projects.project_id"), nullable=False)
    binding_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    task_head_id: Mapped[str | None] = mapped_column(ForeignKey("work_task_heads.task_head_id"))
    run_id: Mapped[str | None] = mapped_column(ForeignKey("work_runs.run_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

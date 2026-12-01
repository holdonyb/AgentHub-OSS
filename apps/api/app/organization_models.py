"""Organization identity and responsibilities outlive execution sessions."""
from app.core.database import Base
from app.organization_schema_v1 import schema

TABLES = schema(Base.metadata)


class OrganizationSettings(Base):
    __table__ = TABLES["organization_settings"]


class OrganizationObjective(Base):
    __table__ = TABLES["organization_objectives"]


class OrganizationResponsibility(Base):
    __table__ = TABLES["organization_responsibilities"]


class OrganizationAssignment(Base):
    __table__ = TABLES["organization_assignments"]


class OrganizationRevision(Base):
    __table__ = TABLES["organization_revisions"]


class OrganizationWorkLink(Base):
    __table__ = TABLES["organization_work_links"]


class OrganizationDecision(Base):
    __table__ = TABLES["organization_decisions"]


class OrganizationMandate(Base):
    __table__ = TABLES["organization_mandates"]


class OrganizationWorkDependency(Base):
    __table__ = TABLES["organization_work_dependencies"]


class OrganizationAttempt(Base):
    __table__ = TABLES["organization_attempts"]


class OrganizationSignal(Base):
    __table__ = TABLES["organization_signals"]

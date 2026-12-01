"""Shared instruction revisions and explicit private companion subscriptions."""
from alembic import op
import sqlalchemy as sa

revision = "0027_shared_skills"
down_revision = "0026_assistant_work"
branch_labels = None
depends_on = None


def schema():
    metadata = sa.MetaData()
    for name, key in (("spaces", "space_id"), ("users", "id"), ("work_projects", "project_id"), ("assistant_companions", "companion_id")):
        sa.Table(name, metadata, sa.Column(key, sa.String(64), primary_key=True))
    skills = sa.Table("shared_skills", metadata,
        sa.Column("skill_id", sa.String(64), primary_key=True),
        sa.Column("space_id", sa.String(64), sa.ForeignKey("spaces.space_id"), nullable=False),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("work_projects.project_id"), nullable=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("active_revision", sa.Integer(), nullable=False), sa.Column("latest_revision", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("access_version", sa.Integer(), nullable=False),
        sa.Column("archived", sa.Boolean(), nullable=False),
        sa.Column("created_by", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False), sa.Index("ix_shared_skills_space", "space_id"))
    revisions = sa.Table("shared_skill_revisions", metadata,
        sa.Column("skill_id", sa.String(64), sa.ForeignKey("shared_skills.skill_id"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True), sa.Column("content", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("created_by", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False))
    bindings = sa.Table("companion_skills", metadata,
        sa.Column("companion_id", sa.String(64), sa.ForeignKey("assistant_companions.companion_id"), primary_key=True),
        sa.Column("skill_id", sa.String(64), sa.ForeignKey("shared_skills.skill_id"), primary_key=True))
    return skills, revisions, bindings


def upgrade():
    inspector, tables = sa.inspect(op.get_bind()), schema()
    existing = set(inspector.get_table_names()) & {table.name for table in tables}
    if existing and len(existing) != len(tables):
        raise RuntimeError("Refused partial shared skill schema")
    for table in tables:
        if not existing:
            table.create(op.get_bind())
            continue
        columns = {column["name"]: column for column in inspector.get_columns(table.name)}
        if set(columns) != set(table.columns.keys()) or any(
            columns[c.name]["nullable"] != c.nullable or not isinstance(columns[c.name]["type"], type(c.type))
            or getattr(columns[c.name]["type"], "length", None) != getattr(c.type, "length", None) for c in table.columns):
            raise RuntimeError("Refused incompatible shared skill columns")
        if inspector.get_pk_constraint(table.name)["constrained_columns"] != [c.name for c in table.primary_key]:
            raise RuntimeError("Refused incompatible shared skill identity")
        actual = {(tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"])) for fk in inspector.get_foreign_keys(table.name)}
        expected = {(tuple(c.parent.name for c in fk.elements), fk.referred_table.name, tuple(c.column.name for c in fk.elements)) for fk in table.foreign_key_constraints}
        if not expected <= actual:
            raise RuntimeError("Refused incompatible shared skill ownership")
        names = {index["name"] for index in inspector.get_indexes(table.name)}
        for index in table.indexes:
            if index.name not in names:
                index.create(op.get_bind())


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        connection.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))
    elif connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE shared_skills, shared_skill_revisions, companion_skills IN ACCESS EXCLUSIVE MODE"))
    for table in schema():
        if connection.execute(sa.select(table).limit(1)).first():
            raise RuntimeError("Cannot discard persistent shared skill revisions")
    for table in reversed(schema()):
        op.drop_table(table.name)

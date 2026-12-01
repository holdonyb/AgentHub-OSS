"""Additive organization objectives, responsibilities and provenance."""
from alembic import op
import sqlalchemy as sa

from app.organization_schema_v1 import schema

revision = "0028_organization"
down_revision = "0027_shared_skills"
branch_labels = None
depends_on = None


def tables():
    metadata = sa.MetaData()
    for name, keys in (("spaces", ["space_id"]), ("users", ["id"]),
                       ("agent_profiles", ["space_id", "profile_id"]),
                       ("work_step_leases", ["space_id", "lease_id"]),
                       ("work_task_heads", ["space_id", "task_head_id"])):
        sa.Table(name, metadata, *[sa.Column(key, sa.String(64), primary_key=True) for key in keys])
    return schema(metadata)


def upgrade():
    connection = op.get_bind()
    inspector, definitions = sa.inspect(connection), tables()
    existing = set(inspector.get_table_names()) & set(definitions)
    if existing and existing != set(definitions):
        raise RuntimeError("Refused partial organization schema")
    for table in definitions.values():
        if not existing:
            table.create(connection)
            continue
        columns = {c["name"]: c for c in inspector.get_columns(table.name)}
        if set(columns) != set(table.columns.keys()) or any(
            columns[c.name]["nullable"] != c.nullable or not isinstance(columns[c.name]["type"], type(c.type))
            or getattr(columns[c.name]["type"], "length", None) != getattr(c.type, "length", None) for c in table.columns):
            raise RuntimeError("Refused incompatible organization columns")
        if inspector.get_pk_constraint(table.name)["constrained_columns"] != [c.name for c in table.primary_key]:
            raise RuntimeError("Refused incompatible organization identity")
        actual = {(tuple(f["constrained_columns"]), f["referred_table"], tuple(f["referred_columns"])) for f in inspector.get_foreign_keys(table.name)}
        expected = {(tuple(c.parent.name for c in f.elements), f.referred_table.name, tuple(c.column.name for c in f.elements)) for f in table.foreign_key_constraints}
        unique = {tuple(c["column_names"]) for c in inspector.get_unique_constraints(table.name)}
        expected_unique = {tuple(c.name for c in constraint.columns) for constraint in table.constraints if isinstance(constraint, sa.UniqueConstraint)}
        if not expected <= actual or not expected_unique <= unique:
            raise RuntimeError("Refused incompatible organization ownership")
        indexes = {index["name"] for index in inspector.get_indexes(table.name)}
        for index in table.indexes:
            if index.name not in indexes:
                index.create(connection)


def downgrade():
    connection = op.get_bind()
    values = list(tables().values())
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE " + ", ".join(t.name for t in values) + " IN ACCESS EXCLUSIVE MODE"))
    else:
        connection.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))
    if any(connection.execute(sa.select(t).limit(1)).first() for t in values):
        raise RuntimeError("Persistent organization records must be preserved")
    for table in reversed(values):
        table.drop(connection)

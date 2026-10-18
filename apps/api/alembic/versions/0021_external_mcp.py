"""Project-scoped OAuth credentials and canonical external Work operations."""
from alembic import op
import sqlalchemy as sa

revision = "0021_external_mcp"
down_revision = "0020_voice_actions"
branch_labels = None
depends_on = None


def _column(name, kind, *, nullable=False, primary=False, foreign=None):
    args = [name, kind]
    if foreign:
        args.append(sa.ForeignKey(foreign))
    return sa.Column(*args, nullable=nullable, primary_key=primary)


def _definitions():
    c = _column
    return {
        "external_oauth_clients": [
            c("client_id", sa.String(64), primary=True), c("space_id", sa.String(), foreign="spaces.space_id"),
            c("name", sa.String(120)), c("redirect_uris_json", sa.Text()), c("allowed_actions_json", sa.Text()),
            c("resource", sa.String(2048)), c("created_by", sa.String(), foreign="users.id"),
            c("created_at", sa.DateTime()), c("revoked_at", sa.DateTime(), nullable=True),
        ],
        "external_oauth_grants": [
            c("grant_id", sa.String(64), primary=True), c("client_id", sa.String(), foreign="external_oauth_clients.client_id"),
            c("space_id", sa.String(), foreign="spaces.space_id"), c("user_id", sa.String(), foreign="users.id"),
            c("resource", sa.String(2048)), c("scopes_json", sa.Text()), c("project_permissions_json", sa.Text()),
            c("created_at", sa.DateTime()), c("expires_at", sa.DateTime()), c("revoked_at", sa.DateTime(), nullable=True),
        ],
        "external_oauth_requests": [
            c("request_id", sa.String(64), primary=True), c("client_id", sa.String(), foreign="external_oauth_clients.client_id"),
            c("user_id", sa.String(), foreign="users.id"), c("session_token_id", sa.String(64)),
            c("redirect_uri", sa.String(2048)), c("resource", sa.String(2048)), c("state", sa.String(2048)),
            c("code_challenge", sa.String(128)), c("scopes_json", sa.Text()), c("choices_json", sa.Text()),
            c("expires_at", sa.DateTime()), c("consented_at", sa.DateTime(), nullable=True),
            c("grant_id", sa.String(), nullable=True, foreign="external_oauth_grants.grant_id"),
            c("code_hash", sa.String(64), nullable=True), c("code_expires_at", sa.DateTime(), nullable=True),
            c("consumed_at", sa.DateTime(), nullable=True),
        ],
        "external_oauth_families": [
            c("family_id", sa.String(64), primary=True), c("grant_id", sa.String(), foreign="external_oauth_grants.grant_id"),
            c("expires_at", sa.DateTime()), c("revoked_at", sa.DateTime(), nullable=True),
        ],
        "external_oauth_access_tokens": [
            c("token_hash", sa.String(64), primary=True), c("family_id", sa.String(), foreign="external_oauth_families.family_id"),
            c("expires_at", sa.DateTime()),
        ],
        "external_oauth_refresh_tokens": [
            c("token_hash", sa.String(64), primary=True), c("family_id", sa.String(), foreign="external_oauth_families.family_id"),
            c("parent_hash", sa.String(64), nullable=True), c("expires_at", sa.DateTime()), c("consumed_at", sa.DateTime(), nullable=True),
        ],
        "external_operations": [
            c("operation_id", sa.String(64), primary=True), c("client_id", sa.String(), foreign="external_oauth_clients.client_id"),
            c("grant_id", sa.String(), foreign="external_oauth_grants.grant_id"),
            c("family_id", sa.String(), foreign="external_oauth_families.family_id"), c("user_id", sa.String(), foreign="users.id"),
            c("space_id", sa.String(), foreign="spaces.space_id"), c("project_id", sa.String(), foreign="work_projects.project_id"),
            c("binding_digest", sa.String(64)), c("request_key", sa.String(128)), c("request_sha256", sa.String(64)),
            c("task_head_id", sa.String(), nullable=True, foreign="work_task_heads.task_head_id"),
            c("run_id", sa.String(), nullable=True, foreign="work_runs.run_id"), c("created_at", sa.DateTime()),
        ],
    }


_UNIQUE = {"external_oauth_requests": ("code_hash",),
           "external_operations": ("client_id", "user_id", "space_id", "request_key")}
_INDEXES = {"external_oauth_clients": ["space_id"], "external_oauth_grants": ["client_id", "user_id"],
            "external_oauth_families": ["grant_id"], "external_oauth_access_tokens": ["family_id"],
            "external_oauth_refresh_tokens": ["family_id"]}


def _adopt(definitions) -> bool:
    inspector = sa.inspect(op.get_bind())
    present = set(definitions) & set(inspector.get_table_names())
    if not present:
        return False
    if present != set(definitions):
        raise RuntimeError("Refused partial external OAuth schema")
    for name, columns in definitions.items():
        expected = {column.name: column for column in columns}
        actual = {column["name"]: column for column in inspector.get_columns(name)}
        if set(expected) != set(actual) or any(bool(actual[key]["nullable"]) != column.nullable for key, column in expected.items()):
            raise RuntimeError("Refused incompatible external OAuth columns")
        if inspector.get_pk_constraint(name)["constrained_columns"] != [column.name for column in columns if column.primary_key]:
            raise RuntimeError("Refused incompatible external OAuth primary key")
        keys = {(tuple(item["constrained_columns"]), item["referred_table"], tuple(item["referred_columns"]))
                for item in inspector.get_foreign_keys(name)}
        required = set()
        for column in columns:
            for foreign in column.foreign_keys:
                table, target = foreign.target_fullname.rsplit(".", 1)
                required.add(((column.name,), table, (target,)))
        if not required <= keys:
            raise RuntimeError("Refused incompatible external OAuth foreign keys")
        if name in _UNIQUE:
            unique = {tuple(item["column_names"]) for item in inspector.get_unique_constraints(name)}
            unique.update(tuple(item["column_names"]) for item in inspector.get_indexes(name) if item["unique"])
            if _UNIQUE[name] not in unique:
                raise RuntimeError("Refused incompatible external OAuth uniqueness")
    return True


def upgrade():
    definitions = _definitions()
    if _adopt(definitions):
        return
    for name, columns in definitions.items():
        extra = [sa.UniqueConstraint(*_UNIQUE[name], name="uq_external_operation_request" if name == "external_operations" else "uq_external_code_hash")] if name in _UNIQUE else []
        op.create_table(name, *columns, *extra)
        for column in _INDEXES.get(name, []):
            op.create_index(f"ix_{name}_{column}", name, [column])


def downgrade():
    connection = op.get_bind()
    definitions = _definitions()
    if connection.dialect.name == "sqlite":
        connection.execute(sa.text("UPDATE spaces SET name = name WHERE 1 = 0"))
    elif connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE " + ", ".join(definitions) + " IN ACCESS EXCLUSIVE MODE"))
    for name in definitions:
        if connection.execute(sa.text(f"SELECT 1 FROM {name} LIMIT 1")).first() is not None:
            raise RuntimeError("Refused to discard external OAuth grants, credentials or operation receipts")
    for name in reversed(definitions):
        op.drop_table(name)

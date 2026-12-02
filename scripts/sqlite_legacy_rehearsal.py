"""Offline, copy-only adoption rehearsal for the inspected b1eb9f9 SQLite shape.

This never starts AgentHub, contacts a Worker, reads row values into Python, or
modifies its source database. A successful result is not deployment approval.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "scripts/schema/legacy-sqlite-b1eb9f9.json"
KNOWN_SCHEMA_SHA256 = "8b53ffeaba974ec0cbd591c03514465ffdcab728b48a9ceeeec063e8a1fb7e52"
BASELINE = "0008_file_transfers"
TARGET = "0023_assistant"
PARENT_INDEXES = {
    "uq_workers_space_worker_id": ("workers", ("space_id", "worker_id")),
    "uq_agent_sessions_space_session_id": ("agent_sessions", ("space_id", "session_id")),
}


class RehearsalRefused(RuntimeError):
    pass


def quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def schema(connection: sqlite3.Connection) -> list[dict]:
    rows = connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master "
                              "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")
    return [dict(zip(("type", "name", "tbl_name", "sql"), row)) for row in rows]


def schema_hash(value: list[dict]) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def source_manifest(archive: Path, expected_sha256: str, commit: str, *, dirty: bool) -> dict:
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or sha256(archive) != expected_sha256:
        raise RehearsalRefused("Candidate archive identity does not match")
    files = {}
    with tarfile.open(archive) as bundle:
        for member in bundle:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or any(part.startswith(".env") or part in {".git", ".runtime"} for part in path.parts):
                raise RehearsalRefused("Private or unsafe candidate archive path")
            if member.isdir():
                continue
            if not member.isfile() or path.as_posix() in files:
                raise RehearsalRefused("Candidate links/devices/duplicate paths are not allowed")
            digest = hashlib.sha256()
            with bundle.extractfile(member) as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            files[path.as_posix()] = digest.hexdigest()
    if not files:
        raise RehearsalRefused("Candidate archive is empty")
    return {"schema": "agenthub.candidate-source.v1", "source_commit": commit,
            "worktree_dirty": dirty, "artifact_sha256": expected_sha256, "files": files}


def candidate_identity(manifest_path: Path | None = None) -> dict:
    if manifest_path is None:
        location = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT,
                                  capture_output=True, text=True, check=False)
        if location.returncode or Path(location.stdout.strip()).resolve() != ROOT.resolve():
            raise RehearsalRefused("An extracted candidate requires an explicit verified source manifest")
        return {"kind": "git_worktree", "source_commit": subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
            capture_output=True, text=True, check=True).stdout.strip(),
            "worktree_dirty": bool(subprocess.run(["git", "status", "--porcelain"], cwd=ROOT,
                capture_output=True, text=True, check=True).stdout.strip())}
    value = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (value.get("schema") != "agenthub.candidate-source.v1"
        or not re.fullmatch(r"[a-f0-9]{40}", str(value.get("source_commit", "")))
        or not re.fullmatch(r"[a-f0-9]{64}", str(value.get("artifact_sha256", "")))
        or type(value.get("worktree_dirty")) is not bool
        or not isinstance(value.get("files"), dict) or not value["files"]):
        raise RehearsalRefused("Invalid candidate source manifest")
    for name, expected in value["files"].items():
        relative = PurePosixPath(name)
        target = ROOT.joinpath(*relative.parts)
        if (relative.is_absolute() or ".." in relative.parts or target.is_symlink()
            or not target.resolve(strict=True).is_relative_to(ROOT.resolve())
            or not re.fullmatch(r"[a-f0-9]{64}", str(expected)) or sha256(target) != expected):
            raise RehearsalRefused("Extracted candidate differs from its verified archive")
    for root in ("apps/api/app", "apps/api/alembic", "packages/protocol", "workers/shared", "scripts"):
        for path in (ROOT / root).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix in {".py", ".ini", ".toml", ".json"}:
                if path.relative_to(ROOT).as_posix() not in value["files"]:
                    raise RehearsalRefused("Extracted candidate contains unlisted executable/configuration files")
    if (ROOT / ".env").exists():
        raise RehearsalRefused("Candidate checkout must not contain production environment configuration")
    return {"kind": "verified_archive_manifest", "source_commit": value["source_commit"],
            "worktree_dirty": value["worktree_dirty"], "artifact_sha256": value["artifact_sha256"],
            "manifest_sha256": sha256(manifest_path), "file_count": len(value["files"])}


def canonical_table_ddl(sql: str) -> dict:
    """Ignore only order of independent table-level CHECK/FK declarations.

    Alembic batch reflection stores these constraints in sets, so their rendered
    order can change between processes. Columns and other clauses remain ordered;
    names, full expressions, FK actions, duplicate declarations, and suffixes are
    retained. UNIQUE/PRIMARY KEY and any ON CONFLICT clause are never reordered.
    """
    start = sql.find("(")
    if start < 0:
        raise RehearsalRefused("Unrecognized table DDL")
    pieces, begin, depth, closing, quote_char = [], start + 1, 1, None, None
    offset = start + 1
    while offset < len(sql):
        char = sql[offset]
        if quote_char is not None:
            if char == quote_char:
                if offset + 1 < len(sql) and sql[offset + 1] == quote_char and quote_char != "]":
                    offset += 2
                    continue
                quote_char = None
        elif char in "'\"`[":
            quote_char = "]" if char == "[" else char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                pieces.append(sql[begin:offset].strip())
                closing = offset
                break
        elif char == "," and depth == 1:
            pieces.append(sql[begin:offset].strip())
            begin = offset + 1
        offset += 1
    if closing is None or any(not item for item in pieces):
        raise RehearsalRefused("Unrecognized table DDL structure")
    independent = re.compile(r'^(?:CONSTRAINT\s+(?:[A-Za-z_]\w*|"(?:""|[^"])*")\s+)?(?:CHECK\s*\(|FOREIGN\s+KEY\s*\()', re.I)
    ordered, unordered = [], []
    for item in pieces:
        if independent.match(item) and not re.search(r"\bON\s+CONFLICT\b", item, re.I):
            unordered.append(item)
        else:
            ordered.append(item)
    return {"prefix": sql[:start], "ordered_clauses": ordered,
            "check_and_foreign_key_clauses": sorted(unordered), "suffix": sql[closing + 1:]}


def semantic_schema_hash(value: list[dict]) -> str:
    canonical = [{**item, "sql": canonical_table_ddl(item["sql"])}
                 if item["type"] == "table" else item for item in value]
    return schema_hash(canonical)


@contextmanager
def readonly(path: Path):
    connection = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=30)
    connection.execute("PRAGMA query_only=ON")
    try:
        yield connection
    finally:
        connection.close()


def runtime_check() -> dict:
    # This is the rehearsal's tested runtime policy, not a claim about the oldest
    # SQLite on which every historical AgentHub endpoint could possibly run.
    if sys.version_info < (3, 11) or sqlite3.sqlite_version_info < (3, 35, 0):
        raise RehearsalRefused("Rehearsal requires a separate Python >= 3.11 / SQLite >= 3.35 runtime")
    return {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
            "executable": sys.executable}


def verify_known_schema(connection: sqlite3.Connection) -> list[dict]:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    expected = manifest["schema"]
    if manifest["schema_sha256"] != KNOWN_SCHEMA_SHA256 or schema_hash(expected) != KNOWN_SCHEMA_SHA256:
        raise RehearsalRefused("Frozen legacy schema manifest is inconsistent")
    actual = schema(connection)
    if schema_hash(actual) != KNOWN_SCHEMA_SHA256:
        raise RehearsalRefused("Unknown or already-versioned SQLite shape; no adoption was attempted")
    return actual


def inventory(connection: sqlite3.Connection, *, require_legacy: bool = False) -> dict:
    actual = verify_known_schema(connection) if require_legacy else schema(connection)
    tables = [row["name"] for row in actual if row["type"] == "table"]
    integrity = connection.execute("PRAGMA integrity_check").fetchall()
    if integrity != [("ok",)]:
        raise RehearsalRefused("SQLite integrity check failed; details intentionally not emitted")
    try:
        foreign_key_errors = sum(1 for _ in connection.execute("PRAGMA foreign_key_check"))
    except sqlite3.DatabaseError as exc:
        raise RehearsalRefused("SQLite foreign-key structure is incompatible") from exc
    if foreign_key_errors:
        raise RehearsalRefused("SQLite foreign-key check failed; row identifiers intentionally not emitted")
    counts = {name: connection.execute("SELECT count(*) FROM " + quote(name)).fetchone()[0] for name in tables}
    tenant_checks = {}
    for table in tables:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(" + quote(table) + ")")}
        if "space_id" in columns and table != "spaces":
            nulls = connection.execute("SELECT count(*) FROM " + quote(table) + " WHERE space_id IS NULL").fetchone()[0]
            orphans = connection.execute("SELECT count(*) FROM " + quote(table) + " AS child WHERE child.space_id IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM spaces AS parent WHERE parent.space_id=child.space_id)").fetchone()[0]
            tenant_checks[table] = {"null_space_rows": nulls, "orphan_space_rows": orphans}
            if nulls or orphans:
                raise RehearsalRefused("Legacy tenant references require explicit repair: " + table)
    # These legacy tables have no actual tenant-aware foreign keys. Check them
    # explicitly rather than treating PRAGMA foreign_key_check as sufficient.
    relationships = (("agent_sessions", "worker_id", "workers", "worker_id"),
                     ("agent_timeline", "session_id", "agent_sessions", "session_id"),
                     ("provider_snapshots", "worker_id", "workers", "worker_id"),
                     ("agent_permissions", "worker_id", "workers", "worker_id"),
                     ("agent_permissions", "session_id", "agent_sessions", "session_id"))
    for child, field, parent, parent_field in relationships:
        missing = connection.execute(f"SELECT count(*) FROM {quote(child)} c WHERE NOT EXISTS "
            f"(SELECT 1 FROM {quote(parent)} p WHERE p.space_id=c.space_id AND p.{quote(parent_field)}=c.{quote(field)})").fetchone()[0]
        if missing:
            raise RehearsalRefused("Legacy cross-tenant or missing parent references: " + child + "." + field)
    for _, (table, columns) in PARENT_INDEXES.items():
        key = ",".join(quote(column) for column in columns)
        duplicate_groups = connection.execute(f"SELECT count(*) FROM (SELECT 1 FROM {quote(table)} GROUP BY {key} HAVING count(*)>1)").fetchone()[0]
        if duplicate_groups:
            raise RehearsalRefused("Legacy tenant identity collision: " + table)
    active_jobs = connection.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running','claimed')").fetchone()[0]
    eligible_personal_spaces = connection.execute("SELECT count(*) FROM spaces s WHERE s.archived_at IS NULL "
        "AND (SELECT count(*) FROM space_memberships m WHERE m.space_id=s.space_id)=1 "
        "AND EXISTS (SELECT 1 FROM space_memberships m JOIN users u ON u.id=m.user_id "
        "WHERE m.space_id=s.space_id AND m.role IN ('owner','admin') AND u.is_active=1)").fetchone()[0]
    return {"schema_sha256": schema_hash(actual), "schema_semantic_sha256": semantic_schema_hash(actual),
            "table_counts": counts,
            "integrity_check": "ok", "foreign_key_errors": 0, "tenant_checks": tenant_checks,
            "active_jobs": active_jobs, "eligible_personal_spaces": eligible_personal_spaces}


def new_directory(path: Path) -> Path:
    # Never reuse a stage directory, follow an output symlink, or overwrite data.
    parent = path.parent.resolve(strict=True)
    target = parent / path.name
    if target.exists() or target.is_symlink():
        raise RehearsalRefused("Output directory must be new")
    target.mkdir(mode=0o700)
    (target / "REHEARSAL_ONLY").write_text("Never serve this directory or deploy this database.\n", encoding="utf-8")
    return target


def seal_snapshot(source: Path, destination: Path) -> dict:
    started = time.monotonic()
    # A backup from an online WAL database is consistent; copying its main file
    # would not be. The source connection is read-only for the entire operation.
    with readonly(source) as src:
        # Pin a WAL read snapshot so ongoing writers cannot restart each backup
        # step. This read transaction does not reserve the database for writing.
        src.execute("BEGIN")
        src.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        required = src.execute("PRAGMA page_count").fetchone()[0] * src.execute("PRAGMA page_size").fetchone()[0]
        if shutil.disk_usage(destination.parent).free < required + 512 * 1024 * 1024:
            raise RehearsalRefused("Insufficient free space for a consistent snapshot and safety margin")
        dst = sqlite3.connect(destination)
        try:
            def check_free_space(_status, _remaining, _total):
                if time.monotonic() - started > 600:
                    raise RehearsalRefused("Snapshot exceeded its ten-minute read-transaction limit")
                if min(shutil.disk_usage(destination.parent).free,
                       shutil.disk_usage(source.resolve().parent).free) < 512 * 1024 * 1024:
                    raise RehearsalRefused("Snapshot stopped before exhausting filesystem safety margin")
            src.backup(dst, pages=1024, sleep=0.05, progress=check_free_space)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
            src.rollback()
    destination.chmod(0o600)
    with readonly(destination) as connection:
        result = inventory(connection, require_legacy=True)
    result.update({"snapshot_sha256": sha256(destination), "snapshot_bytes": destination.stat().st_size,
                   "backup_seconds": round(time.monotonic() - started, 3)})
    return result


def adopt_verified_copy(path: Path) -> None:
    """Only called for an exclusively created, disposable rehearsal copy."""
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN EXCLUSIVE")
        inventory(connection, require_legacy=True)
        for name, (table, columns) in PARENT_INDEXES.items():
            connection.execute(f"CREATE UNIQUE INDEX {quote(name)} ON {quote(table)} "
                               f"({','.join(quote(column) for column in columns)})")
        # This is a checked baseline adoption, never an unverified stamp head.
        # No legacy rows change. A failure rolls back the indexes and version.
        connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        connection.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (BASELINE,))
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RehearsalRefused("Baseline adoption foreign-key check failed")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def compare_legacy_rows(connection: sqlite3.Connection, snapshot: Path) -> dict:
    """Compare inside SQLite and return counts only, never private row values."""
    connection.execute("ATTACH DATABASE ? AS original", (snapshot.resolve().as_uri() + "?mode=ro",))
    result = {}
    try:
        tables = [row[0] for row in connection.execute("SELECT name FROM original.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            info = connection.execute("PRAGMA original.table_info(" + quote(table) + ")").fetchall()
            columns = [row[1] for row in info]
            primary = [row[1] for row in info if row[5]]
            if len(primary) != 1:
                raise RehearsalRefused("Unsupported legacy primary-key shape: " + table)
            key = quote(primary[0])
            mismatch = " OR ".join("a." + quote(column) + " IS NOT b." + quote(column) for column in columns)
            changed = connection.execute(f"SELECT count(*) FROM original.{quote(table)} a LEFT JOIN main.{quote(table)} b "
                f"ON a.{key}=b.{key} WHERE b.{key} IS NULL OR ({mismatch})").fetchone()[0]
            added = connection.execute(f"SELECT count(*) FROM main.{quote(table)} b WHERE NOT EXISTS "
                f"(SELECT 1 FROM original.{quote(table)} a WHERE a.{key}=b.{key})").fetchone()[0]
            result[table] = {"changed_or_removed_rows": changed, "added_rows": added}
            if changed or added:
                raise RehearsalRefused("Legacy row preservation check failed: " + table)
    finally:
        connection.execute("DETACH DATABASE original")
    return result


def migrate_copy(path: Path, log: Path) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGENTHUB_")}
    env["AGENTHUB_DATABASE_URL"] = "sqlite+pysqlite:///" + path.as_posix()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with log.open("x", encoding="utf-8") as output:
        result = subprocess.run([sys.executable, "-m", "alembic", "-c", "apps/api/alembic.ini", "upgrade", TARGET],
                                cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT, check=False)
    if result.returncode:
        raise RehearsalRefused("Migration failed on disposable copy; inspect the host-local migration log")
    sys.path.insert(0, str(ROOT / "apps/api"))
    from app import models  # noqa: F401
    from app.core.database import Base, create_db_engine
    from app.core.resource_access import bootstrap_resource_access
    engine = create_db_engine(env["AGENTHUB_DATABASE_URL"])
    try:
        # create_all skips indexes on existing tables. Add only known legacy
        # model indexes, with checkfirst, and preserve existing global identities.
        from sqlalchemy import inspect as sa_inspect
        legacy = {item["name"] for item in json.loads(MANIFEST.read_text())["schema"] if item["type"] == "table"}
        with engine.begin() as connection:
            inspector = sa_inspect(connection)
            for name in sorted(legacy):
                existing_cols = {col["name"] for col in inspector.get_columns(name)}
                for index in sorted(Base.metadata.tables[name].indexes, key=lambda item: item.name):
                    if {col.name for col in index.columns}.issubset(existing_cols):
                        index.create(connection, checkfirst=True)
        bootstrap_resource_access(engine)
    finally:
        engine.dispose()
    # Make the closed copy standalone before a read-only OS-isolated API smoke.
    # A WAL-mode database can otherwise need writable -wal/-shm siblings even
    # when the main file is opened mode=ro.
    connection = sqlite3.connect(path)
    try:
        if connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise RehearsalRefused("Could not seal migrated copy outside WAL mode")
    finally:
        connection.close()


def rehearse(snapshot: Path, expected_sha256: str, output: Path, *, rounds: int = 2,
             candidate_manifest: Path | None = None) -> dict:
    runtime = runtime_check()
    candidate = candidate_identity(candidate_manifest)
    source = snapshot.resolve(strict=True)
    if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise RehearsalRefused("Use a sealed standalone snapshot, not an open live database")
    if sha256(source) != expected_sha256:
        raise RehearsalRefused("Snapshot SHA256 does not match")
    with readonly(source) as connection:
        before = inventory(connection, require_legacy=True)
    # Snapshot, two migrated copies, rollback copy, rebuild/WAL and safety margin.
    required_free = source.stat().st_size * (rounds + 3) + 512 * 1024 * 1024
    if shutil.disk_usage(output.parent.resolve(strict=True)).free < required_free:
        raise RehearsalRefused("Insufficient free space for retained rehearsal copies and rebuild margin")
    directory = new_directory(output)
    result = {"status": "in_progress", "runtime": runtime, "snapshot_sha256": expected_sha256,
              "source_schema_sha256": KNOWN_SCHEMA_SHA256, "target_revision": TARGET,
              "before": before, "rounds": [], "required_free_bytes": required_free}
    result["candidate_source"] = candidate
    result["candidate_git_head"] = candidate["source_commit"]
    result["candidate_worktree_dirty"] = candidate["worktree_dirty"]
    try:
        for number in range(1, rounds + 1):
            started = time.monotonic()
            if shutil.disk_usage(directory).free < source.stat().st_size * 2 + 512 * 1024 * 1024:
                raise RehearsalRefused("Insufficient current free space for the next migration round")
            target = directory / f"round-{number}.db"
            shutil.copyfile(source, target)
            target.chmod(0o600)
            if sha256(target) != expected_sha256:
                raise RehearsalRefused("Restored round does not match the sealed snapshot")
            adopt_verified_copy(target)
            migrate_copy(target, directory / f"round-{number}-migration.log")
            with readonly(target) as connection:
                revision = connection.execute("SELECT version_num FROM alembic_version").fetchall()
                if revision != [(TARGET,)]:
                    raise RehearsalRefused("Migration did not reach the pinned target")
                after = inventory(connection)
                preservation = compare_legacy_rows(connection, source)
            result["rounds"].append({"number": number, "seconds": round(time.monotonic() - started, 3),
                                     "database_sha256": sha256(target), "database_bytes": target.stat().st_size,
                                     "after": after, "legacy_row_comparison": preservation})
        if len({item["after"]["schema_semantic_sha256"] for item in result["rounds"]}) != 1:
            raise RehearsalRefused("Repeated migrations produced different schema fingerprints")
        started = time.monotonic()
        if shutil.disk_usage(directory).free < source.stat().st_size + 512 * 1024 * 1024:
            raise RehearsalRefused("Insufficient current free space for rollback restoration")
        rollback = directory / "rollback-restored.db"
        shutil.copyfile(source, rollback)
        rollback.chmod(0o600)
        if sha256(rollback) != expected_sha256:
            raise RehearsalRefused("Rollback copy hash mismatch")
        with readonly(rollback) as connection:
            restored = inventory(connection, require_legacy=True)
        if restored["table_counts"] != before["table_counts"]:
            raise RehearsalRefused("Rollback copy row-count mismatch")
        result["rollback_copy"] = {"sha256": expected_sha256, "seconds": round(time.monotonic() - started, 3), "integrity_check": "ok"}
        if sha256(source) != expected_sha256:
            raise RehearsalRefused("Source snapshot changed during rehearsal")
        result["status"] = "schema_rehearsal_passed_pending_isolated_api_and_old_binary_rollback"
        return result
    except BaseException as exc:
        result["status"] = "failed"
        result["failure_type"] = type(exc).__name__
        raise
    finally:
        (directory / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    inspect_parser = sub.add_parser("inspect")
    inspect_parser.add_argument("database", type=Path)
    snapshot_parser = sub.add_parser("snapshot")
    snapshot_parser.add_argument("database", type=Path)
    snapshot_parser.add_argument("--output", type=Path, required=True)
    rehearse_parser = sub.add_parser("rehearse")
    rehearse_parser.add_argument("snapshot", type=Path)
    rehearse_parser.add_argument("--sha256", required=True)
    rehearse_parser.add_argument("--output", type=Path, required=True)
    rehearse_parser.add_argument("--candidate-manifest", type=Path)
    manifest_parser = sub.add_parser("source-manifest")
    manifest_parser.add_argument("archive", type=Path)
    manifest_parser.add_argument("--sha256", required=True)
    manifest_parser.add_argument("--commit", required=True)
    manifest_parser.add_argument("--worktree-state", choices=("clean", "dirty"), required=True)
    manifest_parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    runtime_check()
    if args.command == "inspect":
        with readonly(args.database) as connection:
            result = inventory(connection, require_legacy=True)
    elif args.command == "snapshot":
        directory = new_directory(args.output)
        result = seal_snapshot(args.database, directory / "snapshot.db")
        (directory / "snapshot.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    elif args.command == "rehearse":
        result = rehearse(args.snapshot, args.sha256, args.output, candidate_manifest=args.candidate_manifest)
    else:
        result = source_manifest(args.archive, args.sha256, args.commit, dirty=args.worktree_state == "dirty")
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

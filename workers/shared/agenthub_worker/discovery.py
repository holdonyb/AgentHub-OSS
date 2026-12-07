from __future__ import annotations

import json
import os
import hashlib
import re
import shutil
import sqlite3
import stat as stat_mod
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agenthub_protocol.models import AgentTimelineItem, SessionSnapshot
from agenthub_worker.cli_resolver import build_sanitized_child_env, resolve_backend_executable
from agenthub_worker.paths import (
    infer_claude_workspace_root_from_runtime_ref,
    is_workspace_within_roots,
    normalize_workspace_root,
    project_name_from_root,
)
from agenthub_worker.session_titles import native_session_title, native_title_text


GENERIC_TITLES = {"codex session", "claude session", "kimi session", "opencode session", "session"}
DEFAULT_DISCOVERY_MAX_FILES = 80
DEFAULT_RUNNING_STALE_SECONDS = 1800
DEFAULT_DISCOVERY_HEAD_BYTES = 131_072
DEFAULT_DISCOVERY_TAIL_BYTES = 786_432
DEFAULT_DISCOVERY_CURSOR_TTL_SECONDS = 300
DEFAULT_DISCOVERY_PUBLICATION_RECONCILE_SECONDS = 3600
DISCOVERY_CACHE_VERSION = 6
MAX_CLAUDE_SUBAGENTS_PER_SESSION = 15
HISTORICAL_SUBAGENTS_META_KEY = "historical_subagents_reconciled_v6"
HISTORICAL_CODEX_SUBAGENT_SCAN_LIMIT = 1000
HISTORICAL_CLAUDE_SUBAGENT_SCAN_LIMIT = 500
_HOST_IS_WINDOWS = os.name == "nt"
WINDOWS_ACL_REQUIRED = _HOST_IS_WINDOWS


def _is_windows() -> bool:
    return os.name == "nt"


def _requires_windows_acl() -> bool:
    if not WINDOWS_ACL_REQUIRED:
        return False
    if _HOST_IS_WINDOWS and not _is_windows():
        return False
    return True
DISCOVERY_SENSITIVE_FILE_NAMES = frozenset(
    {
        ".env",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "application_default_credentials.json",
        "auth.json",
        "credentials",
        "credentials.json",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_rsa",
        "kubeconfig",
        "linux-worker.env",
        "macos-worker.env",
        "secrets.json",
        "windows-worker.env.ps1",
    }
)
DISCOVERY_SENSITIVE_FILE_SUFFIXES = frozenset({".key", ".p12", ".pem", ".pfx", ".worker-token"})
DISCOVERY_PRUNED_DIRS = {
    ".git",
    ".hg",
    ".mypy_cache",
    ".next",
    ".pnpm",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "venv",
}
ACK_TITLES = {
    "ok",
    "okay",
    "好",
    "好的",
    "可以",
    "行",
    "继续",
    "继续吧",
    "收到",
    "回复了",
}
CLAUDE_LOCAL_COMMAND_TAGS = (
    "<local-command-caveat>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<command-name>",
    "<command-message>",
    "<command-args>",
)
CODEX_ROLLOUT_SESSION_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$")


@dataclass
class _SessionFileRecord:
    backend: str
    path: Path
    mtime: float
    size: int


@dataclass
class _RootScanState:
    root: Path
    records: dict[str, _SessionFileRecord] = field(default_factory=dict)
    last_full_scan_at: float = 0.0


@dataclass
class _CacheStat:
    st_size: int
    st_mtime: float
    st_mtime_ns: int


def _env_int(name: str, fallback: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(fallback))))
    except ValueError:
        return fallback


def _runtime_dir() -> Path:
    configured = os.getenv("AGENTHUB_DISCOVERY_RUNTIME_DIR", "").strip()
    if configured:
        return Path(configured)
    return Path.home() / ".agenthub"


def _snapshot_cache_path() -> Path:
    configured = os.getenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", "").strip()
    if configured:
        return Path(configured)
    return _runtime_dir() / "discovery-cache.sqlite3"


def discovery_cache_disabled() -> bool:
    return os.getenv("AGENTHUB_DISABLE_DISCOVERY_CACHE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class _ThreadConnSlot:
    def __init__(
        self,
        connection: sqlite3.Connection,
        generation: int,
        db_token: tuple[int, int, int] | None,
    ) -> None:
        self.connection = connection
        self.generation = generation
        self.db_token = db_token
        self.lock = threading.RLock()
        self.closed = False


class _SnapshotCache:
    INDEXED_BACKENDS = ("codex", "claude", "kimi")

    def __init__(self, db_path: Path, *, auto_created_for_path: Path | None = None) -> None:
        self._db_path = db_path
        self._auto_created_for_path = auto_created_for_path
        self._lock = threading.RLock()
        self._write_lock = threading.RLock()
        self._local = threading.local()
        self._slots: dict[int, _ThreadConnSlot] = {}
        self._generation = 0
        self._initialized = False
        self._acl_identity: str | None = None
        self._acl_secured_paths: set[str] = set()
        self._acl_secured_tokens: dict[str, tuple[int, int, int]] = {}
        self._acl_backoff_until: float = 0.0
        self._memory_meta: dict[str, str] = {}
        self._memory_publications: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _is_corruption_error(error: sqlite3.DatabaseError) -> bool:
        message = str(error).lower()
        return any(
            marker in message
            for marker in (
                "file is not a database",
                "database disk image is malformed",
                "malformed database schema",
                "unsupported file format",
            )
        )

    @staticmethod
    def _chmod_private(path: Path, mode: int) -> bool:
        try:
            os.chmod(path, mode)
        except OSError:
            return False
        if not _is_windows():
            try:
                actual_mode = stat_mod.S_IMODE(path.stat().st_mode)
            except OSError:
                return False
            if (actual_mode & 0o077) != 0:
                return False
        return True

    @staticmethod
    def _path_acl_token(path: Path) -> tuple[int, int, int] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        birth_ns = getattr(st, "st_birthtime_ns", None)
        if birth_ns is None and _is_windows():
            birth_ns = getattr(st, "st_ctime_ns", int(st.st_ctime * 1_000_000_000))
        return (
            int(getattr(st, "st_dev", 0)),
            int(getattr(st, "st_ino", 0)),
            int(birth_ns or 0),
        )

    def _secure_single_path_locked(self, path: Path, *, directory: bool) -> bool:
        key = str(path)
        try:
            st = path.stat()
        except FileNotFoundError:
            self._acl_secured_tokens.pop(key, None)
            self._acl_secured_paths.discard(key)
            return not directory
        except OSError:
            self._acl_secured_tokens.pop(key, None)
            self._acl_secured_paths.discard(key)
            return False
        birth_ns = getattr(st, "st_birthtime_ns", None)
        if birth_ns is None and _is_windows():
            birth_ns = getattr(st, "st_ctime_ns", int(st.st_ctime * 1_000_000_000))
        token = (
            int(getattr(st, "st_dev", 0)),
            int(getattr(st, "st_ino", 0)),
            int(birth_ns or 0),
        )
        if key in self._acl_secured_paths and self._acl_secured_tokens.get(key) == token:
            if not _is_windows() and (stat_mod.S_IMODE(st.st_mode) & 0o077) != 0:
                self._acl_secured_tokens.pop(key, None)
                self._acl_secured_paths.discard(key)
            else:
                return True
        self._acl_secured_paths.discard(key)
        self._acl_secured_tokens.pop(key, None)
        if not self._chmod_private(path, 0o700 if directory else 0o600):
            return False
        if _requires_windows_acl():
            acl_res = self._apply_windows_private_acl(path, directory=directory)
            if acl_res is False:
                return False
        refreshed_token = self._path_acl_token(path)
        if refreshed_token is None:
            self._acl_secured_paths.discard(key)
            return False
        self._acl_secured_tokens[key] = refreshed_token
        self._acl_secured_paths.add(key)
        return True

    def _secure_cache_files(self) -> bool:
        with self._lock:
            if not self._secure_single_path_locked(self._db_path.parent, directory=True):
                return False
            for path in (
                self._db_path,
                Path(f"{self._db_path}-wal"),
                Path(f"{self._db_path}-shm"),
            ):
                if not self._secure_single_path_locked(path, directory=False):
                    return False
        return True

    def _ensure_secured(self) -> None:
        res = self._secure_cache_files()
        if res is False:
            raise PermissionError(f"unable to secure discovery cache ACL for {self._db_path}")

    def _windows_identity_name(self) -> str:
        if self._acl_identity is not None:
            return self._acl_identity
        completed = subprocess.run(
            ["whoami"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        identity = completed.stdout.strip()
        if completed.returncode != 0 or not identity:
            raise PermissionError("unable to resolve the Windows account for discovery cache ACLs")
        self._acl_identity = identity
        return identity

    def _apply_windows_private_acl(self, path: Path, *, directory: bool) -> None:
        key = str(path)
        if key in self._acl_secured_paths:
            return
        identity = self._windows_identity_name()
        script = r"""
$targetPath = $env:AGENTHUB_DISCOVERY_ACL_PATH
$identity = $env:AGENTHUB_DISCOVERY_ACL_IDENTITY
$isDirectory = $env:AGENTHUB_DISCOVERY_ACL_DIRECTORY -eq '1'
$acl = if ($isDirectory) {
    New-Object System.Security.AccessControl.DirectorySecurity
} else {
    New-Object System.Security.AccessControl.FileSecurity
}
$acl.SetAccessRuleProtection($true, $false)
$inheritance = if ($isDirectory) {
    [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
} else {
    [System.Security.AccessControl.InheritanceFlags]::None
}
$propagation = [System.Security.AccessControl.PropagationFlags]::None
$allow = [System.Security.AccessControl.AccessControlType]::Allow
$principals = @($identity)
foreach ($principal in $principals) {
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
        $principal,
        [System.Security.AccessControl.FileSystemRights]::FullControl,
        $inheritance,
        $propagation,
        $allow
    )
    [void]$acl.AddAccessRule($rule)
}
$accessSections = [System.Security.AccessControl.AccessControlSections]::Access
if ($isDirectory) {
    [System.IO.Directory]::SetAccessControl($targetPath, $acl)
    $verifiedAcl = [System.IO.Directory]::GetAccessControl($targetPath, $accessSections)
} else {
    [System.IO.File]::SetAccessControl($targetPath, $acl)
    $verifiedAcl = [System.IO.File]::GetAccessControl($targetPath, $accessSections)
}
$allowedSids = @(
    (New-Object System.Security.Principal.NTAccount -ArgumentList $identity).Translate(
        [System.Security.Principal.SecurityIdentifier]
    ).Value
)
$actualSids = @()
foreach ($rule in $verifiedAcl.Access) {
    $sid = $rule.IdentityReference.Translate(
        [System.Security.Principal.SecurityIdentifier]
    ).Value
    $actualSids += $sid
    if ($rule.AccessControlType -ne $allow -or $sid -notin $allowedSids) {
        throw "unexpected ACL entry on discovery cache: $sid"
    }
}
foreach ($requiredSid in $allowedSids) {
    if ($requiredSid -notin $actualSids) {
        throw "missing ACL entry on discovery cache: $requiredSid"
    }
}
"""
        acl_environment = os.environ.copy()
        acl_environment.update(
            {
                "AGENTHUB_DISCOVERY_ACL_PATH": str(path),
                "AGENTHUB_DISCOVERY_ACL_IDENTITY": identity,
                "AGENTHUB_DISCOVERY_ACL_DIRECTORY": "1" if directory else "0",
            }
        )
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=acl_environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0:
            raise PermissionError(f"unable to secure discovery cache ACL for {path}")
        self._acl_secured_paths.add(key)

    def _discard_cache_files(self) -> None:
        with self._lock:
            for path in (
                self._db_path,
                Path(f"{self._db_path}-wal"),
                Path(f"{self._db_path}-shm"),
            ):
                key = str(path)
                self._acl_secured_tokens.pop(key, None)
                self._acl_secured_paths.discard(key)
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _open_connection(db_path: Path) -> sqlite3.Connection:
        if not _is_windows() and not db_path.exists():
            fd = os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            if not _SnapshotCache._chmod_private(db_path, 0o600):
                try:
                    db_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise PermissionError(f"unable to secure discovery cache permissions for {db_path}")
        connection = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _close_slot(self, slot: _ThreadConnSlot) -> None:
        with slot.lock:
            if slot.closed:
                return
            slot.closed = True
            try:
                slot.connection.close()
            except Exception:
                pass
        with self._lock:
            self._slots.pop(id(slot), None)

    def _close_all_connections(self) -> None:
        with self._write_lock:
            with self._lock:
                self._generation += 1
                slots = list(self._slots.values())
                self._slots.clear()
            for slot in slots:
                with slot.lock:
                    if not slot.closed:
                        slot.closed = True
                        try:
                            slot.connection.close()
                        except Exception:
                            pass

    def _purge_on_privacy_failure(self) -> None:
        self._close_all_connections()
        with self._write_lock:
            self._initialized = False
            self._discard_cache_files()

    def _connect(self) -> sqlite3.Connection:
        slot: _ThreadConnSlot | None = getattr(self._local, "slot", None)
        if slot is not None:
            current_db_token = self._path_acl_token(self._db_path)
            if (
                not slot.closed
                and slot.generation == self._generation
                and current_db_token is not None
                and slot.db_token == current_db_token
            ):
                try:
                    self._ensure_secured()
                except Exception:
                    self._purge_on_privacy_failure()
                    raise
                return slot.connection
            self._local.slot = None
            self._close_slot(slot)

        if (
            not self._slots
            and self._acl_backoff_until > time.monotonic()
            and not self._db_path.exists()
        ):
            raise PermissionError(f"discovery cache ACL backoff for {self._db_path}")

        self._db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self._ensure_secured()
        except Exception as exc:
            self._purge_on_privacy_failure()
            if isinstance(exc, PermissionError):
                self._acl_backoff_until = time.monotonic() + 30.0
            raise
        connection: sqlite3.Connection | None = None
        with self._write_lock:
            generation = self._generation
            try:
                connection = self._open_connection(self._db_path)
                connection.execute("PRAGMA schema_version").fetchone()
                self._ensure_schema(connection)
            except sqlite3.DatabaseError as error:
                if connection is not None:
                    connection.close()
                    connection = None
                if not self._is_corruption_error(error):
                    self._initialized = False
                    self._discard_cache_files()
                    raise
                self._close_all_connections()
                self._discard_cache_files()
                self._initialized = False
                generation = self._generation
                connection = self._open_connection(self._db_path)
                try:
                    self._ensure_schema(connection)
                except Exception:
                    connection.close()
                    self._initialized = False
                    self._discard_cache_files()
                    raise
            except Exception as exc:
                if connection is not None:
                    connection.close()
                self._initialized = False
                self._discard_cache_files()
                if isinstance(exc, PermissionError):
                    self._acl_backoff_until = time.monotonic() + 30.0
                raise
            try:
                self._ensure_secured()
            except Exception as exc:
                if connection is not None:
                    connection.close()
                self._initialized = False
                self._discard_cache_files()
                if isinstance(exc, PermissionError):
                    self._acl_backoff_until = time.monotonic() + 30.0
                raise
            db_token = self._path_acl_token(self._db_path)
            new_slot = _ThreadConnSlot(connection, generation, db_token)
            with self._lock:
                self._slots[id(new_slot)] = new_slot
            self._local.slot = new_slot
            return connection

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        if self._initialized:
            return
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS session_snapshot_cache (
                path TEXT PRIMARY KEY,
                backend TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                cache_version INTEGER NOT NULL DEFAULT 1,
                snapshot_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS session_file_index (
                root TEXT NOT NULL,
                path TEXT NOT NULL,
                backend TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime REAL NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(root, path)
            )
            """
        )
        index_primary_key = [
            str(row[1])
            for row in connection.execute("PRAGMA table_info(session_file_index)").fetchall()
            if int(row[5]) > 0
        ]
        if index_primary_key != ["root", "path"]:
            connection.execute("ALTER TABLE session_file_index RENAME TO session_file_index_legacy")
            connection.execute(
                """
                CREATE TABLE session_file_index (
                    root TEXT NOT NULL,
                    path TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime REAL NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(root, path)
                )
                """
            )
            connection.execute(
                """
                INSERT OR REPLACE INTO session_file_index(root, path, backend, size, mtime, updated_at)
                SELECT root, path, backend, size, mtime, updated_at
                FROM session_file_index_legacy
                """
            )
            connection.execute("DROP TABLE session_file_index_legacy")
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_session_file_index_root
            ON session_file_index(root)
            """
        )
        snapshot_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(session_snapshot_cache)").fetchall()
        }
        if "cache_version" not in snapshot_columns:
            connection.execute(
                "ALTER TABLE session_snapshot_cache ADD COLUMN cache_version INTEGER NOT NULL DEFAULT 1"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS session_snapshot_metadata (
                path TEXT PRIMARY KEY,
                backend TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                cache_version INTEGER NOT NULL,
                session_id TEXT NOT NULL,
                status TEXT NOT NULL,
                last_activity_at TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS session_publication_state (
                scope TEXT NOT NULL,
                path TEXT NOT NULL,
                backend TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                cache_version INTEGER NOT NULL,
                published_at TEXT NOT NULL,
                PRIMARY KEY(scope, path)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS discovery_cache_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.commit()
        self._initialized = True

    def _handle_sqlite_error(self, connection: sqlite3.Connection | None, error: sqlite3.Error) -> None:
        if connection is not None:
            try:
                connection.rollback()
            except Exception:
                pass
        if isinstance(error, sqlite3.DatabaseError) and self._is_corruption_error(error):
            self._close_all_connections()
            with self._write_lock:
                self._initialized = False
                self._discard_cache_files()

    def _acquire_thread_connection(self) -> tuple[sqlite3.Connection, threading.RLock | None]:
        connection = self._connect()
        slot: _ThreadConnSlot | None = getattr(self._local, "slot", None)
        if slot is not None and slot.connection is connection and not slot.closed:
            return connection, slot.lock
        return connection, None

    def get_meta(self, key: str) -> str | None:
        if discovery_cache_disabled():
            return self._memory_meta.get(key)
        if key in self._memory_meta and self._acl_backoff_until > time.monotonic():
            return self._memory_meta.get(key)
        connection: sqlite3.Connection | None = None
        try:
            connection, slot_lock = self._acquire_thread_connection()
            if slot_lock is not None:
                with slot_lock:
                    row = connection.execute(
                        "SELECT value FROM discovery_cache_meta WHERE key = ?",
                        (key,),
                    ).fetchone()
            else:
                row = connection.execute(
                    "SELECT value FROM discovery_cache_meta WHERE key = ?",
                    (key,),
                ).fetchone()
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            return self._memory_meta.get(key)
        except (OSError, subprocess.SubprocessError):
            return self._memory_meta.get(key)
        if row is None:
            return self._memory_meta.get(key)
        val = str(row["value"])
        self._memory_meta[key] = val
        return val

    def set_meta(self, key: str, value: str) -> None:
        self._memory_meta[key] = value
        if discovery_cache_disabled():
            return
        updated_at = datetime.now(timezone.utc).isoformat()
        connection: sqlite3.Connection | None = None
        try:
            with self._write_lock:
                connection, slot_lock = self._acquire_thread_connection()
                if slot_lock is not None:
                    with slot_lock:
                        connection.execute(
                            """
                            INSERT INTO discovery_cache_meta(key, value, updated_at)
                            VALUES(?, ?, ?)
                            ON CONFLICT(key) DO UPDATE SET
                                value = excluded.value,
                                updated_at = excluded.updated_at
                            """,
                            (key, value, updated_at),
                        )
                        connection.commit()
                else:
                    connection.execute(
                        """
                        INSERT INTO discovery_cache_meta(key, value, updated_at)
                        VALUES(?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            value = excluded.value,
                            updated_at = excluded.updated_at
                        """,
                        (key, value, updated_at),
                    )
                    connection.commit()
                try:
                    self._ensure_secured()
                except Exception:
                    self._purge_on_privacy_failure()
                    return
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            return
        except (OSError, subprocess.SubprocessError):
            return

    def load(self, path: Path, backend: str, stat: Any) -> SessionSnapshot | None:
        if discovery_cache_disabled():
            return None
        connection: sqlite3.Connection | None = None
        try:
            connection, slot_lock = self._acquire_thread_connection()
            params = (
                str(path),
                backend,
                int(stat.st_size),
                int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
                DISCOVERY_CACHE_VERSION,
            )
            query = """
                SELECT snapshot_json
                FROM session_snapshot_cache
                WHERE path = ? AND backend = ? AND size = ? AND mtime_ns = ? AND cache_version = ?
            """
            if slot_lock is not None:
                with slot_lock:
                    row = connection.execute(query, params).fetchone()
            else:
                row = connection.execute(query, params).fetchone()
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            return None
        except (OSError, subprocess.SubprocessError):
            return None
        if row is None:
            return None
        try:
            return SessionSnapshot.model_validate(json.loads(str(row["snapshot_json"])))
        except (json.JSONDecodeError, ValueError, TypeError):
            return None

    def store(self, path: Path, backend: str, stat: Any, snapshot: SessionSnapshot) -> None:
        if discovery_cache_disabled():
            return
        payload = json.dumps(snapshot.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
        mtime_ns = int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000)))
        now_iso = datetime.now(timezone.utc).isoformat()
        connection: sqlite3.Connection | None = None
        try:
            with self._write_lock:
                connection, slot_lock = self._acquire_thread_connection()

                def _do_store(conn: sqlite3.Connection) -> None:
                    conn.execute(
                        """
                        INSERT INTO session_snapshot_cache(
                            path, backend, size, mtime_ns, cache_version, snapshot_json, updated_at
                        )
                        VALUES(?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(path) DO UPDATE SET
                            backend = excluded.backend,
                            size = excluded.size,
                            mtime_ns = excluded.mtime_ns,
                            cache_version = excluded.cache_version,
                            snapshot_json = excluded.snapshot_json,
                            updated_at = excluded.updated_at
                        """,
                        (
                            str(path),
                            backend,
                            int(stat.st_size),
                            mtime_ns,
                            DISCOVERY_CACHE_VERSION,
                            payload,
                            now_iso,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO session_snapshot_metadata(
                            path, backend, size, mtime_ns, cache_version, session_id, status,
                            last_activity_at, updated_at
                        )
                        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(path) DO UPDATE SET
                            backend = excluded.backend,
                            size = excluded.size,
                            mtime_ns = excluded.mtime_ns,
                            cache_version = excluded.cache_version,
                            session_id = excluded.session_id,
                            status = excluded.status,
                            last_activity_at = excluded.last_activity_at,
                            updated_at = excluded.updated_at
                        """,
                        (
                            str(path),
                            backend,
                            int(stat.st_size),
                            mtime_ns,
                            DISCOVERY_CACHE_VERSION,
                            snapshot.session_id,
                            str(snapshot.status),
                            snapshot.last_activity_at.isoformat() if snapshot.last_activity_at else None,
                            now_iso,
                        ),
                    )
                    conn.commit()

                if slot_lock is not None:
                    with slot_lock:
                        _do_store(connection)
                else:
                    _do_store(connection)
                try:
                    self._ensure_secured()
                except Exception:
                    self._purge_on_privacy_failure()
                    return
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            return
        except (OSError, subprocess.SubprocessError):
            return

    def needs_publication(
        self,
        path: Path,
        backend: str,
        stat: Any,
        scope: str,
        reconcile_seconds: int,
    ) -> bool:
        if discovery_cache_disabled():
            return True
        marker = {
            "scope": scope,
            "path": str(path),
            "backend": backend,
            "size": int(stat.st_size),
            "mtime_ns": int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
            "cache_version": DISCOVERY_CACHE_VERSION,
        }
        return bool(self.publication_candidates([marker], reconcile_seconds))

    def publication_candidates(
        self,
        markers: list[dict[str, Any]],
        reconcile_seconds: int,
    ) -> list[dict[str, Any]]:
        if not markers:
            return []
        if discovery_cache_disabled():
            return list(markers)
        candidates: list[dict[str, Any]] = []
        connection: sqlite3.Connection | None = None
        query = """
            SELECT snapshot.status, snapshot.last_activity_at,
                   publication.size AS published_size,
                   publication.mtime_ns AS published_mtime_ns,
                   publication.cache_version AS published_cache_version,
                   publication.published_at
            FROM session_snapshot_metadata AS snapshot
            LEFT JOIN session_publication_state AS publication
              ON publication.scope = ? AND publication.path = snapshot.path
            WHERE snapshot.path = ? AND snapshot.backend = ?
              AND snapshot.size = ? AND snapshot.mtime_ns = ?
              AND snapshot.cache_version = ?
        """
        try:
            connection, slot_lock = self._acquire_thread_connection()

            def _scan(conn: sqlite3.Connection) -> None:
                for marker in markers:
                    row = conn.execute(
                        query,
                        (
                            str(marker["scope"]),
                            str(marker["path"]),
                            str(marker["backend"]),
                            int(marker["size"]),
                            int(marker["mtime_ns"]),
                            int(marker["cache_version"]),
                        ),
                    ).fetchone()
                    if _publication_row_needs_reconcile(marker, row, reconcile_seconds):
                        candidates.append(marker)

            if slot_lock is not None:
                with slot_lock:
                    _scan(connection)
            else:
                _scan(connection)
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            with self._lock:
                return [
                    marker
                    for marker in markers
                    if _publication_row_needs_reconcile(
                        marker,
                        self._memory_publications.get(
                            hashlib.sha256(
                                f"{marker['scope']}\0{marker['path']}".encode("utf-8", errors="surrogatepass")
                            ).hexdigest()
                        ),
                        reconcile_seconds,
                    )
                ]
        except (OSError, subprocess.SubprocessError):
            with self._lock:
                return [
                    marker
                    for marker in markers
                    if _publication_row_needs_reconcile(
                        marker,
                        self._memory_publications.get(
                            hashlib.sha256(
                                f"{marker['scope']}\0{marker['path']}".encode("utf-8", errors="surrogatepass")
                            ).hexdigest()
                        ),
                        reconcile_seconds,
                    )
                ]
        return candidates

    def mark_publications(self, markers: list[dict[str, Any]]) -> None:
        if not markers or discovery_cache_disabled():
            return
        published_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            for marker in markers:
                mem_key = hashlib.sha256(
                    f"{marker['scope']}\0{marker['path']}".encode("utf-8", errors="surrogatepass")
                ).hexdigest()
                self._memory_publications[mem_key] = {
                    "status": str(marker.get("status") or "ready"),
                    "last_activity_at": marker.get("last_activity_at"),
                    "published_size": int(marker["size"]),
                    "published_mtime_ns": int(marker["mtime_ns"]),
                    "published_cache_version": int(marker["cache_version"]),
                    "published_at": published_at,
                }
                if len(self._memory_publications) > 4096:
                    self._memory_publications.pop(next(iter(self._memory_publications)))
        values = [
            (
                str(marker["scope"]),
                str(marker["path"]),
                str(marker["backend"]),
                int(marker["size"]),
                int(marker["mtime_ns"]),
                int(marker["cache_version"]),
                published_at,
            )
            for marker in markers
        ]
        metadata_values = [
            (
                str(marker["path"]),
                str(marker["backend"]),
                int(marker["size"]),
                int(marker["mtime_ns"]),
                int(marker["cache_version"]),
                str(marker["session_id"]),
                str(marker["status"]),
                marker.get("last_activity_at"),
                published_at,
            )
            for marker in markers
            if marker.get("session_id") and marker.get("status")
        ]
        connection: sqlite3.Connection | None = None
        try:
            with self._write_lock:
                connection, slot_lock = self._acquire_thread_connection()

                def _do_mark(conn: sqlite3.Connection) -> None:
                    if metadata_values:
                        conn.executemany(
                            """
                            INSERT INTO session_snapshot_metadata(
                                path, backend, size, mtime_ns, cache_version, session_id, status,
                                last_activity_at, updated_at
                            )
                            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(path) DO UPDATE SET
                                backend = excluded.backend,
                                size = excluded.size,
                                mtime_ns = excluded.mtime_ns,
                                cache_version = excluded.cache_version,
                                session_id = excluded.session_id,
                                status = excluded.status,
                                last_activity_at = excluded.last_activity_at,
                                updated_at = excluded.updated_at
                            """,
                            metadata_values,
                        )
                    conn.executemany(
                        """
                        INSERT INTO session_publication_state(
                            scope, path, backend, size, mtime_ns, cache_version, published_at
                        )
                        VALUES(?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(scope, path) DO UPDATE SET
                            backend = excluded.backend,
                            size = excluded.size,
                            mtime_ns = excluded.mtime_ns,
                            cache_version = excluded.cache_version,
                            published_at = excluded.published_at
                        """,
                        values,
                    )
                    conn.commit()

                if slot_lock is not None:
                    with slot_lock:
                        _do_mark(connection)
                else:
                    _do_mark(connection)
                try:
                    self._ensure_secured()
                except Exception:
                    self._purge_on_privacy_failure()
                    return
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            return
        except (OSError, subprocess.SubprocessError):
            return

    def load_file_records(self, root: Path) -> list[_SessionFileRecord]:
        if discovery_cache_disabled():
            return []
        connection: sqlite3.Connection | None = None
        try:
            connection, slot_lock = self._acquire_thread_connection()
            query = """
                SELECT path, backend, size, mtime
                FROM session_file_index
                WHERE root = ?
            """
            if slot_lock is not None:
                with slot_lock:
                    rows = connection.execute(query, (str(root),)).fetchall()
            else:
                rows = connection.execute(query, (str(root),)).fetchall()
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            return []
        except (OSError, subprocess.SubprocessError):
            return []
        return [
            _SessionFileRecord(
                backend=str(row["backend"]),
                path=Path(str(row["path"])),
                mtime=float(row["mtime"]),
                size=int(row["size"]),
            )
            for row in rows
        ]

    def upsert_file_records(self, root: Path, records: list[_SessionFileRecord]) -> None:
        if not records or discovery_cache_disabled():
            return
        updated_at = datetime.now(timezone.utc).isoformat()
        values = [
            (str(root), str(record.path), record.backend, record.size, record.mtime, updated_at)
            for record in records
        ]
        connection: sqlite3.Connection | None = None
        try:
            with self._write_lock:
                connection, slot_lock = self._acquire_thread_connection()
                sql = """
                    INSERT INTO session_file_index(root, path, backend, size, mtime, updated_at)
                    VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT(root, path) DO UPDATE SET
                        backend = excluded.backend,
                        size = excluded.size,
                        mtime = excluded.mtime,
                        updated_at = excluded.updated_at
                """
                if slot_lock is not None:
                    with slot_lock:
                        connection.executemany(sql, values)
                        connection.commit()
                else:
                    connection.executemany(sql, values)
                    connection.commit()
                try:
                    self._ensure_secured()
                except Exception:
                    self._purge_on_privacy_failure()
                    return
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            return
        except (OSError, subprocess.SubprocessError):
            return

    def replace_file_records(self, root: Path, records: list[_SessionFileRecord]) -> None:
        if discovery_cache_disabled():
            return
        updated_at = datetime.now(timezone.utc).isoformat()
        values = [
            (str(root), str(record.path), record.backend, record.size, record.mtime, updated_at)
            for record in records
        ]
        connection: sqlite3.Connection | None = None
        try:
            with self._write_lock:
                connection, slot_lock = self._acquire_thread_connection()

                def _do_replace(conn: sqlite3.Connection) -> None:
                    conn.execute("DELETE FROM session_file_index WHERE root = ?", (str(root),))
                    if values:
                        conn.executemany(
                            """
                            INSERT INTO session_file_index(root, path, backend, size, mtime, updated_at)
                            VALUES(?, ?, ?, ?, ?, ?)
                            """,
                            values,
                        )
                    self._prune_unindexed_snapshots(conn)
                    conn.commit()

                if slot_lock is not None:
                    with slot_lock:
                        _do_replace(connection)
                else:
                    _do_replace(connection)
                try:
                    self._ensure_secured()
                except Exception:
                    self._purge_on_privacy_failure()
                    return
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            return
        except (OSError, subprocess.SubprocessError):
            return

    @classmethod
    def _prune_unindexed_snapshots(cls, connection: sqlite3.Connection) -> None:
        placeholders = ", ".join("?" for _ in cls.INDEXED_BACKENDS)
        connection.execute(
            f"""
            DELETE FROM session_snapshot_cache
            WHERE backend IN ({placeholders})
              AND NOT EXISTS (
                SELECT 1 FROM session_file_index
                WHERE session_file_index.path = session_snapshot_cache.path
              )
            """,
            cls.INDEXED_BACKENDS,
        )
        connection.execute(
            f"""
            DELETE FROM session_publication_state
            WHERE backend IN ({placeholders})
              AND NOT EXISTS (
                SELECT 1 FROM session_snapshot_cache
                WHERE session_snapshot_cache.path = session_publication_state.path
              )
            """,
            cls.INDEXED_BACKENDS,
        )
        connection.execute(
            f"""
            DELETE FROM session_snapshot_metadata
            WHERE backend IN ({placeholders})
              AND NOT EXISTS (
                SELECT 1 FROM session_snapshot_cache
                WHERE session_snapshot_cache.path = session_snapshot_metadata.path
              )
            """,
            cls.INDEXED_BACKENDS,
        )

    def delete_file_records(self, root: Path, paths: list[Path]) -> None:
        if not paths or discovery_cache_disabled():
            return
        connection: sqlite3.Connection | None = None
        try:
            with self._write_lock:
                connection, slot_lock = self._acquire_thread_connection()

                def _do_delete(conn: sqlite3.Connection) -> None:
                    conn.executemany(
                        "DELETE FROM session_file_index WHERE root = ? AND path = ?",
                        [(str(root), str(path)) for path in paths],
                    )
                    self._prune_unindexed_snapshots(conn)
                    conn.commit()

                if slot_lock is not None:
                    with slot_lock:
                        _do_delete(connection)
                else:
                    _do_delete(connection)
                try:
                    self._ensure_secured()
                except Exception:
                    self._purge_on_privacy_failure()
                    return
        except sqlite3.Error as error:
            self._handle_sqlite_error(connection, error)
            return
        except (OSError, subprocess.SubprocessError):
            return

    def close(self) -> None:
        self._close_all_connections()

    def reset(self) -> None:
        self._close_all_connections()
        with self._write_lock:
            with self._lock:
                self._initialized = False
                self._acl_secured_paths.clear()
                self._acl_secured_tokens.clear()
                self._acl_backoff_until = 0.0
                self._memory_meta.clear()
                self._memory_publications.clear()
            self._discard_cache_files()


_snapshot_cache: _SnapshotCache | None = None


def _get_snapshot_cache() -> _SnapshotCache:
    global _snapshot_cache
    target_path = _snapshot_cache_path()
    if (
        _snapshot_cache is not None
        and getattr(_snapshot_cache, "_auto_created_for_path", None) is not None
        and _snapshot_cache._auto_created_for_path != target_path
    ):
        _snapshot_cache.close()
        _snapshot_cache = None
    if _snapshot_cache is None:
        _snapshot_cache = _SnapshotCache(target_path, auto_created_for_path=target_path)
    return _snapshot_cache


def reset_discovery_snapshot_cache() -> None:
    global _snapshot_cache
    cache = _snapshot_cache
    if cache is not None:
        cache.reset()
    else:
        db_path = _snapshot_cache_path()
        for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass
    _snapshot_cache = None
    _reset_opencode_discovery_caches()
    try:
        from agenthub_worker.adapters import scanners as _scanners_mod

        clear_fn = getattr(_scanners_mod, "_clear_extended_scanner_caches", None)
        if callable(clear_fn):
            clear_fn()
    except Exception:
        pass


def _is_claude_subagent_path(path: Path) -> bool:
    lower_parts = [part.lower() for part in path.parts]
    return (
        "subagents" in lower_parts
        and path.stem.lower().startswith("agent-")
        and path.suffix.lower() == ".jsonl"
    )


def _claude_subagent_has_markers(path: Path) -> bool:
    if path.with_suffix(".meta.json").is_file():
        return True
    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return b'"isSidechain"' in head or b'"agentId"' in head


def _recent_claude_subagents_for_dir(
    subagents_dir: Path,
    limit: int = MAX_CLAUDE_SUBAGENTS_PER_SESSION,
) -> list[Path]:
    if not subagents_dir.is_dir():
        return []
    candidates: list[tuple[float, str, Path]] = []
    try:
        with os.scandir(subagents_dir) as entries:
            for entry in entries:
                name_lower = entry.name.lower()
                if not (name_lower.startswith("agent-") and name_lower.endswith(".jsonl")):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    stat = entry.stat()
                except OSError:
                    continue
                candidate_path = Path(entry.path)
                if not _claude_subagent_has_markers(candidate_path):
                    continue
                candidates.append((stat.st_mtime, str(candidate_path).lower(), candidate_path))
    except OSError:
        return []
    candidates.sort(reverse=True)
    return [item[2] for item in candidates[:limit]]


class _RecentSessionIndex:
    def __init__(self) -> None:
        self._states: dict[str, _RootScanState] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._states.clear()
            _reset_direct_probe_cursors()

    def recent_files(
        self,
        search_roots: list[Path],
        per_backend_limit: int,
        *,
        only_providers: frozenset[str] | None = None,
    ) -> list[tuple[str, Path]]:
        from agenthub_worker.fs_watcher import filter_roots_for_providers

        core_allowed = (
            frozenset({"codex", "claude", "kimi"})
            if only_providers is None
            else (only_providers & frozenset({"codex", "claude", "kimi"}))
        )
        if not core_allowed:
            return []
        scoped_roots = filter_roots_for_providers(search_roots, core_allowed)
        if not scoped_roots:
            return []

        now = time.time()
        with self._lock:
            candidates: list[_SessionFileRecord] = []
            for root in scoped_roots:
                if not root.exists():
                    continue
                state = self._states.setdefault(str(root), _RootScanState(root=root))
                if not state.records:
                    self._seed_scan(state, now, per_backend_limit, only_providers=only_providers)
                else:
                    self._refresh_known_files(state, only_providers=only_providers)
                    self._probe_new_files(state, per_backend_limit, only_providers=only_providers)
                for record in state.records.values():
                    if only_providers is None or record.backend in only_providers:
                        candidates.append(record)
        candidates.sort(key=lambda item: (item.mtime, str(item.path).lower()), reverse=True)
        selected: list[tuple[str, Path]] = []
        backend_counts: dict[str, int] = {}
        for record in candidates:
            count = backend_counts.get(record.backend, 0)
            if count >= per_backend_limit:
                continue
            selected.append((record.backend, record.path))
            backend_counts[record.backend] = count + 1
        return selected

    def rebuild(self, search_roots: list[Path]) -> dict[str, Any]:
        now = time.time()
        per_backend_limit = _env_int("AGENTHUB_DISCOVERY_MAX_FILES", DEFAULT_DISCOVERY_MAX_FILES)
        backend_counts: dict[str, int] = {}
        total = 0
        with self._lock:
            for root in search_roots:
                if not root.exists():
                    continue
                state = self._states.setdefault(str(root), _RootScanState(root=root))
                self._full_scan(state, now, per_backend_limit)
                for record in state.records.values():
                    backend_counts[record.backend] = backend_counts.get(record.backend, 0) + 1
                    total += 1
        return {
            "roots": len([root for root in search_roots if root.exists()]),
            "files": total,
            "backends": dict(sorted(backend_counts.items())),
        }

    def _full_scan(self, state: _RootScanState, now: float, per_backend_limit: int) -> None:
        records: dict[str, _SessionFileRecord] = {}
        for record in self._iter_root_candidates(state.root, full_scan=True, probe_limit=per_backend_limit):
            records[str(record.path)] = record
        state.records = self._select_recent_records(records.values(), per_backend_limit)
        state.last_full_scan_at = now
        _get_snapshot_cache().replace_file_records(state.root, list(state.records.values()))

    def _seed_scan(
        self,
        state: _RootScanState,
        now: float,
        per_backend_limit: int,
        *,
        only_providers: frozenset[str] | None = None,
    ) -> None:
        state.records = {
            str(record.path): record
            for record in _get_snapshot_cache().load_file_records(state.root)
        }
        self._refresh_known_files(state, only_providers=only_providers)
        self._probe_new_files(state, per_backend_limit, only_providers=only_providers)
        if only_providers is None:
            state.last_full_scan_at = now

    def _refresh_known_files(
        self,
        state: _RootScanState,
        *,
        only_providers: frozenset[str] | None = None,
    ) -> None:
        refreshed: dict[str, _SessionFileRecord] = {}
        changed: list[_SessionFileRecord] = []
        deleted: list[Path] = []
        for key, record in state.records.items():
            if only_providers is not None and record.backend not in only_providers:
                refreshed[key] = record
                continue
            try:
                stat = record.path.stat()
            except OSError:
                deleted.append(record.path)
                continue
            next_record = _SessionFileRecord(
                backend=record.backend,
                path=record.path,
                mtime=stat.st_mtime,
                size=int(stat.st_size),
            )
            refreshed[key] = next_record
            if next_record.mtime != record.mtime or next_record.size != record.size:
                changed.append(next_record)
        state.records = refreshed
        cache = _get_snapshot_cache()
        if changed:
            cache.upsert_file_records(state.root, changed)
        if deleted:
            cache.delete_file_records(state.root, deleted)

    def _probe_new_files(
        self,
        state: _RootScanState,
        per_backend_limit: int,
        *,
        only_providers: frozenset[str] | None = None,
    ) -> None:
        changed: list[_SessionFileRecord] = []
        superseded: list[Path] = []
        for record in self._iter_root_candidates(
            state.root,
            full_scan=False,
            probe_limit=per_backend_limit,
            only_providers=only_providers,
        ):
            key = str(record.path)
            if record.backend == "kimi" and record.path.name.lower() == "wire.jsonl":
                context_path = record.path.parent / "context.jsonl"
                if state.records.pop(str(context_path), None) is not None:
                    superseded.append(context_path)
            if state.records.get(key) == record:
                continue
            state.records[key] = record
            changed.append(record)
        cache = _get_snapshot_cache()
        if changed:
            cache.upsert_file_records(state.root, changed)
        if superseded:
            cache.delete_file_records(state.root, superseded)
        trimmed = self._select_recent_records(state.records.values(), per_backend_limit)
        if trimmed.keys() != state.records.keys():
            state.records = trimmed
            cache.replace_file_records(state.root, list(trimmed.values()))

    @staticmethod
    def _select_recent_records(
        records: Any, per_backend_limit: int
    ) -> dict[str, _SessionFileRecord]:
        selected: dict[str, _SessionFileRecord] = {}
        backend_counts: dict[str, int] = {}
        ordered = sorted(records, key=lambda item: (item.mtime, str(item.path).lower()), reverse=True)
        for record in ordered:
            count = backend_counts.get(record.backend, 0)
            if count >= per_backend_limit:
                continue
            selected[str(record.path)] = record
            backend_counts[record.backend] = count + 1
        return selected

    def _iter_root_candidates(
        self,
        root: Path,
        *,
        full_scan: bool,
        probe_limit: int,
        only_providers: frozenset[str] | None = None,
    ) -> list[_SessionFileRecord]:
        records: list[_SessionFileRecord] = []
        subagent_groups: dict[str, list[_SessionFileRecord]] = {}
        if full_scan:
            iterator = _iter_jsonl_paths(root)
        elif only_providers is None:
            iterator = _probe_recent_jsonl_paths(root, probe_limit)
        else:
            try:
                iterator = _probe_recent_jsonl_paths(root, probe_limit, only_providers=only_providers)
            except TypeError:
                iterator = _probe_recent_jsonl_paths(root, probe_limit)
        for path in iterator:
            lower_parts = [part.lower() for part in path.parts]
            is_subagent = "subagents" in lower_parts
            if is_subagent:
                if only_providers is not None and "claude" not in only_providers:
                    continue
                if not (_is_claude_subagent_path(path) and _claude_subagent_has_markers(path)):
                    continue
            backend = backend_for_session_path(path)
            if is_subagent and not backend:
                backend = "claude"
            if only_providers is not None and backend not in only_providers:
                continue
            if path.name.lower() == "wire.jsonl" and ".kimi" not in lower_parts:
                continue
            if backend == "kimi" and path.name.lower() == "context.jsonl" and (path.parent / "wire.jsonl").exists():
                continue
            if backend not in {"codex", "claude", "kimi", "opencode"}:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            record = _SessionFileRecord(
                backend=backend,
                path=path,
                mtime=stat.st_mtime,
                size=int(stat.st_size),
            )
            if is_subagent:
                subagent_groups.setdefault(str(path.parent), []).append(record)
            else:
                records.append(record)
        for group_records in subagent_groups.values():
            group_records.sort(key=lambda item: (item.mtime, str(item.path).lower()), reverse=True)
            records.extend(group_records[:MAX_CLAUDE_SUBAGENTS_PER_SESSION])
        return records


_recent_session_index = _RecentSessionIndex()


def reset_recent_session_index() -> None:
    _recent_session_index.reset()


def rebuild_recent_session_index(search_roots: list[Path]) -> dict[str, Any]:
    return _recent_session_index.rebuild(search_roots)


def _iter_jsonl_paths(root: Path):
    try:
        walker = os.walk(root)
        for dirpath, dirnames, filenames in walker:
            dirnames[:] = [name for name in dirnames if name.lower() not in DISCOVERY_PRUNED_DIRS]
            for filename in filenames:
                if filename.lower().endswith(".jsonl"):
                    yield Path(dirpath) / filename
    except OSError:
        return


def _codex_runtime_index_paths(root: Path, limit: int) -> list[Path]:
    database_path = root.parent / "state_5.sqlite"
    if not database_path.exists():
        return []
    connection: sqlite3.Connection | None = None
    try:
        uri = database_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(threads)").fetchall()
        }
        if "rollout_path" not in columns:
            return []
        order_column = next(
            (name for name in ("updated_at_ms", "recency_at_ms", "updated_at", "created_at") if name in columns),
            "rollout_path",
        )
        if "source" in columns:
            query = (
                "SELECT rollout_path FROM threads "
                f'ORDER BY CASE WHEN source LIKE \'%subagent%\' THEN 1 ELSE 0 END, "{order_column}" DESC LIMIT ?'
            )
        else:
            query = f'SELECT rollout_path FROM threads ORDER BY "{order_column}" DESC LIMIT ?'
        rows = connection.execute(query, (limit,)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        if connection is not None:
            connection.close()
    results: list[Path] = []
    for row in rows:
        path = Path(str(row[0] or ""))
        if path.is_file() and path.suffix.lower() == ".jsonl":
            results.append(path)
    return results


def _probe_entry_budget(limit: int) -> int:
    return max(64, limit * 4)


@dataclass
class _DirectProbeCursor:
    iterator: Any | None
    last_used: float
    pending: list[tuple[float, str, Path]] = field(default_factory=list)


@dataclass
class _KimiProbeCursor:
    registry_signature: tuple[int, int] | None = None
    registry_offset: int = 0
    workdir_iterator: Any | None = None
    session_iterator: Any | None = None
    last_used: float = 0.0


_direct_probe_iterators: dict[str, _DirectProbeCursor] = {}
_kimi_probe_cursors: dict[str, _KimiProbeCursor] = {}
_direct_probe_lock = threading.Lock()


def _close_probe_iterator(iterator: Any | None) -> None:
    if iterator is None:
        return
    try:
        iterator.close()
    except OSError:
        pass


def _evict_idle_probe_cursors(now: float) -> None:
    cutoff = now - DEFAULT_DISCOVERY_CURSOR_TTL_SECONDS
    for key, cursor in list(_direct_probe_iterators.items()):
        if cursor.last_used >= cutoff:
            continue
        _close_probe_iterator(cursor.iterator)
        _direct_probe_iterators.pop(key, None)
    for key, cursor in list(_kimi_probe_cursors.items()):
        if cursor.last_used >= cutoff:
            continue
        _close_probe_iterator(cursor.session_iterator)
        _close_probe_iterator(cursor.workdir_iterator)
        _kimi_probe_cursors.pop(key, None)


def _reset_direct_probe_cursors() -> None:
    with _direct_probe_lock:
        for cursor in _direct_probe_iterators.values():
            _close_probe_iterator(cursor.iterator)
        _direct_probe_iterators.clear()
        for cursor in _kimi_probe_cursors.values():
            _close_probe_iterator(cursor.session_iterator)
            _close_probe_iterator(cursor.workdir_iterator)
        _kimi_probe_cursors.clear()


def _bounded_direct_jsonl_paths(root: Path, limit: int) -> list[Path]:
    if limit <= 0:
        return []
    key = str(root)
    now = time.time()
    with _direct_probe_lock:
        _evict_idle_probe_cursors(now)
        cursor = _direct_probe_iterators.get(key)
        if cursor is None:
            try:
                entries = os.scandir(root)
            except OSError:
                return []
            cursor = _DirectProbeCursor(iterator=entries, last_used=now)
            _direct_probe_iterators[key] = cursor
        cursor.last_used = now
        candidates = list(cursor.pending)
        cursor.pending.clear()
        if len(candidates) < limit and cursor.iterator is not None:
            for _ in range(_probe_entry_budget(limit)):
                try:
                    entry = next(cursor.iterator)
                except StopIteration:
                    _close_probe_iterator(cursor.iterator)
                    cursor.iterator = None
                    break
                except OSError:
                    _close_probe_iterator(cursor.iterator)
                    cursor.iterator = None
                    break
                try:
                    if not entry.is_file() or not entry.name.lower().endswith(".jsonl"):
                        continue
                    stat = entry.stat()
                except OSError:
                    continue
                path = Path(entry.path)
                candidates.append((stat.st_mtime, str(path).lower(), path))
        candidates.sort(reverse=True)
        selected = candidates[:limit]
        cursor.pending.extend(candidates[limit:])
        if cursor.iterator is None and not cursor.pending:
            _direct_probe_iterators.pop(key, None)
    return [path for _, _, path in selected]


def _provider_home(root: Path, marker: str) -> Path | None:
    for candidate in (root, *root.parents):
        if candidate.name.lower() == marker:
            return candidate
    return None


def _probe_codex_recent_paths(root: Path, limit: int) -> list[Path]:
    results: list[Path] = []
    seen: set[str] = set()

    def append(path: Path) -> None:
        key = str(path)
        if key in seen or not path.is_file():
            return
        seen.add(key)
        results.append(path)

    for path in _codex_runtime_index_paths(root, limit):
        append(path)
    if len(results) >= limit:
        return results[:limit]
    for path in _bounded_direct_jsonl_paths(root, limit - len(results)):
        append(path)
    if len(results) >= limit:
        return results[:limit]
    today = datetime.now()
    for days_back in range(0, 14):
        if len(results) >= limit:
            break
        stamp = today - timedelta(days=days_back)
        day_dir = root / stamp.strftime("%Y") / stamp.strftime("%m") / stamp.strftime("%d")
        if not day_dir.exists():
            continue
        for entry in _bounded_direct_jsonl_paths(day_dir, limit - len(results)):
            append(entry)
    return results[:limit]


def _claude_project_bucket(project: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", project)


def _probe_claude_recent_paths(root: Path, limit: int) -> list[Path]:
    results: list[Path] = []
    seen_paths: set[str] = set()

    def append(path: Path) -> None:
        key = str(path)
        if key in seen_paths or not path.is_file():
            return
        seen_paths.add(key)
        results.append(path)

    def append_primary_and_subagents(primary_path: Path) -> None:
        append(primary_path)
        sub_dir = primary_path.with_suffix("") / "subagents"
        for sub_path in _recent_claude_subagents_for_dir(sub_dir, MAX_CLAUDE_SUBAGENTS_PER_SESSION):
            append(sub_path)

    claude_home = _provider_home(root, ".claude")
    projects_root = claude_home / "projects" if claude_home is not None and root == claude_home else root
    if claude_home is not None and root == claude_home / "projects":
        projects_root = root
    history_path = claude_home / "history.jsonl" if claude_home is not None else root.parent / "history.jsonl"
    if history_path.exists() and root == (claude_home / "projects" if claude_home is not None else root):
        seen_sessions: set[str] = set()
        for row in reversed(_bounded_jsonl_rows(history_path)):
            session_id = str(row.get("sessionId") or row.get("session_id") or "").strip()
            project = str(row.get("project") or row.get("cwd") or "").strip()
            if not session_id or not project or session_id in seen_sessions:
                continue
            seen_sessions.add(session_id)
            append_primary_and_subagents(projects_root / _claude_project_bucket(project) / f"{session_id}.jsonl")
            if len(results) >= limit:
                break
    if len(results) < limit:
        for candidate in _bounded_direct_jsonl_paths(root, limit):
            append_primary_and_subagents(candidate)
            if len(results) >= limit:
                break
    if len(results) < limit:
        # Also inspect bucket subdirectories (e.g. `.claude/projects/<bucket>/*.jsonl` and `<session>/subagents`)
        # when history.jsonl is absent or partial.
        if not history_path.exists():
            try:
                subdirs = [Path(entry.path) for entry in os.scandir(root) if entry.is_dir()]
            except OSError:
                subdirs = []
            for subdir in subdirs[:32]:
                if subdir.name.lower() == "subagents":
                    for sub_path in _recent_claude_subagents_for_dir(subdir, MAX_CLAUDE_SUBAGENTS_PER_SESSION):
                        append(sub_path)
                    continue
                if (subdir / "subagents").is_dir():
                    for sub_path in _recent_claude_subagents_for_dir(
                        subdir / "subagents", MAX_CLAUDE_SUBAGENTS_PER_SESSION
                    ):
                        append(sub_path)
                for candidate in _bounded_direct_jsonl_paths(subdir, limit):
                    append_primary_and_subagents(candidate)
                if len(results) >= limit:
                    break
    return results[: max(limit, len(results))] if len(results) <= limit * 2 else results[: limit * 2]


def _probe_kimi_recent_paths(root: Path, limit: int) -> list[Path]:
    kimi_home = _provider_home(root, ".kimi")
    sessions_root = kimi_home / "sessions" if kimi_home is not None else root
    registry_path = kimi_home / "kimi.json" if kimi_home is not None else root.parent / "kimi.json"
    try:
        registry_stat = registry_path.stat()
        registry_signature = (
            int(getattr(registry_stat, "st_mtime_ns", int(registry_stat.st_mtime * 1_000_000_000))),
            int(registry_stat.st_size),
        )
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        registry_signature = None
        registry = {}
    work_dirs = registry.get("work_dirs") if isinstance(registry, dict) else []
    if not isinstance(work_dirs, list):
        work_dirs = []
    results: list[Path] = []
    seen: set[str] = set()

    def append_session(session_dir: Path) -> None:
        wire_path = session_dir / "wire.jsonl"
        context_path = session_dir / "context.jsonl"
        candidate = wire_path if wire_path.is_file() else context_path
        if not candidate.is_file() or str(candidate) in seen:
            return
        seen.add(str(candidate))
        results.append(candidate)

    key = str(sessions_root)
    now = time.time()
    with _direct_probe_lock:
        _evict_idle_probe_cursors(now)
        cursor = _kimi_probe_cursors.setdefault(key, _KimiProbeCursor())
        cursor.last_used = now
        if cursor.registry_signature != registry_signature:
            cursor.registry_signature = registry_signature
            cursor.registry_offset = 0

        registry_budget = min(_probe_entry_budget(limit), len(work_dirs))
        if work_dirs:
            start = cursor.registry_offset % len(work_dirs)
            for offset in range(registry_budget):
                item = work_dirs[(start + offset) % len(work_dirs)]
                if not isinstance(item, dict):
                    continue
                raw_path = str(item.get("path") or "").strip()
                session_id = str(item.get("last_session_id") or "").strip()
                if not raw_path or not session_id:
                    continue
                workdir_hash = hashlib.md5(raw_path.encode()).hexdigest()
                append_session(sessions_root / workdir_hash / session_id)
            cursor.registry_offset = (start + registry_budget) % len(work_dirs)

        remaining_budget = _probe_entry_budget(limit)
        while remaining_budget > 0:
            if cursor.session_iterator is not None:
                try:
                    session_entry = next(cursor.session_iterator)
                except StopIteration:
                    _close_probe_iterator(cursor.session_iterator)
                    cursor.session_iterator = None
                    continue
                except OSError:
                    _close_probe_iterator(cursor.session_iterator)
                    cursor.session_iterator = None
                    continue
                remaining_budget -= 1
                try:
                    if session_entry.is_dir():
                        append_session(Path(session_entry.path))
                except OSError:
                    continue
                continue

            if cursor.workdir_iterator is None:
                try:
                    cursor.workdir_iterator = os.scandir(sessions_root)
                except OSError:
                    break
            try:
                workdir_entry = next(cursor.workdir_iterator)
            except StopIteration:
                _close_probe_iterator(cursor.workdir_iterator)
                cursor.workdir_iterator = None
                break
            except OSError:
                _close_probe_iterator(cursor.workdir_iterator)
                cursor.workdir_iterator = None
                break
            remaining_budget -= 1
            try:
                if workdir_entry.is_dir():
                    cursor.session_iterator = os.scandir(workdir_entry.path)
            except OSError:
                cursor.session_iterator = None
    return results


def _probe_recent_jsonl_paths(
    root: Path,
    limit: int,
    *,
    only_providers: frozenset[str] | None = None,
):
    backend = backend_for_session_path(root)
    if backend == "codex":
        if only_providers is None or "codex" in only_providers:
            yield from _probe_codex_recent_paths(root, limit)
        return
    if backend == "claude":
        if only_providers is None or "claude" in only_providers:
            yield from _probe_claude_recent_paths(root, limit)
        return
    if backend == "kimi":
        if only_providers is None or "kimi" in only_providers:
            yield from _probe_kimi_recent_paths(root, limit)
        return
    seen: set[str] = set()

    def emit(paths: list[Path]):
        for path in paths:
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            yield path

    direct_counts: dict[str, int] = {}
    direct_limit = limit * 4
    for path in _bounded_direct_jsonl_paths(root, direct_limit):
        backend = backend_for_session_path(path)
        if only_providers is not None and backend not in only_providers:
            continue
        count = direct_counts.get(backend, 0)
        if count >= limit:
            continue
        direct_counts[backend] = count + 1
        yield from emit([path])
    known_roots = (
        ("codex", root / ".codex" / "sessions", _probe_codex_recent_paths),
        ("claude", root / ".claude" / "projects", _probe_claude_recent_paths),
        ("kimi", root / ".kimi" / "sessions", _probe_kimi_recent_paths),
    )
    for provider_name, provider_root, probe in known_roots:
        if only_providers is not None and provider_name not in only_providers:
            continue
        if not provider_root.exists():
            continue
        yield from emit(probe(provider_root, limit))


def backend_for_session_path(path: Path) -> str:
    lower_parts = [part.lower() for part in path.parts]
    lower_name = path.name.lower()
    if "codex" in lower_name or ".codex" in lower_parts:
        return "codex"
    if "claude" in lower_name or ".claude" in lower_parts:
        return "claude"
    if "kimi" in lower_name or ".kimi" in lower_parts:
        return "kimi"
    if "opencode" in lower_name or ".opencode" in lower_parts:
        return "opencode"
    return ""


def recent_session_files(
    search_roots: list[Path],
    max_files: int | None = None,
    *,
    only_providers: set[str] | frozenset[str] | None = None,
) -> list[tuple[str, Path]]:
    from agenthub_worker.fs_watcher import normalize_only_providers

    per_backend_limit = max_files or _env_int("AGENTHUB_DISCOVERY_MAX_FILES", DEFAULT_DISCOVERY_MAX_FILES)
    return _recent_session_index.recent_files(
        search_roots,
        per_backend_limit,
        only_providers=normalize_only_providers(only_providers),
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                rows.append(value)
    return rows


def _parse_jsonl_lines(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _complete_head_text(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    if not text:
        return ""
    if text.endswith("\n"):
        return text
    return text.rsplit("\n", 1)[0] if "\n" in text else ""


def _complete_tail_text(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    if not text:
        return ""
    if text.startswith("\n"):
        return text.lstrip("\n")
    if "\n" in text:
        return text.split("\n", 1)[1]
    return ""


def _bounded_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    head_bytes = _env_int("AGENTHUB_DISCOVERY_HEAD_BYTES", DEFAULT_DISCOVERY_HEAD_BYTES)
    tail_bytes = _env_int("AGENTHUB_DISCOVERY_TAIL_BYTES", DEFAULT_DISCOVERY_TAIL_BYTES)
    stat = path.stat()
    if stat.st_size <= head_bytes + tail_bytes:
        return _read_jsonl(path)

    with path.open("rb") as handle:
        head = handle.read(head_bytes)
        handle.seek(max(0, stat.st_size - tail_bytes))
        tail = handle.read(tail_bytes)
    return _parse_jsonl_lines(_complete_head_text(head) + "\n" + _complete_tail_text(tail))


def _cached_session_snapshot(
    path: Path,
    backend: str,
    parser: Any,
    stat: Any | None = None,
) -> SessionSnapshot:
    stat = stat or (_publication_source(backend, path)[1] if backend in {"codex", "claude"} else path.stat())
    cached = _get_snapshot_cache().load(path, backend, stat)
    if cached is not None and not _cached_running_status_is_stale(cached):
        return cached
    snapshot = parser(path, stat)
    _get_snapshot_cache().store(path, backend, stat, snapshot)
    return snapshot


def _cached_running_status_is_stale(snapshot: SessionSnapshot) -> bool:
    if snapshot.status != "running" or snapshot.last_activity_at is None:
        return False
    last_activity_at = snapshot.last_activity_at
    if last_activity_at.tzinfo is not None:
        now = datetime.now(timezone.utc)
    else:
        now = datetime.now().replace(tzinfo=None)
    stale_seconds = _env_int(
        "AGENTHUB_DISCOVERY_RUNNING_STALE_SECONDS",
        DEFAULT_RUNNING_STALE_SECONDS,
    )
    return last_activity_at < now - timedelta(seconds=stale_seconds)


def _stored_running_status_is_stale(last_activity_at: Any) -> bool:
    if not last_activity_at:
        return True
    try:
        parsed = datetime.fromisoformat(str(last_activity_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    if parsed.tzinfo is not None:
        now = datetime.now(timezone.utc)
    else:
        now = datetime.now().replace(tzinfo=None)
    stale_seconds = _env_int(
        "AGENTHUB_DISCOVERY_RUNNING_STALE_SECONDS",
        DEFAULT_RUNNING_STALE_SECONDS,
    )
    return parsed < now - timedelta(seconds=stale_seconds)


def _publication_row_needs_reconcile(
    marker: dict[str, Any],
    row: sqlite3.Row | None,
    reconcile_seconds: int,
) -> bool:
    if row is None or row["published_at"] is None:
        return True
    if (
        int(row["published_size"]) != int(marker["size"])
        or int(row["published_mtime_ns"]) != int(marker["mtime_ns"])
        or int(row["published_cache_version"]) != int(marker["cache_version"])
    ):
        return True
    if str(row["status"] or "") == "running" and _stored_running_status_is_stale(row["last_activity_at"]):
        return True
    try:
        published_at = datetime.fromisoformat(str(row["published_at"]).replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        if published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=timezone.utc)
        jitter_window = max(1, reconcile_seconds // 5)
        seed = f"{marker['scope']}|{marker['path']}".encode("utf-8")
        jitter_seconds = int.from_bytes(hashlib.sha256(seed).digest()[:4], "big") % jitter_window
        return published_at < now - timedelta(seconds=reconcile_seconds + jitter_seconds)
    except (TypeError, ValueError):
        return True


def _combined_cache_stat(paths: list[Path]) -> _CacheStat:
    digest = hashlib.sha256()
    total_size = 0
    latest_mtime = 0.0
    for path in sorted((path for path in paths if path.exists()), key=lambda item: str(item).lower()):
        stat = path.stat()
        total_size += int(stat.st_size)
        latest_mtime = max(latest_mtime, stat.st_mtime)
        digest.update(str(path).encode("utf-8", errors="surrogatepass"))
        digest.update(str(int(stat.st_size)).encode())
        digest.update(str(int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000)))).encode())
    signature = int.from_bytes(digest.digest()[:8], "big") & ((1 << 63) - 1)
    return _CacheStat(st_size=total_size, st_mtime=latest_mtime, st_mtime_ns=signature)


def _sqlite_wal_stat(db_path: Path) -> _CacheStat:
    """Fold `(db, -wal, -shm)` `(mtime_ns, size)` plus WAL/SHM commit headers into a `_CacheStat`."""
    digest = hashlib.sha256()
    total_size = 0
    latest_mtime = 0.0
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    for candidate, header_bytes in ((db_path, 0), (wal_path, 32), (shm_path, 136)):
        try:
            st = candidate.stat()
        except OSError:
            digest.update(f"missing:{candidate.name}|".encode("utf-8", errors="surrogatepass"))
            continue
        size = int(st.st_size)
        mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
        total_size += size
        latest_mtime = max(latest_mtime, st.st_mtime)
        digest.update(f"{candidate.name}:{size}:{mtime_ns}|".encode("utf-8", errors="surrogatepass"))
        if header_bytes > 0 and size > 0:
            try:
                with candidate.open("rb") as fh:
                    digest.update(fh.read(header_bytes))
            except OSError:
                pass
    signature = int.from_bytes(digest.digest()[:8], "big") & ((1 << 63) - 1)
    return _CacheStat(st_size=total_size, st_mtime=latest_mtime, st_mtime_ns=signature)


def publication_marker_from_stat(backend: str, cache_path: Path, stat: Any) -> dict[str, Any]:
    scope = os.getenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "").strip()
    return {
        "scope": scope,
        "path": str(cache_path),
        "backend": backend,
        "size": int(stat.st_size),
        "mtime_ns": int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
        "cache_version": DISCOVERY_CACHE_VERSION,
    }


def filter_publication_markers(markers: list[dict[str, Any]]) -> set[int]:
    """Return `id(marker)` set for markers that require publication or lack a scope."""
    if not markers:
        return set()
    scoped_markers = [m for m in markers if m.get("scope")]
    if not scoped_markers:
        return {id(m) for m in markers}
    reconcile_seconds = _env_int(
        "AGENTHUB_DISCOVERY_PUBLICATION_RECONCILE_SECONDS",
        DEFAULT_DISCOVERY_PUBLICATION_RECONCILE_SECONDS,
    )
    candidates = _get_snapshot_cache().publication_candidates(scoped_markers, reconcile_seconds)
    candidate_ids = {id(m) for m in candidates}
    return {id(m) for m in markers if not m.get("scope") or id(m) in candidate_ids}


def _publication_source(backend: str, path: Path) -> tuple[Path, Any]:
    if backend in {"codex", "claude"}:
        if backend == "claude" and _is_claude_subagent_path(path):
            meta_sidecar = path.with_suffix(".meta.json")
            if meta_sidecar.is_file():
                return path, _combined_cache_stat([path, meta_sidecar])
            return path, path.stat()
        stat = path.stat()
        session_id = _codex_session_id_from_path(path) if backend == "codex" else path.stem
        title, source = native_session_title(path, backend, session_id)
        if not title:
            return path, stat
        # Only this session's saved name affects its cache/publication marker.
        # Unrelated DB writes must not force all transcripts to be reparsed.
        marker = f"{stat.st_mtime_ns}|{title}|{source}".encode("utf-8")
        signature = int.from_bytes(hashlib.sha256(marker).digest()[:8], "big") & ((1 << 63) - 1)
        return path, _CacheStat(st_size=stat.st_size, st_mtime=stat.st_mtime, st_mtime_ns=signature)
    if backend != "kimi":
        return path, path.stat()
    session_dir = path if path.is_dir() else path.parent
    kimi_root = _kimi_root_for_session(session_dir)
    related_paths = [
        session_dir / "wire.jsonl",
        session_dir / "context.jsonl",
        session_dir / "state.json",
    ]
    if kimi_root is not None:
        related_paths.append(kimi_root / "kimi.json")
    cache_path = next((candidate for candidate in related_paths[:2] if candidate.exists()), session_dir)
    return cache_path, _combined_cache_stat(related_paths)


def session_file_needs_publication(backend: str, path: Path) -> bool:
    try:
        marker = session_publication_marker(backend, path)
    except OSError:
        return True
    return publication_marker_needs_publication(marker)


def session_publication_marker(backend: str, path: Path) -> dict[str, Any]:
    scope = os.getenv("AGENTHUB_DISCOVERY_PUBLICATION_SCOPE", "").strip()
    cache_path, stat = _publication_source(backend, path)
    return {
        "scope": scope,
        "path": str(cache_path),
        "backend": backend,
        "size": int(stat.st_size),
        "mtime_ns": int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
        "cache_version": DISCOVERY_CACHE_VERSION,
    }


def publication_marker_needs_publication(marker: dict[str, Any]) -> bool:
    scope = str(marker.get("scope") or "")
    if not scope:
        return True
    reconcile_seconds = _env_int(
        "AGENTHUB_DISCOVERY_PUBLICATION_RECONCILE_SECONDS",
        DEFAULT_DISCOVERY_PUBLICATION_RECONCILE_SECONDS,
    )
    stat = _CacheStat(
        st_size=int(marker["size"]),
        st_mtime=0.0,
        st_mtime_ns=int(marker["mtime_ns"]),
    )
    return _get_snapshot_cache().needs_publication(
        Path(str(marker["path"])),
        str(marker["backend"]),
        stat,
        scope,
        reconcile_seconds,
    )


def session_publication_candidates(
    session_files: list[tuple[str, Path]],
) -> list[tuple[str, Path, dict[str, Any]]]:
    prepared: list[tuple[str, Path, dict[str, Any]]] = []
    for backend, path in session_files:
        if backend == "opencode":
            continue
        try:
            marker = session_publication_marker(backend, path)
        except OSError:
            continue
        prepared.append((backend, path, marker))
    scoped_markers = [marker for _backend, _path, marker in prepared if marker.get("scope")]
    if not scoped_markers:
        return prepared
    reconcile_seconds = _env_int(
        "AGENTHUB_DISCOVERY_PUBLICATION_RECONCILE_SECONDS",
        DEFAULT_DISCOVERY_PUBLICATION_RECONCILE_SECONDS,
    )
    candidates = _get_snapshot_cache().publication_candidates(scoped_markers, reconcile_seconds)
    candidate_ids = {id(marker) for marker in candidates}
    return [
        (backend, path, marker)
        for backend, path, marker in prepared
        if not marker.get("scope") or id(marker) in candidate_ids
    ]


def attach_session_publication_marker(
    session: dict[str, Any],
    backend: str,
    path: Path,
    *,
    marker: dict[str, Any] | None = None,
) -> None:
    marker = marker or session_publication_marker(backend, path)
    if not marker.get("scope"):
        return
    session["_agenthub_publication"] = marker


def mark_session_publications(sessions: list[dict[str, Any]]) -> None:
    markers: list[dict[str, Any]] = []
    for session in sessions:
        if not isinstance(session, dict):
            continue
        source_marker = session.get("_agenthub_publication")
        if not isinstance(source_marker, dict):
            continue
        marker = dict(source_marker)
        last_activity_at = session.get("last_activity_at")
        if hasattr(last_activity_at, "isoformat"):
            last_activity_at = last_activity_at.isoformat()
        marker.update(
            {
                "session_id": session.get("session_id"),
                "status": session.get("status") or "ready",
                "last_activity_at": last_activity_at,
            }
        )
        markers.append(marker)
    _get_snapshot_cache().mark_publications(markers)


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in {"text", "output_text", "input_text"} and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif item.get("type") == "tool_use":
                    parts.append(f"[tool_use] {item.get('name') or item.get('content') or ''}".strip())
                elif item.get("type") == "tool_result":
                    parts.append(f"[tool_result] {_text_from_content(item.get('content'))}".strip())
                elif isinstance(item.get("content"), (str, list, dict)):
                    parts.append(_text_from_content(item["content"]))
        return "\n".join(part for part in parts if part)
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        parts: list[str] = []
        for key in ("message", "output", "stdout", "stderr", "description", "error"):
            if isinstance(content.get(key), (str, list, dict)):
                parts.append(_text_from_content(content[key]))
        if isinstance(content.get("display"), list):
            parts.append(_text_from_content(content["display"]))
        if parts:
            return "\n".join(part for part in parts if part)
        if isinstance(content.get("content"), (str, list, dict)):
            return _text_from_content(content["content"])
    return ""


def _timestamp(value: Any, fallback: datetime) -> datetime:
    if isinstance(value, (int, float)):
        # Kimi wire timestamps are seconds; JS-style timestamps are milliseconds.
        seconds = value / 1000 if value > 10_000_000_000 else value
        return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(tzinfo=None)
    if isinstance(value, str):
        normalized = value.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
            return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            return fallback
    return fallback


def _compact(value: str, limit: int = 140) -> str:
    compacted = " ".join(value.split())
    return f"{compacted[: limit - 3]}..." if len(compacted) > limit else compacted


def _clean_claude_display_text(value: str) -> str:
    lines: list[str] = []
    for raw_line in value.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if any(tag in lower for tag in CLAUDE_LOCAL_COMMAND_TAGS):
            continue
        if lower.startswith("[tool_use]"):
            continue
        lines.append(raw_line)
    return "\n".join(lines).strip()


def _claude_tool_input_text(value: Any) -> str:
    if isinstance(value, dict):
        ordered_parts: list[str] = []
        for key in ("subject", "description", "activeForm", "command", "file_path", "path", "taskId", "status"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                ordered_parts.append(f"{key}: {candidate.strip()}")
        for key, candidate in value.items():
            if key in {"subject", "description", "activeForm", "command", "file_path", "path", "taskId", "status"}:
                continue
            if isinstance(candidate, (str, int, float, bool)) and str(candidate).strip():
                ordered_parts.append(f"{key}: {candidate}")
        return "\n".join(ordered_parts)
    return _text_from_content(value)


def _claude_tool_call_text(item: dict[str, Any]) -> str:
    tool_name = str(item.get("name") or "tool").strip() or "tool"
    detail = _claude_tool_input_text(item.get("input"))
    return f"调用工具: {tool_name}" if not detail else f"调用工具: {tool_name}\n{detail[:2000]}"


def _is_sensitive_discovery_file(raw_path: str) -> bool:
    normalized = str(raw_path or "").strip().replace("\\", "/")
    if not normalized:
        return False
    file_path = Path(normalized)
    name = file_path.name.casefold()
    suffix = file_path.suffix.casefold()
    return (
        name in DISCOVERY_SENSITIVE_FILE_NAMES
        or name.startswith(".env.")
        or name.endswith(".env")
        or suffix in DISCOVERY_SENSITIVE_FILE_SUFFIXES
    )


def discover_all_local_sessions_enabled() -> bool:
    return os.environ.get("AGENTHUB_DISCOVER_ALL_LOCAL_SESSIONS", "").strip().lower() in {"1", "true", "yes"}


def session_within_workspace_roots(
    workspace_root: str | None,
    workspace_roots: list[Path] | tuple[Path, ...] | None,
) -> bool:
    if not workspace_roots or discover_all_local_sessions_enabled():
        return True
    return is_workspace_within_roots(workspace_root, workspace_roots)


def filter_sessions_by_workspace_roots(
    sessions: list[dict[str, Any]],
    workspace_roots: list[Path] | tuple[Path, ...] | None,
) -> list[dict[str, Any]]:
    if not workspace_roots or discover_all_local_sessions_enabled():
        return list(sessions)
    return [
        session
        for session in sessions
        if isinstance(session, dict)
        and session_within_workspace_roots(str(session.get("workspace_root") or ""), workspace_roots)
    ]


def _should_hide_claude_tool_call(item: dict[str, Any]) -> bool:
    return str(item.get("name") or "").strip().lower() == "agent"


def _claude_tool_result_text(item: dict[str, Any], row: dict[str, Any]) -> str:
    detail = _clean_claude_display_text(_text_from_content(item.get("content")))
    result = row.get("toolUseResult")
    if isinstance(result, dict):
        if isinstance(result.get("task"), dict):
            task = result["task"]
            task_id = str(task.get("id") or "").strip()
            subject = str(task.get("subject") or "").strip()
            task_line = " ".join(part for part in (f"#{task_id}" if task_id else "", subject) if part).strip()
            if task_line:
                detail = task_line if not detail else f"{detail}\n{task_line}"
        elif isinstance(result.get("file"), dict):
            file_info = result["file"]
            file_path = str(file_info.get("filePath") or "").strip()
            if file_path and _is_sensitive_discovery_file(file_path):
                detail = f"file: {file_path}\n[REDACTED sensitive file content]"
            else:
                file_content = _text_from_content(file_info.get("content"))
                file_parts = [part for part in (f"file: {file_path}" if file_path else "", file_content) if part]
                if file_parts:
                    joined = "\n".join(file_parts)
                    detail = joined if not detail else f"{detail}\n{joined}"
        elif any(isinstance(result.get(key), str) and str(result.get(key)).strip() for key in ("stdout", "stderr")):
            stdout = str(result.get("stdout") or "").strip()
            stderr = str(result.get("stderr") or "").strip()
            output_parts = []
            if stdout:
                output_parts.append(stdout)
            if stderr:
                output_parts.append(f"stderr:\n{stderr}")
            if output_parts:
                joined = "\n".join(output_parts)
                detail = joined if not detail else f"{detail}\n{joined}"
        elif result.get("success") is not None:
            success = "success" if result.get("success") else "failed"
            task_id = str(result.get("taskId") or "").strip()
            updated_fields = result.get("updatedFields")
            status_change = result.get("statusChange")
            parts = [f"success: {success}"]
            if task_id:
                parts.append(f"taskId: {task_id}")
            if isinstance(updated_fields, list) and updated_fields:
                parts.append(f"updatedFields: {', '.join(str(field) for field in updated_fields)}")
            if isinstance(status_change, dict):
                before = str(status_change.get("from") or "").strip()
                after = str(status_change.get("to") or "").strip()
                if before or after:
                    parts.append(f"status: {before or '?'} -> {after or '?'}")
            joined = "\n".join(parts)
            detail = joined if not detail else f"{detail}\n{joined}"
    elif isinstance(result, str) and result.strip():
        detail = result.strip() if not detail else f"{detail}\n{result.strip()}"
    return "工具结果:" if not detail else f"工具结果:\n{detail[:4000]}"


def _is_uuidish(value: str) -> bool:
    stripped = value.lower().replace("rollout-", "")
    return sum(ch.isdigit() or ch in "abcdef-" for ch in stripped) >= max(12, int(len(stripped) * 0.65))


def _title_from_text(value: str, fallback: str) -> str:
    compacted = _compact(value, 42)
    normalized = compacted.strip().lower()
    if not compacted or _is_uuidish(compacted) or normalized in GENERIC_TITLES or normalized in ACK_TITLES:
        return fallback
    return compacted


def _title_source(messages: list[dict[str, Any]]) -> str:
    for item in messages:
        if item["role"] == "user" and item["text"]:
            return str(item["text"])
    for item in messages:
        if item["role"] in {"assistant", "user"} and item["text"]:
            return str(item["text"])
    return ""


def _fallback_title(workspace_root: str, backend: str, mtime: datetime) -> str:
    project = project_name_from_root(workspace_root)
    stamp = mtime.strftime("%m-%d %H:%M")
    return f"{project} · {backend} · {stamp}"


def _activity_summary(status: str, preview: str, action: str | None = None) -> str:
    clean = _compact(preview, 120)
    if status == "running":
        return f"正在执行：{_compact(action or clean or '继续处理中', 110)}"
    if status == "needs_reply":
        return f"等你回复：{clean or '需要你接一下'}"
    if status == "failed":
        return f"出现异常：{clean or '需要排查'}"
    return f"最近上下文：{clean}" if clean else "当前空闲"


def _codex_session_id_from_path(path: Path) -> str:
    match = CODEX_ROLLOUT_SESSION_RE.match(path.stem)
    if match:
        return match.group(1)
    return path.stem


def _infer_claude_workspace_root_from_path(path: Path) -> str:
    return infer_claude_workspace_root_from_runtime_ref(str(path))


def _is_fresh_action(last_message: dict[str, Any] | None, last_activity_at: datetime) -> bool:
    if not last_message or last_message.get("kind") != "action":
        return False
    stale_seconds = _env_int("AGENTHUB_DISCOVERY_RUNNING_STALE_SECONDS", DEFAULT_RUNNING_STALE_SECONDS)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return last_activity_at >= now - timedelta(seconds=stale_seconds)


def _session_status_from_messages(
    last_message: dict[str, Any] | None,
    last_conversation: dict[str, Any] | None,
    last_activity_at: datetime,
) -> str:
    if _is_fresh_action(last_message, last_activity_at):
        return "running"
    if (last_conversation and last_conversation.get("role") == "assistant") or (
        last_message and last_message.get("role") == "assistant"
    ):
        return "needs_reply"
    return "ready"


def _dedupe_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in messages:
        created_at = item.get("created_at")
        timestamp = created_at.isoformat() if isinstance(created_at, datetime) else str(created_at or "")
        key = (
            str(item.get("role") or ""),
            str(item.get("kind") or ""),
            str(item.get("text") or "").strip(),
            timestamp,
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _timeline_item_type(message: dict[str, Any]) -> str:
    kind = str(message.get("kind") or "")
    role = str(message.get("role") or "")
    if kind in {"user_message", "user"} or role == "user":
        return "user_message"
    if kind in {"assistant_message", "assistant"} or role == "assistant":
        return "assistant_message"
    if "error" in kind:
        return "error"
    if kind in {"reasoning", "todo", "compaction"}:
        return kind
    return "tool_call"


def _timeline_from_messages(messages: list[dict[str, Any]]) -> list[AgentTimelineItem]:
    items: list[AgentTimelineItem] = []
    for index, message in enumerate(messages, start=1):
        text = str(message.get("text") or "").strip()
        if not text:
            continue
        created_at = message.get("created_at")
        items.append(
            AgentTimelineItem(
                seq=index,
                item_type=_timeline_item_type(message),  # type: ignore[arg-type]
                role=str(message.get("role") or "system"),
                text=text,
                tool_call_id=str(message.get("tool_call_id") or "") or None,
                tool_name=str(message.get("tool_name") or "") or None,
                status="completed",
                payload=dict(message.get("payload") or {}, kind=message.get("kind")),
                created_at=created_at if isinstance(created_at, datetime) else None,
            )
        )
    return items


def _snapshot(
    *,
    session_id: str,
    backend: str,
    workspace_root: str,
    runtime_session_ref: str,
    messages: list[dict[str, Any]],
    fallback_mtime: datetime,
    metadata: dict[str, Any],
    controls: dict[str, Any] | None = None,
    session_role: str = "primary",
    parent_session_id: str | None = None,
    subagent_role: str | None = None,
) -> SessionSnapshot:
    workspace_root = normalize_workspace_root(workspace_root)
    sorted_messages = sorted(_dedupe_messages(messages), key=lambda item: item["created_at"])
    last_message = sorted_messages[-1] if sorted_messages else None
    last_conversation = next(
        (item for item in reversed(sorted_messages) if item["role"] in {"assistant", "user"} and item["text"]),
        None,
    )
    latest_action = next((item for item in reversed(sorted_messages) if item["kind"] == "action" and item["text"]), None)
    last_activity_at = last_message["created_at"] if last_message else fallback_mtime
    last_role = str(last_message["role"]) if last_message else "system"
    status = _session_status_from_messages(last_message, last_conversation, last_activity_at)
    preview_source = (last_conversation or last_message or {}).get("text", "")
    fallback = _fallback_title(workspace_root, backend, fallback_mtime)
    heuristic_title = _title_from_text(_title_source(sorted_messages), fallback)
    activity = _activity_summary(status, str(preview_source), str(latest_action["text"]) if latest_action else None)
    display_title = heuristic_title
    last_text = str(last_conversation["text"]) if last_conversation else str(preview_source)
    timeline = _timeline_from_messages(sorted_messages)

    return SessionSnapshot(
        session_id=session_id,
        backend=backend,  # type: ignore[arg-type]
        workspace_root=workspace_root,
        project_name=project_name_from_root(workspace_root),
        runtime_session_ref=runtime_session_ref,
        status=status,
        session_role="subagent" if session_role == "subagent" else "primary",
        parent_session_id=parent_session_id,
        subagent_role=subagent_role,
        title=display_title,
        display_title=display_title,
        heuristic_title=heuristic_title,
        activity_summary=activity,
        last_message=last_text,
        last_activity_at=last_activity_at,
        last_role=last_role,
        controls=controls or {},
        runtime_metadata={"messages": sorted_messages[-20:]},
        metadata=metadata,
        timeline=timeline,
    )


def _opencode_workspace_roots(search_roots: list[Path] | None) -> list[Path]:
    if not search_roots:
        return []
    roots: list[Path] = []
    for root in search_roots:
        normalized = normalize_workspace_root(str(root))
        lowered = normalized.lower()
        if any(marker in lowered for marker in ("/.codex", "/.claude", "/.kimi", "/.local/share/opencode")):
            continue
        roots.append(root)
    return roots


def _opencode_query_roots(search_roots: list[Path] | None) -> list[Path | None]:
    if not search_roots:
        return [None]
    roots: list[Path | None] = []
    seen: set[str] = set()
    for root in search_roots:
        normalized = normalize_workspace_root(str(root))
        lowered = normalized.lower()
        if any(marker in lowered for marker in ("/.codex", "/.claude", "/.kimi", "/.local/share/opencode")):
            continue
        if not root.exists() or not root.is_dir():
            continue
        key = normalized.casefold()
        if key in seen:
            continue
        seen.add(key)
        roots.append(root)
    return roots


def _opencode_row_value(row: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


_OPENCODE_SUBAGENT_TITLE_RE = re.compile(r"@([A-Za-z0-9_.-]+)\s+subagent", re.IGNORECASE)
_OPENCODE_CLI_PROBE_TTL_SECONDS = 300.0


@dataclass
class _OpenCodeSessionEntry:
    session_id: str
    workspace_root: str
    cache_path: Path
    stat: _CacheStat
    row: dict[str, Any]
    messages: list[dict[str, Any]]
    discovery_source: str


_opencode_db_session_cache: dict[str, tuple[tuple[int, int], list[_OpenCodeSessionEntry]]] = {}
_opencode_cli_probe_cache: dict[tuple[str, str, int], tuple[float, list[dict[str, Any]]]] = {}
_opencode_cache_lock = threading.Lock()


def _reset_opencode_discovery_caches() -> None:
    with _opencode_cache_lock:
        _opencode_db_session_cache.clear()
        _opencode_cli_probe_cache.clear()


def _opencode_entry_stat(row: dict[str, Any], raw_messages: list[dict[str, Any]], fallback_mtime: float) -> _CacheStat:
    serialized = json.dumps(
        {"row": row, "messages": raw_messages},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8", errors="surrogatepass")
    signature = int.from_bytes(hashlib.sha256(serialized).digest()[:8], "big") & ((1 << 63) - 1)
    return _CacheStat(st_size=len(serialized), st_mtime=fallback_mtime, st_mtime_ns=signature)


def _extract_opencode_db_messages(
    session_id: str,
    raw_messages: list[dict[str, Any]],
    fallback_dt: datetime,
) -> list[dict[str, Any]]:
    parsed_messages: list[dict[str, Any]] = []
    for mrow in raw_messages:
        data_dict: dict[str, Any] = {}
        raw_data = mrow.get("data")
        if isinstance(raw_data, str) and raw_data.strip().startswith("{"):
            try:
                loaded = json.loads(raw_data)
                if isinstance(loaded, dict):
                    data_dict = loaded
            except ValueError:
                data_dict = {}
        elif isinstance(raw_data, dict):
            data_dict = raw_data

        role = str(mrow.get("role") or data_dict.get("role") or "assistant").strip().lower() or "assistant"
        raw_content = mrow.get("content")
        if raw_content is None:
            raw_content = data_dict.get("content") or data_dict.get("text") or data_dict.get("summary") or ""
        text = _text_from_content(raw_content).strip()
        if not text:
            continue
        ts = _timestamp(
            mrow.get("time_created")
            or mrow.get("created_at")
            or mrow.get("time_updated")
            or data_dict.get("time_created")
            or data_dict.get("createdAt"),
            fallback_dt,
        )
        kind = "user" if role == "user" else ("assistant" if role == "assistant" else "action")
        parsed_messages.append(
            {
                "session_id": session_id,
                "role": role if role in {"user", "assistant", "system"} else "system",
                "text": text,
                "created_at": ts,
                "kind": kind,
            }
        )
    return parsed_messages


def _opencode_snapshot_from_row(
    row: dict[str, Any],
    *,
    raw_messages: list[dict[str, Any]] | None = None,
    discovery_source: str = "opencode_cli",
) -> SessionSnapshot | None:
    session_id = _opencode_row_value(row, "id", "session_id", "sessionId")
    workspace_root = normalize_workspace_root(
        _opencode_row_value(row, "path", "cwd", "directory", "dir", "workspace_root", "workspaceRoot", "project")
    )
    if not session_id or not workspace_root:
        return None
    row_ts_raw = (
        row.get("time_updated")
        or row.get("updated_at")
        or row.get("updatedAt")
        or row.get("updated")
        or row.get("time_created")
        or row.get("created_at")
        or row.get("createdAt")
        or row.get("created")
    )
    row_activity_at = _timestamp(
        row_ts_raw,
        datetime.now(timezone.utc).replace(tzinfo=None),
    )
    parsed_messages = _extract_opencode_db_messages(session_id, raw_messages or [], row_activity_at)
    sorted_messages = sorted(_dedupe_messages(parsed_messages), key=lambda item: item["created_at"])
    last_msg = sorted_messages[-1] if sorted_messages else None
    last_conv = next(
        (m for m in reversed(sorted_messages) if m["role"] in {"user", "assistant"} and m["text"]),
        None,
    )
    last_activity_at = (
        max(row_activity_at, last_msg["created_at"]) if last_msg is not None else row_activity_at
    )
    title = _opencode_row_value(row, "title", "name") or _fallback_title(workspace_root, "opencode", last_activity_at)
    explicit_summary = _opencode_row_value(row, "summary", "description")
    latest_conv_text = str(last_conv["text"]).strip() if last_conv is not None else ""
    msg_newer_than_row = bool(last_msg is not None and last_msg["created_at"] > row_activity_at)

    if explicit_summary and not msg_newer_than_row:
        activity_summary = explicit_summary
    elif latest_conv_text:
        activity_summary = _activity_summary("ready", latest_conv_text)
    else:
        activity_summary = explicit_summary or "当前空闲"

    last_message = latest_conv_text or (explicit_summary if explicit_summary else "")
    last_role = (
        str(last_msg["role"])
        if last_msg is not None
        else ("assistant" if activity_summary != "当前空闲" else "system")
    )

    parent_id = _opencode_row_value(row, "parent_id", "parentID", "parentId")
    agent_value = _opencode_row_value(row, "agent", "subagent_role", "role")
    title_role_match = _OPENCODE_SUBAGENT_TITLE_RE.search(title)
    is_subagent = bool(parent_id) or (title_role_match is not None and bool(row.get("is_subagent")))
    if parent_id:
        session_role = "subagent"
        parent_session_id: str | None = parent_id
        subagent_role: str | None = agent_value or (title_role_match.group(1) if title_role_match else "subagent")
    else:
        session_role = "subagent" if is_subagent else "primary"
        parent_session_id = None
        subagent_role = (agent_value or "subagent") if is_subagent else None

    timeline = _timeline_from_messages(sorted_messages) if sorted_messages else []
    runtime_meta: dict[str, Any] = {"discovery_source": discovery_source}
    if sorted_messages:
        runtime_meta["messages"] = sorted_messages[-20:]

    return SessionSnapshot(
        session_id=session_id,
        backend="opencode",
        workspace_root=workspace_root,
        project_name=project_name_from_root(workspace_root),
        runtime_session_ref=f"opencode/{session_id}",
        status="ready",
        session_role=session_role,  # type: ignore[arg-type]
        parent_session_id=parent_session_id,
        subagent_role=subagent_role,
        title=title,
        display_title=title,
        heuristic_title=title,
        activity_summary=activity_summary,
        last_message=last_message,
        last_activity_at=last_activity_at,
        last_role=last_role,
        controls={},
        runtime_metadata=runtime_meta,
        metadata={},
        timeline=timeline,
    )


def _find_opencode_db_candidates(
    search_roots: list[Path] | None,
    *,
    extra_roots: list[Path] | None = None,
) -> list[Path]:
    db_candidates: list[Path] = []
    seen_dbs: set[str] = set()

    def add_db(candidate: Path) -> None:
        if not candidate.is_file():
            return
        key = str(candidate.resolve()).lower()
        if key not in seen_dbs:
            seen_dbs.add(key)
            db_candidates.append(candidate)

    combined_roots = list(search_roots or []) + list(extra_roots or [])
    for root in combined_roots:
        if root.is_file() and root.name.lower() == "opencode.db":
            add_db(root)
        elif root.is_dir():
            add_db(root / "opencode.db")
            add_db(root / "opencode" / "opencode.db")
            add_db(root / ".local" / "share" / "opencode" / "opencode.db")

    if not search_roots and not extra_roots:
        xdg_data = os.getenv("XDG_DATA_HOME", "").strip()
        if xdg_data:
            add_db(Path(xdg_data) / "opencode" / "opencode.db")
        home = Path(os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home()))
        add_db(home / ".local" / "share" / "opencode" / "opencode.db")

    return db_candidates


def _load_opencode_db_entries(db_path: Path) -> tuple[bool, list[_OpenCodeSessionEntry]]:
    """Read `(session, message)` entries from `opencode.db` with WAL-aware DB-level caching."""
    wal_stat = _sqlite_wal_stat(db_path)
    sig = (wal_stat.st_size, wal_stat.st_mtime_ns)
    cache_key = str(db_path.resolve()).lower()
    if not discovery_cache_disabled():
        with _opencode_cache_lock:
            cached = _opencode_db_session_cache.get(cache_key)
            if cached is not None and cached[0] == sig:
                return True, list(cached[1])

    conn: sqlite3.Connection | None = None
    entries: list[_OpenCodeSessionEntry] = []
    seen_ids: set[str] = set()
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        has_session_table = False
        raw_session_rows: list[dict[str, Any]] = []
        for table_name in ("session_v2", "session"):
            if table_name not in tables:
                continue
            has_session_table = True
            cols = {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()}
            order_col = next(
                (c for c in ("time_updated", "updated_at", "time_created", "created_at") if c in cols),
                None,
            )
            order_sql = f'ORDER BY "{order_col}" DESC' if order_col else ""
            rows = conn.execute(f'SELECT * FROM "{table_name}" {order_sql} LIMIT 80').fetchall()
            for row in rows:
                rdict = dict(row)
                sid = _opencode_row_value(rdict, "id", "session_id", "sessionId")
                wroot = normalize_workspace_root(
                    _opencode_row_value(
                        rdict, "path", "cwd", "directory", "dir", "workspace_root", "workspaceRoot", "project"
                    )
                )
                if not sid or not wroot or sid in seen_ids:
                    continue
                seen_ids.add(sid)
                raw_session_rows.append(rdict)

        if not has_session_table:
            return False, []

        messages_by_sid: dict[str, list[dict[str, Any]]] = {}
        if raw_session_rows and "message" in tables:
            try:
                msg_cols = {str(r[1]) for r in conn.execute('PRAGMA table_info("message")').fetchall()}
                if "session_id" in msg_cols:
                    sids = [
                        _opencode_row_value(r, "id", "session_id", "sessionId")
                        for r in raw_session_rows
                    ]
                    placeholders = ", ".join("?" for _ in sids)
                    msg_order = next(
                        (c for c in ("time_created", "created_at", "time_updated", "id") if c in msg_cols),
                        None,
                    )
                    msg_order_sql = f'ORDER BY "{msg_order}" ASC' if msg_order else ""
                    mrows = conn.execute(
                        f'SELECT * FROM "message" WHERE session_id IN ({placeholders}) {msg_order_sql}',
                        sids,
                    ).fetchall()
                    for mrow in mrows:
                        mdict = dict(mrow)
                        msid = str(mdict.get("session_id") or "")
                        if msid:
                            messages_by_sid.setdefault(msid, []).append(mdict)
            except sqlite3.Error:
                messages_by_sid = {}

        for rdict in raw_session_rows:
            sid = _opencode_row_value(rdict, "id", "session_id", "sessionId")
            wroot = normalize_workspace_root(
                _opencode_row_value(
                    rdict, "path", "cwd", "directory", "dir", "workspace_root", "workspaceRoot", "project"
                )
            )
            s_msgs = messages_by_sid.get(sid, [])
            entry_stat = _opencode_entry_stat(rdict, s_msgs, wal_stat.st_mtime)
            vpath = Path(f"{db_path}::opencode::{sid}")
            entries.append(
                _OpenCodeSessionEntry(
                    session_id=sid,
                    workspace_root=wroot,
                    cache_path=vpath,
                    stat=entry_stat,
                    row=rdict,
                    messages=s_msgs,
                    discovery_source="opencode_db",
                )
            )
    except (OSError, sqlite3.Error):
        return False, []
    finally:
        if conn is not None:
            conn.close()

    if not discovery_cache_disabled():
        with _opencode_cache_lock:
            _opencode_db_session_cache[cache_key] = (sig, list(entries))
    return True, entries


def _materialize_opencode_entry(entry: _OpenCodeSessionEntry) -> SessionSnapshot | None:
    def _parse(_cache_path: Path, _stat: Any) -> SessionSnapshot:
        snap = _opencode_snapshot_from_row(
            entry.row,
            raw_messages=entry.messages,
            discovery_source=entry.discovery_source,
        )
        if snap is None:
            raise ValueError(f"invalid opencode session row: {entry.session_id}")
        return snap

    try:
        return _cached_session_snapshot(entry.cache_path, "opencode", _parse, stat=entry.stat)
    except ValueError:
        return None


def _probe_opencode_cli_entries(search_roots: list[Path] | None) -> list[_OpenCodeSessionEntry]:
    try:
        prefix = resolve_backend_executable("opencode", which=shutil.which)
    except RuntimeError:
        prefix = None
    if prefix is None:
        return []

    run_args = (
        ["opencode", "session", "list", "--format", "json"]
        if len(prefix) == 1
        else [*prefix, "session", "list", "--format", "json"]
    )
    exe_path = prefix[0]
    run_fn_id = id(subprocess.run)
    now_mono = float(time.monotonic())
    child_env: dict[str, str] | None = None
    entries: list[_OpenCodeSessionEntry] = []
    seen_ids: set[str] = set()

    for root in _opencode_query_roots(search_roots):
        root_key = normalize_workspace_root(str(root)).casefold() if root is not None else "<default>"
        probe_key = (root_key, str(exe_path), run_fn_id)
        rows: list[dict[str, Any]] | None = None
        if not discovery_cache_disabled():
            with _opencode_cache_lock:
                cached = _opencode_cli_probe_cache.get(probe_key)
                if cached is not None and (now_mono - cached[0]) < _OPENCODE_CLI_PROBE_TTL_SECONDS:
                    rows = cached[1]
        if rows is None:
            if child_env is None:
                child_env = build_sanitized_child_env()
            fetched_rows: list[dict[str, Any]] = []
            try:
                completed = subprocess.run(
                    run_args,
                    executable=exe_path,
                    cwd=str(root) if root is not None else None,
                    env=child_env,
                    text=True,
                    capture_output=True,
                    timeout=10,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError:
                completed = None
            if completed is not None and completed.returncode == 0 and (completed.stdout or "").strip():
                try:
                    payload = json.loads(completed.stdout)
                except json.JSONDecodeError:
                    payload = None
                raw_list = payload.get("sessions") if isinstance(payload, dict) else payload
                if isinstance(raw_list, list):
                    fetched_rows = [item for item in raw_list if isinstance(item, dict)]
            rows = fetched_rows
            if not discovery_cache_disabled():
                with _opencode_cache_lock:
                    _opencode_cli_probe_cache[probe_key] = (now_mono, rows)

        for rdict in rows:
            sid = _opencode_row_value(rdict, "id", "session_id", "sessionId")
            wroot = normalize_workspace_root(
                _opencode_row_value(
                    rdict, "path", "cwd", "directory", "dir", "workspace_root", "workspaceRoot", "project"
                )
            )
            if not sid or not wroot or sid in seen_ids:
                continue
            seen_ids.add(sid)
            entry_stat = _opencode_entry_stat(rdict, [], 0.0)
            entries.append(
                _OpenCodeSessionEntry(
                    session_id=sid,
                    workspace_root=wroot,
                    cache_path=Path(f"opencode_cli::{sid}"),
                    stat=entry_stat,
                    row=rdict,
                    messages=[],
                    discovery_source="opencode_cli",
                )
            )
    return entries


def _collect_opencode_entries(
    search_roots: list[Path] | None,
    *,
    extra_db_roots: list[Path] | None = None,
) -> list[_OpenCodeSessionEntry]:
    db_candidates = _find_opencode_db_candidates(search_roots, extra_roots=extra_db_roots)
    entries: list[_OpenCodeSessionEntry] = []
    seen_ids: set[str] = set()
    readable_db_found = False
    for db_path in db_candidates:
        ok, db_entries = _load_opencode_db_entries(db_path)
        if ok:
            readable_db_found = True
        for entry in db_entries:
            if entry.session_id in seen_ids:
                continue
            seen_ids.add(entry.session_id)
            entries.append(entry)

    # When a readable opencode.db SQLite database exists locally, avoid spawning the opencode CLI on idle polls.
    if not readable_db_found:
        for cli_entry in _probe_opencode_cli_entries(search_roots):
            if cli_entry.session_id in seen_ids:
                continue
            seen_ids.add(cli_entry.session_id)
            entries.append(cli_entry)
    return entries


def _discover_opencode_sqlite_sessions(search_roots: list[Path] | None) -> list[SessionSnapshot]:
    snapshots: list[SessionSnapshot] = []
    seen_ids: set[str] = set()
    for db_path in _find_opencode_db_candidates(search_roots):
        _ok, db_entries = _load_opencode_db_entries(db_path)
        for entry in db_entries:
            if entry.session_id in seen_ids:
                continue
            snap = _materialize_opencode_entry(entry)
            if snap is None:
                continue
            seen_ids.add(snap.session_id)
            snapshots.append(snap)
    return snapshots


def discover_opencode_sessions(search_roots: list[Path] | None = None) -> list[SessionSnapshot]:
    workspace_roots = _opencode_workspace_roots(search_roots)
    sessions: list[SessionSnapshot] = []
    seen: set[str] = set()

    for entry in _collect_opencode_entries(search_roots):
        if workspace_roots and not session_within_workspace_roots(entry.workspace_root, workspace_roots):
            continue
        if entry.session_id in seen:
            continue
        snap = _materialize_opencode_entry(entry)
        if snap is None:
            continue
        seen.add(snap.session_id)
        sessions.append(snap)

    sessions.sort(key=lambda item: item.last_activity_at or datetime.min, reverse=True)
    return sessions


_BUILTIN_DISCOVER_OPENCODE_SESSIONS = discover_opencode_sessions


def _discover_opencode_publication_sessions(
    search_roots: list[Path] | None,
    *,
    extra_db_roots: list[Path] | None,
    workspace_roots: list[Path] | None,
) -> list[dict[str, Any]]:
    entries = _collect_opencode_entries(search_roots, extra_db_roots=extra_db_roots)
    scoped_entries = [
        entry
        for entry in entries
        if session_within_workspace_roots(entry.workspace_root, workspace_roots)
    ]
    if not scoped_entries:
        return []
    marker_pairs = [
        (entry, publication_marker_from_stat("opencode", entry.cache_path, entry.stat))
        for entry in scoped_entries
    ]
    dirty_marker_ids = filter_publication_markers([marker for _entry, marker in marker_pairs])
    published_candidates: list[dict[str, Any]] = []
    for entry, marker in marker_pairs:
        if id(marker) not in dirty_marker_ids:
            continue
        snap = _materialize_opencode_entry(entry)
        if snap is None:
            continue
        session_dict = snap.model_dump(mode="json")
        attach_session_publication_marker(session_dict, "opencode", entry.cache_path, marker=marker)
        published_candidates.append(session_dict)
    return published_candidates


def _message(session_id: str, role: str, text: str, created_at: datetime, kind: str) -> dict[str, Any] | None:
    clean = text.strip()
    if not clean:
        return None
    return {"session_id": session_id, "role": role, "text": clean, "created_at": created_at, "kind": kind}


def _kimi_tool_name(payload: dict[str, Any]) -> str:
    function = payload.get("function") if isinstance(payload.get("function"), dict) else {}
    return str(
        function.get("name")
        or payload.get("name")
        or payload.get("tool")
        or payload.get("sender")
        or payload.get("action")
        or "function"
    ).strip()


def _kimi_tool_call_text(payload: dict[str, Any]) -> str:
    tool_name = _kimi_tool_name(payload)
    function = payload.get("function") if isinstance(payload.get("function"), dict) else {}
    arguments = _text_from_content(function.get("arguments") or payload.get("arguments") or "")
    summary = _text_from_content(payload.get("description") or "")
    detail = arguments or summary
    return f"调用工具: {tool_name}" if not detail else f"调用工具: {tool_name}\n{detail[:1000]}"


def _kimi_tool_result_text(payload: dict[str, Any]) -> str:
    content = payload.get("return_value")
    if content is None:
        content = payload.get("content")
    if content is None:
        content = payload.get("result")
    if content is None:
        content = payload.get("return")
    detail = _text_from_content(content)
    return "工具结果:" if not detail else f"工具结果:\n{detail[:4000]}"


def _extract_codex_subagent_fields(source: dict[str, Any]) -> tuple[str, str | None, str | None]:
    raw_src = source.get("source")
    parsed_src: Any = raw_src
    if isinstance(raw_src, str) and raw_src.strip().startswith("{"):
        try:
            parsed_src = json.loads(raw_src)
        except ValueError:
            parsed_src = raw_src
    thread_source = str(source.get("thread_source") or "").strip().lower()
    parsed_src_str = parsed_src.strip().lower() if isinstance(parsed_src, str) else ""
    is_subagent = (
        (isinstance(parsed_src, dict) and ("subagent" in parsed_src or "guardian_review" in parsed_src))
        or parsed_src_str in {"subagent", "guardian_review"}
        or thread_source in {"subagent", "guardian_review"}
        or bool(source.get("parent_thread_id"))
        or bool(source.get("attached_thread_parent_id"))
    )
    if not is_subagent:
        return "primary", None, None

    sub_val = parsed_src.get("subagent") if isinstance(parsed_src, dict) else None
    sub_dict = sub_val if isinstance(sub_val, dict) else {}
    thread_spawn = sub_dict.get("thread_spawn") if isinstance(sub_dict.get("thread_spawn"), dict) else {}
    parent_session_id = str(
        thread_spawn.get("parent_thread_id")
        or sub_dict.get("parent_thread_id")
        or source.get("parent_thread_id")
        or source.get("attached_thread_parent_id")
        or ""
    ).strip() or None

    explicit_role = str(
        thread_spawn.get("agent_role")
        or source.get("agent_role")
        or sub_dict.get("agent_role")
        or ""
    ).strip()
    fallback_identity = ""
    if not explicit_role:
        nickname = str(
            thread_spawn.get("agent_nickname")
            or sub_dict.get("agent_nickname")
            or source.get("agent_nickname")
            or ""
        ).strip()
        raw_agent_path = str(
            thread_spawn.get("agent_path")
            or sub_dict.get("agent_path")
            or source.get("agent_path")
            or ""
        ).strip()
        path_leaf = (
            raw_agent_path.replace("\\", "/").rstrip("/").split("/")[-1].strip()
            if raw_agent_path
            else ""
        )
        if nickname and path_leaf and nickname != path_leaf:
            fallback_identity = f"{nickname} ({path_leaf})"
        else:
            fallback_identity = nickname or path_leaf

    guardian_role = (
        "guardian_review"
        if (
            thread_source == "guardian_review"
            or parsed_src_str == "guardian_review"
            or (isinstance(parsed_src, dict) and "guardian_review" in parsed_src)
        )
        else ""
    )
    subagent_role = (
        str(
            explicit_role
            or fallback_identity
            or sub_dict.get("other")
            or (sub_val if isinstance(sub_val, str) else "")
            or guardian_role
            or "subagent"
        ).strip()
        or "subagent"
    )[:64]
    return "subagent", parent_session_id, subagent_role


def _parse_codex_jsonl_uncached(path: Path, stat: os.stat_result) -> SessionSnapshot:
    rows = _bounded_jsonl_rows(path)
    fallback_mtime = datetime.fromtimestamp(stat.st_mtime)
    session_id = _codex_session_id_from_path(path)
    session_id_from_path = session_id
    workspace_root = ""
    messages: list[dict[str, Any]] = []
    explicit_title = ""
    session_role = "primary"
    parent_session_id: str | None = None
    subagent_role: str | None = None
    session_meta_seen = False
    for row in rows:
        row_type = row.get("type")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        timestamp = _timestamp(row.get("timestamp"), fallback_mtime)
        if row_type in {"session", "session_meta"}:
            if not session_meta_seen:
                source = payload if row_type == "session_meta" else row
                candidate_session_id = str(source.get("id") or source.get("session_id") or "").strip()
                if candidate_session_id and (
                    _is_uuidish(candidate_session_id)
                    or session_id_from_path == path.stem
                    or candidate_session_id == session_id_from_path
                    or candidate_session_id == path.stem
                ):
                    session_id = candidate_session_id
                workspace_root = str(source.get("cwd") or source.get("workspace_root") or workspace_root)
                explicit_title = str(source.get("title") or explicit_title)
                session_role, parent_session_id, subagent_role = _extract_codex_subagent_fields(source)
                session_meta_seen = True
            continue
        if row_type == "message":
            role = str(row.get("role") or "assistant")
            text = _text_from_content(row.get("content") or row.get("message"))
            if item := _message(session_id, role, text, timestamp, role):
                messages.append(item)
            continue
        if row_type == "event_msg":
            payload_type = payload.get("type")
            if payload_type == "user_message":
                if item := _message(session_id, "user", str(payload.get("message") or ""), timestamp, "user_message"):
                    messages.append(item)
            elif payload_type == "agent_message":
                if item := _message(session_id, "assistant", str(payload.get("message") or ""), timestamp, str(payload.get("phase") or "assistant")):
                    messages.append(item)
            elif payload_type == "exec_command_end":
                command = payload.get("command") or payload.get("parsed_cmd") or []
                command_text = " ".join(command) if isinstance(command, list) else str(command)
                exit_code = payload.get("exit_code")
                exit_text = f"\n退出码: {exit_code}" if exit_code is not None else ""
                text = f"执行命令: {command_text}{exit_text}"
                if item := _message(session_id, "system", text, timestamp, "action"):
                    messages.append(item)
            continue
        if row_type == "response_item":
            payload_type = payload.get("type")
            if payload_type == "message" and payload.get("role") == "assistant":
                text = _text_from_content(payload.get("content"))
                if item := _message(session_id, "assistant", text, timestamp, str(payload.get("phase") or "assistant")):
                    messages.append(item)
            elif payload_type == "function_call":
                text = f"调用工具: {payload.get('name') or 'unknown'}\n{payload.get('arguments') or ''}"
                if item := _message(session_id, "system", text, timestamp, "action"):
                    messages.append(item)
            elif payload_type == "function_call_output":
                text = f"工具结果:\n{str(payload.get('output') or '')[:1000]}"
                if item := _message(session_id, "system", text, timestamp, "action"):
                    messages.append(item)

    workspace_root = workspace_root or str(path.parent)
    snapshot = _snapshot(
        session_id=session_id,
        backend="codex",
        workspace_root=workspace_root,
        runtime_session_ref=str(path),
        messages=messages,
        fallback_mtime=fallback_mtime,
        metadata={"source": "codex_jsonl", "path": str(path), "explicit_title": explicit_title},
        session_role=session_role,
        parent_session_id=parent_session_id,
        subagent_role=subagent_role,
    )
    saved_title, title_source = native_session_title(path, "codex", session_id)
    if saved_title and (title_source != "codex_db_title" or not explicit_title):
        explicit_title = saved_title
        snapshot.metadata["explicit_title"] = explicit_title
        snapshot.metadata["title_source"] = title_source
    explicit_title = native_title_text(explicit_title, session_id)
    if explicit_title:
        snapshot.heuristic_title = explicit_title
        snapshot.display_title = explicit_title
        snapshot.title = explicit_title
    return snapshot


def parse_codex_jsonl(path: Path) -> SessionSnapshot:
    return _cached_session_snapshot(path, "codex", _parse_codex_jsonl_uncached)


def _parse_claude_jsonl_uncached(path: Path, stat: os.stat_result) -> SessionSnapshot:
    rows = _bounded_jsonl_rows(path)
    fallback_mtime = datetime.fromtimestamp(stat.st_mtime)
    is_subagent_file = _is_claude_subagent_path(path)
    path_agent_id = path.stem[len("agent-") :] if path.stem.lower().startswith("agent-") else ""
    path_root_session_id = (
        path.parent.parent.name
        if is_subagent_file and path.parent.parent.name.lower() not in {"projects", ".claude", ""}
        else ""
    )
    meta: dict[str, Any] = {}
    meta_sidecar_path = path.with_suffix(".meta.json")
    if meta_sidecar_path.is_file():
        try:
            loaded_meta = json.loads(meta_sidecar_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded_meta, dict):
                meta = loaded_meta
        except (OSError, ValueError):
            meta = {}

    is_subagent = is_subagent_file
    root_session_id = path_root_session_id
    agent_id = path_agent_id
    session_id = f"{root_session_id}:agent-{agent_id}" if (is_subagent and root_session_id and agent_id) else path.stem
    workspace_root = ""
    inferred_workspace_root = _infer_claude_workspace_root_from_path(path)
    messages: list[dict[str, Any]] = []
    explicit_title = ""
    title_records: list[dict[str, Any]] = []
    hidden_tool_call_ids: set[str] = set()
    for row in rows:
        timestamp = _timestamp(row.get("timestamp"), fallback_mtime)
        row_type = row.get("type")
        if row_type in {"custom-title", "ai-title"}:
            title_records.append(row)
            continue
        candidate_session_id = str(row.get("sessionId") or row.get("session_id") or "").strip()
        row_agent_id = str(row.get("agentId") or "").strip()
        if row.get("isSidechain") is True and row_agent_id:
            is_subagent = True
            if not agent_id:
                agent_id = row_agent_id
        if is_subagent:
            if candidate_session_id and not root_session_id:
                root_session_id = candidate_session_id
            effective_root = root_session_id or candidate_session_id or path.parent.name
            effective_agent = agent_id or row_agent_id or path.stem
            if effective_agent.lower().startswith("agent-"):
                effective_agent = effective_agent[len("agent-") :]
            session_id = f"{effective_root}:agent-{effective_agent}"
        elif candidate_session_id:
            session_id = candidate_session_id
        candidate_workspace_root = str(row.get("cwd") or row.get("workspace_root") or "").strip()
        if candidate_workspace_root and not workspace_root:
            workspace_root = candidate_workspace_root
        if row_type == "summary":
            title_records.append(row)
            continue
        if row_type in {"assistant", "user"}:
            message_payload = row.get("message") if isinstance(row.get("message"), dict) else {}
            role = str(message_payload.get("role") or row_type)
            content = message_payload.get("content") or row.get("content")
            if isinstance(content, list):
                text_parts: list[str] = []
                for content_item in content:
                    if not isinstance(content_item, dict):
                        text_parts.append(str(content_item))
                        continue
                    item_type = str(content_item.get("type") or "").strip().lower()
                    if item_type == "tool_use":
                        tool_call_id = str(content_item.get("id") or "").strip()
                        if _should_hide_claude_tool_call(content_item):
                            if tool_call_id:
                                hidden_tool_call_ids.add(tool_call_id)
                            continue
                        if item := _message(session_id, "system", _claude_tool_call_text(content_item), timestamp, "action"):
                            item["tool_name"] = str(content_item.get("name") or "").strip()
                            item["tool_call_id"] = tool_call_id
                            messages.append(item)
                        continue
                    if item_type == "tool_result":
                        tool_call_id = str(content_item.get("tool_use_id") or content_item.get("id") or "").strip()
                        if tool_call_id and tool_call_id in hidden_tool_call_ids:
                            continue
                        if item := _message(session_id, "system", _claude_tool_result_text(content_item, row), timestamp, "action"):
                            item["tool_call_id"] = tool_call_id
                            if isinstance(row.get("sourceToolAssistantUUID"), str):
                                item["payload"] = {"source_tool_assistant_uuid": row["sourceToolAssistantUUID"]}
                            messages.append(item)
                        continue
                    if item_type == "thinking":
                        continue
                    text_parts.append(_text_from_content(content_item))
                text = _clean_claude_display_text("\n".join(part for part in text_parts if part))
            else:
                text = _clean_claude_display_text(_text_from_content(content))
            if text and (item := _message(session_id, role, text, timestamp, role)):
                messages.append(item)
        elif row_type == "system" and row.get("subtype") in {"api_error", "stop_hook_summary"}:
            text = _text_from_content(row.get("summary") or row.get("message") or row.get("error") or row.get("cause") or "")
            if item := _message(session_id, "system", text, timestamp, str(row.get("subtype"))):
                messages.append(item)
    normalized_workspace_root = normalize_workspace_root(workspace_root) if workspace_root else ""
    if inferred_workspace_root and normalized_workspace_root:
        inferred_prefix = f"{inferred_workspace_root.casefold()}/"
        if normalized_workspace_root.casefold().startswith(inferred_prefix):
            workspace_root = inferred_workspace_root
    workspace_root = workspace_root or inferred_workspace_root or str(path.parent)
    session_role = "subagent" if is_subagent else "primary"
    parent_session_id: str | None = None
    subagent_role: str | None = None
    if is_subagent:
        effective_root = root_session_id or path_root_session_id
        parent_agent_id = str(meta.get("parentAgentId") or "").strip()
        if parent_agent_id and effective_root:
            if parent_agent_id.startswith("agent-"):
                parent_session_id = f"{effective_root}:{parent_agent_id}"
            else:
                parent_session_id = f"{effective_root}:agent-{parent_agent_id}"
        else:
            parent_session_id = effective_root or None
        subagent_role = str(meta.get("agentType") or "subagent").strip() or "subagent"

    saved_title, title_source = ("", "") if is_subagent else native_session_title(path, "claude", session_id)
    log_titles: dict[str, str] = {}
    for row in title_records:
        if row.get("sessionId") and row["sessionId"] != session_id:
            continue
        field = {"custom-title": "customTitle", "ai-title": "aiTitle", "summary": "summary"}[row["type"]]
        if isinstance(row.get(field), str):
            log_titles[field] = row[field].strip()
    meta_desc = str(meta.get("description") or "").strip() if is_subagent else ""
    for title, source in (
        (log_titles.get("customTitle", ""), "claude_custom_title"),
        (saved_title if title_source == "claude_index_customTitle" else "", title_source),
        (log_titles.get("aiTitle", ""), "claude_ai_title"),
        (saved_title if title_source == "claude_index_aiTitle" else "", title_source),
        (log_titles.get("summary", ""), "claude_summary"),
        (saved_title, title_source),
        (meta_desc, "claude_subagent_meta_description"),
    ):
        title = native_title_text(title, session_id)
        if title:
            explicit_title, title_source = title, source
            break
    snapshot = _snapshot(
        session_id=session_id,
        backend="claude",
        workspace_root=workspace_root,
        runtime_session_ref=str(path),
        messages=messages,
        fallback_mtime=fallback_mtime,
        metadata={"source": "claude_jsonl", "path": str(path), "explicit_title": explicit_title, "title_source": title_source},
        session_role=session_role,
        parent_session_id=parent_session_id,
        subagent_role=subagent_role,
    )
    if explicit_title:
        snapshot.heuristic_title = explicit_title
        snapshot.display_title = explicit_title
        snapshot.title = explicit_title
    return snapshot


def parse_claude_jsonl(path: Path) -> SessionSnapshot:
    return _cached_session_snapshot(path, "claude", _parse_claude_jsonl_uncached)


def _kimi_root_for_session(session_dir: Path) -> Path | None:
    for parent in session_dir.parents:
        if parent.name == ".kimi":
            return parent
    return None


def _kimi_workspace_from_registry(session_dir: Path, session_id: str) -> tuple[str, str]:
    fallback_hash = session_dir.parent.name
    fallback_root = str(session_dir.parent)
    kimi_root = _kimi_root_for_session(session_dir)
    registry_path = kimi_root / "kimi.json" if kimi_root else None
    if not registry_path or not registry_path.exists():
        return fallback_root, fallback_hash

    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback_root, fallback_hash

    work_dirs = registry.get("work_dirs") if isinstance(registry, dict) else []
    if not isinstance(work_dirs, list):
        return fallback_root, fallback_hash

    session_match = ""
    for item in work_dirs:
        if not isinstance(item, dict):
            continue
        raw_path = item.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        workdir_hash = hashlib.md5(raw_path.encode()).hexdigest()
        if workdir_hash == fallback_hash:
            return raw_path, workdir_hash
        if item.get("last_session_id") == session_id:
            session_match = raw_path

    if session_match:
        return session_match, fallback_hash
    return fallback_root, fallback_hash


def _parse_kimi_session_uncached(session_dir: Path, stat: Any) -> SessionSnapshot:
    wire_path = session_dir / "wire.jsonl"
    context_path = session_dir / "context.jsonl"
    state_path = session_dir / "state.json"
    stat_path = wire_path if wire_path.exists() else context_path
    stat = stat_path.stat()
    fallback_mtime = datetime.fromtimestamp(stat.st_mtime)
    session_id = session_dir.name
    workspace_root, workdir_hash = _kimi_workspace_from_registry(session_dir, session_id)
    messages: list[dict[str, Any]] = []

    if wire_path.exists():
        for row in _bounded_jsonl_rows(wire_path):
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
            timestamp = _timestamp(row.get("timestamp"), fallback_mtime)
            if message.get("type") == "TurnBegin":
                text = _text_from_content(payload.get("user_input"))
                if item := _message(session_id, "user", text, timestamp, "user"):
                    messages.append(item)
            elif message.get("type") == "ContentPart" and payload.get("type") == "text":
                if item := _message(session_id, "assistant", str(payload.get("text") or ""), timestamp, "assistant"):
                    messages.append(item)
            elif message.get("type") == "ToolCall":
                text = _kimi_tool_call_text(payload)
                if item := _message(session_id, "system", text, timestamp, "action"):
                    item["tool_name"] = _kimi_tool_name(payload)
                    item["tool_call_id"] = str(payload.get("id") or "")
                    item["payload"] = {"source_type": message.get("type")}
                    messages.append(item)
            elif message.get("type") == "ToolResult":
                text = _kimi_tool_result_text(payload)
                if item := _message(session_id, "system", text, timestamp, "action"):
                    item["tool_name"] = str(payload.get("sender") or "")
                    item["tool_call_id"] = str(payload.get("tool_call_id") or "")
                    item["payload"] = {"source_type": message.get("type")}
                    messages.append(item)
            elif message.get("type") == "ApprovalRequest":
                text = _kimi_tool_call_text(payload)
                if item := _message(session_id, "system", text, timestamp, "action"):
                    item["tool_name"] = _kimi_tool_name(payload)
                    item["tool_call_id"] = str(payload.get("tool_call_id") or payload.get("id") or "")
                    item["payload"] = {"source_type": message.get("type")}
                    messages.append(item)

    if not messages and context_path.exists():
        for row in _bounded_jsonl_rows(context_path):
            role = str(row.get("role") or "")
            if role.startswith("_"):
                continue
            text = _text_from_content(row.get("content"))
            if item := _message(session_id, role or "assistant", text, fallback_mtime, role or "assistant"):
                messages.append(item)

    controls: dict[str, Any] = {}
    kimi_metadata: dict[str, Any] = {
        "source": "kimi_session",
        "path": str(session_dir),
        "workdir_hash": workdir_hash,
    }
    session_role = "primary"
    parent_session_id: str | None = None
    subagent_role: str | None = None
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                approval = state.get("approval") if isinstance(state.get("approval"), dict) else {}
                if isinstance(approval, dict):
                    controls["yolo"] = bool(approval.get("yolo"))
                if "plan_mode" in state:
                    controls["plan_mode"] = bool(state.get("plan_mode"))
                if isinstance(state.get("dynamic_subagents"), list):
                    kimi_metadata["dynamic_subagents"] = state["dynamic_subagents"]
                raw_parent = str(state.get("parent_session_id") or state.get("parentSession") or "").strip()
                if raw_parent or state.get("is_subagent") is True or str(state.get("origin") or "") == "subagent":
                    session_role = "subagent"
                    parent_session_id = raw_parent or None
                    subagent_role = str(state.get("subagent_role") or state.get("agent_name") or "subagent").strip() or "subagent"
        except (OSError, json.JSONDecodeError):
            controls = {}

    return _snapshot(
        session_id=session_id,
        backend="kimi",
        workspace_root=workspace_root,
        runtime_session_ref=str(session_dir),
        messages=messages,
        fallback_mtime=fallback_mtime,
        metadata=kimi_metadata,
        controls=controls,
        session_role=session_role,
        parent_session_id=parent_session_id,
        subagent_role=subagent_role,
    )


def parse_kimi_session(session_dir: Path) -> SessionSnapshot:
    kimi_root = _kimi_root_for_session(session_dir)
    related_paths = [
        session_dir / "wire.jsonl",
        session_dir / "context.jsonl",
        session_dir / "state.json",
    ]
    if kimi_root is not None:
        related_paths.append(kimi_root / "kimi.json")
    stat = _combined_cache_stat(related_paths)
    cache_path = next((path for path in related_paths[:2] if path.exists()), session_dir)
    return _cached_session_snapshot(
        cache_path,
        "kimi",
        lambda _cache_path, cache_stat: _parse_kimi_session_uncached(session_dir, cache_stat),
        stat=stat,
    )


def discover_worker_capabilities(*, bridge_binary: str, windows: bool | None = None) -> dict[str, bool]:
    """Unified capability probe across Windows, Linux, and macOS workers."""
    from agenthub_worker.cli_resolver import is_cli_command_available
    from agenthub_worker.providers import discover_registered_backend_capabilities

    capabilities = discover_registered_backend_capabilities(windows=windows)
    capabilities[bridge_binary] = is_cli_command_available(bridge_binary, windows=windows)
    capabilities["file_transfer_v2"] = True
    capabilities["workspace_snapshot_v1"] = True
    return capabilities


def _scandir_jsonl_files_bounded(roots: list[Path], max_files: int, *, claude_subagents_only: bool = False) -> list[Path]:
    found: list[Path] = []
    seen_files: set[str] = set()
    visited_dirs: set[str] = set()
    stack: list[Path] = list(reversed(roots))
    while stack and len(found) < max_files:
        current = stack.pop()
        norm_dir = str(current).replace("\\", "/").rstrip("/").lower()
        if not norm_dir or norm_dir in visited_dirs:
            continue
        visited_dirs.add(norm_dir)
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError:
            continue
        subdirs: list[Path] = []
        files: list[Path] = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() not in DISCOVERY_PRUNED_DIRS:
                        subdirs.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".jsonl"):
                    candidate = Path(entry.path)
                    if claude_subagents_only and not _is_claude_subagent_path(candidate):
                        continue
                    files.append(candidate)
            except OSError:
                continue
        files.sort(key=lambda p: str(p).lower(), reverse=True)
        for file_path in files:
            key = str(file_path).lower()
            if key in seen_files:
                continue
            seen_files.add(key)
            found.append(file_path)
            if len(found) >= max_files:
                break
        subdirs.sort(key=lambda p: str(p).lower())
        stack.extend(subdirs)
    return found


def _codex_first_line_has_subagent_marker(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            first_line = handle.readline(65_536)
    except OSError:
        return False
    return any(
        marker in first_line
        for marker in (
            b"subagent",
            b"parent_thread_id",
            b"attached_thread_parent_id",
            b"guardian_review",
        )
    )


def _discover_historical_subagents_once(
    search_roots: list[Path],
    *,
    effective_workspace_roots: list[Path] | None,
    parsers: dict[str, Any],
    only_providers: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    from agenthub_worker.fs_watcher import filter_roots_for_providers

    want_codex = only_providers is None or "codex" in only_providers
    want_claude = only_providers is None or "claude" in only_providers
    if not want_codex and not want_claude:
        return []
    target_hist = frozenset(({"codex"} if want_codex else set()) | ({"claude"} if want_claude else set()))
    scoped_roots = filter_roots_for_providers(search_roots, target_hist)
    if not scoped_roots:
        return []
    cache = _get_snapshot_cache()
    raw_meta = cache.get_meta(HISTORICAL_SUBAGENTS_META_KEY)
    reconciled_roots: set[str] = set()
    if raw_meta:
        try:
            decoded = json.loads(raw_meta)
            if isinstance(decoded, dict) and isinstance(decoded.get("roots"), list):
                reconciled_roots = {str(item) for item in decoded["roots"]}
            elif isinstance(decoded, list):
                reconciled_roots = {str(item) for item in decoded}
            else:
                return []
        except (ValueError, TypeError):
            return []

    existing_roots = [root for root in scoped_roots if root.exists()]
    if not existing_roots:
        return []
    pending_roots = [
        root
        for root in existing_roots
        if normalize_workspace_root(str(root)).casefold() not in reconciled_roots
    ]
    if not pending_roots:
        return []

    codex_scan_roots: list[Path] = []
    claude_scan_roots: list[Path] = []
    completed_roots: list[Path] = []
    for root in pending_roots:
        backend = backend_for_session_path(root)
        if backend == "codex":
            if want_codex:
                codex_scan_roots.append((root / "sessions") if (root / "sessions").is_dir() else root)
                completed_roots.append(root)
        elif backend == "claude":
            if want_claude:
                claude_scan_roots.append((root / "projects") if (root / "projects").is_dir() else root)
                completed_roots.append(root)
        else:
            if want_codex and (root / ".codex" / "sessions").is_dir():
                codex_scan_roots.append(root / ".codex" / "sessions")
            if want_claude and (root / ".claude" / "projects").is_dir():
                claude_scan_roots.append(root / ".claude" / "projects")
            if want_codex and want_claude:
                completed_roots.append(root)

    discovered: list[dict[str, Any]] = []
    codex_parser = parsers.get("codex", parse_codex_jsonl)
    claude_parser = parsers.get("claude", parse_claude_jsonl)

    if want_codex and codex_scan_roots and codex_parser is not None:
        for path in _scandir_jsonl_files_bounded(codex_scan_roots, HISTORICAL_CODEX_SUBAGENT_SCAN_LIMIT):
            if not _codex_first_line_has_subagent_marker(path):
                continue
            try:
                snapshot = codex_parser(path)
            except OSError:
                continue
            if snapshot.session_role != "subagent":
                continue
            session_dict = snapshot.model_dump(mode="json")
            if not session_within_workspace_roots(str(session_dict.get("workspace_root") or ""), effective_workspace_roots):
                continue
            try:
                attach_session_publication_marker(session_dict, "codex", path)
            except OSError:
                pass
            discovered.append(session_dict)

    if want_claude and claude_scan_roots and claude_parser is not None:
        for path in _scandir_jsonl_files_bounded(
            claude_scan_roots,
            HISTORICAL_CLAUDE_SUBAGENT_SCAN_LIMIT,
            claude_subagents_only=True,
        ):
            if not _claude_subagent_has_markers(path):
                continue
            try:
                snapshot = claude_parser(path)
            except OSError:
                continue
            if snapshot.session_role != "subagent":
                continue
            session_dict = snapshot.model_dump(mode="json")
            if not session_within_workspace_roots(str(session_dict.get("workspace_root") or ""), effective_workspace_roots):
                continue
            try:
                attach_session_publication_marker(session_dict, "claude", path)
            except OSError:
                pass
            discovered.append(session_dict)

    if completed_roots:
        updated_roots = sorted(
            reconciled_roots | {normalize_workspace_root(str(root)).casefold() for root in completed_roots}
        )
        cache.set_meta(
            HISTORICAL_SUBAGENTS_META_KEY,
            json.dumps({"reconciled": True, "roots": updated_roots}, separators=(",", ":")),
        )
    return discovered


def discover_worker_sessions(
    search_roots: list[Path],
    *,
    opencode_roots: list[Path] | None = None,
    workspace_roots: list[Path] | None = None,
    only_providers: set[str] | frozenset[str] | None = None,
    recent_session_files_fn: Any = None,
    discover_opencode_sessions_fn: Any = None,
    jsonl_parsers: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Unified session discovery across Windows, Linux, and macOS workers."""
    import inspect
    from agenthub_worker.adapters.scanners import discover_extended_publication_sessions
    from agenthub_worker.fs_watcher import filter_roots_for_providers, normalize_only_providers

    allowed = normalize_only_providers(only_providers)
    if allowed is not None and not allowed:
        return []

    effective_workspace_roots = workspace_roots if workspace_roots is not None else opencode_roots
    files_fn = recent_session_files if recent_session_files_fn is None else recent_session_files_fn
    opencode_fn = discover_opencode_sessions if discover_opencode_sessions_fn is None else discover_opencode_sessions_fn
    parsers = {
        "codex": parse_codex_jsonl,
        "claude": parse_claude_jsonl,
        "kimi": lambda p: parse_kimi_session(p.parent),
    }
    if jsonl_parsers:
        parsers.update(jsonl_parsers)

    sessions: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    core_providers = frozenset(parsers.keys())
    if allowed is None or (allowed & core_providers):
        scoped_core_roots = (
            filter_roots_for_providers(search_roots, allowed & core_providers)
            if allowed is not None
            else search_roots
        )
        if scoped_core_roots or not search_roots:
            if files_fn is recent_session_files:
                session_files = recent_session_files(scoped_core_roots, only_providers=allowed)
            else:
                accepts_only = False
                try:
                    sig = inspect.signature(files_fn)
                    accepts_only = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "only_providers"
                        for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_only = False
                if accepts_only and allowed is not None:
                    session_files = files_fn(scoped_core_roots, only_providers=allowed)
                else:
                    session_files = files_fn(scoped_core_roots)
                if allowed is not None:
                    session_files = [(b, p) for b, p in session_files if b in allowed]
        else:
            session_files = []
    else:
        session_files = []

    for backend, path, marker in session_publication_candidates(session_files):
        if allowed is not None and backend not in allowed:
            continue
        parser_fn = parsers.get(backend)
        if parser_fn is None:
            continue
        try:
            session = parser_fn(path).model_dump(mode="json")
            if not session_within_workspace_roots(str(session.get("workspace_root") or ""), effective_workspace_roots):
                continue
            attach_session_publication_marker(session, backend, path, marker=marker)
            sid = str(session.get("session_id") or "")
            if sid:
                seen_keys.add((backend, sid))
            sessions.append(session)
        except OSError:
            continue

    if allowed is None or "opencode" in allowed:
        oc_extra_roots = (
            filter_roots_for_providers(search_roots, frozenset({"opencode"}))
            if effective_workspace_roots and allowed is not None
            else (search_roots if effective_workspace_roots else None)
        )
        oc_primary_roots = (
            effective_workspace_roots
            if effective_workspace_roots
            else (
                filter_roots_for_providers(search_roots, frozenset({"opencode"}))
                if allowed is not None
                else search_roots
            )
        )
        should_run_opencode = bool(
            oc_primary_roots
            or oc_extra_roots
            or (not effective_workspace_roots and not search_roots)
        )
        if should_run_opencode and opencode_fn is _BUILTIN_DISCOVER_OPENCODE_SESSIONS and discover_opencode_sessions is _BUILTIN_DISCOVER_OPENCODE_SESSIONS:
            for oc_session in _discover_opencode_publication_sessions(
                oc_primary_roots,
                extra_db_roots=oc_extra_roots,
                workspace_roots=effective_workspace_roots,
            ):
                sid = str(oc_session.get("session_id") or "")
                key = ("opencode", sid)
                if not sid or key in seen_keys:
                    continue
                seen_keys.add(key)
                sessions.append(oc_session)
        elif should_run_opencode:
            for snapshot in opencode_fn(oc_primary_roots):
                if not session_within_workspace_roots(snapshot.workspace_root, effective_workspace_roots):
                    continue
                key = (snapshot.backend, snapshot.session_id)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                session_dict = snapshot.model_dump(mode="json")
                snap_stat = _opencode_entry_stat(
                    {
                        "id": snapshot.session_id,
                        "workspace_root": snapshot.workspace_root,
                        "title": snapshot.title,
                        "summary": snapshot.activity_summary,
                        "last_activity_at": snapshot.last_activity_at.isoformat() if snapshot.last_activity_at else "",
                    },
                    [],
                    0.0,
                )
                vpath = Path(f"opencode_custom::{snapshot.session_id}")
                marker = publication_marker_from_stat("opencode", vpath, snap_stat)
                if marker.get("scope") and not publication_marker_needs_publication(marker):
                    continue
                _get_snapshot_cache().store(vpath, "opencode", snap_stat, snapshot)
                attach_session_publication_marker(session_dict, "opencode", vpath, marker=marker)
                sessions.append(session_dict)

    for ext_session in discover_extended_publication_sessions(
        search_roots,
        workspace_roots=effective_workspace_roots,
        only_providers=allowed,
    ):
        backend_name = str(ext_session.get("backend") or "")
        sid = str(ext_session.get("session_id") or "")
        if not backend_name or not sid or (backend_name, sid) in seen_keys:
            continue
        seen_keys.add((backend_name, sid))
        sessions.append(ext_session)

    for hist_session in _discover_historical_subagents_once(
        search_roots,
        effective_workspace_roots=effective_workspace_roots,
        parsers=parsers,
        only_providers=allowed,
    ):
        backend_name = str(hist_session.get("backend") or "")
        sid = str(hist_session.get("session_id") or "")
        if not backend_name or not sid or (backend_name, sid) in seen_keys:
            continue
        seen_keys.add((backend_name, sid))
        sessions.append(hist_session)

    return sessions

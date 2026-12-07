"""Read the names saved by each native tool, independently of transcript text."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Callable, TypeVar

Title = tuple[str, str]
_T = TypeVar("_T")

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_STATE_DB_RE = re.compile(r"state_(\d+)\.sqlite")
_MAX_ROOT_CACHE_ENTRIES = 16
_MAX_KNOWN_SESSION_IDS = 256
_MAX_CACHED_DB_ROWS = 2048


@dataclass
class _CodexDbCacheEntry:
    database_str: str
    uri: str
    signature: tuple
    has_threads_table: bool | None = None
    has_name_col: bool = False
    rows: dict[str, tuple[str, str]] = field(default_factory=dict)
    known_ids: dict[str, None] = field(default_factory=dict)


_cache: dict[tuple[str, str], tuple[tuple, object]] = {}
_codex_db_path_cache: dict[str, tuple[tuple, Path]] = {}
_codex_db_cache: dict[str, _CodexDbCacheEntry] = {}
_lock = threading.RLock()


def reset_session_title_cache() -> None:
    with _lock:
        _cache.clear()
        _codex_db_path_cache.clear()
        _codex_db_cache.clear()


def native_title_text(value: object, session_id: str) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or value == session_id:
        return ""
    if len(value) == 36 and value[8] == "-" and _UUID_RE.fullmatch(value):
        return ""
    return value


def _signature(paths: list[Path]) -> tuple:
    parts = []
    for path in paths:
        try:
            stat = path.stat()
            parts.append((str(path), stat.st_size, stat.st_mtime_ns, stat.st_ino))
        except OSError:
            parts.append((str(path), None))
    return tuple(parts)


def _dir_signature(path: Path) -> tuple:
    try:
        stat = path.stat()
        return (
            stat.st_mtime_ns,
            getattr(stat, "st_ctime_ns", 0),
            stat.st_size,
            stat.st_ino,
        )
    except OSError:
        return (None,)


def _cached(kind: str, root: Path, paths: list[Path], reader: Callable[[], _T]) -> _T:
    key = (kind, str(root))
    signature = _signature(paths)
    with _lock:
        previous = _cache.get(key)
        if previous is not None and previous[0] == signature:
            return previous[1]  # type: ignore[return-value]
        data = reader()
        if len(_cache) >= _MAX_ROOT_CACHE_ENTRIES and key not in _cache:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (signature, data)
        return data


def _codex_home(path: Path) -> Path | None:
    for parent in path.parents:
        if parent.name in {"sessions", "archived_sessions"}:
            return parent.parent
    for parent in path.parents:
        if (parent / "session_index.jsonl").is_file() or (parent / "state_5.sqlite").is_file():
            return parent
    return None


def _index_time(value: object) -> float:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def _codex_index(path: Path) -> dict[str, str]:
    titles: dict[str, str] = {}
    updated: dict[str, float] = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                    continue
                session_id = row["id"]
                stamp = _index_time(row.get("updated_at"))
                if stamp >= updated.get(session_id, -1):
                    titles[session_id] = native_title_text(row.get("thread_name"), session_id)
                    updated[session_id] = stamp
    except OSError:
        pass
    return titles


def _codex_index_cached(root: Path) -> dict[str, str]:
    index = root / "session_index.jsonl"
    return _cached("codex_index", root, [index], lambda: _codex_index(index))


def _resolve_codex_database(root: Path) -> Path:
    root_key = str(root)
    dir_sig = _dir_signature(root)
    with _lock:
        cached = _codex_db_path_cache.get(root_key)
        if cached is not None and cached[0] == dir_sig:
            return cached[1]

        best_num = -1
        best_path: Path | None = None
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    match = _STATE_DB_RE.fullmatch(entry.name)
                    if match is not None:
                        num = int(match.group(1))
                        if num > best_num:
                            best_num = num
                            best_path = Path(entry.path)
        except OSError:
            pass

        resolved = best_path if best_path is not None else (root / "state_5.sqlite")
        if len(_codex_db_path_cache) >= _MAX_ROOT_CACHE_ENTRIES and root_key not in _codex_db_path_cache:
            _codex_db_path_cache.pop(next(iter(_codex_db_path_cache)))
        _codex_db_path_cache[root_key] = (dir_sig, resolved)
        return resolved


def _touch_known_session_id(known_ids: dict[str, None], session_id: str) -> None:
    if session_id in known_ids:
        known_ids.pop(session_id)
    elif len(known_ids) >= _MAX_KNOWN_SESSION_IDS:
        known_ids.pop(next(iter(known_ids)))
    known_ids[session_id] = None


def _codex_db_session_titles(root: Path, database: Path, session_id: str) -> tuple[str, str]:
    wal_path = Path(f"{database}-wal")
    db_sig = _signature([database, wal_path])
    root_key = str(root)
    if db_sig[0][1] is None:
        with _lock:
            existing = _codex_db_cache.get(root_key)
            if existing is not None and existing.signature != db_sig:
                existing.signature = db_sig
                existing.has_threads_table = False
                existing.rows.clear()
        return ("", "")

    db_str = str(database)
    with _lock:
        entry = _codex_db_cache.get(root_key)
        if entry is not None and entry.signature == db_sig and entry.database_str == db_str:
            _touch_known_session_id(entry.known_ids, session_id)
            if entry.has_threads_table is False:
                return ("", "")
            cached_pair = entry.rows.get(session_id)
            if cached_pair is not None:
                return cached_pair
            query_ids = [session_id]
        else:
            if entry is not None and entry.database_str == db_str:
                uri = entry.uri
            else:
                try:
                    uri = database.resolve().as_uri() + "?mode=ro"
                except OSError:
                    return ("", "")
            known_ids = dict(entry.known_ids) if entry is not None else {}
            _touch_known_session_id(known_ids, session_id)
            entry = _CodexDbCacheEntry(
                database_str=db_str,
                uri=uri,
                signature=db_sig,
                known_ids=known_ids,
            )
            if len(_codex_db_cache) >= _MAX_ROOT_CACHE_ENTRIES and root_key not in _codex_db_cache:
                _codex_db_cache.pop(next(iter(_codex_db_cache)))
            _codex_db_cache[root_key] = entry
            query_ids = list(known_ids.keys())

        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(entry.uri, uri=True, timeout=0.05, cached_statements=4)
            if entry.has_threads_table is None:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
                if not {"id", "title"}.issubset(columns):
                    entry.has_threads_table = False
                    return ("", "")
                entry.has_threads_table = True
                entry.has_name_col = "name" in columns

            # Identifiers are fixed here; old Codex databases have no `name` column.
            if len(query_ids) == 1:
                sql = (
                    "SELECT id, title, name FROM threads WHERE id = ?"
                    if entry.has_name_col
                    else "SELECT id, title, NULL FROM threads WHERE id = ?"
                )
            else:
                placeholders = ",".join("?" for _ in query_ids)
                sql = (
                    f"SELECT id, title, name FROM threads WHERE id IN ({placeholders})"
                    if entry.has_name_col
                    else f"SELECT id, title, NULL FROM threads WHERE id IN ({placeholders})"
                )

            fetched: dict[str, tuple[str, str]] = {qid: ("", "") for qid in query_ids}
            for row_id, raw_title, raw_name in connection.execute(sql, query_ids):
                sid_str = str(row_id)
                fetched[sid_str] = (
                    native_title_text(raw_name, sid_str),
                    native_title_text(raw_title, sid_str),
                )

            if len(entry.rows) + len(fetched) > _MAX_CACHED_DB_ROWS:
                entry.rows.clear()
            entry.rows.update(fetched)
            return entry.rows.get(session_id, ("", ""))
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                entry.has_threads_table = False
            return ("", "")
        except (OSError, sqlite3.Error):
            entry.has_threads_table = False
            return ("", "")
        finally:
            if connection is not None:
                connection.close()


def _codex_session_title(root: Path, session_id: str) -> Title:
    if not session_id:
        return ("", "")
    database = _resolve_codex_database(root)
    name, legacy_title = _codex_db_session_titles(root, database, session_id)
    # Modern desktop `title` usually contains the original prompt. `name`
    # and session_index.thread_name are the separately saved native names.
    if name:
        return (name, "codex_db_name")
    indexed_title = _codex_index_cached(root).get(session_id, "")
    if indexed_title:
        return (indexed_title, "codex_session_index")
    if legacy_title:
        return (legacy_title, "codex_db_title")
    return ("", "")


def _claude_titles(project: Path) -> dict[str, Title]:
    index = project / "sessions-index.json"

    def read() -> dict[str, Title]:
        try:
            data = json.loads(index.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entries = data.get("entries", []) if isinstance(data, dict) else []
        if not isinstance(entries, list):
            return {}
        result = {}
        for row in entries:
            if not isinstance(row, dict) or not isinstance(row.get("sessionId"), str):
                continue
            session_id = row["sessionId"]
            for field_name in ("customTitle", "aiTitle", "summary"):
                title = native_title_text(row.get(field_name), session_id)
                if title:
                    result[session_id] = (title, f"claude_index_{field_name}")
                    break
        return result

    return _cached("claude", project, [index], read)


def native_session_title(path: Path, backend: str, session_id: str) -> Title:
    if backend == "codex":
        root = _codex_home(path)
        return _codex_session_title(root, session_id) if root is not None else ("", "")
    if backend == "claude":
        return _claude_titles(path.parent).get(session_id, ("", ""))
    return "", ""

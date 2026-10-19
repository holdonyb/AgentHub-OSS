"""Read the names saved by each native tool, independently of transcript text."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

Title = tuple[str, str]
_cache: dict[tuple[str, str], tuple[tuple, dict[str, Title]]] = {}
_lock = threading.Lock()


def native_title_text(value: object, session_id: str) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value == session_id or re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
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


def _cached(kind: str, root: Path, paths: list[Path], reader: Callable[[], dict[str, Title]]) -> dict[str, Title]:
    key = (kind, str(root))
    signature = _signature(paths)
    with _lock:
        previous = _cache.get(key)
        if previous is not None and previous[0] == signature:
            return previous[1]
        titles = reader()
        if len(_cache) >= 16 and key not in _cache:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (signature, titles)
        return titles


def _codex_home(path: Path) -> Path | None:
    for parent in path.parents:
        if parent.name in {"sessions", "archived_sessions"}:
            return parent.parent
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


def _codex_database(path: Path) -> dict[str, tuple[str, str]]:
    if not path.is_file():
        return {}
    connection = None
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
        if not {"id", "title"}.issubset(columns):
            return {}
        # Identifiers are fixed here; old Codex databases have no `name` column.
        query = "SELECT id, title, name FROM threads" if "name" in columns else "SELECT id, title, NULL FROM threads"
        return {str(row[0]): (native_title_text(row[2], str(row[0])), native_title_text(row[1], str(row[0]))) for row in connection.execute(query)}
    except (OSError, sqlite3.Error):
        return {}
    finally:
        if connection is not None:
            connection.close()


def _codex_titles(root: Path) -> dict[str, Title]:
    try:
        databases = [path for path in root.glob("state_*.sqlite") if re.fullmatch(r"state_\d+\.sqlite", path.name)]
    except OSError:
        databases = []
    database = max(databases, key=lambda p: int(p.stem.split("_")[1]), default=root / "state_5.sqlite")
    index = root / "session_index.jsonl"

    def read() -> dict[str, Title]:
        indexed = _codex_index(index)
        stored = _codex_database(database)
        result = {}
        for session_id in indexed.keys() | stored.keys():
            name, legacy_title = stored.get(session_id, ("", ""))
            # Modern desktop `title` usually contains the original prompt. `name`
            # and session_index.thread_name are the separately saved native names.
            if name:
                result[session_id] = (name, "codex_db_name")
            elif indexed.get(session_id):
                result[session_id] = (indexed[session_id], "codex_session_index")
            elif legacy_title:
                result[session_id] = (legacy_title, "codex_db_title")
        return result

    return _cached("codex", root, [index, database, Path(str(database) + "-wal")], read)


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
            for field in ("customTitle", "aiTitle", "summary"):
                title = native_title_text(row.get(field), session_id)
                if title:
                    result[session_id] = (title, f"claude_index_{field}")
                    break
        return result

    return _cached("claude", project, [index], read)


def native_session_title(path: Path, backend: str, session_id: str) -> Title:
    if backend == "codex":
        root = _codex_home(path)
        return _codex_titles(root).get(session_id, ("", "")) if root is not None else ("", "")
    if backend == "claude":
        return _claude_titles(path.parent).get(session_id, ("", ""))
    return "", ""

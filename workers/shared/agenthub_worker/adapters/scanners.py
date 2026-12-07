"""Session discovery scanners for `agy`, `dsh`, `grok`, `gemini`, `qwen`, `pi`,
`codebuddy`, `workbuddy`, and AOAP/ACP open adapter plugins.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from agenthub_protocol.models import AgentTimelineItem, SessionSnapshot
from agenthub_worker.adapters.plugins import aoap_sessions_dir
from agenthub_worker.cli_resolver import build_sanitized_child_env, resolve_node_executable
from agenthub_worker.paths import (
    infer_claude_workspace_root_from_runtime_ref,
    normalize_workspace_root,
    project_name_from_root,
)

ZSTD_FRAME_MAGIC = 0xFD2FB528
ZSTD_SKIPPABLE_MAGIC_MIN = 0x184D2A50
ZSTD_SKIPPABLE_MAGIC_MAX = 0x184D2A5F


def _parse_ts(value: Any, fallback: datetime) -> datetime:
    if isinstance(value, (int, float)):
        seconds = value / 1000.0 if value > 10_000_000_000 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(tzinfo=None)
        except (OSError, OverflowError, ValueError):
            return fallback
    if isinstance(value, str) and value.strip():
        raw = value.strip().replace("Z", "+00:00")
        # Truncate >6 fractional digits (e.g. Go `.2572755+00:00` in agy SQLite) for Python 3.10 compat
        raw = re.sub(r"\.(\d{6})\d+", r".\1", raw)
        try:
            parsed = datetime.fromisoformat(raw)
            return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            return fallback
    return fallback


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                t = str(item.get("type") or "").lower()
                if t in {"", "text", "input_text", "output_text"} and isinstance(item.get("text"), str):
                    parts.append(item["text"].strip())
                elif isinstance(item.get("content"), (str, list, dict)):
                    sub = _extract_content_text(item["content"])
                    if sub:
                        parts.append(sub)
        return "\n".join(p for p in parts if p).strip()
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"].strip()
        if isinstance(content.get("content"), (str, list, dict)):
            return _extract_content_text(content["content"])
    return ""


def _compact(text: str, limit: int = 120) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return f"{collapsed[: limit - 3]}..."


def _build_session_snapshot(
    *,
    session_id: str,
    backend: str,
    workspace_root: str,
    runtime_session_ref: str,
    messages: list[dict[str, Any]],
    fallback_mtime: datetime,
    metadata: dict[str, Any],
    explicit_title: str = "",
    explicit_preview: str = "",
    explicit_status: str | None = None,
    session_role: str = "primary",
    parent_session_id: str | None = None,
    subagent_role: str | None = None,
    controls: dict[str, Any] | None = None,
) -> SessionSnapshot:
    normalized_root = normalize_workspace_root(workspace_root or ".")
    ordered = sorted(messages, key=lambda item: item["created_at"])
    last_msg = ordered[-1] if ordered else None
    last_conv = next(
        (m for m in reversed(ordered) if m["role"] in {"user", "assistant"} and m["text"]),
        None,
    )
    last_activity = last_msg["created_at"] if last_msg else fallback_mtime
    last_role = str(last_msg["role"]) if last_msg else ("assistant" if explicit_preview else "system")

    if explicit_status:
        status = explicit_status
    elif last_conv and last_conv["role"] == "assistant":
        status = "needs_reply"
    else:
        status = "ready"

    first_user_text = next((m["text"] for m in ordered if m["role"] == "user" and m["text"]), "")
    project_name = project_name_from_root(normalized_root)
    fallback_title = f"{project_name} · {backend} · {last_activity.strftime('%m-%d %H:%M')}"
    title_candidate = (
        explicit_title.strip()
        or _compact(first_user_text, 48)
        or _compact(explicit_preview, 48)
        or fallback_title
    )
    last_text = str(last_conv["text"]) if last_conv else explicit_preview.strip()
    preview_clean = _compact(last_text or explicit_preview, 120)
    if status == "running":
        activity_summary = f"正在执行：{_compact(preview_clean or '继续处理中', 110)}"
    elif status == "needs_reply":
        activity_summary = f"等你回复：{preview_clean or '需要你接一下'}"
    else:
        activity_summary = f"最近上下文：{preview_clean}" if preview_clean else "当前空闲"

    timeline: list[AgentTimelineItem] = []
    for idx, msg in enumerate(ordered, start=1):
        txt = str(msg.get("text") or "").strip()
        if not txt:
            continue
        kind = str(msg.get("kind") or "")
        role = str(msg.get("role") or "system")
        if role == "user":
            item_type = "user_message"
        elif role == "assistant":
            item_type = "assistant_message"
        elif kind == "reasoning":
            item_type = "reasoning"
        elif "error" in kind:
            item_type = "error"
        else:
            item_type = "tool_call"
        timeline.append(
            AgentTimelineItem(
                seq=idx,
                item_type=item_type,  # type: ignore[arg-type]
                role=role,
                text=txt,
                tool_call_id=str(msg.get("tool_call_id") or "") or None,
                tool_name=str(msg.get("tool_name") or "") or None,
                status="completed",
                payload={"kind": kind},
                created_at=msg["created_at"],
            )
        )

    return SessionSnapshot(
        session_id=session_id,
        backend=backend,
        workspace_root=normalized_root,
        project_name=project_name,
        runtime_session_ref=runtime_session_ref,
        status=status,
        session_role="subagent" if session_role == "subagent" else "primary",
        parent_session_id=parent_session_id,
        subagent_role=subagent_role,
        title=title_candidate,
        display_title=title_candidate,
        heuristic_title=title_candidate,
        activity_summary=activity_summary,
        last_message=last_text,
        last_activity_at=last_activity,
        last_role=last_role,
        controls=controls or {},
        runtime_metadata={"messages": ordered[-20:]},
        metadata=metadata,
        timeline=timeline,
    )


# ---------------------------------------------------------------------------
# 1. Antigravity CLI (`agy`) Session Scanner
# ---------------------------------------------------------------------------


def _file_uri_to_workspace_path(uri: str) -> str:
    cleaned = str(uri or "").strip()
    if not cleaned:
        return ""
    if cleaned.lower().startswith("file://"):
        parsed = urlsplit(cleaned)
        raw_path = unquote(parsed.path or "")
        # Windows `file:///e:/Work/...` -> `/e:/Work/...` -> `e:/Work/...`
        if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":" and raw_path[1].isalpha():
            raw_path = raw_path[1:]
        return normalize_workspace_root(raw_path) if raw_path else ""
    return normalize_workspace_root(unquote(cleaned))


def _parse_agy_workspace_uris(raw_uris: Any) -> str:
    if isinstance(raw_uris, list):
        candidates = raw_uris
    elif isinstance(raw_uris, str) and raw_uris.strip():
        text = raw_uris.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                candidates = parsed if isinstance(parsed, list) else [text]
            except ValueError:
                candidates = [text]
        else:
            candidates = [text]
    else:
        return ""
    for entry in candidates:
        resolved = _file_uri_to_workspace_path(str(entry or ""))
        if resolved:
            return resolved
    return ""


def _parse_agy_transcript(transcript_path: Path, fallback_dt: datetime) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if not transcript_path.is_file():
        return messages
    try:
        lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return messages
    for raw_line in lines[-300:]:
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        row_type = str(row.get("type") or "").strip().upper()
        ts = _parse_ts(row.get("created_at") or row.get("timestamp"), fallback_dt)
        if row_type == "USER_INPUT":
            text = _extract_content_text(row.get("content") or row.get("text"))
            if text:
                messages.append({"role": "user", "kind": "user", "text": text, "created_at": ts})
        elif row_type == "PLANNER_RESPONSE":
            thinking = str(row.get("thinking") or "").strip()
            if thinking:
                messages.append({"role": "system", "kind": "reasoning", "text": thinking, "created_at": ts})
            text = _extract_content_text(row.get("content") or row.get("text") or row.get("response"))
            if text:
                messages.append({"role": "assistant", "kind": "assistant", "text": text, "created_at": ts})
        elif row_type in {"TOOL_CALL", "ACTION"}:
            tool_name = str(row.get("tool_name") or row.get("name") or "tool").strip()
            detail = _extract_content_text(row.get("content") or row.get("arguments") or "")
            messages.append(
                {
                    "role": "system",
                    "kind": "action",
                    "tool_name": tool_name,
                    "text": f"调用工具: {tool_name}" + (f"\n{detail[:1000]}" if detail else ""),
                    "created_at": ts,
                }
            )
    return messages


@dataclass
class _ExtendedCandidate:
    backend: str
    cache_path: Path
    stat: Any
    workspace_hint: str | None
    parse_fn: Callable[[], SessionSnapshot | None]


_agy_db_row_cache: dict[str, tuple[tuple[int, int, int], list[tuple[dict[str, Any], str]], float]] = {}
_dsh_projcache_memo: dict[str, tuple[tuple[int, int], dict[str, dict[str, Any]]]] = {}
_gemini_projects_memo: dict[str, tuple[tuple[int, int], tuple[dict[str, str], dict[str, str]]]] = {}
_scanner_memo_lock = threading.Lock()


def _clear_extended_scanner_caches() -> None:
    with _scanner_memo_lock:
        _agy_db_row_cache.clear()
        _dsh_projcache_memo.clear()
        _gemini_projects_memo.clear()


def reset_discovery_snapshot_cache() -> None:
    from agenthub_worker import discovery as _discovery

    _clear_extended_scanner_caches()
    _discovery.reset_discovery_snapshot_cache()


def _agy_conversation_stat(
    row_dict: dict[str, Any],
    parent_id: str,
    transcript_path: Path,
    fallback_mtime: float,
) -> Any:
    from agenthub_worker.discovery import _CacheStat

    digest = hashlib.sha256()
    row_bytes = json.dumps(
        {"row": row_dict, "parent_id": parent_id},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8", errors="surrogatepass")
    digest.update(row_bytes)
    total_size = len(row_bytes)
    latest_mtime = fallback_mtime
    try:
        tst = transcript_path.stat()
        tsize = int(tst.st_size)
        tmtime_ns = int(getattr(tst, "st_mtime_ns", int(tst.st_mtime * 1_000_000_000)))
        total_size += tsize
        latest_mtime = max(latest_mtime, tst.st_mtime)
        digest.update(f"|transcript:{tsize}:{tmtime_ns}".encode("utf-8"))
    except OSError:
        digest.update(b"|transcript:missing")
    sig = int.from_bytes(digest.digest()[:8], "big") & ((1 << 63) - 1)
    return _CacheStat(st_size=total_size, st_mtime=latest_mtime, st_mtime_ns=sig)


def _find_agy_db_candidates(search_roots: list[Path] | None) -> list[Path]:
    db_candidates: list[Path] = []
    seen_dbs: set[str] = set()

    def add_db(candidate: Path) -> None:
        if not candidate.is_file():
            return
        key = str(candidate.resolve()).lower()
        if key not in seen_dbs:
            seen_dbs.add(key)
            db_candidates.append(candidate)

    explicit_dir = os.getenv("AGENTHUB_AGY_DATA_DIR", "").strip()
    if explicit_dir:
        add_db(Path(explicit_dir) / "conversation_summaries.db")
        add_db(Path(explicit_dir) / "state.vscdb")

    for root in search_roots or []:
        if root.is_file() and root.name.lower() in {"conversation_summaries.db", "state.vscdb"}:
            add_db(root)
        elif root.is_dir():
            for db_name in ("conversation_summaries.db", "state.vscdb"):
                add_db(root / db_name)
                add_db(root / "antigravity-cli" / db_name)
                add_db(root / ".gemini" / "antigravity-cli" / db_name)

    if not search_roots:
        home = Path(os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home()))
        add_db(home / ".gemini" / "antigravity-cli" / "conversation_summaries.db")
        add_db(home / ".gemini" / "antigravity-cli" / "state.vscdb")

    return db_candidates


def _load_agy_db_rows(db_path: Path, limit: int) -> tuple[list[tuple[dict[str, Any], str]], float]:
    from agenthub_worker.discovery import _sqlite_wal_stat, discovery_cache_disabled

    wal_stat = _sqlite_wal_stat(db_path)
    sig = (wal_stat.st_size, wal_stat.st_mtime_ns, int(limit))
    cache_key = str(db_path.resolve()).lower()
    if not discovery_cache_disabled():
        with _scanner_memo_lock:
            cached = _agy_db_row_cache.get(cache_key)
            if cached is not None and cached[0] == sig:
                return list(cached[1]), cached[2]

    conn: sqlite3.Connection | None = None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "conversation_summaries" not in tables:
            return [], wal_stat.st_mtime
        columns = {
            str(r[1])
            for r in conn.execute('PRAGMA table_info("conversation_summaries")').fetchall()
        }
        if "conversation_id" not in columns:
            return [], wal_stat.st_mtime
        wanted = [
            col
            for col in (
                "conversation_id",
                "title",
                "preview",
                "last_modified_time",
                "workspace_uris",
                "status",
                "parent_conversation_id",
                "nesting_depth",
                "agent_name",
                "app_data_dir",
            )
            if col in columns
        ]
        order_clause = "ORDER BY last_modified_time DESC" if "last_modified_time" in columns else ""
        query = f"SELECT {', '.join(wanted)} FROM conversation_summaries {order_clause} LIMIT ?"
        rows = conn.execute(query, (limit,)).fetchall()
        parent_lookup: dict[str, str] = {}
        if "conversation_parents" in tables:
            try:
                for prow in conn.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall():
                    if prow[0] and prow[1]:
                        parent_lookup[str(prow[0])] = str(prow[1])
            except sqlite3.Error:
                pass
    except (OSError, sqlite3.Error):
        return [], wal_stat.st_mtime
    finally:
        if conn is not None:
            conn.close()

    extracted: list[tuple[dict[str, Any], str]] = []
    for row in rows:
        rdict = dict(row)
        cid = str(rdict.get("conversation_id") or "").strip()
        if not cid:
            continue
        pid = str(rdict.get("parent_conversation_id") or parent_lookup.get(cid) or "").strip()
        extracted.append((rdict, pid))

    fallback_mtime = wal_stat.st_mtime or db_path.stat().st_mtime
    if not discovery_cache_disabled():
        with _scanner_memo_lock:
            _agy_db_row_cache[cache_key] = (sig, list(extracted), fallback_mtime)
    return extracted, fallback_mtime


def _build_agy_snapshot_uncached(
    *,
    conv_id: str,
    row_dict: dict[str, Any],
    parent_id: str,
    db_path: Path,
    agy_root: Path,
    transcript_path: Path,
    workspace_root: str,
    fallback_mtime_ts: float,
) -> SessionSnapshot:
    from agenthub_worker import discovery as _discovery

    fallback_mtime = datetime.fromtimestamp(fallback_mtime_ts)
    last_dt = _parse_ts(row_dict.get("last_modified_time"), fallback_mtime)
    latest_file_ts = fallback_mtime_ts
    if transcript_path.is_file():
        try:
            latest_file_ts = max(latest_file_ts, transcript_path.stat().st_mtime)
        except OSError:
            pass
    latest_file_utc = datetime.fromtimestamp(latest_file_ts, tz=timezone.utc).replace(tzinfo=None)
    effective_activity_utc = max(last_dt, latest_file_utc)

    raw_status = str(row_dict.get("status") or "").strip()
    explicit_status: str | None = None
    if raw_status == "CASCADE_RUN_STATUS_RUNNING":
        stale_secs = _discovery._env_int(
            "AGENTHUB_DISCOVERY_RUNNING_STALE_SECONDS",
            _discovery.DEFAULT_RUNNING_STALE_SECONDS,
        )
        now_naive = _discovery.datetime.now(timezone.utc).replace(tzinfo=None)
        if effective_activity_utc >= now_naive - timedelta(seconds=stale_secs):
            explicit_status = "running"

    try:
        nesting_depth = int(row_dict.get("nesting_depth") or 0)
    except (TypeError, ValueError):
        nesting_depth = 0
    agent_name = str(row_dict.get("agent_name") or "").strip()
    is_subagent = nesting_depth > 0 or bool(parent_id) or bool(agent_name)
    messages = _parse_agy_transcript(transcript_path, last_dt)

    snapshot = _build_session_snapshot(
        session_id=conv_id,
        backend="agy",
        workspace_root=workspace_root,
        runtime_session_ref=str(transcript_path if transcript_path.is_file() else db_path),
        messages=messages,
        fallback_mtime=last_dt,
        metadata={
            "source": "agy_sqlite",
            "db_path": str(db_path),
            "transcript_path": str(transcript_path) if transcript_path.is_file() else None,
            "nesting_depth": nesting_depth,
        },
        explicit_title=str(row_dict.get("title") or ""),
        explicit_preview=str(row_dict.get("preview") or ""),
        explicit_status=explicit_status,
        session_role="subagent" if is_subagent else "primary",
        parent_session_id=parent_id or None,
        subagent_role=(agent_name or "subagent") if is_subagent else None,
    )
    if (
        explicit_status == "running"
        and snapshot.last_activity_at is not None
        and snapshot.last_activity_at < effective_activity_utc
    ):
        snapshot.last_activity_at = effective_activity_utc
    return snapshot


def _collect_agy_candidates(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 80,
) -> list[_ExtendedCandidate]:
    from agenthub_worker.discovery import _cached_session_snapshot

    db_candidates = _find_agy_db_candidates(search_roots)
    candidates: list[_ExtendedCandidate] = []
    seen_ids: set[str] = set()

    for db_path in db_candidates:
        agy_root = db_path.parent
        rows_and_parents, fallback_mtime_ts = _load_agy_db_rows(db_path, limit)
        for row_dict, parent_id in rows_and_parents:
            conv_id = str(row_dict.get("conversation_id") or "").strip()
            if not conv_id or conv_id in seen_ids:
                continue
            seen_ids.add(conv_id)

            workspace_root = _parse_agy_workspace_uris(row_dict.get("workspace_uris")) or str(agy_root)
            data_dir_raw = str(row_dict.get("app_data_dir") or "").strip()
            data_dir = Path(data_dir_raw) if data_dir_raw and Path(data_dir_raw).is_dir() else agy_root
            transcript_path = data_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            vpath = Path(f"{db_path}::agy::{conv_id}")
            conv_stat = _agy_conversation_stat(row_dict, parent_id, transcript_path, fallback_mtime_ts)

            def _make_thunk(
                _vpath: Path = vpath,
                _stat: Any = conv_stat,
                _cid: str = conv_id,
                _row: dict[str, Any] = row_dict,
                _pid: str = parent_id,
                _db: Path = db_path,
                _aroot: Path = agy_root,
                _tpath: Path = transcript_path,
                _wroot: str = workspace_root,
                _fmtime: float = fallback_mtime_ts,
            ) -> Callable[[], SessionSnapshot | None]:
                return lambda: _cached_session_snapshot(
                    _vpath,
                    "agy",
                    lambda _p, _s: _build_agy_snapshot_uncached(
                        conv_id=_cid,
                        row_dict=_row,
                        parent_id=_pid,
                        db_path=_db,
                        agy_root=_aroot,
                        transcript_path=_tpath,
                        workspace_root=_wroot,
                        fallback_mtime_ts=_fmtime,
                    ),
                    stat=_stat,
                )

            candidates.append(
                _ExtendedCandidate(
                    backend="agy",
                    cache_path=vpath,
                    stat=conv_stat,
                    workspace_hint=workspace_root,
                    parse_fn=_make_thunk(),
                )
            )
    return candidates


def discover_agy_sessions(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 80,
) -> list[SessionSnapshot]:
    snapshots: list[SessionSnapshot] = []
    for cand in _collect_agy_candidates(search_roots, limit=limit):
        try:
            snap = cand.parse_fn()
        except Exception:
            continue
        if snap is not None:
            snapshots.append(snap)
    return snapshots


# ---------------------------------------------------------------------------
# 2. DeepSeek Harness (`dsh`) Multi-Frame Zstd Session Scanner
# ---------------------------------------------------------------------------


def scan_zstd_frames(buffer: bytes) -> list[tuple[int, int]]:
    """Locate complete concatenated RFC 8878 Zstandard frame `[start, end)` byte slices."""
    frames: list[tuple[int, int]] = []
    offset = 0
    total = len(buffer)
    while offset + 4 <= total:
        start = offset
        magic = int.from_bytes(buffer[offset : offset + 4], "little")
        if ZSTD_SKIPPABLE_MAGIC_MIN <= magic <= ZSTD_SKIPPABLE_MAGIC_MAX:
            if offset + 8 > total:
                break
            skip_size = int.from_bytes(buffer[offset + 4 : offset + 8], "little")
            if offset + 8 + skip_size > total:
                break
            offset += 8 + skip_size
            continue
        if magic != ZSTD_FRAME_MAGIC:
            break
        offset += 4
        if offset >= total:
            break
        descriptor = buffer[offset]
        offset += 1
        fcs_flag = descriptor >> 6
        single_segment = (descriptor & 0x20) != 0
        checksum_flag = (descriptor & 0x04) != 0
        dict_flag = descriptor & 0x03
        dict_bytes = 4 if dict_flag == 3 else dict_flag
        fcs_bytes = (1 if single_segment else 0) if fcs_flag == 0 else (1 << fcs_flag)
        rem_header = (0 if single_segment else 1) + dict_bytes + fcs_bytes
        if total - offset < rem_header:
            break
        offset += rem_header
        complete = False
        while offset + 3 <= total:
            block_header = int.from_bytes(buffer[offset : offset + 3], "little")
            offset += 3
            last_block = (block_header & 1) != 0
            block_type = (block_header >> 1) & 3
            block_size = block_header >> 3
            if block_type == 3:
                break
            payload_bytes = 1 if block_type == 1 else block_size
            if total - offset < payload_bytes:
                break
            offset += payload_bytes
            if last_block:
                complete = True
                break
        if not complete:
            break
        if checksum_flag:
            if total - offset < 4:
                break
            offset += 4
        frames.append((start, offset))
    return frames


def decompress_concatenated_zstd(data: bytes) -> bytes:
    """Decompress single or concatenated Zstandard frames via Python 3.14, `zstandard`, or Node >=22."""
    if not data:
        return b""
    frames = scan_zstd_frames(data)

    # 1. Python 3.14+ stdlib `compression.zstd`
    try:
        from compression import zstd as py_zstd  # type: ignore[import-not-found]

        if frames:
            return b"".join(py_zstd.decompress(data[s:e]) for s, e in frames)
        return py_zstd.decompress(data)
    except Exception:
        pass

    # 2. `zstandard` package if installed
    try:
        import zstandard  # type: ignore[import-not-found]

        dctx = zstandard.ZstdDecompressor()
        if frames:
            chunks: list[bytes] = []
            for s, e in frames:
                try:
                    chunks.append(dctx.decompress(data[s:e]))
                except zstandard.ZstdError:
                    with dctx.stream_reader(io.BytesIO(data[s:e])) as reader:
                        chunks.append(reader.read())
            return b"".join(chunks)
        with dctx.stream_reader(io.BytesIO(data), read_across_frames=True) as reader:
            return reader.read()
    except Exception:
        pass

    # 3. Node >=22 `node:zlib` multi-frame fallback
    node22 = resolve_node_executable(22)
    if node22 is None:
        raise RuntimeError("Cannot decompress Zstandard session log: need Python 3.14+, zstandard, or Node >=22")

    node_multi_frame_js = (
        'const z=require("node:zlib");const cs=[];process.stdin.on("data",c=>cs.push(c));'
        'process.stdin.on("end",()=>{const b=Buffer.concat(cs);const fs=JSON.parse(process.argv[1]);'
        'if(fs.length){for(const [s,e] of fs){process.stdout.write(z.zstdDecompressSync(b.subarray(s,e)));}}'
        'else{process.stdout.write(z.zstdDecompressSync(b));}});'
    )
    if frames:
        completed = subprocess.run(
            [node22, "-e", node_multi_frame_js, json.dumps(frames)],
            input=data,
            capture_output=True,
            timeout=15,
            check=False,
            env=build_sanitized_child_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode == 0:
            return completed.stdout

    # Fallback stream pipe for non-standard Zstd streams
    completed_stream = subprocess.run(
        [
            node22,
            "-e",
            "process.stdin.pipe(require('node:zlib').createZstdDecompress()).pipe(process.stdout)",
        ],
        input=data,
        capture_output=True,
        timeout=15,
        check=False,
        env=build_sanitized_child_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed_stream.returncode != 0:
        raise RuntimeError(
            f"Node Zstd decompression failed: {completed_stream.stderr.decode('utf-8', errors='replace')[:400]}"
        )
    return completed_stream.stdout


def _load_dsh_projcache(dsh_root: Path) -> dict[str, dict[str, Any]]:
    cache_path = dsh_root / "storages" / "session_projcache.json"
    if not cache_path.is_file():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}

    sessions_table = raw
    if isinstance(raw.get("tables"), dict) and isinstance(raw["tables"].get("sessions"), dict):
        sessions_table = raw["tables"]["sessions"]
    elif isinstance(raw.get("sessions"), dict):
        sessions_table = raw["sessions"]

    extracted: dict[str, dict[str, Any]] = {}
    for session_key, entry in sessions_table.items():
        if not isinstance(entry, dict):
            continue
        identity = entry.get("identity") if isinstance(entry.get("identity"), dict) else entry
        rows = entry.get("rows") if isinstance(entry.get("rows"), dict) else {}
        title_row = rows.get("title")
        title_val = ""
        if isinstance(title_row, dict) and isinstance(title_row.get("val"), str):
            title_val = title_row["val"].strip()
        elif isinstance(entry.get("title"), str):
            title_val = entry["title"].strip()
        extracted[str(session_key)] = {
            "cwd": str(identity.get("cwd") or entry.get("cwd") or "").strip(),
            "createdAt": identity.get("createdAt") or entry.get("createdAt"),
            "title": title_val,
        }
    return extracted


def _load_dsh_projcache_memoized(dsh_root: Path) -> dict[str, dict[str, Any]]:
    from agenthub_worker.discovery import discovery_cache_disabled

    cache_path = dsh_root / "storages" / "session_projcache.json"
    try:
        st = cache_path.stat()
    except OSError:
        return {}
    sig = (int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))))
    key = str(cache_path.resolve()).lower()
    if not discovery_cache_disabled():
        with _scanner_memo_lock:
            cached = _dsh_projcache_memo.get(key)
            if cached is not None and cached[0] == sig:
                return cached[1]
    loaded = _load_dsh_projcache(dsh_root)
    if not discovery_cache_disabled():
        with _scanner_memo_lock:
            _dsh_projcache_memo[key] = (sig, loaded)
    return loaded


def _dsh_file_stat(path: Path, projcache: dict[str, dict[str, Any]] | None) -> Any:
    from agenthub_worker.discovery import _CacheStat

    st = path.stat()
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
    cached_info = (projcache or {}).get(path.parent.name)
    if not cached_info:
        return st
    marker = f"{mtime_ns}|{cached_info.get('cwd') or ''}|{cached_info.get('title') or ''}".encode(
        "utf-8", errors="surrogatepass"
    )
    sig = int.from_bytes(hashlib.sha256(marker).digest()[:8], "big") & ((1 << 63) - 1)
    return _CacheStat(st_size=int(st.st_size), st_mtime=st.st_mtime, st_mtime_ns=sig)


def _parse_dsh_session_file_uncached(
    path: Path,
    stat: Any,
    *,
    projcache: dict[str, dict[str, Any]] | None = None,
) -> SessionSnapshot:
    fallback_dt = datetime.fromtimestamp(stat.st_mtime)
    if path.name.lower().endswith(".zstd"):
        raw_text = decompress_concatenated_zstd(path.read_bytes()).decode("utf-8", errors="replace")
    else:
        raw_text = path.read_text(encoding="utf-8", errors="replace")

    session_id = path.parent.name
    workspace_root = ""
    explicit_title = ""
    session_role = "primary"
    parent_session_id: str | None = None
    subagent_role: str | None = None
    messages: list[dict[str, Any]] = []

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ev_type = str(row.get("type") or "").strip()
        ts = _parse_ts(row.get("time") or row.get("createdAt") or row.get("timestamp"), fallback_dt)
        data = row.get("data") if isinstance(row.get("data"), dict) else {}

        if ev_type == "session":
            session_id = str(row.get("id") or session_id).strip() or session_id
            workspace_root = str(row.get("cwd") or workspace_root).strip()
            origin = str(row.get("origin") or "").strip().lower()
            parent_raw = str(row.get("parentSession") or row.get("parent_session_id") or "").strip()
            try:
                depth = int(row.get("delegationDepth") or 0)
            except (TypeError, ValueError):
                depth = 0
            preset = str(row.get("agentPreset") or row.get("subagent_role") or "").strip()
            if origin == "subagent" or bool(parent_raw) or depth > 0:
                session_role = "subagent"
                parent_session_id = parent_raw or None
                subagent_role = preset or "subagent"
            continue

        if ev_type == "session/title":
            t_val = str(data.get("title") or "").strip()
            if t_val:
                explicit_title = t_val
            continue

        if ev_type in {"user/message", "user"}:
            text = _extract_content_text(data.get("content") or row.get("content"))
            if text:
                messages.append({"role": "user", "kind": "user", "text": text, "created_at": ts})
            continue

        if ev_type in {"assistant/message", "assistant"}:
            msg_obj = data.get("message") if isinstance(data.get("message"), dict) else row
            text = _extract_content_text(msg_obj.get("content") or data.get("content"))
            if text:
                messages.append({"role": "assistant", "kind": "assistant", "text": text, "created_at": ts})
            continue

        if ev_type == "tool/call":
            tool_name = str(data.get("name") or "tool").strip()
            args_txt = _extract_content_text(data.get("arguments") or "")
            messages.append(
                {
                    "role": "system",
                    "kind": "action",
                    "tool_name": tool_name,
                    "tool_call_id": str(data.get("callId") or ""),
                    "text": f"调用工具: {tool_name}" + (f"\n{args_txt[:800]}" if args_txt else ""),
                    "created_at": ts,
                }
            )

    cached_info = (projcache or {}).get(session_id) or (projcache or {}).get(path.parent.name) or {}
    if not workspace_root:
        workspace_root = str(cached_info.get("cwd") or path.parent)
    if not explicit_title and cached_info.get("title"):
        explicit_title = str(cached_info["title"])

    return _build_session_snapshot(
        session_id=session_id,
        backend="dsh",
        workspace_root=workspace_root,
        runtime_session_ref=str(path),
        messages=messages,
        fallback_mtime=fallback_dt,
        metadata={"source": "dsh_zstd" if path.name.endswith(".zstd") else "dsh_jsonl", "path": str(path)},
        explicit_title=explicit_title,
        session_role=session_role,
        parent_session_id=parent_session_id,
        subagent_role=subagent_role,
    )


def parse_dsh_session_file(path: Path, *, projcache: dict[str, dict[str, Any]] | None = None) -> SessionSnapshot:
    from agenthub_worker.discovery import _cached_session_snapshot

    stat = _dsh_file_stat(path, projcache)
    return _cached_session_snapshot(
        path,
        "dsh",
        lambda _p, _s: _parse_dsh_session_file_uncached(path, _s, projcache=projcache),
        stat=stat,
    )


def _collect_dsh_candidates(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 60,
) -> list[_ExtendedCandidate]:
    dsh_roots: list[Path] = []
    seen_roots: set[str] = set()

    def add_root(candidate: Path) -> None:
        if not candidate.exists():
            return
        key = str(candidate.resolve()).lower()
        if key not in seen_roots:
            seen_roots.add(key)
            dsh_roots.append(candidate)

    for root in search_roots or []:
        if root.is_file() and root.name in {"session.jsonl.zstd", "session.jsonl"}:
            # `<dsh_root>/sessions/--proj--/session-uuid/session.jsonl.zstd`
            if len(root.parents) >= 3 and root.parents[2].name == "sessions":
                add_root(root.parents[3])
            else:
                add_root(root.parent)
        elif root.is_dir():
            if (root / "storages" / "session_projcache.json").exists() or (root / "sessions").is_dir():
                if root.name.lower() in {".dsh", "dsh-home"} or (root / "storages").is_dir():
                    add_root(root)
            for sub_name in (".dsh", "dsh-home"):
                if (root / sub_name).is_dir():
                    add_root(root / sub_name)

    if not search_roots:
        dsh_env = os.getenv("DSH_HOME", "").strip()
        if dsh_env:
            add_root(Path(dsh_env))
        home = Path(os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home()))
        add_root(home / ".dsh")
        add_root(Path("E:/dsh-home"))

    result: list[_ExtendedCandidate] = []
    seen_files: set[str] = set()
    for dsh_root in dsh_roots:
        projcache = _load_dsh_projcache_memoized(dsh_root)
        sessions_dir = dsh_root / "sessions"
        file_candidates: list[tuple[float, Path]] = []
        scan_base = sessions_dir if sessions_dir.is_dir() else dsh_root
        try:
            for pattern in ("*/*/session.jsonl.zstd", "*/*/session.jsonl", "session.jsonl.zstd", "session.jsonl"):
                for file_path in scan_base.glob(pattern):
                    if file_path.is_file():
                        file_candidates.append((file_path.stat().st_mtime, file_path))
        except OSError:
            continue
        file_candidates.sort(key=lambda item: item[0], reverse=True)
        for _mtime, file_path in file_candidates[:limit]:
            fkey = str(file_path.resolve()).lower()
            if fkey in seen_files:
                continue
            seen_files.add(fkey)
            try:
                fstat = _dsh_file_stat(file_path, projcache)
            except OSError:
                continue
            hint_cwd = str((projcache.get(file_path.parent.name) or {}).get("cwd") or "").strip() or None
            result.append(
                _ExtendedCandidate(
                    backend="dsh",
                    cache_path=file_path,
                    stat=fstat,
                    workspace_hint=hint_cwd,
                    parse_fn=lambda _fp=file_path, _pc=projcache: parse_dsh_session_file(_fp, projcache=_pc),
                )
            )
    return result


def discover_dsh_sessions(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 60,
) -> list[SessionSnapshot]:
    snapshots: list[SessionSnapshot] = []
    seen_ids: set[str] = set()
    for cand in _collect_dsh_candidates(search_roots, limit=limit):
        try:
            snap = cand.parse_fn()
        except Exception:
            continue
        if snap is None or snap.session_id in seen_ids:
            continue
        seen_ids.add(snap.session_id)
        snapshots.append(snap)
    return snapshots


# ---------------------------------------------------------------------------
# 3. xAI Grok CLI (`grok`) Session Scanner
# ---------------------------------------------------------------------------


def _grok_dir_source(session_dir: Path) -> tuple[Path, Any] | None:
    from agenthub_worker.discovery import _combined_cache_stat

    summary_path = session_dir / "summary.json"
    history_path = session_dir / "chat_history.jsonl"
    events_path = session_dir / "events.jsonl"
    if not (summary_path.is_file() or history_path.is_file()):
        return None
    cache_path = history_path if history_path.is_file() else summary_path
    return cache_path, _combined_cache_stat([summary_path, history_path, events_path])


def _parse_grok_session_dir_uncached(session_dir: Path, _stat: Any) -> SessionSnapshot:
    summary_path = session_dir / "summary.json"
    history_path = session_dir / "chat_history.jsonl"
    events_path = session_dir / "events.jsonl"
    if not (summary_path.is_file() or history_path.is_file()):
        raise ValueError(f"missing grok session files in {session_dir}")

    stat_target = history_path if history_path.is_file() else summary_path
    fallback_dt = datetime.fromtimestamp(stat_target.stat().st_mtime)

    summary: dict[str, Any] = {}
    if summary_path.is_file():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                summary = loaded
        except (OSError, ValueError):
            summary = {}

    info = summary.get("info") if isinstance(summary.get("info"), dict) else {}
    session_id = str(info.get("id") or summary.get("id") or summary.get("session_id") or session_dir.name).strip()
    decoded_parent_cwd = unquote(session_dir.parent.name)
    workspace_root = str(info.get("cwd") or summary.get("cwd") or decoded_parent_cwd or session_dir.parent).strip()
    last_dt = _parse_ts(summary.get("updated_at") or summary.get("created_at"), fallback_dt)
    explicit_title = str(summary.get("title") or summary.get("session_summary") or "").strip()

    parent_sid = str(summary.get("parent_session_id") or info.get("parent_session_id") or "").strip()
    agent_name = str(summary.get("agent_name") or "").strip()
    session_role = "subagent" if bool(parent_sid) or str(summary.get("origin") or "") == "subagent" else "primary"
    subagent_role: str | None = (agent_name or "subagent") if session_role == "subagent" else None

    messages: list[dict[str, Any]] = []
    synthetic_user_messages: list[dict[str, Any]] = []
    if history_path.is_file():
        try:
            lines = history_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for _idx, raw_line in enumerate(lines):
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            row_type = str(row.get("type") or row.get("role") or "").strip().lower()
            ts = _parse_ts(row.get("timestamp") or row.get("ts"), last_dt)
            if row_type == "system":
                continue
            if row_type == "user":
                text = _extract_content_text(row.get("content"))
                if not text:
                    continue
                entry = {"role": "user", "kind": "user", "text": text, "created_at": ts}
                if row.get("synthetic_reason"):
                    synthetic_user_messages.append(entry)
                else:
                    messages.append(entry)
            elif row_type == "assistant":
                text = _extract_content_text(row.get("content"))
                if text:
                    messages.append({"role": "assistant", "kind": "assistant", "text": text, "created_at": ts})
            elif row_type == "reasoning":
                text = _extract_content_text(row.get("summary") or row.get("content"))
                if text:
                    messages.append({"role": "system", "kind": "reasoning", "text": text, "created_at": ts})
            elif row_type in {"tool_call", "function_call"}:
                tname = str(row.get("name") or "tool").strip()
                messages.append({"role": "system", "kind": "action", "tool_name": tname, "text": f"调用工具: {tname}", "created_at": ts})

    if not any(m["role"] == "user" for m in messages) and synthetic_user_messages:
        messages.insert(0, synthetic_user_messages[0])

    if events_path.is_file():
        try:
            for raw_line in events_path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]:
                if not raw_line.strip():
                    continue
                ev = json.loads(raw_line)
                if not isinstance(ev, dict):
                    continue
                if ev.get("ts"):
                    last_dt = max(last_dt, _parse_ts(ev.get("ts"), last_dt))
                rel = ev.get("session_relationship")
                if isinstance(rel, dict) and (rel.get("kind") == "subagent" or rel.get("parent_session_id")):
                    session_role = "subagent"
                    parent_sid = str(rel.get("parent_session_id") or parent_sid).strip()
                    subagent_role = str(rel.get("agent_role") or agent_name or "subagent")
        except (OSError, ValueError):
            pass

    controls: dict[str, Any] = {}
    if summary.get("current_model_id"):
        controls["model"] = str(summary["current_model_id"])
    if summary.get("reasoning_effort"):
        controls["reasoning_effort"] = str(summary["reasoning_effort"])

    return _build_session_snapshot(
        session_id=session_id,
        backend="grok",
        workspace_root=workspace_root,
        runtime_session_ref=str(session_dir),
        messages=messages,
        fallback_mtime=last_dt,
        metadata={"source": "grok_session", "path": str(session_dir)},
        explicit_title=explicit_title,
        session_role=session_role,
        parent_session_id=parent_sid or None,
        subagent_role=subagent_role,
        controls=controls,
    )


def parse_grok_session_dir(session_dir: Path) -> SessionSnapshot | None:
    from agenthub_worker.discovery import _cached_session_snapshot

    src = _grok_dir_source(session_dir)
    if src is None:
        return None
    cache_path, stat = src
    try:
        return _cached_session_snapshot(
            cache_path,
            "grok",
            lambda _p, _s: _parse_grok_session_dir_uncached(session_dir, _s),
            stat=stat,
        )
    except (OSError, ValueError):
        return None


def _collect_grok_candidates(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 60,
) -> list[_ExtendedCandidate]:
    sessions_roots: list[Path] = []
    seen_roots: set[str] = set()

    def add_root(candidate: Path) -> None:
        if not candidate.is_dir():
            return
        key = str(candidate.resolve()).lower()
        if key not in seen_roots:
            seen_roots.add(key)
            sessions_roots.append(candidate)

    for root in search_roots or []:
        if not root.exists():
            continue
        if root.is_dir():
            if root.name.lower() == "sessions" and root.parent.name.lower() == ".grok":
                add_root(root)
            elif root.name.lower() == ".grok" and (root / "sessions").is_dir():
                add_root(root / "sessions")
            elif (root / ".grok" / "sessions").is_dir():
                add_root(root / ".grok" / "sessions")

    if not search_roots:
        grok_home = Path(os.getenv("GROK_HOME") or (Path(os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home())) / ".grok"))
        add_root(grok_home / "sessions")

    dir_candidates: list[tuple[float, Path]] = []
    for sroot in sessions_roots:
        try:
            for session_dir in sroot.glob("*/*"):
                if session_dir.is_dir() and ((session_dir / "summary.json").is_file() or (session_dir / "chat_history.jsonl").is_file()):
                    target = (session_dir / "chat_history.jsonl") if (session_dir / "chat_history.jsonl").is_file() else (session_dir / "summary.json")
                    dir_candidates.append((target.stat().st_mtime, session_dir))
        except OSError:
            continue

    dir_candidates.sort(key=lambda item: item[0], reverse=True)
    result: list[_ExtendedCandidate] = []
    seen_dirs: set[str] = set()
    for _mtime, session_dir in dir_candidates[:limit]:
        dkey = str(session_dir.resolve()).lower()
        if dkey in seen_dirs:
            continue
        seen_dirs.add(dkey)
        src = _grok_dir_source(session_dir)
        if src is None:
            continue
        cache_path, stat = src
        result.append(
            _ExtendedCandidate(
                backend="grok",
                cache_path=cache_path,
                stat=stat,
                workspace_hint=None,
                parse_fn=lambda _sd=session_dir: parse_grok_session_dir(_sd),
            )
        )
    return result


def discover_grok_sessions(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 60,
) -> list[SessionSnapshot]:
    snapshots: list[SessionSnapshot] = []
    seen_ids: set[str] = set()
    for cand in _collect_grok_candidates(search_roots, limit=limit):
        snap = cand.parse_fn()
        if snap is None or snap.session_id in seen_ids:
            continue
        seen_ids.add(snap.session_id)
        snapshots.append(snap)
    return snapshots


# ---------------------------------------------------------------------------
# 4. Gemini CLI (`gemini`) & Qwen Code (`qwen`) `$set` / `$push` State Scanners
# ---------------------------------------------------------------------------


def _apply_dot_set(state: dict[str, Any], key_path: str, value: Any) -> None:
    if "." not in key_path:
        state[key_path] = value
        return
    parts = key_path.split(".")
    cursor: Any = state
    for idx, part in enumerate(parts[:-1]):
        next_part = parts[idx + 1]
        if isinstance(cursor, list):
            try:
                list_idx = int(part)
            except ValueError:
                return
            while len(cursor) <= list_idx:
                cursor.append({} if not next_part.isdigit() else [])
            cursor = cursor[list_idx]
        elif isinstance(cursor, dict):
            if part not in cursor or not isinstance(cursor[part], (dict, list)):
                cursor[part] = [] if next_part.isdigit() else {}
            cursor = cursor[part]
        else:
            return
    final_key = parts[-1]
    if isinstance(cursor, list):
        try:
            final_idx = int(final_key)
        except ValueError:
            return
        while len(cursor) <= final_idx:
            cursor.append(None)
        cursor[final_idx] = value
    elif isinstance(cursor, dict):
        cursor[final_key] = value


def materialize_gemini_session_state(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Materialize Gemini/Qwen JSONL incremental `$set` and `$push` state mutations."""
    state: dict[str, Any] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        has_ops = False
        if isinstance(row.get("$set"), dict):
            has_ops = True
            for key, val in row["$set"].items():
                _apply_dot_set(state, str(key), val)
        if isinstance(row.get("$push"), dict):
            has_ops = True
            for key, val in row["$push"].items():
                target = state.get(key)
                if not isinstance(target, list):
                    target = []
                    state[key] = target
                if isinstance(val, dict) and isinstance(val.get("$each"), list):
                    target.extend(val["$each"])
                else:
                    target.append(val)
        if not has_ops:
            for key, val in row.items():
                if not str(key).startswith("$"):
                    state[key] = val
    return state


def _load_gemini_projects_map(provider_home: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Return `(slug_to_path, hash_to_path)` from `<provider_home>/projects.json`."""
    slug_map: dict[str, str] = {}
    hash_map: dict[str, str] = {}
    projects_file = provider_home / "projects.json"
    if not projects_file.is_file():
        return slug_map, hash_map
    try:
        data = json.loads(projects_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return slug_map, hash_map
    projects = data.get("projects") if isinstance(data, dict) and isinstance(data.get("projects"), dict) else data
    if not isinstance(projects, dict):
        return slug_map, hash_map

    for raw_k, raw_v in projects.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            continue
        k_is_path = ("/" in raw_k or "\\" in raw_k or (len(raw_k) >= 2 and raw_k[1] == ":"))
        v_is_path = ("/" in raw_v or "\\" in raw_v or (len(raw_v) >= 2 and raw_v[1] == ":"))
        if k_is_path and not v_is_path:
            workspace_path, slug = raw_k, raw_v
        elif v_is_path and not k_is_path:
            slug, workspace_path = raw_k, raw_v
        else:
            workspace_path, slug = raw_k, raw_v
        norm = normalize_workspace_root(workspace_path)
        slug_map[slug] = norm
        slug_map[slug.lower()] = norm
        for variant in (workspace_path, norm, workspace_path.lower(), norm.lower()):
            digest = hashlib.sha256(variant.encode("utf-8")).hexdigest()
            hash_map[digest] = norm
    return slug_map, hash_map


def _load_gemini_projects_map_memoized(provider_home: Path) -> tuple[dict[str, str], dict[str, str]]:
    from agenthub_worker.discovery import discovery_cache_disabled

    projects_file = provider_home / "projects.json"
    try:
        st = projects_file.stat()
    except OSError:
        return {}, {}
    sig = (int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))))
    key = str(projects_file.resolve()).lower()
    if not discovery_cache_disabled():
        with _scanner_memo_lock:
            cached = _gemini_projects_memo.get(key)
            if cached is not None and cached[0] == sig:
                return cached[1]
    loaded = _load_gemini_projects_map(provider_home)
    if not discovery_cache_disabled():
        with _scanner_memo_lock:
            _gemini_projects_memo[key] = (sig, loaded)
    return loaded


def _gemini_file_stat(path: Path, slug_map: dict[str, str] | None) -> Any:
    from agenthub_worker.discovery import _CacheStat

    st = path.stat()
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
    slug = path.parent.parent.name if path.parent.name.lower() == "chats" else path.parent.name
    mapped_root = (slug_map or {}).get(slug) or (slug_map or {}).get(slug.lower()) or ""
    if not mapped_root:
        return st
    marker = f"{mtime_ns}|{mapped_root}".encode("utf-8", errors="surrogatepass")
    sig = int.from_bytes(hashlib.sha256(marker).digest()[:8], "big") & ((1 << 63) - 1)
    return _CacheStat(st_size=int(st.st_size), st_mtime=st.st_mtime, st_mtime_ns=sig)


def _parse_gemini_family_session_file_uncached(
    path: Path,
    stat: Any,
    *,
    backend: str = "gemini",
    slug_map: dict[str, str] | None = None,
    hash_map: dict[str, str] | None = None,
) -> SessionSnapshot:
    fallback_dt = datetime.fromtimestamp(stat.st_mtime)
    raw_text = path.read_text(encoding="utf-8", errors="replace")

    if path.suffix.lower() == ".json":
        parsed = json.loads(raw_text)
        state = parsed if isinstance(parsed, dict) else {}
    else:
        rows: list[dict[str, Any]] = []
        for raw_line in raw_text.splitlines():
            if raw_line.strip():
                try:
                    item = json.loads(raw_line)
                    if isinstance(item, dict):
                        rows.append(item)
                except ValueError:
                    continue
        if not rows:
            raise ValueError(f"empty {backend} session file: {path}")
        state = materialize_gemini_session_state(rows)

    session_id = str(state.get("sessionId") or state.get("id") or path.stem).strip()
    if not session_id:
        raise ValueError(f"missing session_id in {path}")

    slug = path.parent.parent.name if path.parent.name.lower() == "chats" else path.parent.name
    proj_hash = str(state.get("projectHash") or "").strip()
    workspace_root = str(
        state.get("cwd")
        or state.get("workspaceRoot")
        or (slug_map or {}).get(slug)
        or (slug_map or {}).get(slug.lower())
        or (hash_map or {}).get(proj_hash)
        or path.parent
    )

    last_dt = _parse_ts(state.get("lastUpdated") or state.get("startTime"), fallback_dt)
    kind = str(state.get("kind") or "").strip().lower()
    parent_sid = str(state.get("parentSessionId") or state.get("parent_session_id") or "").strip()
    is_subagent = kind == "subagent" or bool(parent_sid)
    subagent_role = str(state.get("agentName") or state.get("subagentRole") or "subagent") if is_subagent else None

    messages: list[dict[str, Any]] = []
    raw_messages = state.get("messages")
    if isinstance(raw_messages, list):
        for msg in raw_messages:
            if not isinstance(msg, dict):
                continue
            mtype = str(msg.get("type") or msg.get("role") or "").strip().lower()
            ts = _parse_ts(msg.get("timestamp") or msg.get("createdAt"), last_dt)
            text = _extract_content_text(msg.get("content") or msg.get("text") or msg.get("parts"))
            if mtype in {"user", "human"}:
                if text:
                    messages.append({"role": "user", "kind": "user", "text": text, "created_at": ts})
            elif mtype in {"gemini", "qwen", "assistant", "model"}:
                thoughts = msg.get("thoughts")
                if isinstance(thoughts, list) and thoughts:
                    t_str = _extract_content_text(thoughts)
                    if t_str:
                        messages.append({"role": "system", "kind": "reasoning", "text": t_str, "created_at": ts})
                tool_calls = msg.get("toolCalls")
                if isinstance(tool_calls, list):
                    for tc in tool_calls:
                        if isinstance(tc, dict):
                            tname = str(tc.get("name") or "tool").strip()
                            messages.append(
                                {"role": "system", "kind": "action", "tool_name": tname, "text": f"调用工具: {tname}", "created_at": ts}
                            )
                if text:
                    messages.append({"role": "assistant", "kind": "assistant", "text": text, "created_at": ts})

    explicit_title = str(state.get("title") or state.get("summary") or "").strip()
    return _build_session_snapshot(
        session_id=session_id,
        backend=backend,
        workspace_root=workspace_root,
        runtime_session_ref=str(path),
        messages=messages,
        fallback_mtime=last_dt,
        metadata={"source": f"{backend}_session", "path": str(path), "slug": slug},
        explicit_title=explicit_title,
        session_role="subagent" if is_subagent else "primary",
        parent_session_id=parent_sid or None,
        subagent_role=subagent_role,
    )


def parse_gemini_family_session_file(
    path: Path,
    *,
    backend: str = "gemini",
    slug_map: dict[str, str] | None = None,
    hash_map: dict[str, str] | None = None,
) -> SessionSnapshot | None:
    from agenthub_worker.discovery import _cached_session_snapshot

    try:
        stat = _gemini_file_stat(path, slug_map)
        return _cached_session_snapshot(
            path,
            backend,
            lambda _p, _s: _parse_gemini_family_session_file_uncached(
                path, _s, backend=backend, slug_map=slug_map, hash_map=hash_map
            ),
            stat=stat,
        )
    except (OSError, ValueError):
        return None


def _collect_gemini_family_candidates(
    backend: str,
    search_roots: list[Path] | None = None,
    *,
    limit: int = 60,
) -> list[_ExtendedCandidate]:
    marker = f".{backend}"
    env_var = "GEMINI_CLI_HOME" if backend == "gemini" else "QWEN_HOME"
    provider_homes: list[Path] = []
    seen_homes: set[str] = set()

    def add_home(candidate: Path) -> None:
        if not candidate.is_dir():
            return
        key = str(candidate.resolve()).lower()
        if key not in seen_homes:
            seen_homes.add(key)
            provider_homes.append(candidate)

    for root in search_roots or []:
        if not root.exists():
            continue
        if root.is_dir():
            if root.name.lower() == marker:
                add_home(root)
            elif (root / marker).is_dir():
                add_home(root / marker)
            elif root.parent.name.lower() == marker:
                add_home(root.parent)

    if not search_roots:
        configured = os.getenv(env_var, "").strip()
        if configured:
            add_home(Path(configured))
        home = Path(os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home()))
        add_home(home / marker)

    result: list[_ExtendedCandidate] = []
    seen_files: set[str] = set()

    for phome in provider_homes:
        slug_map, hash_map = _load_gemini_projects_map_memoized(phome)
        file_candidates: list[tuple[float, Path]] = []
        tmp_dir = phome / "tmp"
        if tmp_dir.is_dir():
            try:
                for pattern in ("*/chats/session-*.jsonl", "*/chats/session-*.json"):
                    for fpath in tmp_dir.glob(pattern):
                        if fpath.is_file():
                            file_candidates.append((fpath.stat().st_mtime, fpath))
            except OSError:
                pass
        if backend == "qwen" and (phome / "projects").is_dir():
            try:
                for fpath in (phome / "projects").glob("*/*.jsonl"):
                    if fpath.is_file():
                        file_candidates.append((fpath.stat().st_mtime, fpath))
            except OSError:
                pass

        file_candidates.sort(key=lambda item: item[0], reverse=True)
        for _mtime, fpath in file_candidates[:limit]:
            fkey = str(fpath.resolve()).lower()
            if fkey in seen_files:
                continue
            seen_files.add(fkey)
            try:
                fstat = _gemini_file_stat(fpath, slug_map)
            except OSError:
                continue
            result.append(
                _ExtendedCandidate(
                    backend=backend,
                    cache_path=fpath,
                    stat=fstat,
                    workspace_hint=None,
                    parse_fn=lambda _fp=fpath, _b=backend, _sm=slug_map, _hm=hash_map: parse_gemini_family_session_file(
                        _fp, backend=_b, slug_map=_sm, hash_map=_hm
                    ),
                )
            )
    return result


def discover_gemini_family_sessions(
    backend: str,
    search_roots: list[Path] | None = None,
    *,
    limit: int = 60,
) -> list[SessionSnapshot]:
    snapshots: list[SessionSnapshot] = []
    seen_ids: set[str] = set()
    for cand in _collect_gemini_family_candidates(backend, search_roots, limit=limit):
        snap = cand.parse_fn()
        if snap is None or snap.session_id in seen_ids:
            continue
        seen_ids.add(snap.session_id)
        snapshots.append(snap)
    return snapshots


# ---------------------------------------------------------------------------
# 5. Pi (`pi`), CodeBuddy / WorkBuddy, and AOAP/ACP Plugin Session Scanners
# ---------------------------------------------------------------------------


def _parse_pi_session_jsonl_uncached(path: Path, stat: Any) -> SessionSnapshot:
    fallback_dt = datetime.fromtimestamp(stat.st_mtime)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    session_id = path.stem
    workspace_root = ""
    parent_sid = ""
    messages: list[dict[str, Any]] = []
    explicit_title = ""

    for raw_line in lines:
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        rtype = str(row.get("type") or "").strip()
        ts = _parse_ts(row.get("timestamp"), fallback_dt)
        if rtype == "session":
            session_id = str(row.get("id") or session_id).strip()
            workspace_root = str(row.get("cwd") or workspace_root).strip()
            parent_sid = str(row.get("parentSession") or "").strip()
            explicit_title = str(row.get("title") or explicit_title).strip()
        elif rtype == "message":
            msg = row.get("message") if isinstance(row.get("message"), dict) else row
            role = str(msg.get("role") or "").strip().lower()
            text = _extract_content_text(msg.get("content"))
            if role in {"user", "assistant"} and text:
                messages.append({"role": role, "kind": role, "text": text, "created_at": ts})

    return _build_session_snapshot(
        session_id=session_id,
        backend="pi",
        workspace_root=workspace_root or str(path.parent),
        runtime_session_ref=str(path),
        messages=messages,
        fallback_mtime=fallback_dt,
        metadata={"source": "pi_jsonl", "path": str(path)},
        explicit_title=explicit_title,
        session_role="subagent" if parent_sid else "primary",
        parent_session_id=parent_sid or None,
        subagent_role="subagent" if parent_sid else None,
    )


def parse_pi_session_jsonl(path: Path) -> SessionSnapshot | None:
    from agenthub_worker.discovery import _cached_session_snapshot

    try:
        stat = path.stat()
        return _cached_session_snapshot(path, "pi", _parse_pi_session_jsonl_uncached, stat=stat)
    except (OSError, ValueError):
        return None


def _parse_buddy_session_jsonl_uncached(path: Path, stat: Any, *, backend: str) -> SessionSnapshot:
    fallback_dt = datetime.fromtimestamp(stat.st_mtime)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    session_id = path.stem
    workspace_root = ""
    explicit_title = ""
    is_subagent = "subagents" in [p.lower() for p in path.parts] and path.stem.startswith("agent-")
    parent_sid = path.parent.parent.name if is_subagent else ""
    if is_subagent:
        session_id = f"{parent_sid}:{path.stem}"

    messages: list[dict[str, Any]] = []
    for raw_line in lines:
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ts = _parse_ts(row.get("timestamp"), fallback_dt)
        if not is_subagent and row.get("sessionId"):
            session_id = str(row["sessionId"]).strip()
        if not workspace_root and (row.get("cwd") or row.get("workspace_root")):
            workspace_root = str(row.get("cwd") or row.get("workspace_root")).strip()
        if row.get("type") == "summary" and isinstance(row.get("summary"), str):
            explicit_title = row["summary"].strip()
            continue
        msg = row.get("message") if isinstance(row.get("message"), dict) else row
        role = str(msg.get("role") or row.get("type") or "").strip().lower()
        if role in {"user", "assistant"}:
            text = _extract_content_text(msg.get("content") or row.get("content"))
            if text:
                messages.append({"role": role, "kind": role, "text": text, "created_at": ts})

    if not workspace_root:
        rewritten = str(path).replace(f".{backend}", ".claude")
        workspace_root = infer_claude_workspace_root_from_runtime_ref(rewritten) or str(path.parent)

    return _build_session_snapshot(
        session_id=session_id,
        backend=backend,
        workspace_root=workspace_root,
        runtime_session_ref=str(path),
        messages=messages,
        fallback_mtime=fallback_dt,
        metadata={"source": f"{backend}_jsonl", "path": str(path)},
        explicit_title=explicit_title,
        session_role="subagent" if is_subagent else "primary",
        parent_session_id=parent_sid or None,
        subagent_role="subagent" if is_subagent else None,
    )


def parse_buddy_session_jsonl(path: Path, *, backend: str) -> SessionSnapshot | None:
    from agenthub_worker.discovery import _cached_session_snapshot

    try:
        stat = path.stat()
        return _cached_session_snapshot(
            path,
            backend,
            lambda _p, _s: _parse_buddy_session_jsonl_uncached(path, _s, backend=backend),
            stat=stat,
        )
    except (OSError, ValueError):
        return None


def _collect_pi_and_buddy_candidates(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 40,
    only_providers: set[str] | frozenset[str] | None = None,
) -> list[_ExtendedCandidate]:
    from agenthub_worker.fs_watcher import filter_roots_for_providers, normalize_only_providers

    allowed = normalize_only_providers(only_providers)
    want_pi = allowed is None or "pi" in allowed
    wanted_buddies = tuple(b for b in ("codebuddy", "workbuddy") if allowed is None or b in allowed)
    if not want_pi and not wanted_buddies:
        return []

    target_set = frozenset(({"pi"} if want_pi else set()) | set(wanted_buddies))
    effective_roots = (
        filter_roots_for_providers(search_roots, target_set)
        if search_roots is not None and allowed is not None
        else search_roots
    )
    if search_roots and not effective_roots:
        return []

    pi_dirs: list[Path] = []
    buddy_dirs: list[tuple[str, Path]] = []

    for root in effective_roots or []:
        if not root.is_dir():
            continue
        lower_parts = [p.lower() for p in root.parts]
        if want_pi:
            if ".pi" in lower_parts:
                pi_dirs.append(root)
            elif (root / ".pi" / "agent" / "sessions").is_dir():
                pi_dirs.append(root / ".pi" / "agent" / "sessions")
        for bname in wanted_buddies:
            marker = f".{bname}"
            if marker in lower_parts:
                buddy_dirs.append((bname, root))
            else:
                for sub in ("projects", "sessions"):
                    if (root / marker / sub).is_dir():
                        buddy_dirs.append((bname, root / marker / sub))

    if not search_roots:
        home = Path(os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home()))
        if want_pi and (home / ".pi" / "agent" / "sessions").is_dir():
            pi_dirs.append(home / ".pi" / "agent" / "sessions")
        for bname in wanted_buddies:
            for sub in ("projects", "sessions"):
                cand = home / f".{bname}" / sub
                if cand.is_dir():
                    buddy_dirs.append((bname, cand))

    result: list[_ExtendedCandidate] = []
    seen_files: set[str] = set()

    pi_files: list[tuple[float, Path]] = []
    for pdir in pi_dirs:
        try:
            for f in pdir.rglob("*.jsonl"):
                if f.is_file():
                    pi_files.append((f.stat().st_mtime, f))
        except OSError:
            continue
    pi_files.sort(key=lambda item: item[0], reverse=True)
    for _m, f in pi_files[:limit]:
        fkey = str(f.resolve()).lower()
        if fkey in seen_files:
            continue
        seen_files.add(fkey)
        try:
            fstat = f.stat()
        except OSError:
            continue
        result.append(
            _ExtendedCandidate(
                backend="pi",
                cache_path=f,
                stat=fstat,
                workspace_hint=None,
                parse_fn=lambda _f=f: parse_pi_session_jsonl(_f),
            )
        )

    for bname, bdir in buddy_dirs:
        bfiles: list[tuple[float, Path]] = []
        try:
            for f in bdir.rglob("*.jsonl"):
                if f.is_file():
                    bfiles.append((f.stat().st_mtime, f))
        except OSError:
            continue
        bfiles.sort(key=lambda item: item[0], reverse=True)
        for _m, f in bfiles[:limit]:
            fkey = f"{bname}:{str(f.resolve()).lower()}"
            if fkey in seen_files:
                continue
            seen_files.add(fkey)
            try:
                fstat = f.stat()
            except OSError:
                continue
            result.append(
                _ExtendedCandidate(
                    backend=bname,
                    cache_path=f,
                    stat=fstat,
                    workspace_hint=None,
                    parse_fn=lambda _f=f, _b=bname: parse_buddy_session_jsonl(_f, backend=_b),
                )
            )

    return result


def discover_pi_and_buddy_sessions(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 40,
) -> list[SessionSnapshot]:
    snapshots: list[SessionSnapshot] = []
    seen_ids: set[tuple[str, str]] = set()
    for cand in _collect_pi_and_buddy_candidates(search_roots, limit=limit):
        snap = cand.parse_fn()
        if snap and (cand.backend, snap.session_id) not in seen_ids:
            seen_ids.add((cand.backend, snap.session_id))
            snapshots.append(snap)
    return snapshots


def _parse_aoap_session_jsonl_uncached(f: Path, stat: Any) -> SessionSnapshot:
    lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
    fallback_dt = datetime.fromtimestamp(stat.st_mtime)
    session_id = f.stem
    backend = f.parent.name
    workspace_root = "."
    messages: list[dict[str, Any]] = []
    for raw_line in lines:
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ts = _parse_ts(row.get("timestamp"), fallback_dt)
        if row.get("type") == "session":
            session_id = str(row.get("session_id") or session_id)
            backend = str(row.get("backend") or backend)
            workspace_root = str(row.get("workspace_root") or workspace_root)
        elif row.get("type") == "message":
            role = str(row.get("role") or "assistant")
            text = str(row.get("text") or "").strip()
            if text:
                messages.append({"role": role, "kind": role, "text": text, "created_at": ts})
    return _build_session_snapshot(
        session_id=session_id,
        backend=backend,
        workspace_root=workspace_root,
        runtime_session_ref=str(f),
        messages=messages,
        fallback_mtime=fallback_dt,
        metadata={"source": "aoap_session", "path": str(f)},
    )


def _collect_aoap_candidates(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 40,
    only_providers: set[str] | frozenset[str] | None = None,
) -> list[_ExtendedCandidate]:
    from agenthub_worker.discovery import _cached_session_snapshot
    from agenthub_worker.fs_watcher import (
        KNOWN_STATIC_PROVIDERS,
        filter_roots_for_providers,
        normalize_only_providers,
    )

    allowed = normalize_only_providers(only_providers)
    want_all_aoap = allowed is None or "aoap" in allowed
    custom_aoap_plugins: tuple[str, ...] = ()
    if allowed is not None and not want_all_aoap:
        custom_aoap_plugins = tuple(
            sorted(
                p
                for p in allowed
                if p not in KNOWN_STATIC_PROVIDERS
                and "/" not in p
                and "\\" not in p
                and p not in {".", ".."}
            )
        )
        if not custom_aoap_plugins:
            return []

    effective_roots = (
        filter_roots_for_providers(search_roots, frozenset({"aoap", *custom_aoap_plugins}))
        if search_roots is not None and allowed is not None
        else search_roots
    )
    if search_roots and not effective_roots:
        return []

    candidate_dirs: list[Path] = []
    if effective_roots is None:
        base_dir = aoap_sessions_dir()
        if base_dir.is_dir():
            candidate_dirs.append(base_dir)
    else:
        for root in effective_roots:
            if not root.is_dir():
                continue
            if root.name == "aoap_sessions":
                candidate_dirs.append(root)
            elif (root / "aoap_sessions").is_dir():
                candidate_dirs.append(root / "aoap_sessions")
            elif (root / ".agenthub" / "aoap_sessions").is_dir():
                candidate_dirs.append(root / ".agenthub" / "aoap_sessions")
    if not candidate_dirs:
        return []
    files: list[tuple[float, Path]] = []
    for base_dir in candidate_dirs:
        try:
            if want_all_aoap:
                matched_iter = base_dir.glob("*/*.jsonl")
            else:
                matched_files: list[Path] = []
                for plugin_name in custom_aoap_plugins:
                    plugin_dir = base_dir / plugin_name
                    if plugin_dir.is_dir():
                        matched_files.extend(plugin_dir.glob("*.jsonl"))
                matched_iter = iter(matched_files)
            for f in matched_iter:
                if f.is_file():
                    files.append((f.stat().st_mtime, f))
        except OSError:
            continue
    files.sort(key=lambda item: item[0], reverse=True)
    result: list[_ExtendedCandidate] = []
    seen_files: set[str] = set()
    for _m, f in files[:limit]:
        fkey = str(f.resolve()).lower()
        if fkey in seen_files:
            continue
        seen_files.add(fkey)
        try:
            fstat = f.stat()
        except OSError:
            continue
        backend_hint = f.parent.name.strip().lower() or "aoap"

        def _make_aoap_thunk(_f: Path = f, _b: str = backend_hint, _s: Any = fstat) -> Callable[[], SessionSnapshot | None]:
            def _load() -> SessionSnapshot | None:
                try:
                    return _cached_session_snapshot(_f, _b, _parse_aoap_session_jsonl_uncached, stat=_s)
                except (OSError, ValueError):
                    return None

            return _load

        result.append(
            _ExtendedCandidate(
                backend=backend_hint,
                cache_path=f,
                stat=fstat,
                workspace_hint=None,
                parse_fn=_make_aoap_thunk(),
            )
        )
    return result


def discover_aoap_plugin_sessions(
    search_roots: list[Path] | None = None,
    *,
    limit: int = 40,
) -> list[SessionSnapshot]:
    snapshots: list[SessionSnapshot] = []
    for cand in _collect_aoap_candidates(search_roots, limit=limit):
        snap = cand.parse_fn()
        if snap is not None:
            snapshots.append(snap)
    return snapshots


def discover_all_extended_sessions(
    search_roots: list[Path] | None = None,
    *,
    only_providers: set[str] | frozenset[str] | None = None,
) -> list[SessionSnapshot]:
    """Run all extended v1.3.0 native CLI and AOAP plugin session scanners."""
    from agenthub_worker.fs_watcher import filter_roots_for_providers, normalize_only_providers

    allowed = normalize_only_providers(only_providers)
    if allowed is not None and not allowed:
        return []

    def _roots_for(provider: str) -> tuple[bool, list[Path] | None]:
        if allowed is not None and provider not in allowed:
            return False, None
        if search_roots is None or allowed is None:
            return True, search_roots
        scoped = filter_roots_for_providers(search_roots, frozenset({provider}))
        if search_roots and not scoped:
            return False, None
        return True, scoped

    results: list[SessionSnapshot] = []
    ok, r = _roots_for("agy")
    if ok:
        results.extend(discover_agy_sessions(r))
    ok, r = _roots_for("dsh")
    if ok:
        results.extend(discover_dsh_sessions(r))
    ok, r = _roots_for("grok")
    if ok:
        results.extend(discover_grok_sessions(r))
    ok, r = _roots_for("gemini")
    if ok:
        results.extend(discover_gemini_family_sessions("gemini", r))
    ok, r = _roots_for("qwen")
    if ok:
        results.extend(discover_gemini_family_sessions("qwen", r))
    if allowed is None or (allowed & {"pi", "codebuddy", "workbuddy"}):
        seen_pb: set[tuple[str, str]] = set()
        for cand in _collect_pi_and_buddy_candidates(search_roots, only_providers=allowed):
            snap = cand.parse_fn()
            if snap and (cand.backend, snap.session_id) not in seen_pb:
                seen_pb.add((cand.backend, snap.session_id))
                results.append(snap)
    for cand in _collect_aoap_candidates(search_roots, only_providers=allowed):
        snap = cand.parse_fn()
        if snap is not None:
            results.append(snap)
    return results


def discover_extended_publication_sessions(
    search_roots: list[Path] | None = None,
    *,
    workspace_roots: list[Path] | None = None,
    only_providers: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Discover dirty/unpublished extended scanner sessions with `_SnapshotCache` & publication markers."""
    from agenthub_worker.discovery import (
        attach_session_publication_marker,
        filter_publication_markers,
        publication_marker_from_stat,
        session_within_workspace_roots,
    )
    from agenthub_worker.fs_watcher import filter_roots_for_providers, normalize_only_providers

    allowed = normalize_only_providers(only_providers)
    if allowed is not None and not allowed:
        return []

    def _roots_for(provider: str) -> tuple[bool, list[Path] | None]:
        if allowed is not None and provider not in allowed:
            return False, None
        if search_roots is None or allowed is None:
            return True, search_roots
        scoped = filter_roots_for_providers(search_roots, frozenset({provider}))
        if search_roots and not scoped:
            return False, None
        return True, scoped

    all_candidates: list[_ExtendedCandidate] = []
    ok, r = _roots_for("agy")
    if ok:
        all_candidates.extend(_collect_agy_candidates(r))
    ok, r = _roots_for("dsh")
    if ok:
        all_candidates.extend(_collect_dsh_candidates(r))
    ok, r = _roots_for("grok")
    if ok:
        all_candidates.extend(_collect_grok_candidates(r))
    ok, r = _roots_for("gemini")
    if ok:
        all_candidates.extend(_collect_gemini_family_candidates("gemini", r))
    ok, r = _roots_for("qwen")
    if ok:
        all_candidates.extend(_collect_gemini_family_candidates("qwen", r))
    if allowed is None or (allowed & {"pi", "codebuddy", "workbuddy"}):
        all_candidates.extend(_collect_pi_and_buddy_candidates(search_roots, only_providers=allowed))
    all_candidates.extend(_collect_aoap_candidates(search_roots, only_providers=allowed))

    if not all_candidates:
        return []

    filtered_candidates: list[tuple[_ExtendedCandidate, dict[str, Any]]] = []
    for cand in all_candidates:
        if cand.workspace_hint and not session_within_workspace_roots(cand.workspace_hint, workspace_roots):
            continue
        marker = publication_marker_from_stat(cand.backend, cand.cache_path, cand.stat)
        filtered_candidates.append((cand, marker))

    if not filtered_candidates:
        return []

    dirty_ids = filter_publication_markers([marker for _cand, marker in filtered_candidates])
    sessions: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for cand, marker in filtered_candidates:
        if id(marker) not in dirty_ids:
            continue
        try:
            snap = cand.parse_fn()
        except Exception:
            continue
        if snap is None:
            continue
        if not session_within_workspace_roots(snap.workspace_root, workspace_roots):
            continue
        key = (snap.backend, snap.session_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        session_dict = snap.model_dump(mode="json")
        if snap.backend != marker["backend"]:
            marker = dict(marker, backend=snap.backend)
        attach_session_publication_marker(session_dict, snap.backend, cand.cache_path, marker=marker)
        sessions.append(session_dict)
    return sessions

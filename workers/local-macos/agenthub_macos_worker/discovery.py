from __future__ import annotations

from pathlib import Path

from agenthub_worker.discovery import (
    discover_opencode_sessions,
    discover_worker_capabilities,
    discover_worker_sessions,
    parse_claude_jsonl,
    parse_codex_jsonl,
    parse_kimi_session,
    recent_session_files,
)
from agenthub_worker.remote_desktop_posix import is_posix_gui_available


def discover_capabilities() -> dict[str, bool]:
    capabilities = discover_worker_capabilities(bridge_binary="tmux")
    capabilities["remote_desktop_v1"] = is_posix_gui_available(platform_name="darwin")
    return capabilities


def discover_sessions(
    search_roots: list[Path],
    *,
    opencode_roots: list[Path] | None = None,
    workspace_roots: list[Path] | None = None,
    only_providers: set[str] | frozenset[str] | None = None,
) -> list[dict]:
    return discover_worker_sessions(
        search_roots,
        opencode_roots=opencode_roots,
        workspace_roots=workspace_roots,
        only_providers=only_providers,
        recent_session_files_fn=recent_session_files,
        discover_opencode_sessions_fn=discover_opencode_sessions,
        jsonl_parsers={
            "codex": parse_codex_jsonl,
            "claude": parse_claude_jsonl,
            "kimi": lambda path: parse_kimi_session(path.parent),
        },
    )

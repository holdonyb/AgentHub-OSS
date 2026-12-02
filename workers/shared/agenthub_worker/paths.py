from __future__ import annotations

from collections.abc import Sequence
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath


CLAUDE_WINDOWS_PROJECT_BUCKET_RE = re.compile(r"^(?P<drive>[A-Za-z])--(?P<path>.+)$")


def normalize_workspace_root(path: str) -> str:
    value = path.strip().replace("\\", "/")
    if len(value) >= 2 and value[1] == ":":
        drive = value[0].upper()
        rest = value[2:].lstrip("/")
        return f"{drive}:/{rest}" if rest else f"{drive}:/"
    if value.startswith("/"):
        return str(PurePosixPath(value))
    return value.rstrip("/")


def project_name_from_root(path: str) -> str:
    normalized = normalize_workspace_root(path)
    if len(normalized) >= 2 and normalized[1] == ":":
        return PureWindowsPath(normalized).name or normalized
    return Path(normalized).name or normalized


def infer_claude_workspace_root_from_runtime_ref(path: str) -> str:
    value = str(path or "").strip()
    if not value:
        return ""
    parts = [part for part in value.replace("\\", "/").split("/") if part]
    try:
        projects_index = next(
            index for index, part in enumerate(parts[:-2]) if part == ".claude" and parts[index + 1] == "projects"
        )
    except StopIteration:
        return ""
    bucket = parts[projects_index + 2]
    if not bucket:
        return ""
    match = CLAUDE_WINDOWS_PROJECT_BUCKET_RE.fullmatch(bucket)
    if match:
        segments = [segment for segment in match.group("path").split("-") if segment]
        if not segments:
            return ""
        return normalize_workspace_root(f"{match.group('drive')}:/{'/'.join(segments)}")
    if "--" in bucket:
        segments = [segment for segment in bucket.split("--") if segment]
        if not segments:
            return ""
        return normalize_workspace_root(f"/{'/'.join(segments)}")
    if bucket.startswith("-"):
        segments = [segment for segment in bucket.split("-") if segment]
        if not segments:
            return ""
        return normalize_workspace_root(f"/{'/'.join(segments)}")
    return ""


def is_workspace_within_roots(
    workspace_root: str | Path | None,
    registered_roots: Sequence[Path | str] | None,
) -> bool:
    if not registered_roots:
        return False
    raw = str(workspace_root or "").strip()
    if not raw or "\x00" in raw:
        return False
    is_win_drive = len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha()
    if is_win_drive and ".." in PureWindowsPath(raw).parts:
        return False
    if not is_win_drive and ".." in PurePosixPath(raw.replace("\\", "/")).parts:
        return False

    if os.name != "nt" and is_win_drive:
        target_win = PureWindowsPath(normalize_workspace_root(raw))
        for root in registered_roots:
            root_raw = str(root or "").strip()
            if not (len(root_raw) >= 2 and root_raw[1] == ":" and root_raw[0].isalpha()):
                continue
            if ".." in PureWindowsPath(root_raw).parts:
                continue
            if target_win.is_relative_to(PureWindowsPath(normalize_workspace_root(root_raw))):
                return True
        return False

    try:
        resolved_target = Path(raw).resolve()
    except OSError:
        return False
    for root in registered_roots:
        root_raw = str(root or "").strip()
        if not root_raw:
            continue
        try:
            resolved_root = Path(root_raw).resolve()
        except OSError:
            continue
        if resolved_target.is_relative_to(resolved_root):
            return True
    return False


def default_agent_session_roots(home: str | None = None, *, include_missing: bool = False) -> list[Path]:
    home_value = home or os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home())
    home_path = Path(home_value)
    core_candidates = [
        home_path / ".codex" / "sessions",
        home_path / ".claude" / "projects",
        home_path / ".kimi" / "sessions",
        home_path / ".local" / "share" / "opencode",
    ]
    extended_candidates = [
        home_path / ".gemini" / "antigravity-cli",
        home_path / ".gemini",
        home_path / ".qwen",
        home_path / ".dsh",
        home_path / ".grok" / "sessions",
        home_path / ".pi" / "agent" / "sessions",
        home_path / ".codebuddy" / "projects",
        home_path / ".workbuddy" / "projects",
    ]
    if home is None:
        dsh_env = os.getenv("DSH_HOME", "").strip()
        if dsh_env:
            extended_candidates.append(Path(dsh_env))
        default_sys_home = os.environ.get("USERPROFILE") or os.environ.get("HOME") or ""
        if not default_sys_home or str(home_path).lower() == str(Path(default_sys_home)).lower():
            extended_candidates.append(Path("E:/dsh-home"))
    roots = [path for path in core_candidates if include_missing or path.exists()]
    for path in extended_candidates:
        if path.exists() and path not in roots:
            roots.append(path)
    return roots

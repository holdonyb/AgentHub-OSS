"""Windows-safe backend CLI resolution and child process environment sanitization."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import os
from pathlib import Path
import re
import shutil

_STDLIB_WHICH = shutil.which

WINDOWS_SCRIPT_SHIM_SUFFIXES = frozenset({".cmd", ".bat", ".ps1"})

STRIPPED_AGENTHUB_ENV_KEYS = frozenset(
    {
        "AGENTHUB_WORKER_TOKEN",
        "AGENTHUB_WORKER_TOKEN_PATH",
        "AGENTHUB_ENROLLMENT_TOKEN",
        "AGENTHUB_ENROLLMENT_TOKEN_FILE",
        "AGENTHUB_WORKER_REGISTRATION_TOKEN",
        "AGENTHUB_BOOTSTRAP_TOKEN",
        "AGENTHUB_SECRET_ENCRYPTION_KEY",
    }
)

_CMD_DP0_EXE_RE = re.compile(r'"?%(?:~)?dp0%?[\\/]([^"\r\n*?<>|]+?\.exe)"?', re.IGNORECASE)
_CMD_DP0_JS_RE = re.compile(r'"?%(?:~)?dp0%?[\\/]([^"\r\n*?<>|]+?\.(?:c?m?js))"?', re.IGNORECASE)


def build_sanitized_child_env(
    overrides: Mapping[str, str] | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a child process environment without AgentHub worker/bootstrap credentials."""
    source = os.environ if base_env is None else base_env
    sanitized = {
        str(key): str(value)
        for key, value in source.items()
        if str(key).upper() not in STRIPPED_AGENTHUB_ENV_KEYS
    }
    if overrides:
        for key, value in overrides.items():
            if str(key).upper() in STRIPPED_AGENTHUB_ENV_KEYS:
                continue
            sanitized[str(key)] = str(value)
    return sanitized


def _find_native_exe_on_path(exe_name: str) -> str | None:
    candidate_name = exe_name if exe_name.lower().endswith(".exe") else f"{exe_name}.exe"
    found = _STDLIB_WHICH(candidate_name)
    if found and Path(found).suffix.lower() == ".exe" and Path(found).is_file():
        return found
    for raw_dir in os.environ.get("PATH", "").split(os.pathsep):
        entry = raw_dir.strip().strip('"')
        if not entry:
            continue
        candidate = Path(entry) / candidate_name
        if candidate.is_file():
            return str(candidate)
    return None


def _resolve_known_vendor_exe(shim_path: Path) -> str | None:
    npm_dir = shim_path.parent
    stem = shim_path.stem.lower()
    if stem == "codex":
        for pattern in (
            "node_modules/@openai/codex/node_modules/@openai/codex-win32-*/vendor/**/codex.exe",
            "node_modules/@openai/codex-win32-*/vendor/**/codex.exe",
        ):
            for candidate in npm_dir.glob(pattern):
                if candidate.is_file():
                    return str(candidate)
    elif stem == "claude":
        candidate = npm_dir / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        if candidate.is_file():
            return str(candidate)
    elif stem == "opencode":
        for pattern in (
            "node_modules/opencode*/bin/opencode.exe",
            "node_modules/@opencode-ai/*/bin/opencode.exe",
            "node_modules/opencode-ai/node_modules/opencode-windows-*/bin/opencode.exe",
        ):
            for candidate in npm_dir.glob(pattern):
                if candidate.is_file():
                    return str(candidate)
    return None


def _parse_npm_cmd_shim(shim_path: Path) -> list[str] | None:
    if shim_path.suffix.lower() not in {".cmd", ".bat"} or not shim_path.is_file():
        return None
    try:
        with shim_path.open("r", encoding="utf-8", errors="replace") as handle:
            content = handle.read(16_384)
    except OSError:
        return None

    npm_dir = shim_path.parent
    try:
        resolved_npm_dir = npm_dir.resolve()
    except OSError:
        return None

    for exe_match in _CMD_DP0_EXE_RE.finditer(content):
        rel_exe = exe_match.group(1).lstrip("\\/")
        if Path(rel_exe).name.lower() == "node.exe":
            continue
        try:
            exe_target = (npm_dir / rel_exe).resolve()
        except OSError:
            continue
        if exe_target.is_file() and exe_target.is_relative_to(resolved_npm_dir):
            return [str(exe_target)]

    for js_match in _CMD_DP0_JS_RE.finditer(content):
        rel_js = js_match.group(1).lstrip("\\/")
        try:
            js_target = (npm_dir / rel_js).resolve()
        except OSError:
            continue
        if not (js_target.is_file() and js_target.is_relative_to(resolved_npm_dir)):
            continue
        local_node = npm_dir / "node.exe"
        node_exe = str(local_node.resolve()) if local_node.is_file() else _find_native_exe_on_path("node.exe")
        if node_exe:
            return [node_exe, str(js_target)]
    return None


def resolve_windows_shim_command(executable_path: str) -> list[str]:
    """Resolve a Windows `.cmd`/`.bat`/`.ps1` shim into a direct `.exe` or `[node.exe, script.js]` command."""
    if os.name != "nt":
        return [executable_path]
    shim_path = Path(executable_path)
    if shim_path.suffix.lower() not in WINDOWS_SCRIPT_SHIM_SUFFIXES:
        return [executable_path]

    sibling_exe = shim_path.with_suffix(".exe")
    if sibling_exe.is_file():
        return [str(sibling_exe)]

    vendor_exe = _resolve_known_vendor_exe(shim_path)
    if vendor_exe:
        return [vendor_exe]

    parsed_npm = _parse_npm_cmd_shim(shim_path)
    if parsed_npm:
        return parsed_npm

    if shim_path.is_file():
        path_exe = _find_native_exe_on_path(f"{shim_path.stem}.exe")
        if path_exe:
            return [path_exe]
        raise RuntimeError(
            f"Refusing to execute Windows batch/script shim without a native binary or Node entrypoint: {executable_path}"
        )

    # Non-existent synthetic shim path supplied by unit test mocks of shutil.which.
    return [executable_path]


def resolve_backend_executable(
    binary_name: str,
    *,
    which: Callable[[str], str | None] | None = None,
) -> list[str] | None:
    """Resolve `binary_name` to a safe direct argv prefix without `.cmd`/`.bat` shell shims on Windows."""
    which_fn = shutil.which if which is None else which
    if os.name == "nt" and which_fn is _STDLIB_WHICH and not Path(binary_name).suffix:
        native_exe = _find_native_exe_on_path(f"{binary_name}.exe")
        if native_exe:
            return [native_exe]

    found = which_fn(binary_name)
    if found is None:
        return None
    return resolve_windows_shim_command(found)

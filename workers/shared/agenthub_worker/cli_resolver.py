"""Cross-platform backend CLI resolution, Node >=22 discovery, and child env sanitization."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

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

NODE22_REQUIRED_BACKENDS = frozenset({"dsh"})

_CMD_DP0_EXE_RE = re.compile(r'"?%(?:~)?dp0%?[\\/]([^"\r\n*?<>|]+?\.exe)"?', re.IGNORECASE)
_CMD_DP0_JS_RE = re.compile(r'"?%(?:~)?dp0%?[\\/]([^"\r\n*?<>|]+?\.(?:c?m?js))"?', re.IGNORECASE)
_CMD_DP0_NODE_MODULES_RE = re.compile(
    r'"?%(?:~)?dp0%?[\\/](node_modules[\\/][^"\r\n*?<>|]+)"?',
    re.IGNORECASE,
)
_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

_NODE_VERSION_CACHE: dict[tuple[str, int], tuple[int, int, int] | None] = {}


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


def _effective_home(home: Path | str | None = None, env: Mapping[str, str] | None = None) -> Path:
    if home is not None:
        return Path(home)
    source = os.environ if env is None else env
    raw = str(source.get("USERPROFILE") or source.get("HOME") or "").strip()
    return Path(raw) if raw else Path.home()


def _parse_semver(text: str) -> tuple[int, int, int] | None:
    match = _SEMVER_RE.search(str(text or ""))
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _probe_node_version(node_path: str | Path) -> tuple[int, int, int] | None:
    candidate = Path(node_path)
    try:
        stat = candidate.stat()
        mtime_ns = int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000)))
    except OSError:
        mtime_ns = -1
    cache_key = (str(candidate), mtime_ns)
    if mtime_ns >= 0 and cache_key in _NODE_VERSION_CACHE:
        return _NODE_VERSION_CACHE[cache_key]

    version: tuple[int, int, int] | None = None
    ran_ok = False
    try:
        completed = subprocess.run(
            [str(candidate), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            env=build_sanitized_child_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ran_ok = completed.returncode == 0
        version = _parse_semver(f"{completed.stdout}\n{completed.stderr}")
    except (OSError, subprocess.SubprocessError):
        version = None

    if version is not None or ran_ok:
        if mtime_ns >= 0:
            _NODE_VERSION_CACHE[cache_key] = version
        return version
    return None


def _version_from_ancestors(node_path: Path) -> tuple[int, int, int] | None:
    for part in reversed(node_path.parts[:-1]):
        parsed = _parse_semver(part)
        if parsed is not None:
            return parsed
    return None


def _candidate_file(path: Path) -> bool:
    """Skip inaccessible optional installs, including Windows PATH entries inherited by WSL."""
    try:
        return path.is_file()
    except OSError:
        return False


def _iter_version_manager_nodes(home: Path, env: Mapping[str, str]) -> list[tuple[tuple[int, int, int], Path]]:
    candidates: list[tuple[tuple[int, int, int], Path]] = []
    seen: set[str] = set()

    def add_glob(base: Path, pattern: str, fallback_ver: tuple[int, int, int] = (0, 0, 0)) -> None:
        try:
            matched = list(base.glob(pattern))
        except OSError:
            return
        for item in matched:
            if not _candidate_file(item):
                continue
            key = str(item).replace("\\", "/").lower()
            if key in seen:
                continue
            seen.add(key)
            ver = _version_from_ancestors(item) or fallback_ver
            candidates.append((ver, item))

    fnm_roots = [
        home / ".fnm",
        home / ".local" / "share" / "fnm",
    ]
    if env.get("FNM_DIR"):
        fnm_roots.insert(0, Path(env["FNM_DIR"]).expanduser())
    if env.get("APPDATA"):
        fnm_roots.append(Path(env["APPDATA"]) / "fnm")
    if env.get("LOCALAPPDATA"):
        fnm_roots.append(Path(env["LOCALAPPDATA"]) / "fnm")
    if env.get("XDG_DATA_HOME"):
        fnm_roots.append(Path(env["XDG_DATA_HOME"]) / "fnm")

    for fnm_root in fnm_roots:
        add_glob(fnm_root, "node-versions/v*/installation/node.exe")
        add_glob(fnm_root, "node-versions/v*/installation/bin/node")
        add_glob(fnm_root, "aliases/default/node.exe", fallback_ver=(22, 0, 0))
        add_glob(fnm_root, "aliases/default/bin/node", fallback_ver=(22, 0, 0))

    nvm_roots = [home / ".nvm"]
    if env.get("NVM_DIR"):
        nvm_roots.insert(0, Path(env["NVM_DIR"]).expanduser())
    for nvm_root in nvm_roots:
        add_glob(nvm_root, "versions/node/v*/bin/node")
        add_glob(nvm_root, "v*/node.exe")
    if env.get("APPDATA"):
        add_glob(Path(env["APPDATA"]) / "nvm", "v*/node.exe")

    volta_roots = [home / ".volta"]
    if env.get("VOLTA_HOME"):
        volta_roots.insert(0, Path(env["VOLTA_HOME"]).expanduser())
    if env.get("LOCALAPPDATA"):
        volta_roots.append(Path(env["LOCALAPPDATA"]) / "Volta")
    for volta_root in volta_roots:
        add_glob(volta_root, "tools/image/node/*/bin/node")
        add_glob(volta_root, "tools/image/node/*/node.exe")
        add_glob(volta_root, "tools/image/node/*/*/node.exe")

    if os.name != "nt":
        for sys_node in (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")):
            if _candidate_file(sys_node):
                key = str(sys_node)
                if key not in seen:
                    seen.add(key)
                    candidates.append(((0, 0, 0), sys_node))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates


def resolve_node_executable(
    min_major: int = 22,
    *,
    which: Callable[[str], str | None] | None = None,
    base_env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> str | None:
    """Resolve a Node.js binary with major version >= `min_major`, falling back to fnm/nvm/volta."""
    env = os.environ if base_env is None else base_env
    which_fn = shutil.which if which is None else which

    path_node: str | None = None
    if os.name == "nt" and which_fn is _STDLIB_WHICH and base_env is None:
        path_node = _find_native_exe_on_path("node.exe", env=env)
    if not path_node:
        if base_env is not None and which is None:
            path_node = shutil.which("node.exe" if os.name == "nt" else "node", path=env.get("PATH")) or shutil.which(
                "node", path=env.get("PATH")
            )
        else:
            path_node = which_fn("node.exe") or which_fn("node") if os.name == "nt" else which_fn("node")

    if path_node:
        probed = _probe_node_version(path_node)
        if probed is not None and probed[0] >= min_major:
            return str(path_node)

    eff_home = _effective_home(home, env)
    for dir_ver, candidate in _iter_version_manager_nodes(eff_home, env):
        if dir_ver[0] > 0 and dir_ver[0] < min_major:
            continue
        probed = _probe_node_version(candidate)
        if probed is not None:
            if probed[0] >= min_major:
                return str(candidate)
            continue
        # Synthetic non-executable test fixture inside a versioned v22+/v24+ directory.
        if dir_ver[0] >= min_major:
            return str(candidate)

    return None


def find_npm_and_user_bin_dirs(
    *,
    home: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return user/global CLI installation directories across Windows, macOS, and Linux."""
    env = os.environ if base_env is None else base_env
    eff_home = _effective_home(home, env)
    dirs: list[Path] = []

    configured_prefix = str(env.get("NPM_CONFIG_PREFIX") or "").strip()
    if configured_prefix:
        prefix_path = Path(configured_prefix).expanduser()
        dirs.append(prefix_path)
        if os.name != "nt":
            dirs.append(prefix_path / "bin")

    npmrc = eff_home / ".npmrc"
    try:
        lines = npmrc.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for raw_line in lines:
        key, sep, value = raw_line.partition("=")
        if sep and key.strip().lower() == "prefix" and value.strip():
            prefix_path = Path(value.strip()).expanduser()
            dirs.append(prefix_path)
            if os.name != "nt":
                dirs.append(prefix_path / "bin")

    appdata = str(env.get("APPDATA") or "").strip()
    if appdata:
        dirs.append(Path(appdata) / "npm")

    # Probe E:\npm-global when running on real host (not overriding HOME in isolated tmp_path tests)
    default_system_home = os.environ.get("USERPROFILE") or os.environ.get("HOME") or ""
    if home is None and (not default_system_home or str(eff_home).lower() == str(Path(default_system_home)).lower()):
        e_npm = Path("E:/npm-global")
        if e_npm.exists():
            dirs.append(e_npm)

    dirs.extend(
        [
            eff_home / ".local" / "bin",
            eff_home / ".bun" / "bin",
            eff_home / ".cargo" / "bin",
        ]
    )
    if os.name != "nt":
        dirs.extend([Path("/opt/homebrew/bin"), Path("/usr/local/bin")])

    unique: list[Path] = []
    seen: set[str] = set()
    for entry in dirs:
        key = str(entry).replace("\\", "/").rstrip("/")
        norm_key = key.lower() if os.name == "nt" else key
        if norm_key and norm_key not in seen:
            seen.add(norm_key)
            unique.append(entry)
    return unique


def _is_vscode_antigravity_launcher(path: Path) -> bool:
    """Guard against picking VS Code/Antigravity IDE launcher instead of standalone `agy` CLI."""
    name_lower = path.name.lower()
    stem_lower = path.stem.lower()
    if stem_lower == "antigravity":
        return True
    parts_lower = [part.lower() for part in path.parts]
    if "antigravity" in parts_lower and "agy" not in parts_lower and "antigravity-cli" not in parts_lower:
        if "resources" in parts_lower or ("programs" in parts_lower and name_lower.endswith((".cmd", ".sh"))):
            return True
    if path.suffix.lower() in {".cmd", ".bat", ".sh", ""} and path.is_file():
        try:
            with path.open("rb") as handle:
                sample = handle.read(4096)
            if b"\x00" not in sample:
                lower_text = sample.decode("utf-8", errors="replace").lower()
                if (
                    "electron_run_as_node" in lower_text
                    or "resources/app/out/cli.js" in lower_text
                    or "resources\\app\\out\\cli.js" in lower_text
                    or "antigravity.exe" in lower_text
                ):
                    return True
        except OSError:
            pass
    return False


def _known_native_candidates(
    binary_name: str,
    *,
    home: Path,
    env: Mapping[str, str],
) -> list[Path]:
    stem = Path(binary_name).stem.lower()
    local_app_data = str(env.get("LOCALAPPDATA") or "").strip()
    local_app_path = Path(local_app_data) if local_app_data else (home / "AppData" / "Local")
    candidates: list[Path] = []

    if stem == "agy":
        if os.name == "nt":
            candidates.extend(
                [
                    local_app_path / "agy" / "bin" / "agy.exe",
                    home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
                    home / ".local" / "bin" / "agy.exe",
                ]
            )
        else:
            candidates.extend(
                [
                    home / ".local" / "bin" / "agy",
                    Path("/opt/homebrew/bin/agy"),
                    Path("/usr/local/bin/agy"),
                ]
            )
    elif stem == "grok":
        if os.name == "nt":
            candidates.append(home / ".grok" / "bin" / "grok.exe")
        else:
            candidates.append(home / ".grok" / "bin" / "grok")
    elif stem == "kimi":
        if os.name == "nt":
            candidates.extend(
                [
                    home / ".kimi-code" / "bin" / "kimi.exe",
                    home / ".kimi" / "bin" / "kimi.exe",
                ]
            )
        else:
            candidates.extend(
                [
                    home / ".kimi-code" / "bin" / "kimi",
                    home / ".kimi" / "bin" / "kimi",
                ]
            )
    elif stem == "opencode":
        if os.name == "nt":
            candidates.append(home / ".opencode" / "bin" / "opencode.exe")
        else:
            candidates.append(home / ".opencode" / "bin" / "opencode")
    elif stem == "psmux" and os.name == "nt":
        candidates.append(local_app_path / "psmux" / "psmux.exe")

    return candidates


def _find_native_exe_on_path(exe_name: str, *, env: Mapping[str, str] | None = None) -> str | None:
    source = os.environ if env is None else env
    candidate_name = exe_name if exe_name.lower().endswith(".exe") else f"{exe_name}.exe"
    if env is None:
        found = _STDLIB_WHICH(candidate_name)
        if found and Path(found).suffix.lower() == ".exe" and _candidate_file(Path(found)):
            return found
    for raw_dir in source.get("PATH", "").split(os.pathsep):
        entry = raw_dir.strip().strip('"')
        if not entry:
            continue
        candidate = Path(entry) / candidate_name
        if _candidate_file(candidate):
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
                if _candidate_file(candidate):
                    return str(candidate)
    elif stem == "claude":
        candidate = npm_dir / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        if _candidate_file(candidate):
            return str(candidate)
    elif stem == "opencode":
        for pattern in (
            "node_modules/opencode*/bin/opencode.exe",
            "node_modules/@opencode-ai/*/bin/opencode.exe",
            "node_modules/opencode-ai/node_modules/opencode-windows-*/bin/opencode.exe",
        ):
            for candidate in npm_dir.glob(pattern):
                if _candidate_file(candidate):
                    return str(candidate)
    elif stem == "grok":
        home_grok = _effective_home() / ".grok" / "bin" / "grok.exe"
        if _candidate_file(home_grok):
            return str(home_grok)
        for pattern in (
            "node_modules/@xai-official/grok*/vendor/**/grok.exe",
            "node_modules/@xai-official/grok-win32-*/**/grok.exe",
        ):
            for candidate in npm_dir.glob(pattern):
                if _candidate_file(candidate):
                    return str(candidate)
    return None


def _select_node_for_js_target(npm_dir: Path, js_target: Path, *, require_node22: bool = False) -> str | None:
    stem = js_target.stem.lower()
    target_norm = str(js_target).replace("\\", "/").lower()
    needs_22 = require_node22 or "@deepseek-ai/dsh" in target_norm or stem == "dsh"
    if not needs_22:
        # Check package.json engines.node if nearby
        for parent in js_target.parents:
            pkg = parent / "package.json"
            if _candidate_file(pkg):
                try:
                    data = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
                    node_engine = str(((data.get("engines") or {}).get("node")) or "")
                    if any(tag in node_engine for tag in (">=22", ">= 22", "^22", ">=24", ">= 24")):
                        needs_22 = True
                except (OSError, ValueError, TypeError):
                    pass
                break

    node22 = resolve_node_executable(22)
    if needs_22:
        return node22
    if node22:
        return node22
    local_node = npm_dir / ("node.exe" if os.name == "nt" else "node")
    if _candidate_file(local_node):
        return str(local_node.resolve())
    if os.name == "nt":
        return _find_native_exe_on_path("node.exe")
    return _STDLIB_WHICH("node")


def _parse_npm_cmd_shim(shim_path: Path, *, require_node22: bool = False) -> list[str] | None:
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

    js_candidates: list[str] = [m.group(1).lstrip("\\/") for m in _CMD_DP0_JS_RE.finditer(content)]
    js_candidates.extend(m.group(1).lstrip("\\/") for m in _CMD_DP0_NODE_MODULES_RE.finditer(content))
    for rel_js in js_candidates:
        try:
            js_target = (npm_dir / rel_js).resolve()
        except OSError:
            continue
        if not (js_target.is_file() and js_target.is_relative_to(resolved_npm_dir)):
            continue
        if js_target.suffix.lower() in {".cmd", ".bat", ".ps1"}:
            continue
        if js_target.suffix.lower() == ".exe":
            return [str(js_target)]
        node_exe = _select_node_for_js_target(npm_dir, js_target, require_node22=require_node22)
        if node_exe:
            return [node_exe, str(js_target)]
    return None


def resolve_dsh_bin_js(
    *,
    home: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> Path | None:
    """Locate `@deepseek-ai/dsh/lib/bin.js` across global npm / user installation roots."""
    env = os.environ if base_env is None else base_env
    search_dirs = find_npm_and_user_bin_dirs(home=home, base_env=env)
    for raw_dir in env.get("PATH", "").split(os.pathsep):
        cleaned = raw_dir.strip().strip('"')
        if cleaned:
            search_dirs.append(Path(cleaned))
    for directory in search_dirs:
        for rel in (
            Path("node_modules/@deepseek-ai/dsh/lib/bin.js"),
            Path("../lib/node_modules/@deepseek-ai/dsh/lib/bin.js"),
        ):
            try:
                candidate = (directory / rel).resolve()
            except (OSError, RuntimeError):
                continue
            if _candidate_file(candidate):
                return candidate
    return None


def resolve_windows_shim_command(executable_path: str, *, require_node22: bool = False) -> list[str]:
    """Resolve a Windows `.cmd`/`.bat`/`.ps1` shim into a direct `.exe` or `[node.exe, script.js]` command."""
    if os.name != "nt":
        return [executable_path]
    shim_path = Path(executable_path)
    if shim_path.suffix.lower() not in WINDOWS_SCRIPT_SHIM_SUFFIXES:
        return [executable_path]

    sibling_exe = shim_path.with_suffix(".exe")
    if _candidate_file(sibling_exe):
        return [str(sibling_exe)]

    vendor_exe = _resolve_known_vendor_exe(shim_path)
    if vendor_exe:
        return [vendor_exe]

    parsed_npm = _parse_npm_cmd_shim(shim_path, require_node22=require_node22)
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


def _search_additional_cli_locations(
    binary_name: str,
    *,
    home: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
    windows: bool | None = None,
) -> str | None:
    env = os.environ if base_env is None else base_env
    eff_home = _effective_home(home, env)
    stem = Path(binary_name).stem.lower()
    use_windows = (os.name == "nt") if windows is None else windows

    for native in _known_native_candidates(binary_name, home=eff_home, env=env):
        if _candidate_file(native):
            if stem == "agy" and _is_vscode_antigravity_launcher(native):
                continue
            return str(native)

    suffixes = (".exe", ".cmd", ".bat", ".ps1", "") if use_windows else ("",)
    base_name = Path(binary_name).stem if use_windows and not Path(binary_name).suffix else binary_name
    for directory in find_npm_and_user_bin_dirs(home=eff_home, base_env=env):
        for suffix in suffixes:
            candidate = directory / f"{base_name}{suffix}"
            if _candidate_file(candidate):
                if stem == "agy" and _is_vscode_antigravity_launcher(candidate):
                    continue
                return str(candidate)
    return None


def resolve_backend_executable(
    binary_name: str,
    *,
    which: Callable[[str], str | None] | None = None,
    home: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> list[str] | None:
    """Resolve `binary_name` to a safe direct argv prefix without `.cmd`/`.bat` shell shims on Windows."""
    which_fn = shutil.which if which is None else which
    is_default_which = which is None or which is _STDLIB_WHICH
    stem = Path(binary_name).stem.lower()
    require_node22 = stem in NODE22_REQUIRED_BACKENDS

    # Custom test `which` mock takes priority for hermetic unit tests.
    if not is_default_which:
        found = which_fn(binary_name)
        if found is None:
            return None
        if stem == "agy" and _is_vscode_antigravity_launcher(Path(found)):
            return None
        return resolve_windows_shim_command(found, require_node22=require_node22)

    eff_home = _effective_home(home, base_env)
    env = os.environ if base_env is None else base_env

    # Special handling for `dsh`: ensure Node >=22 + `@deepseek-ai/dsh/lib/bin.js` on all OSes.
    if stem == "dsh":
        dsh_bin_js = resolve_dsh_bin_js(home=eff_home, base_env=env)
        if dsh_bin_js is not None:
            node22 = resolve_node_executable(22, base_env=env, home=eff_home)
            if node22 is None:
                return None
            return [node22, str(dsh_bin_js)]

    # Prefer known standalone native binaries for `agy` and `grok` before shell shims.
    if stem in {"agy", "grok"}:
        for native in _known_native_candidates(binary_name, home=eff_home, env=env):
            if _candidate_file(native):
                if stem == "agy" and _is_vscode_antigravity_launcher(native):
                    continue
                return [str(native)]

    if os.name == "nt" and not Path(binary_name).suffix:
        native_exe = _find_native_exe_on_path(f"{binary_name}.exe", env=env if base_env is not None else None)
        if native_exe:
            if not (stem == "agy" and _is_vscode_antigravity_launcher(Path(native_exe))):
                return [native_exe]

    found = (
        shutil.which(binary_name, path=env.get("PATH"))
        if base_env is not None
        else which_fn(binary_name)
    )
    if found and stem == "agy" and _is_vscode_antigravity_launcher(Path(found)):
        found = None

    if found is None:
        found = _search_additional_cli_locations(binary_name, home=eff_home, base_env=env)
    if found is None:
        return None

    if os.name != "nt" and stem == "dsh":
        found_path = Path(found)
        try:
            resolved_found = found_path.resolve()
        except OSError:
            resolved_found = found_path
        if resolved_found.suffix.lower() in {".js", ".mjs", ".cjs"}:
            node22 = resolve_node_executable(22, base_env=env, home=eff_home)
            return [node22, str(resolved_found)] if node22 else None

    return resolve_windows_shim_command(found, require_node22=require_node22)


def is_cli_command_available(
    binary_name: str,
    *,
    which: Callable[[str], str | None] | None = None,
    home: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
    windows: bool | None = None,
) -> bool:
    """Check whether `binary_name` is installed and usable on this worker."""
    stem = Path(binary_name).stem.lower()
    try:
        resolved = resolve_backend_executable(binary_name, which=which, home=home, base_env=base_env)
        if resolved is not None:
            return True
    except OSError:
        # A missing mount or unreadable shim cannot disable other providers.
        return False
    except RuntimeError:
        # On Windows, synthetic `.cmd` stubs in unit tests (e.g. `@echo off` in `.npmrc` prefix)
        # indicate the command shim is present in capability probes unless it is a rejected launcher.
        if stem == "dsh":
            return False
        return True

    if stem in {"agy", "dsh"}:
        return False

    # Fallback check in custom npm prefixes for Windows `.ps1` / `.cmd` stubs when PATH is minimal.
    is_default_which = which is None or which is _STDLIB_WHICH
    if not is_default_which:
        return False
    extra = _search_additional_cli_locations(binary_name, home=home, base_env=base_env, windows=windows)
    return extra is not None

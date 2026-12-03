"""First-class native CLI adapter definitions, command builders, output parsers, and probes."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any
import uuid

from agenthub_worker.cli_resolver import (
    build_sanitized_child_env,
    resolve_backend_executable,
    resolve_dsh_bin_js,
    resolve_node_executable,
)

DSH_RUNNER_PATH = Path(__file__).resolve().parent.parent / "dsh_runner.mjs"

ALLOWED_AGY_MODES = frozenset({"accept-edits", "auto", "plan"})
ALLOWED_AGY_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
ALLOWED_PERMISSION_MODES = frozenset(
    {"default", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan"}
)
ALLOWED_SUBAGENT_PERMISSION_MODES = frozenset({"default", "acceptEdits", "plan"})
ALLOWED_GROK_PERMISSION_MODES = ALLOWED_PERMISSION_MODES
ALLOWED_GEMINI_APPROVAL_MODES = frozenset({"default", "auto_edit", "yolo", "plan"})
STREAM_JSON_EXECUTABLES = frozenset(
    {
        "agy",
        "grok",
        "gemini",
        "qwen",
        "pi",
        "claude",
        "workbuddy",
        "codebuddy",
        "cursor-agent",
        "droid",
        "mcode",
        "omp",
    }
)

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,179}$")
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$")
_SAFE_AGENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_EFFORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class NativeAdapterSpec:
    backend: str
    executable: str
    display_name: str
    default_models: list[dict[str, str]] = field(default_factory=list)
    modes: list[dict[str, str]] = field(default_factory=list)
    features: dict[str, Any] = field(default_factory=dict)
    json_output: bool = False
    handoff_login: list[str] = field(default_factory=list)
    handoff_logout: list[str] = field(default_factory=list)


def _m(model_id: str, label: str | None = None) -> dict[str, str]:
    return {"id": model_id, "label": label or model_id}


NATIVE_ADAPTER_SPECS: dict[str, NativeAdapterSpec] = {
    "agy": NativeAdapterSpec(
        backend="agy",
        executable="agy",
        display_name="Antigravity CLI",
        default_models=[
            _m("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
            _m("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
            _m("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
        ],
        modes=[
            {"id": "accept-edits", "label": "accept-edits", "kind": "permission_mode"},
            {"id": "auto", "label": "auto", "kind": "permission_mode"},
            {"id": "plan", "label": "plan", "kind": "permission_mode"},
        ],
        features={
            "yolo": True,
            "permission_mode": True,
            "agent": True,
            "stream_json": True,
            "interaction_bridge": "compatibility",
            "goal": True,
            "native_runtime_prompts": False,
        },
        json_output=True,
        handoff_login=["agy", "login"],
        handoff_logout=["agy", "logout"],
    ),
    "dsh": NativeAdapterSpec(
        backend="dsh",
        executable="dsh",
        display_name="DeepSeek Harness",
        default_models=[
            _m("deepseek-v4-flash", "DeepSeek V4 Flash"),
            _m("deepseek-chat", "DeepSeek Chat"),
            _m("deepseek-reasoner", "DeepSeek Reasoner"),
        ],
        modes=[
            {"id": "headless", "label": "Headless", "kind": "reply_mode"},
        ],
        features={
            "yolo": False,
            "interaction_bridge": "compatibility",
            "goal": True,
            "native_runtime_prompts": False,
        },
        json_output=False,
        handoff_login=["dsh", "--profile", "tui"],
        handoff_logout=["dsh", "--profile", "tui"],
    ),
    "grok": NativeAdapterSpec(
        backend="grok",
        executable="grok",
        display_name="Grok CLI",
        default_models=[
            _m("grok-4", "Grok 4"),
            _m("grok-code-fast-1", "Grok Code Fast 1"),
        ],
        modes=[
            {"id": "default", "label": "default", "kind": "permission_mode"},
            {"id": "acceptEdits", "label": "acceptEdits", "kind": "permission_mode"},
            {"id": "auto", "label": "auto", "kind": "permission_mode"},
            {"id": "dontAsk", "label": "dontAsk", "kind": "permission_mode"},
            {"id": "bypassPermissions", "label": "bypassPermissions", "kind": "permission_mode"},
            {"id": "plan", "label": "plan", "kind": "permission_mode"},
        ],
        features={
            "yolo": True,
            "permission_mode": True,
            "agent": True,
            "stream_json": True,
            "interaction_bridge": "compatibility",
            "goal": True,
            "native_runtime_prompts": False,
        },
        json_output=True,
        handoff_login=["grok", "login"],
        handoff_logout=["grok", "logout"],
    ),
    "gemini": NativeAdapterSpec(
        backend="gemini",
        executable="gemini",
        display_name="Gemini CLI",
        default_models=[
            _m("gemini-2.5-pro", "Gemini 2.5 Pro"),
            _m("gemini-2.5-flash", "Gemini 2.5 Flash"),
        ],
        modes=[
            {"id": "default", "label": "default", "kind": "approval_mode"},
            {"id": "auto_edit", "label": "auto_edit", "kind": "approval_mode"},
            {"id": "yolo", "label": "yolo", "kind": "approval_mode"},
            {"id": "plan", "label": "plan", "kind": "approval_mode"},
        ],
        features={
            "yolo": True,
            "acp": True,
            "stream_json": True,
            "interaction_bridge": "compatibility",
            "goal": True,
            "native_runtime_prompts": False,
        },
        json_output=True,
        handoff_login=["gemini"],
        handoff_logout=["gemini"],
    ),
    "qwen": NativeAdapterSpec(
        backend="qwen",
        executable="qwen",
        display_name="Qwen Code",
        default_models=[
            _m("qwen3-coder-plus", "Qwen3 Coder Plus"),
            _m("qwen-max", "Qwen Max"),
        ],
        modes=[
            {"id": "default", "label": "default", "kind": "approval_mode"},
            {"id": "auto_edit", "label": "auto_edit", "kind": "approval_mode"},
            {"id": "yolo", "label": "yolo", "kind": "approval_mode"},
            {"id": "plan", "label": "plan", "kind": "approval_mode"},
        ],
        features={
            "yolo": True,
            "stream_json": True,
            "interaction_bridge": "compatibility",
            "goal": True,
            "native_runtime_prompts": False,
        },
        json_output=True,
        handoff_login=["qwen"],
        handoff_logout=["qwen"],
    ),
    "pi": NativeAdapterSpec(
        backend="pi",
        executable="pi",
        display_name="Pi Coding Agent",
        default_models=[_m("anthropic/claude-sonnet-4", "Claude Sonnet 4")],
        modes=[],
        features={"yolo": False, "stream_json": True, "interaction_bridge": "compatibility"},
        json_output=True,
    ),
    "workbuddy": NativeAdapterSpec(
        backend="workbuddy",
        executable="workbuddy",
        display_name="Tencent WorkBuddy",
        default_models=[_m("deepseek-v3", "DeepSeek V3")],
        modes=[
            {"id": "default", "label": "default", "kind": "permission_mode"},
            {"id": "acceptEdits", "label": "acceptEdits", "kind": "permission_mode"},
            {"id": "plan", "label": "plan", "kind": "permission_mode"},
        ],
        features={"yolo": True, "permission_mode": True, "stream_json": True, "interaction_bridge": "compatibility"},
        json_output=True,
    ),
    "codebuddy": NativeAdapterSpec(
        backend="codebuddy",
        executable="codebuddy",
        display_name="Tencent CodeBuddy",
        default_models=[_m("deepseek-v3", "DeepSeek V3")],
        modes=[
            {"id": "default", "label": "default", "kind": "permission_mode"},
            {"id": "acceptEdits", "label": "acceptEdits", "kind": "permission_mode"},
            {"id": "plan", "label": "plan", "kind": "permission_mode"},
        ],
        features={"yolo": True, "permission_mode": True, "stream_json": True, "interaction_bridge": "compatibility"},
        json_output=True,
    ),
    "cursor": NativeAdapterSpec(
        backend="cursor",
        executable="cursor-agent",
        display_name="Cursor Agent",
        default_models=[_m("auto", "Auto")],
        modes=[],
        features={"yolo": True, "stream_json": True, "interaction_bridge": "compatibility"},
        json_output=True,
        handoff_login=["cursor-agent", "login"],
        handoff_logout=["cursor-agent", "logout"],
    ),
    "copilot": NativeAdapterSpec(
        backend="copilot",
        executable="copilot",
        display_name="GitHub Copilot CLI",
        default_models=[_m("claude-sonnet-4.5", "Claude Sonnet 4.5"), _m("gpt-5", "GPT-5")],
        modes=[],
        features={"yolo": True, "interaction_bridge": "compatibility"},
        json_output=False,
    ),
    "goose": NativeAdapterSpec(
        backend="goose",
        executable="goose",
        display_name="Block Goose",
        default_models=[_m("default", "Default")],
        modes=[],
        features={"yolo": False, "acp": True, "interaction_bridge": "compatibility"},
        json_output=False,
    ),
    "aider": NativeAdapterSpec(
        backend="aider",
        executable="aider",
        display_name="Aider",
        default_models=[_m("sonnet", "Claude Sonnet"), _m("deepseek", "DeepSeek")],
        modes=[],
        features={"yolo": True, "interaction_bridge": "compatibility"},
        json_output=False,
    ),
    "droid": NativeAdapterSpec(
        backend="droid",
        executable="droid",
        display_name="Factory Droid",
        default_models=[_m("claude-sonnet-4", "Claude Sonnet 4")],
        modes=[],
        features={"yolo": True, "stream_json": True, "interaction_bridge": "compatibility"},
        json_output=True,
    ),
    "crush": NativeAdapterSpec(
        backend="crush",
        executable="crush",
        display_name="Charm Crush",
        default_models=[_m("default", "Default")],
        modes=[],
        features={"yolo": False, "interaction_bridge": "compatibility"},
        json_output=False,
    ),
    "hermes": NativeAdapterSpec(
        backend="hermes",
        executable="hermes",
        display_name="Nous Hermes",
        default_models=[_m("default", "Default")],
        modes=[],
        features={"yolo": False, "interaction_bridge": "compatibility"},
        json_output=False,
    ),
    "mcode": NativeAdapterSpec(
        backend="mcode",
        executable="mcode",
        display_name="MCode CLI",
        default_models=[_m("default", "Default")],
        modes=[],
        features={"yolo": True, "stream_json": True, "interaction_bridge": "compatibility"},
        json_output=True,
    ),
    "omp": NativeAdapterSpec(
        backend="omp",
        executable="omp",
        display_name="Oh-My-Pi",
        default_models=[_m("default", "Default")],
        modes=[],
        features={"yolo": False, "stream_json": True, "interaction_bridge": "compatibility"},
        json_output=True,
    ),
}


def _reject_unsafe_cli_token(value: str, label: str) -> None:
    if value.startswith("-") or any(ch.isspace() or ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"Invalid {label}")


def _validate_session_id(session_id: str) -> str:
    cleaned = str(session_id or "").strip()
    if not cleaned:
        raise ValueError("Invalid session_id")
    _reject_unsafe_cli_token(cleaned, "session_id")
    if not _SAFE_SESSION_ID_RE.fullmatch(cleaned):
        raise ValueError("Invalid session_id")
    return cleaned


def _validate_workspace_root_arg(workspace_root: str) -> str:
    cleaned = str(workspace_root or ".").strip() or "."
    if cleaned.startswith("-") or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError("Invalid workspace_root")
    return cleaned


def _validate_extra_dirs_arg(extra_dirs: list[str]) -> list[str]:
    validated: list[str] = []
    for raw in extra_dirs:
        if not isinstance(raw, str):
            raise ValueError("Invalid extra_workspace_dir")
        if any(ch == "," or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
            raise ValueError("Invalid extra_workspace_dir")
        cleaned = raw.strip()
        if not cleaned:
            continue
        if cleaned.startswith("-"):
            raise ValueError("Invalid extra_workspace_dir")
        validated.append(cleaned)
    return validated


def _validate_permission_mode(value: str, *, backend: str, is_subagent: bool = False) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    _reject_unsafe_cli_token(cleaned, "permission_mode")
    if cleaned not in ALLOWED_PERMISSION_MODES:
        raise ValueError(f"Unsupported {backend} permission_mode: {cleaned}")
    if is_subagent and cleaned not in ALLOWED_SUBAGENT_PERMISSION_MODES:
        return "default"
    return cleaned


def _append_prompt(args: list[str], prompt: str) -> None:
    if prompt.startswith("-"):
        args.extend(["--", prompt])
    else:
        args.append(prompt)


def _validate_model(model: str) -> str:
    cleaned = str(model or "").strip()
    if cleaned:
        _reject_unsafe_cli_token(cleaned, "model identifier")
        if not _SAFE_MODEL_RE.fullmatch(cleaned):
            raise ValueError("Invalid model identifier")
    return cleaned


def _validate_agent(agent: str) -> str:
    cleaned = str(agent or "").strip()
    if cleaned:
        _reject_unsafe_cli_token(cleaned, "agent identifier")
        if not _SAFE_AGENT_RE.fullmatch(cleaned):
            raise ValueError("Invalid agent identifier")
    return cleaned


def _validate_effort(effort: str) -> str:
    cleaned = str(effort or "").strip()
    if cleaned:
        _reject_unsafe_cli_token(cleaned, "effort identifier")
        if not _SAFE_EFFORT_RE.fullmatch(cleaned):
            raise ValueError("Invalid effort identifier")
    return cleaned


def create_dsh_model_patch_file(model: str) -> str | None:
    """Create a temporary YAML patch overlay file for `@deepseek-ai/dsh` model selection."""
    cleaned = _validate_model(model)
    if not cleaned:
        return None
    if "/" in cleaned:
        provider_name, model_name = cleaned.split("/", 1)
        yaml_body = (
            "- id: agent-default-model\n"
            "  config:\n"
            f"    provider: {json.dumps(provider_name)}\n"
            f"    model: {json.dumps(model_name)}\n"
        )
    else:
        yaml_body = (
            "- id: agent-default-model\n"
            "  config:\n"
            f"    model: {json.dumps(cleaned)}\n"
        )
    fd, temp_path = tempfile.mkstemp(prefix="agenthub-dsh-model-", suffix=".yml")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(yaml_body)
    return temp_path


def _agy_common_flags(
    args: list[str],
    *,
    model: str,
    controls: dict[str, Any],
    extra_dirs: list[str],
    is_subagent: bool = False,
) -> None:
    if model:
        args.extend(["--model", model])
    raw_mode = str(controls.get("mode") or controls.get("permission_mode") or "").strip()
    if raw_mode == "acceptEdits":
        raw_mode = "accept-edits"
    if not raw_mode and str(controls.get("reply_mode") or "").strip() == "plan":
        raw_mode = "plan"
    if raw_mode:
        _reject_unsafe_cli_token(raw_mode, "mode")
        if is_subagent and raw_mode.lower() in {"auto", "bypasspermissions", "dontask"}:
            raw_mode = "accept-edits"
        if raw_mode not in ALLOWED_AGY_MODES:
            raise ValueError(f"Unsupported agy mode: {raw_mode}")
        args.extend(["--mode", raw_mode])
    effort = _validate_effort(str(controls.get("effort") or controls.get("reasoning_effort") or ""))
    if effort:
        if effort not in ALLOWED_AGY_EFFORTS:
            raise ValueError(f"Unsupported agy effort: {effort}")
        args.extend(["--effort", effort])
    agent = _validate_agent(str(controls.get("agent") or ""))
    if agent:
        args.extend(["--agent", agent])
    if controls.get("sandbox") is True or str(controls.get("sandbox_mode") or "") in {"read-only", "workspace-write"}:
        args.append("--sandbox")
    if not is_subagent and controls.get("yolo") is True:
        args.append("--dangerously-skip-permissions")
    for directory in extra_dirs:
        args.extend(["--add-dir", directory])


def _grok_common_flags(
    args: list[str],
    *,
    model: str,
    controls: dict[str, Any],
    is_subagent: bool = False,
) -> None:
    if model:
        args.extend(["-m", model])
    perm_mode = str(controls.get("permission_mode") or "").strip()
    if not perm_mode and str(controls.get("reply_mode") or "").strip() == "plan":
        perm_mode = "plan"
    if perm_mode:
        perm_mode = _validate_permission_mode(perm_mode, backend="grok", is_subagent=is_subagent)
        args.extend(["--permission-mode", perm_mode])
    if not is_subagent and (controls.get("yolo") is True or controls.get("always_approve") is True):
        args.append("--always-approve")
    effort = _validate_effort(str(controls.get("reasoning_effort") or controls.get("effort") or ""))
    if effort:
        args.extend(["--reasoning-effort", effort])
    agent = _validate_agent(str(controls.get("agent") or ""))
    if agent:
        args.extend(["--agent", agent])


def _gemini_family_common_flags(
    args: list[str],
    *,
    model: str,
    controls: dict[str, Any],
    extra_dirs: list[str],
    is_subagent: bool = False,
) -> None:
    if model:
        args.extend(["-m", model])
    approval = str(controls.get("approval_mode") or "").strip()
    if approval in {"auto-edit", "acceptEdits"}:
        approval = "auto_edit"
    elif approval.lower() == "never":
        approval = "yolo"
    if not approval and str(controls.get("reply_mode") or "").strip() == "plan":
        approval = "plan"
    if approval:
        _reject_unsafe_cli_token(approval, "approval_mode")
        if is_subagent and approval.lower() in {"yolo", "never"}:
            approval = "default"
        if approval not in ALLOWED_GEMINI_APPROVAL_MODES:
            raise ValueError(f"Unsupported gemini approval_mode: {approval}")
        args.extend(["--approval-mode", approval])
    if not is_subagent and controls.get("yolo") is True:
        args.append("-y")
    if controls.get("sandbox") is True or str(controls.get("sandbox_mode") or "") in {"read-only", "workspace-write"}:
        args.append("-s")
    if extra_dirs:
        args.extend(["--include-directories", ",".join(extra_dirs)])


def build_native_session_start_command(
    backend: str,
    *,
    job: dict[str, Any],
    workspace_root: str,
    prompt: str,
    model: str,
    controls: dict[str, Any],
    extra_dirs: list[str],
    dsh_patch_file: str | None = None,
    is_subagent: bool = False,
) -> list[str]:
    spec = NATIVE_ADAPTER_SPECS.get(backend)
    if spec is None:
        raise ValueError(f"Unsupported native backend: {backend}")
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    workspace_root = _validate_workspace_root_arg(workspace_root)
    model = _validate_model(model)
    extra_dirs = _validate_extra_dirs_arg(extra_dirs)
    effective_subagent = (
        is_subagent
        or str(job.get("session_role") or "").strip().lower() == "subagent"
        or str(payload.get("session_role") or "").strip().lower() == "subagent"
    )

    if backend == "agy":
        args = ["agy", "-p", "--output-format", "json"]
        _agy_common_flags(args, model=model, controls=controls, extra_dirs=extra_dirs, is_subagent=effective_subagent)
        _append_prompt(args, prompt)
        return args

    if backend == "dsh":
        resolved = resolve_backend_executable("dsh")
        args = list(resolved) if resolved else ["dsh"]
        args.extend(["--profile", "headless"])
        patch_path = (dsh_patch_file or "").strip()
        if patch_path:
            if patch_path.startswith("-") or "\x00" in patch_path:
                raise ValueError("Invalid dsh_patch_file")
            args.extend(["--patch", patch_path])
        _append_prompt(args, prompt)
        return args

    if backend == "grok":
        explicit_sid = str(payload.get("session_id") or "").strip()
        if explicit_sid and not _UUID_RE.fullmatch(explicit_sid):
            _validate_session_id(explicit_sid)
        new_sid = explicit_sid if _UUID_RE.fullmatch(explicit_sid) else str(uuid.uuid4())
        args = ["grok", "--cwd", workspace_root]
        if job.get("kind") == "session_fork":
            source_sid = str(payload.get("source_session_id") or job.get("target_session_id") or "").strip()
            if source_sid:
                _validate_session_id(source_sid)
                if payload.get("source_session_id") is not None and not _UUID_RE.fullmatch(source_sid):
                    if not job.get("target_session_id") or str(job.get("target_session_id")).strip() != source_sid:
                        raise ValueError("Invalid grok source_session_id")
                if _UUID_RE.fullmatch(source_sid):
                    args.extend(["-r", source_sid, "--fork-session", "-s", new_sid])
                else:
                    args.extend(["-s", new_sid])
            else:
                args.extend(["-s", new_sid])
        else:
            args.extend(["-s", new_sid])
        args.extend(["--output-format", "json"])
        _grok_common_flags(args, model=model, controls=controls, is_subagent=effective_subagent)
        args.extend(["-p", f" {prompt}" if prompt.startswith("-") else prompt])
        return args

    if backend in {"gemini", "qwen"}:
        args = [backend]
        explicit_sid = str(payload.get("session_id") or "").strip()
        if explicit_sid:
            _validate_session_id(explicit_sid)
            if _UUID_RE.fullmatch(explicit_sid):
                args.extend(["--session-id", explicit_sid])
        if backend == "gemini":
            args.append("--skip-trust")
        args.extend(["-o", "json"])
        _gemini_family_common_flags(args, model=model, controls=controls, extra_dirs=extra_dirs, is_subagent=effective_subagent)
        args.extend(["-p", f" {prompt}" if prompt.startswith("-") else prompt])
        return args

    if backend in {"workbuddy", "codebuddy"}:
        args = [backend, "-p", "--output-format", "json"]
        if model:
            args.extend(["--model", model])
        perm = _validate_permission_mode(
            str(controls.get("permission_mode") or ""),
            backend=backend,
            is_subagent=effective_subagent,
        )
        if perm:
            args.extend(["--permission-mode", perm])
        if not effective_subagent and controls.get("yolo") is True:
            args.append("--dangerously-skip-permissions")
        for directory in extra_dirs:
            args.extend(["--add-dir", directory])
        _append_prompt(args, prompt)
        return args

    if backend in {"pi", "omp"}:
        args = [spec.executable, "-p", "--mode", "json"]
        if model:
            args.extend(["--model", model])
        effort = _validate_effort(str(controls.get("effort") or controls.get("reasoning_effort") or ""))
        if effort:
            args.extend(["--thinking", effort])
        _append_prompt(args, prompt)
        return args

    if backend == "cursor":
        args = ["cursor-agent", "-p", "--output-format", "json"]
        if model:
            args.extend(["--model", model])
        if not effective_subagent and controls.get("yolo") is True:
            args.append("--force")
        _append_prompt(args, prompt)
        return args

    if backend == "copilot":
        args = ["copilot"]
        if model:
            args.extend(["--model", model])
        if not effective_subagent and controls.get("yolo") is True:
            args.append("--allow-all-tools")
        args.extend(["-p", f" {prompt}" if prompt.startswith("-") else prompt])
        return args

    if backend == "goose":
        args = ["goose", "run", "-t", f" {prompt}" if prompt.startswith("-") else prompt]
        return args

    if backend == "aider":
        args = ["aider", "--no-pretty"]
        if not effective_subagent and controls.get("yolo") is True:
            args.append("--yes-always")
        if model:
            args.extend(["--model", model])
        args.append(f"--message={prompt}")
        return args

    if backend == "droid":
        args = ["droid", "exec", "--output-format", "json"]
        if model:
            args.extend(["-m", model])
        if not effective_subagent and controls.get("yolo") is True:
            args.extend(["--auto", "high"])
        _append_prompt(args, prompt)
        return args

    if backend == "crush":
        args = ["crush", "run", "-c", workspace_root, "-q"]
        _append_prompt(args, prompt)
        return args

    if backend == "hermes":
        args = ["hermes", "chat"]
        if model:
            args.extend(["-m", model])
        args.extend(["-q", f" {prompt}" if prompt.startswith("-") else prompt])
        return args

    if backend == "mcode":
        args = ["mcode", "-p", "--output-format", "json"]
        if model:
            args.extend(["--model", model])
        _append_prompt(args, prompt)
        return args

    raise ValueError(f"Unsupported native backend: {backend}")


def build_native_session_input_command(
    backend: str,
    *,
    session_id: str,
    workspace_root: str,
    prompt: str,
    model: str,
    controls: dict[str, Any],
    extra_dirs: list[str],
    dsh_patch_file: str | None = None,
    is_subagent: bool = False,
) -> list[str]:
    spec = NATIVE_ADAPTER_SPECS.get(backend)
    if spec is None:
        raise ValueError(f"Unsupported native backend: {backend}")
    session_id = _validate_session_id(session_id)
    workspace_root = _validate_workspace_root_arg(workspace_root)
    model = _validate_model(model)
    extra_dirs = _validate_extra_dirs_arg(extra_dirs)

    if backend == "agy":
        args = ["agy", "-p", "-r", session_id, "--output-format", "json"]
        _agy_common_flags(args, model=model, controls=controls, extra_dirs=extra_dirs, is_subagent=is_subagent)
        _append_prompt(args, prompt)
        return args

    if backend == "dsh":
        node22 = resolve_node_executable(22) or "node"
        dsh_bin = resolve_dsh_bin_js()
        args = [node22, str(DSH_RUNNER_PATH)]
        if dsh_bin is not None:
            args.extend(["--dsh-bin", str(dsh_bin)])
        args.extend(["--session-id", session_id, "--cwd", workspace_root])
        patch_path = (dsh_patch_file or "").strip()
        if patch_path:
            if patch_path.startswith("-") or "\x00" in patch_path:
                raise ValueError("Invalid dsh_patch_file")
            args.extend(["--patch", patch_path])
        args.extend(["--", prompt])
        return args

    if backend == "grok":
        args = ["grok", "--cwd", workspace_root, "-r", session_id]
        if controls.get("fork_session") is True:
            args.append("--fork-session")
        args.extend(["--output-format", "json"])
        _grok_common_flags(args, model=model, controls=controls, is_subagent=is_subagent)
        args.extend(["-p", f" {prompt}" if prompt.startswith("-") else prompt])
        return args

    if backend in {"gemini", "qwen"}:
        args = [backend, "-r", session_id]
        if backend == "gemini":
            args.append("--skip-trust")
        args.extend(["-o", "json"])
        _gemini_family_common_flags(args, model=model, controls=controls, extra_dirs=extra_dirs, is_subagent=is_subagent)
        args.extend(["-p", f" {prompt}" if prompt.startswith("-") else prompt])
        return args

    if backend in {"workbuddy", "codebuddy"}:
        args = [backend, "-p", "-r", session_id, "--output-format", "json"]
        if model:
            args.extend(["--model", model])
        perm = _validate_permission_mode(
            str(controls.get("permission_mode") or ""),
            backend=backend,
            is_subagent=is_subagent,
        )
        if perm:
            args.extend(["--permission-mode", perm])
        if not is_subagent and controls.get("yolo") is True:
            args.append("--dangerously-skip-permissions")
        for directory in extra_dirs:
            args.extend(["--add-dir", directory])
        _append_prompt(args, prompt)
        return args

    if backend in {"pi", "omp"}:
        args = [spec.executable, "-p", "--mode", "json", "--session", session_id]
        if model:
            args.extend(["--model", model])
        effort = _validate_effort(str(controls.get("effort") or controls.get("reasoning_effort") or ""))
        if effort:
            args.extend(["--thinking", effort])
        _append_prompt(args, prompt)
        return args

    if backend == "cursor":
        args = ["cursor-agent", "-p", "--resume", session_id, "--output-format", "json"]
        if model:
            args.extend(["--model", model])
        if not is_subagent and controls.get("yolo") is True:
            args.append("--force")
        _append_prompt(args, prompt)
        return args

    if backend == "copilot":
        args = ["copilot", "--resume", session_id]
        if model:
            args.extend(["--model", model])
        if not is_subagent and controls.get("yolo") is True:
            args.append("--allow-all-tools")
        args.extend(["-p", f" {prompt}" if prompt.startswith("-") else prompt])
        return args

    if backend == "goose":
        return ["goose", "run", "-r", "-n", session_id, "-t", f" {prompt}" if prompt.startswith("-") else prompt]

    if backend == "aider":
        args = ["aider", "--no-pretty", "--restore-chat-history"]
        if not is_subagent and controls.get("yolo") is True:
            args.append("--yes-always")
        if model:
            args.extend(["--model", model])
        args.append(f"--message={prompt}")
        return args

    if backend == "droid":
        args = ["droid", "exec", "-s", session_id, "--output-format", "json"]
        if model:
            args.extend(["-m", model])
        if not is_subagent and controls.get("yolo") is True:
            args.extend(["--auto", "high"])
        _append_prompt(args, prompt)
        return args

    if backend == "crush":
        args = ["crush", "run", "-c", workspace_root, "-q"]
        _append_prompt(args, prompt)
        return args

    if backend == "hermes":
        args = ["hermes", "chat", "--resume", session_id]
        if model:
            args.extend(["-m", model])
        args.extend(["-q", f" {prompt}" if prompt.startswith("-") else prompt])
        return args

    if backend == "mcode":
        args = ["mcode", "-p", "-r", session_id, "--output-format", "json"]
        if model:
            args.extend(["--model", model])
        _append_prompt(args, prompt)
        return args

    raise ValueError(f"Unsupported native backend: {backend}")


def _extract_raw_delta_text(value: Any) -> str:
    """Extract streaming delta text without stripping boundary whitespace."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if str(value.get("type") or "").lower() in {"thinking", "thinking_delta", "signature_delta", "input_json_delta"}:
            return ""
        for key in ("text", "delta", "content"):
            candidate = value.get(key)
            if isinstance(candidate, str):
                return candidate
            if isinstance(candidate, dict):
                nested = _extract_raw_delta_text(candidate)
                if nested:
                    return nested
    return ""


def is_stream_json_executable(executable_arg: str) -> bool:
    stem = Path(str(executable_arg or "").strip()).stem.lower()
    return stem in STREAM_JSON_EXECUTABLES


def upgrade_command_for_streaming(args: list[str]) -> list[str]:
    """Upgrade a single-shot JSON CLI command to incremental stream-JSON/NDJSON output."""
    if not args:
        return list(args)
    stem = Path(str(args[0] or "").strip()).stem.lower()
    upgraded = list(args)

    if stem == "claude":
        has_print = "-p" in upgraded or "--print" in upgraded
        has_format = "--output-format" in upgraded or any(a.startswith("--output-format=") for a in upgraded)
        if has_print and not has_format:
            anchor = "-p" if "-p" in upgraded else "--print"
            idx = upgraded.index(anchor) + 1
            insert_tokens = ["--output-format", "stream-json"]
            if "--verbose" not in upgraded:
                insert_tokens.append("--verbose")
            upgraded[idx:idx] = insert_tokens
        return upgraded

    if stem == "grok":
        if "--output-format" in upgraded:
            idx = upgraded.index("--output-format")
            if idx + 1 < len(upgraded) and upgraded[idx + 1] == "json":
                upgraded[idx + 1] = "streaming-messages-json"
                if "--include-partial-messages" not in upgraded:
                    upgraded.insert(idx + 2, "--include-partial-messages")
        return upgraded

    if stem in {"gemini", "qwen"}:
        for flag in ("-o", "--output-format"):
            if flag in upgraded:
                idx = upgraded.index(flag)
                if idx + 1 < len(upgraded) and upgraded[idx + 1] == "json":
                    upgraded[idx + 1] = "stream-json"
                    break
        return upgraded

    if stem in {"agy", "workbuddy", "codebuddy", "cursor-agent", "droid", "mcode"}:
        if "--output-format" in upgraded:
            idx = upgraded.index("--output-format")
            if idx + 1 < len(upgraded) and upgraded[idx + 1] == "json":
                upgraded[idx + 1] = "stream-json"
        elif stem in {"workbuddy", "codebuddy"} and ("-p" in upgraded or "--print" in upgraded):
            anchor = "-p" if "-p" in upgraded else "--print"
            idx = upgraded.index(anchor) + 1
            upgraded[idx:idx] = ["--output-format", "stream-json"]
        return upgraded

    return upgraded


def _format_stream_tool_call(tool_name: str, raw_input: Any) -> str:
    clean_name = str(tool_name or "tool").strip() or "tool"
    detail = ""
    if isinstance(raw_input, str) and raw_input.strip():
        detail = raw_input.strip()
    elif isinstance(raw_input, dict) and raw_input:
        parts: list[str] = []
        for key in ("command", "file_path", "path", "description", "query", "url"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(f"{key}: {val.strip()}")
        if not parts:
            try:
                detail = json.dumps(raw_input, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError):
                detail = ""
        else:
            detail = "\n".join(parts)
    return f"调用工具: {clean_name}" if not detail else f"调用工具: {clean_name}\n{detail[:1000]}"


class IncrementalCliStreamParser:
    """Line-by-line incremental parser for stream-JSON, NDJSON, and AOAP JSONL CLI adapters."""

    def __init__(self, *, max_raw_chars: int = 2_000_000) -> None:
        self.max_raw_chars = max_raw_chars
        self.raw_lines: list[str] = []
        self._raw_char_count = 0
        self.delta_chunks: list[str] = []
        self._delta_char_count = 0
        self.latest_snapshot_text: str = ""
        self.plain_lines: list[str] = []
        self._plain_char_count = 0
        self.session_id: str = ""
        self.error_message: str = ""
        self._saw_deltas = False
        self._seen_tool_ids: set[str] = set()

    def _append_plain_line(self, line: str) -> None:
        if not line or self._plain_char_count >= self.max_raw_chars:
            return
        sep_cost = 1 if self.plain_lines else 0
        remaining = self.max_raw_chars - self._plain_char_count - sep_cost
        if remaining <= 0:
            self._plain_char_count = self.max_raw_chars
            return
        clipped = line[:remaining]
        self.plain_lines.append(clipped)
        self._plain_char_count += sep_cost + len(clipped)

    def _append_delta_chunk(self, piece: str) -> str:
        if not piece or self._delta_char_count >= self.max_raw_chars:
            return ""
        remaining = self.max_raw_chars - self._delta_char_count
        clipped = piece[:remaining]
        self.delta_chunks.append(clipped)
        self._delta_char_count += len(clipped)
        return clipped

    def current_text(self) -> str:
        joined_deltas = "".join(self.delta_chunks).strip()
        if self._saw_deltas and joined_deltas:
            if len(self.latest_snapshot_text) > len(joined_deltas):
                return self.latest_snapshot_text
            return joined_deltas
        if self.latest_snapshot_text:
            return self.latest_snapshot_text
        if joined_deltas:
            return joined_deltas
        return "\n".join(self.plain_lines).strip()

    def final_text(self) -> str:
        raw_joined = "".join(self.raw_lines)
        current = self.current_text()
        if current:
            return current
        return parse_cli_json_output(raw_joined)

    def _emit_tool_event(
        self,
        events: list[dict[str, Any]],
        *,
        tool_name: str,
        tool_call_id: str = "",
        tool_input: Any = None,
    ) -> None:
        clean_id = str(tool_call_id or "").strip()
        if clean_id and clean_id in self._seen_tool_ids:
            return
        if clean_id:
            self._seen_tool_ids.add(clean_id)
        clean_name = str(tool_name or "tool").strip() or "tool"
        events.append(
            {
                "kind": "tool_call",
                "item_type": "tool_call",
                "role": "system",
                "tool_name": clean_name,
                "tool_call_id": clean_id or None,
                "text": _format_stream_tool_call(clean_name, tool_input),
                "is_tool_boundary": True,
                "session_id": self.session_id or None,
            }
        )

    def feed_line(self, raw_line: str) -> list[dict[str, Any]]:
        if self._raw_char_count < self.max_raw_chars:
            remaining = self.max_raw_chars - self._raw_char_count
            clipped = raw_line[:remaining]
            self.raw_lines.append(clipped)
            self._raw_char_count += len(clipped)

        stripped = raw_line.strip()
        if not stripped:
            return []
        if not stripped.startswith("{"):
            self._append_plain_line(stripped)
            return []
        try:
            row = json.loads(stripped)
        except ValueError:
            self._append_plain_line(stripped)
            return []
        if not isinstance(row, dict):
            return []

        events: list[dict[str, Any]] = []
        ev_sid = str(row.get("session_id") or row.get("sessionId") or "").strip()
        if ev_sid:
            self.session_id = ev_sid

        row_type = str(row.get("type") or row.get("event") or "").strip().lower()
        if row_type == "error" or row.get("is_error") is True and row_type == "result":
            err = str(row.get("error") or row.get("message") or row.get("result") or "").strip()
            if err:
                self.error_message = err
            return events

        # Unwrap Anthropic / Claude / Grok `stream_event` wrapper
        if row_type == "stream_event" and isinstance(row.get("event"), dict):
            inner = row["event"]
            inner_type = str(inner.get("type") or "").strip().lower()
            if inner_type == "content_block_start" and isinstance(inner.get("content_block"), dict):
                cb = inner["content_block"]
                if str(cb.get("type") or "").lower() == "tool_use":
                    self._emit_tool_event(
                        events,
                        tool_name=str(cb.get("name") or "tool"),
                        tool_call_id=str(cb.get("id") or ""),
                        tool_input=cb.get("input"),
                    )
                return events
            if inner_type == "content_block_delta":
                piece = _extract_raw_delta_text(inner.get("delta"))
                if piece:
                    self._saw_deltas = True
                    clipped = self._append_delta_chunk(piece)
                    if clipped:
                        events.append(
                            {
                                "kind": "assistant_delta",
                                "item_type": "assistant_message",
                                "role": "assistant",
                                "delta": clipped,
                                "text": "".join(self.delta_chunks),
                                "is_tool_boundary": False,
                                "session_id": self.session_id or None,
                            }
                        )
                return events
            return events

        # Direct delta events (AOAP, Pi `--mode json`, Gemini `-o stream-json`, ACP-like NDJSON)
        if row_type in {"delta", "chunk", "assistant_delta", "agent_message_chunk", "content_block_delta", "message_update"}:
            source_obj = (
                row.get("assistantMessageEvent")
                if row_type == "message_update" and isinstance(row.get("assistantMessageEvent"), dict)
                else (row.get("delta") if row.get("delta") is not None else row)
            )
            if isinstance(source_obj, dict) and str(source_obj.get("type") or "").lower() in {"toolcall_start", "tool_use"}:
                self._emit_tool_event(
                    events,
                    tool_name=str(source_obj.get("toolName") or source_obj.get("name") or "tool"),
                    tool_call_id=str(source_obj.get("toolCallId") or source_obj.get("id") or ""),
                )
                return events
            piece = _extract_raw_delta_text(source_obj)
            if not piece and isinstance(row.get("text"), str):
                piece = row["text"]
            if piece:
                self._saw_deltas = True
                clipped = self._append_delta_chunk(piece)
                if clipped:
                    events.append(
                        {
                            "kind": "assistant_delta",
                            "item_type": "assistant_message",
                            "role": "assistant",
                            "delta": clipped,
                            "text": "".join(self.delta_chunks),
                            "is_tool_boundary": False,
                            "session_id": self.session_id or None,
                        }
                    )
            return events

        # Gemini / Qwen `-o stream-json` emits `{"type":"message","role":"assistant","content":"...","delta":true}`
        if row_type in {"message", "assistant", "gemini"} and row.get("delta") is True:
            if str(row.get("role") or "assistant").lower() != "user":
                piece = row.get("content") if isinstance(row.get("content"), str) else _extract_raw_delta_text(row)
                if piece:
                    self._saw_deltas = True
                    clipped = self._append_delta_chunk(piece)
                    if clipped:
                        events.append(
                            {
                                "kind": "assistant_delta",
                                "item_type": "assistant_message",
                                "role": "assistant",
                                "delta": clipped,
                                "text": "".join(self.delta_chunks),
                                "is_tool_boundary": False,
                                "session_id": self.session_id or None,
                            }
                        )
            return events

        # Explicit tool call events
        if row_type in {"tool_use", "tool_call", "function_call", "tool_execution_start", "action"}:
            self._emit_tool_event(
                events,
                tool_name=str(row.get("tool_name") or row.get("toolName") or row.get("name") or row.get("tool") or "tool"),
                tool_call_id=str(row.get("tool_id") or row.get("toolCallId") or row.get("call_id") or row.get("id") or ""),
                tool_input=row.get("parameters") or row.get("input") or row.get("arguments") or row.get("args"),
            )
            return events

        if row_type in {"session", "session_started", "init", "system", "tool_result", "tool_execution_end", "user", "user_message"}:
            return events
        if str(row.get("role") or "").lower() == "user":
            return events

        # Whole `assistant` / `message` / `message_end` / `result` events (may also contain `tool_use` blocks!)
        msg_obj = row.get("message") if isinstance(row.get("message"), dict) else row
        if str(msg_obj.get("role") or "").lower() == "user":
            return events
        msg_content = msg_obj.get("content")
        if isinstance(msg_content, list):
            for block in msg_content:
                if isinstance(block, dict) and str(block.get("type") or "").lower() == "tool_use":
                    self._emit_tool_event(
                        events,
                        tool_name=str(block.get("name") or "tool"),
                        tool_call_id=str(block.get("id") or ""),
                        tool_input=block.get("input"),
                    )

        extracted = _extract_text_value(row)
        if extracted:
            prev_text = self.current_text()
            self.latest_snapshot_text = extracted[: self.max_raw_chars]
            next_text = self.current_text()
            if next_text and next_text != prev_text:
                events.append(
                    {
                        "kind": "assistant_message",
                        "item_type": "assistant_message",
                        "role": "assistant",
                        "delta": "",
                        "text": next_text,
                        "is_tool_boundary": False,
                        "session_id": self.session_id or None,
                    }
                )
        return events


class ThrottledProgressReporter:
    """Throttles incremental assistant progress updates (>= min_interval_seconds) while flushing immediately on tool boundaries."""

    def __init__(
        self,
        callback: Any,
        *,
        min_interval_seconds: float = 0.25,
        clock: Any = None,
    ) -> None:
        self.callback = callback if callable(callback) else None
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self.clock = clock or time.monotonic
        self._last_emit_at: float | None = None
        self._pending_assistant_event: dict[str, Any] | None = None

    def _invoke(self, event: dict[str, Any], now: float) -> None:
        if self.callback is None:
            return
        self._last_emit_at = now
        try:
            self.callback(event)
        except Exception:
            pass

    def emit(self, event: dict[str, Any]) -> None:
        if self.callback is None:
            return
        now = float(self.clock())
        if event.get("is_tool_boundary") is True or event.get("item_type") == "tool_call":
            if self._pending_assistant_event is not None:
                pending = self._pending_assistant_event
                self._pending_assistant_event = None
                self._invoke(pending, now)
            self._invoke(event, now)
            return

        if self._last_emit_at is None or (now - self._last_emit_at) >= self.min_interval_seconds:
            self._pending_assistant_event = None
            self._invoke(event, now)
        else:
            self._pending_assistant_event = event

    def flush(self) -> None:
        if self.callback is None or self._pending_assistant_event is None:
            return
        pending = self._pending_assistant_event
        self._pending_assistant_event = None
        self._invoke(pending, float(self.clock()))


def _extract_text_value(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                item_type = str(item.get("type") or "").lower()
                if item_type in {"", "text", "output_text"} and isinstance(item.get("text"), str):
                    parts.append(item["text"].strip())
                elif isinstance(item.get("content"), (str, list, dict)):
                    nested = _extract_text_value(item["content"])
                    if nested:
                        parts.append(nested)
        return "\n".join(part for part in parts if part).strip()
    if isinstance(value, dict):
        for key in ("result", "response", "reply", "text", "content", "output", "message"):
            if key in value:
                extracted = _extract_text_value(value[key])
                if extracted:
                    return extracted
    return ""


def parse_cli_json_output(raw_output: str) -> str:
    """Extract clean assistant reply text from single-JSON or NDJSON CLI output, with plain fallback."""
    stripped = str(raw_output or "").strip()
    if not stripped:
        return ""

    # Try full JSON object first
    try:
        parsed = json.loads(stripped)
        extracted = _extract_text_value(parsed)
        if extracted:
            return extracted
    except (ValueError, TypeError):
        pass

    # Try NDJSON stream (e.g., Pi `--mode json`, stream-json, or JSON followed by logs)
    last_message_text = ""
    deltas: list[str] = []
    parsed_any_json = False
    for line in stripped.splitlines():
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            row = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        parsed_any_json = True
        row_type = str(row.get("type") or "").lower()
        if row_type == "stream_event" and isinstance(row.get("event"), dict):
            piece = _extract_raw_delta_text(row["event"].get("delta"))
            if piece:
                deltas.append(piece)
            continue
        if row_type in {"delta", "chunk", "assistant_delta", "content_block_delta", "message_update"}:
            source_obj = (
                row.get("assistantMessageEvent")
                if row_type == "message_update" and isinstance(row.get("assistantMessageEvent"), dict)
                else (row.get("delta") if row.get("delta") is not None else row)
            )
            piece = _extract_raw_delta_text(source_obj) or _extract_text_value(source_obj)
            if piece:
                deltas.append(piece)
            continue
        if row_type in {"message", "assistant", "gemini"} and row.get("delta") is True:
            if str(row.get("role") or "assistant").lower() != "user":
                piece = row.get("content") if isinstance(row.get("content"), str) else _extract_raw_delta_text(row)
                if piece:
                    deltas.append(piece)
            continue
        if row.get("role") == "user" or row_type in {"user", "user_message", "system", "init", "session", "tool_use", "tool_call", "tool_result"}:
            continue
        extracted = _extract_text_value(row)
        if extracted:
            last_message_text = extracted

    if last_message_text:
        return last_message_text
    if deltas:
        return "".join(deltas).strip()
    if parsed_any_json:
        return stripped
    return stripped


def probe_native_adapter_auth(backend: str, home: Path | None = None) -> str:
    eff_home = home or Path(os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home()))
    if backend == "agy":
        agy_dir = eff_home / ".gemini" / "antigravity-cli"
        if (agy_dir / "conversation_summaries.db").exists() or (eff_home / ".gemini" / "antigravity").exists():
            return "ready"
        return "unknown"
    if backend == "dsh":
        dsh_dir = Path(os.getenv("DSH_HOME") or (eff_home / ".dsh"))
        if (dsh_dir / ".credentials.yaml").is_file() or bool(os.getenv("DEEPSEEK_API_KEY", "").strip()):
            return "ready"
        return "auth_required"
    if backend == "grok":
        grok_home = Path(os.getenv("GROK_HOME") or (eff_home / ".grok"))
        auth_file = grok_home / "auth.json"
        if auth_file.is_file() and auth_file.stat().st_size > 2:
            return "ready"
        if bool(os.getenv("XAI_API_KEY", "").strip()):
            return "ready"
        return "auth_required"
    if backend == "gemini":
        gem_home = Path(os.getenv("GEMINI_CLI_HOME") or (eff_home / ".gemini"))
        if (
            (gem_home / "oauth_creds.json").is_file()
            or (gem_home / "google_accounts.json").is_file()
            or bool(os.getenv("GEMINI_API_KEY", "").strip())
            or bool(os.getenv("GOOGLE_API_KEY", "").strip())
        ):
            return "ready"
        return "auth_required"
    if backend == "qwen":
        qwen_home = Path(os.getenv("QWEN_HOME") or (eff_home / ".qwen"))
        if (
            (qwen_home / "oauth_creds.json").is_file()
            or bool(os.getenv("DASHSCOPE_API_KEY", "").strip())
            or bool(os.getenv("OPENAI_API_KEY", "").strip())
        ):
            return "ready"
        return "unknown"
    if backend == "pi":
        if (eff_home / ".pi" / "agent" / "auth.json").is_file():
            return "ready"
        return "unknown"
    return "unknown"


def parse_agy_models_output(output: str) -> list[dict[str, str]]:
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_line in str(output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "\t" in line:
            model_id, label = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            model_id = parts[0]
            label = parts[1] if len(parts) > 1 else parts[0]
        model_id = model_id.strip()
        label = label.strip() or model_id
        if not model_id or model_id in seen or not _SAFE_MODEL_RE.fullmatch(model_id):
            continue
        seen.add(model_id)
        models.append({"id": model_id, "label": label})
    return models


def parse_grok_models_cache(payload: Any) -> list[dict[str, str]]:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    raw_models = payload.get("models") if isinstance(payload, dict) else payload
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    if isinstance(raw_models, dict):
        for raw_key, raw_val in raw_models.items():
            mid = str(raw_key or "").strip()
            if not mid or mid in seen or not _SAFE_MODEL_RE.fullmatch(mid):
                continue
            seen.add(mid)
            label = mid
            if isinstance(raw_val, dict):
                info = raw_val.get("info")
                if isinstance(info, dict):
                    label = str(
                        info.get("display_name")
                        or info.get("label")
                        or info.get("title")
                        or info.get("name")
                        or mid
                    ).strip()
                else:
                    label = str(
                        raw_val.get("display_name")
                        or raw_val.get("label")
                        or raw_val.get("title")
                        or mid
                    ).strip()
            models.append({"id": mid, "label": label or mid})
        return models
    if not isinstance(raw_models, list):
        return []
    for item in raw_models:
        if isinstance(item, str) and item.strip():
            mid = item.strip()
            if mid not in seen and _SAFE_MODEL_RE.fullmatch(mid):
                seen.add(mid)
                models.append({"id": mid, "label": mid})
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("slug") or item.get("model_id") or item.get("name") or "").strip()
            if not mid or mid in seen or not _SAFE_MODEL_RE.fullmatch(mid):
                continue
            seen.add(mid)
            label = str(item.get("display_name") or item.get("label") or item.get("title") or mid).strip()
            models.append({"id": mid, "label": label or mid})
    return models


_AGY_MODELS_CACHE: dict[tuple[str, int], tuple[float, list[dict[str, str]]]] = {}
_AGY_MODELS_CACHE_TTL_SECONDS = 300.0


def probe_native_adapter_models(
    backend: str,
    default_models: list[dict[str, str]],
    *,
    home: Path | None = None,
) -> list[dict[str, str]]:
    eff_home = home or Path(os.getenv("USERPROFILE") or os.getenv("HOME") or str(Path.home()))
    if backend == "agy":
        prefix = resolve_backend_executable("agy")
        if prefix:
            cache_key = (prefix[0], id(subprocess.run))
            now = time.monotonic()
            cached = _AGY_MODELS_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _AGY_MODELS_CACHE_TTL_SECONDS:
                return [dict(item) for item in cached[1]]
            try:
                completed = subprocess.run(
                    [*prefix, "models"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                    executable=prefix[0],
                    env=build_sanitized_child_env(),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                parsed = parse_agy_models_output(completed.stdout)
                if parsed:
                    _AGY_MODELS_CACHE[cache_key] = (now, [dict(item) for item in parsed])
                    return parsed
            except (OSError, subprocess.SubprocessError):
                pass
        return default_models

    if backend == "grok":
        grok_home = Path(os.getenv("GROK_HOME") or (eff_home / ".grok"))
        cache_path = grok_home / "models_cache.json"
        if cache_path.is_file():
            try:
                parsed = parse_grok_models_cache(json.loads(cache_path.read_text(encoding="utf-8", errors="replace")))
                if parsed:
                    return parsed
            except (OSError, ValueError):
                pass
        return default_models

    return default_models

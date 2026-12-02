from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from agenthub_worker import cli_resolver, discovery, executor, providers, runtime
from agenthub_worker.adapters import (
    NATIVE_ADAPTER_SPECS,
    decompress_concatenated_zstd,
    discover_agy_sessions,
    discover_dsh_sessions,
    discover_gateway_profiles,
    discover_gemini_family_sessions,
    discover_grok_sessions,
    discover_open_adapter_plugins,
    discover_pi_and_buddy_sessions,
    parse_agy_models_output,
    parse_cli_json_output,
    parse_grok_models_cache,
    scan_zstd_frames,
)
from agenthub_worker.discovery import (
    DISCOVERY_CACHE_VERSION,
    discover_opencode_sessions,
    parse_claude_jsonl,
    parse_codex_jsonl,
    parse_kimi_session,
    recent_session_files,
)
from agenthub_worker.executor import build_backend_command, build_session_start_command, execute_job
from agenthub_worker.providers import provider_snapshots_from_capabilities
from agenthub_worker.runtime import (
    WORKER_SYSTEM_CAPABILITY_KEYS,
    WorkerRuntime,
    reachable_backends_from_capabilities,
)
import agenthub_linux_worker.discovery as linux_discovery
import agenthub_windows_worker.discovery as windows_discovery


def _load_macos_module(rel_path: str, name: str) -> Any:
    full_path = Path(__file__).resolve().parents[3] / rel_path
    spec = importlib.util.spec_from_file_location(name, full_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


macos_discovery = _load_macos_module("workers/local-macos/agenthub_macos_worker/discovery.py", "macos_disc_v130")
macos_main = _load_macos_module("workers/local-macos/agenthub_macos_worker/main.py", "macos_main_v130")


class _CaptureClient:
    def __init__(self) -> None:
        self.heartbeats: list[dict[str, Any]] = []
        self.published_sessions: list[list[dict[str, Any]]] = []
        self.published_providers: list[list[dict[str, Any]]] = []

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.heartbeats.append(payload)
        return {"worker": {"worker_id": "w1"}}

    def publish_sessions(self, sessions: list[dict[str, Any]]) -> None:
        self.published_sessions.append(sessions)

    def publish_provider_snapshots(self, snapshots: list[dict[str, Any]]) -> None:
        self.published_providers.append(snapshots)

    def publish_timeline(self, session_id: str, items: list[dict[str, Any]], *, replace: bool = False) -> None:
        pass

    def claim_job(self) -> dict[str, Any] | None:
        return None

    def complete_job(self, job_id: str, result_text: str) -> None:
        pass

    def fail_job(self, job_id: str, error_text: str) -> None:
        pass


# ---------------------------------------------------------------------------
# 1. Capabilities vs `reachable_backends` Separation & Unified OS Discovery
# ---------------------------------------------------------------------------


def test_capabilities_vs_reachable_backends_separation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(runtime, "strict_process_supported", lambda: True)
    raw_caps = {
        "codex": True,
        "agy": True,
        "dsh": True,
        "grok": True,
        "gemini": False,
        "zai": True,
        "claude:rabbitcode": True,
        "echo-agent": True,
        "psmux": True,
        "tmux": True,
        "file_transfer_v2": True,
        "workspace_snapshot_v1": True,
        "remote_assist_v1": True,
        "remote_desktop_v1": True,
        "remote_uac_bridge_v1": True,
        "runtime_events_v1": True,
    }
    filtered = reachable_backends_from_capabilities(raw_caps)
    assert filtered == ["codex", "agy", "dsh", "grok", "zai", "claude:rabbitcode", "echo-agent"]
    for sys_key in WORKER_SYSTEM_CAPABILITY_KEYS:
        assert sys_key not in filtered

    client = _CaptureClient()
    worker_rt = WorkerRuntime(
        client=client,
        worker_id="win-test",
        workspace_roots=[tmp_path],
        discover_capabilities=lambda: dict(raw_caps),
        discover_sessions=lambda _roots: [],
        runtime_event_state_dir=tmp_path / "rt-events",
    )
    try:
        worker_rt.heartbeat_once()
    finally:
        worker_rt.shutdown()

    hb = client.heartbeats[-1]
    assert hb["reachable_backends"] == ["codex", "agy", "dsh", "grok", "zai", "claude:rabbitcode", "echo-agent"]
    assert hb["capabilities"]["psmux"] is True
    assert hb["capabilities"]["file_transfer_v2"] is True
    assert hb["capabilities"]["workspace_snapshot_v1"] is True
    assert hb["capabilities"]["assistant_inference_v1"] is True
    assert hb["capabilities"]["runtime_events_v1"] is True

    # macOS worker lifts old 4-backend ceiling while still stripping system keys
    mac_filtered = macos_main._reachable_backends(raw_caps)
    assert mac_filtered == ["codex", "agy", "dsh", "grok", "zai", "claude:rabbitcode", "echo-agent"]


# ---------------------------------------------------------------------------
# 2. Smart Binary & Node >=22 Resolver
# ---------------------------------------------------------------------------


def test_node22_resolver_finds_fnm_node22_when_path_node_is_v20(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli_resolver._NODE_VERSION_CACHE.clear()
    fake_home = tmp_path / "home"
    path_bin = tmp_path / "path-bin"
    path_bin.mkdir(parents=True)
    node20 = path_bin / ("node.exe" if os.name == "nt" else "node")
    node20.write_text("fake-v20", encoding="utf-8")

    fnm_subpath = "installation/node.exe" if os.name == "nt" else "installation/bin/node"
    fnm_node20 = fake_home / ".fnm" / "node-versions" / "v20.11.0" / fnm_subpath
    fnm_node22 = fake_home / ".fnm" / "node-versions" / "v22.23.2" / fnm_subpath
    fnm_node24 = fake_home / ".fnm" / "node-versions" / "v24.18.0" / fnm_subpath
    for candidate in (fnm_node20, fnm_node22, fnm_node24):
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("fake-node", encoding="utf-8")

    def fake_run(args: list[str], **_kwargs: Any) -> SimpleNamespace:
        exe = str(args[0])
        if exe == str(node20) or "v20.11.0" in exe:
            return SimpleNamespace(returncode=0, stdout="v20.9.0\n", stderr="")
        if "v22.23.2" in exe:
            return SimpleNamespace(returncode=0, stdout="v22.23.2\n", stderr="")
        if "v24.18.0" in exe:
            return SimpleNamespace(returncode=0, stdout="v24.18.0\n", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="error")

    monkeypatch.setattr(cli_resolver.subprocess, "run", fake_run)
    env = {"PATH": str(path_bin), "USERPROFILE": str(fake_home), "HOME": str(fake_home)}

    resolved = cli_resolver.resolve_node_executable(22, base_env=env, home=fake_home)
    assert resolved == str(fnm_node24)

    # Also verify dsh resolution pairs Node >=22 with @deepseek-ai/dsh/lib/bin.js
    npm_prefix = tmp_path / "npm-global"
    dsh_bin = npm_prefix / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
    dsh_bin.parent.mkdir(parents=True)
    dsh_bin.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    env["NPM_CONFIG_PREFIX"] = str(npm_prefix)
    dsh_argv = cli_resolver.resolve_backend_executable("dsh", home=fake_home, base_env=env)
    assert dsh_argv == [str(fnm_node24), str(dsh_bin.resolve())]


def test_agy_resolver_rejects_vscode_antigravity_ide_launcher(tmp_path: Path) -> None:
    ide_dir = tmp_path / "Programs" / "Antigravity" / "bin"
    ide_dir.mkdir(parents=True)
    ide_shim = ide_dir / "antigravity.cmd"
    ide_shim.write_text('@SET ELECTRON_RUN_AS_NODE=1\n"%~dp0\\..\\Antigravity.exe" "%~dp0\\..\\resources\\app\\out\\cli.js" %*\n', encoding="utf-8")
    disguised_shim = ide_dir / "agy.cmd"
    disguised_shim.write_text('@SET ELECTRON_RUN_AS_NODE=1\n"%~dp0\\..\\Antigravity.exe" "%~dp0\\..\\resources\\app\\out\\cli.js" %*\n', encoding="utf-8")

    assert cli_resolver._is_vscode_antigravity_launcher(ide_shim) is True
    assert cli_resolver._is_vscode_antigravity_launcher(disguised_shim) is True

    fake_home = tmp_path / "home"
    local_app = fake_home / "AppData" / "Local"
    real_agy = local_app / "agy" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
    if os.name != "nt":
        real_agy = fake_home / ".local" / "bin" / "agy"
    real_agy.parent.mkdir(parents=True, exist_ok=True)
    real_agy.write_text("binary", encoding="utf-8")

    env = {"PATH": str(ide_dir), "LOCALAPPDATA": str(local_app), "USERPROFILE": str(fake_home), "HOME": str(fake_home)}
    resolved = cli_resolver.resolve_backend_executable("agy", home=fake_home, base_env=env)
    assert resolved == [str(real_agy)]


# ---------------------------------------------------------------------------
# 3. Subagent Hierarchy Extraction on Existing Scanners (Codex, Claude, OpenCode, Kimi)
# ---------------------------------------------------------------------------


def test_codex_subagent_hierarchy_extraction_and_sqlite_priority(tmp_path: Path) -> None:
    assert DISCOVERY_CACHE_VERSION >= 5
    discovery.reset_discovery_snapshot_cache()
    discovery.reset_recent_session_index()

    codex_home = tmp_path / ".codex"
    sessions_root = codex_home / "sessions"
    sessions_root.mkdir(parents=True)

    primary_file = sessions_root / "rollout-2026-12-01T10-00-00-primary-uuid.jsonl"
    primary_file.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-01T10:00:00Z",
                "type": "session_meta",
                "payload": {"id": "primary-uuid", "cwd": "E:/Work/AgentHub", "source": "cli"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    sub_spawn_file = sessions_root / "rollout-2026-12-01T10-01-00-sub-spawn-uuid.jsonl"
    sub_spawn_file.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-01T10:01:00Z",
                "type": "session_meta",
                "payload": {
                    "id": "sub-spawn-uuid",
                    "cwd": "E:/Work/AgentHub",
                    "source": {
                        "subagent": {
                            "thread_spawn": {
                                "parent_thread_id": "primary-uuid",
                                "depth": 1,
                                "agent_role": "explorer",
                            }
                        }
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    sub_direct_file = sessions_root / "rollout-2026-12-01T10-02-00-sub-direct-uuid.jsonl"
    sub_direct_file.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-01T10:02:00Z",
                "type": "session_meta",
                "payload": {
                    "id": "sub-direct-uuid",
                    "cwd": "E:/Work/AgentHub",
                    "parent_thread_id": "primary-uuid",
                    "agent_role": "reviewer",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    primary_snap = parse_codex_jsonl(primary_file)
    assert primary_snap.session_role == "primary"
    assert primary_snap.parent_session_id is None
    assert primary_snap.subagent_role is None

    sub_spawn_snap = parse_codex_jsonl(sub_spawn_file)
    assert sub_spawn_snap.session_role == "subagent"
    assert sub_spawn_snap.parent_session_id == "primary-uuid"
    assert sub_spawn_snap.subagent_role == "explorer"

    sub_direct_snap = parse_codex_jsonl(sub_direct_file)
    assert sub_direct_snap.session_role == "subagent"
    assert sub_direct_snap.parent_session_id == "primary-uuid"
    assert sub_direct_snap.subagent_role == "reviewer"

    # Verify SQLite index prioritizes non-subagent primary threads even when subagents have newer timestamps
    db = sqlite3.connect(codex_home / "state_5.sqlite")
    db.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, source TEXT, updated_at INTEGER)")
    db.execute("INSERT INTO threads VALUES ('sub1', ?, '{\"subagent\":{}}', 9999)", (str(sub_spawn_file),))
    db.execute("INSERT INTO threads VALUES ('prim', ?, 'cli', 100)", (str(primary_file),))
    db.commit()
    db.close()

    indexed = discovery._codex_runtime_index_paths(sessions_root, limit=1)
    assert indexed == [primary_file]


def test_claude_subagent_discovery_prevents_parent_session_id_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTHUB_DISCOVERY_SNAPSHOT_DB", str(tmp_path / "cache.sqlite3"))
    discovery.reset_discovery_snapshot_cache()
    discovery.reset_recent_session_index()

    bucket = tmp_path / ".claude" / "projects" / "E--Work-AgentHub"
    root_uuid = "0b729ccf-cdd0-4534-a5fd-1d24075593ec"
    subagents_dir = bucket / root_uuid / "subagents"
    subagents_dir.mkdir(parents=True)

    parent_file = bucket / f"{root_uuid}.jsonl"
    parent_file.write_text(
        json.dumps(
            {
                "sessionId": root_uuid,
                "cwd": "E:/Work/AgentHub",
                "type": "user",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "Audit worker adapters"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    sub1_file = subagents_dir / "agent-a111.jsonl"
    sub1_file.write_text(
        json.dumps(
            {
                "sessionId": root_uuid,  # Critical: parent's UUID inside subagent file!
                "isSidechain": True,
                "agentId": "a111",
                "cwd": "E:/Work/AgentHub",
                "type": "assistant",
                "timestamp": "2026-12-01T10:01:00Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Subagent 1 report"}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (subagents_dir / "agent-a111.meta.json").write_text(
        json.dumps({"agentType": "code-reviewer", "description": "Review CLI resolver"}),
        encoding="utf-8",
    )

    # Nested child subagent with parentAgentId
    sub2_file = subagents_dir / "agent-b222.jsonl"
    sub2_file.write_text(
        json.dumps(
            {
                "sessionId": root_uuid,
                "isSidechain": True,
                "agentId": "b222",
                "cwd": "E:/Work/AgentHub",
                "type": "assistant",
                "timestamp": "2026-12-01T10:02:00Z",
                "message": {"role": "assistant", "content": "Nested subagent report"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (subagents_dir / "agent-b222.meta.json").write_text(
        json.dumps({"agentType": "research", "parentAgentId": "a111", "description": "Deep Zstd check"}),
        encoding="utf-8",
    )

    sessions = windows_discovery.discover_sessions([tmp_path / ".claude" / "projects"])
    by_id = {s["session_id"]: s for s in sessions}

    assert root_uuid in by_id
    assert f"{root_uuid}:agent-a111" in by_id
    assert f"{root_uuid}:agent-b222" in by_id

    assert by_id[root_uuid]["session_role"] == "primary"
    assert by_id[root_uuid]["parent_session_id"] is None

    sub1 = by_id[f"{root_uuid}:agent-a111"]
    assert sub1["session_role"] == "subagent"
    assert sub1["parent_session_id"] == root_uuid
    assert sub1["subagent_role"] == "code-reviewer"
    assert sub1["title"] == "Review CLI resolver"

    sub2 = by_id[f"{root_uuid}:agent-b222"]
    assert sub2["session_role"] == "subagent"
    assert sub2["parent_session_id"] == f"{root_uuid}:agent-a111"
    assert sub2["subagent_role"] == "research"
    assert sub2["title"] == "Deep Zstd check"


def test_opencode_and_kimi_subagent_extraction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opencode_db = tmp_path / ".local" / "share" / "opencode" / "opencode.db"
    opencode_db.parent.mkdir(parents=True)
    conn = sqlite3.connect(opencode_db)
    conn.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT, agent TEXT, time_updated INTEGER)"
    )
    conn.execute(
        "INSERT INTO session VALUES ('ses_root', NULL, 'E:/Work/AgentHub', 'Main OpenCode', 'build', 1760000001000)"
    )
    conn.execute(
        "INSERT INTO session VALUES ('ses_child', 'ses_root', 'E:/Work/AgentHub', '@explore subagent scan', 'explore', 1760000002000)"
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(discovery, "resolve_backend_executable", lambda *_a, **_kw: None)
    snaps = discover_opencode_sessions([opencode_db])
    by_id = {s.session_id: s for s in snaps}
    assert by_id["ses_root"].session_role == "primary"
    assert by_id["ses_child"].session_role == "subagent"
    assert by_id["ses_child"].parent_session_id == "ses_root"
    assert by_id["ses_child"].subagent_role == "explore"

    # Kimi dynamic_subagents metadata
    kimi_session = tmp_path / ".kimi" / "sessions" / "whash" / "kimi-main"
    kimi_session.mkdir(parents=True)
    (kimi_session / "wire.jsonl").write_text(
        '{"timestamp":1775529995.0,"message":{"type":"TurnBegin","payload":{"user_input":"Run swarm"}}}\n',
        encoding="utf-8",
    )
    (kimi_session / "state.json").write_text(
        json.dumps({"approval": {"yolo": False}, "dynamic_subagents": [{"name": "researcher"}]}),
        encoding="utf-8",
    )
    kimi_snap = parse_kimi_session(kimi_session)
    assert kimi_snap.metadata["dynamic_subagents"] == [{"name": "researcher"}]


# ---------------------------------------------------------------------------
# 4. Native CLI Command Builders & Session Scanners (`agy`, `dsh`, `grok`, `gemini`, `qwen`, `pi`, `buddy`)
# ---------------------------------------------------------------------------


def test_native_cli_command_builders_and_output_parsers(monkeypatch: pytest.MonkeyPatch) -> None:
    # agy start & resume
    agy_start = build_session_start_command(
        {
            "kind": "session_start",
            "backend": "agy",
            "workspace_root": "E:/Work/AgentHub",
            "payload": {
                "prompt": "-check flags",
                "controls": {
                    "model": "gemini-4-carbon-high",
                    "mode": "auto",
                    "effort": "high",
                    "agent": "research",
                    "sandbox": True,
                    "yolo": True,
                    "extra_workspace_dirs": ["E:/Work/Shared"],
                },
            },
        }
    )
    assert agy_start[:4] == ["agy", "-p", "--output-format", "json"]
    assert "--model" in agy_start and "gemini-4-carbon-high" in agy_start
    assert "--mode" in agy_start and "auto" in agy_start
    assert "--effort" in agy_start and "high" in agy_start
    assert "--agent" in agy_start and "research" in agy_start
    assert "--sandbox" in agy_start
    assert "--dangerously-skip-permissions" in agy_start
    assert "--add-dir" in agy_start and "E:/Work/Shared" in agy_start
    assert agy_start[-2:] == ["--", "-check flags"]

    agy_resume = build_backend_command(
        {
            "kind": "session_input",
            "backend": "agy",
            "target_session_id": "conv-1234",
            "workspace_root": "E:/Work/AgentHub",
            "payload": {"prompt": "continue please", "controls": {"mode": "plan"}},
        }
    )
    assert agy_resume[:6] == ["agy", "-p", "-r", "conv-1234", "--output-format", "json"]
    assert "--mode" in agy_resume and "plan" in agy_resume
    assert agy_resume[-1] == "continue please"

    # dsh start & resume
    dsh_start = build_session_start_command(
        {
            "kind": "session_start",
            "backend": "dsh",
            "workspace_root": "E:/Work/AgentHub",
            "payload": {"prompt": "summarize repo", "controls": {"model": "deepseek-reasoner"}},
        }
    )
    assert "--profile" in dsh_start and "headless" in dsh_start
    assert "--patch" in dsh_start
    patch_file = Path(dsh_start[dsh_start.index("--patch") + 1])
    assert patch_file.is_file()
    assert "deepseek-reasoner" in patch_file.read_text(encoding="utf-8")
    assert dsh_start[-1] == "summarize repo"

    dsh_resume = build_backend_command(
        {
            "kind": "session_input",
            "backend": "dsh",
            "target_session_id": "session-abc123",
            "workspace_root": "E:/Work/AgentHub",
            "payload": {"prompt": "next turn", "controls": {"model": "deepseek-chat"}},
        }
    )
    assert any("dsh_runner.mjs" in part for part in dsh_resume)
    assert "--session-id" in dsh_resume and "session-abc123" in dsh_resume
    assert "--patch" in dsh_resume
    assert dsh_resume[-1] == "next turn"

    # grok start & resume
    grok_start = build_session_start_command(
        {
            "kind": "session_start",
            "backend": "grok",
            "workspace_root": "E:/Work/AgentHub",
            "payload": {
                "session_id": "11111111-2222-3333-4444-555555555555",
                "prompt": "fix tests",
                "controls": {
                    "model": "grok-4",
                    "permission_mode": "acceptEdits",
                    "yolo": True,
                    "reasoning_effort": "high",
                },
            },
        }
    )
    assert grok_start[:5] == ["grok", "--cwd", "E:/Work/AgentHub", "-s", "11111111-2222-3333-4444-555555555555"]
    assert "--output-format" in grok_start and "json" in grok_start
    assert "-m" in grok_start and "grok-4" in grok_start
    assert "--permission-mode" in grok_start and "acceptEdits" in grok_start
    assert "--always-approve" in grok_start
    assert "--reasoning-effort" in grok_start and "high" in grok_start
    assert grok_start[-2:] == ["-p", "fix tests"]

    grok_resume = build_backend_command(
        {
            "kind": "session_input",
            "backend": "grok",
            "target_session_id": "11111111-2222-3333-4444-555555555555",
            "workspace_root": "E:/Work/AgentHub",
            "payload": {"prompt": "ship it", "controls": {"fork_session": True}},
        }
    )
    assert "-r" in grok_resume and "--fork-session" in grok_resume

    # gemini & qwen
    gemini_start = build_session_start_command(
        {
            "kind": "session_start",
            "backend": "gemini",
            "workspace_root": "E:/Work/AgentHub",
            "payload": {
                "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                "prompt": "audit code",
                "controls": {
                    "model": "gemini-2.5-pro",
                    "approval_mode": "auto_edit",
                    "yolo": True,
                    "sandbox": True,
                    "extra_workspace_dirs": ["E:/Work/Lib"],
                },
            },
        }
    )
    assert "--skip-trust" in gemini_start
    assert "-o" in gemini_start and "json" in gemini_start
    assert "--approval-mode" in gemini_start and "auto_edit" in gemini_start
    assert "-y" in gemini_start and "-s" in gemini_start
    assert "--include-directories" in gemini_start

    qwen_resume = build_backend_command(
        {
            "kind": "session_input",
            "backend": "qwen",
            "target_session_id": "qwen-ses-1",
            "workspace_root": "E:/Work/AgentHub",
            "payload": {"prompt": "continue"},
        }
    )
    assert qwen_resume[:3] == ["qwen", "-r", "qwen-ses-1"]
    assert "--skip-trust" not in qwen_resume

    # Verify remaining 12 built-in native CLI specs build both start and resume commands cleanly
    for extra_backend in (
        "pi",
        "workbuddy",
        "codebuddy",
        "cursor",
        "copilot",
        "goose",
        "aider",
        "droid",
        "crush",
        "hermes",
        "mcode",
        "omp",
    ):
        assert extra_backend in NATIVE_ADAPTER_SPECS
        s_cmd = build_session_start_command(
            {"kind": "session_start", "backend": extra_backend, "workspace_root": "E:/Work", "payload": {"prompt": "hi"}}
        )
        r_cmd = build_backend_command(
            {
                "kind": "session_input",
                "backend": extra_backend,
                "target_session_id": "sid-1",
                "workspace_root": "E:/Work",
                "payload": {"prompt": "hi"},
            }
        )
        assert s_cmd and r_cmd

    # Output & model parsers
    assert parse_cli_json_output('{"result":"Clean answer","session_id":"123"}') == "Clean answer"
    assert parse_cli_json_output('{"response":{"content":[{"type":"text","text":"Block reply"}]}}') == "Block reply"
    assert parse_cli_json_output("Plain text fallback") == "Plain text fallback"
    models = parse_agy_models_output("gemini-4-carbon-high\tGemini 4 Carbon (High)\ngemini-3.8-flash-low\tGemini 3.8 Flash\n")
    assert models == [
        {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
        {"id": "gemini-3.8-flash-low", "label": "Gemini 3.8 Flash"},
    ]
    grok_models = parse_grok_models_cache({"models": [{"id": "grok-4", "display_name": "Grok 4"}]})
    assert grok_models == [{"id": "grok-4", "label": "Grok 4"}]
    grok_dict_models = parse_grok_models_cache(
        {
            "models": {
                "grok-4.7": {"info": {"display_name": "Grok 4.7"}, "api_key": "xai-never-leak-key"},
                "grok-4.7-build-fast": {"info": {"name": "Grok 4.7 Build Fast"}, "api_key": "xai-never-leak-key"},
            }
        }
    )
    assert grok_dict_models == [
        {"id": "grok-4.7", "label": "Grok 4.7"},
        {"id": "grok-4.7-build-fast", "label": "Grok 4.7 Build Fast"},
    ]
    assert "xai-never-leak-key" not in json.dumps(grok_dict_models)


def test_agy_session_scanner_and_subagent_detection(tmp_path: Path) -> None:
    agy_root = tmp_path / ".gemini" / "antigravity-cli"
    agy_root.mkdir(parents=True)
    db_path = agy_root / "conversation_summaries.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT,
            preview TEXT,
            last_modified_time TEXT,
            workspace_uris TEXT,
            status TEXT,
            parent_conversation_id TEXT,
            nesting_depth INTEGER,
            agent_name TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "conv-main-1",
            "Implement v1.3.0 adapters",
            "All tests green",
            "2026-12-02 14:30:00.1234567+00:00",
            '["file:///e:/Work/AgentHub-OSS"]',
            "CASCADE_RUN_STATUS_RUNNING",
            "",
            0,
            "",
        ),
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "conv-sub-1",
            "Worker Track 2",
            "Subagent completed",
            "2026-12-02 14:35:00+00:00",
            '["file:///e:/Work/AgentHub-OSS"]',
            "IDLE",
            "conv-main-1",
            1,
            "worker-engineer",
        ),
    )
    conn.commit()
    conn.close()

    transcript = agy_root / "brain" / "conv-main-1" / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps({"type": "USER_INPUT", "created_at": "2026-12-02T14:29:00Z", "content": "Ship v1.3.0"})
        + "\n"
        + json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-02T14:30:00Z",
                "thinking": "Checking adapters",
                "content": "Working on adapters now.",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    snaps = discover_agy_sessions([agy_root])
    by_id = {s.session_id: s for s in snaps}

    main_s = by_id["conv-main-1"]
    assert main_s.backend == "agy"
    assert main_s.workspace_root == "E:/Work/AgentHub-OSS"
    assert main_s.status == "running"
    assert main_s.session_role == "primary"
    assert main_s.last_message == "Working on adapters now."
    assert [t.item_type for t in main_s.timeline] == ["user_message", "reasoning", "assistant_message"]

    sub_s = by_id["conv-sub-1"]
    assert sub_s.session_role == "subagent"
    assert sub_s.parent_session_id == "conv-main-1"
    assert sub_s.subagent_role == "worker-engineer"


def test_dsh_multiframe_zstd_session_scanner_and_subagent_origin(tmp_path: Path) -> None:
    node22 = cli_resolver.resolve_node_executable(22)
    assert node22 is not None, "Expected Node >=22 via fnm on host"

    def compress_frame(line_obj: dict[str, Any]) -> bytes:
        raw = (json.dumps(line_obj, ensure_ascii=False) + "\n").encode("utf-8")
        res = subprocess.run(
            [
                node22,
                "-e",
                'const z=require("node:zlib");const cs=[];process.stdin.on("data",c=>cs.push(c));'
                'process.stdin.on("end",()=>process.stdout.write(z.zstdCompressSync(Buffer.concat(cs))));',
            ],
            input=raw,
            capture_output=True,
            check=True,
        )
        return res.stdout

    dsh_root = tmp_path / ".dsh"
    (dsh_root / "storages").mkdir(parents=True)
    (dsh_root / "storages" / "session_projcache.json").write_text(
        json.dumps(
            {
                "tables": {
                    "sessions": {
                        "session-primary-1": {
                            "identity": {"cwd": "E:\\Work\\AgentHub", "createdAt": 1760000000000},
                            "rows": {"title": {"ver": 1, "seq": 3, "val": "DSH Primary Task"}},
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # Multi-frame Zstd primary session (3 independent Zstd frames concatenated!)
    p_dir = dsh_root / "sessions" / "--E-Work-AgentHub--" / "session-primary-1"
    p_dir.mkdir(parents=True)
    concatenated_primary = b"".join(
        [
            compress_frame(
                {
                    "type": "session",
                    "version": 1,
                    "id": "session-primary-1",
                    "createdAt": 1760000000000,
                    "cwd": "E:\\Work\\AgentHub",
                    "delegationDepth": 0,
                }
            ),
            compress_frame(
                {
                    "type": "user/message",
                    "seq": 1,
                    "time": 1760000001000,
                    "data": {"role": "user", "content": [{"type": "text", "text": "Hello DSH"}]},
                }
            ),
            compress_frame(
                {
                    "type": "assistant/message",
                    "seq": 2,
                    "time": 1760000002000,
                    "data": {
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "DSH multi-frame reply"}]}
                    },
                }
            ),
        ]
    )
    (p_dir / "session.jsonl.zstd").write_bytes(concatenated_primary)
    assert len(scan_zstd_frames(concatenated_primary)) == 3
    assert b"DSH multi-frame reply" in decompress_concatenated_zstd(concatenated_primary)

    # Subagent DSH session (`origin == "subagent"` + `parentSession`)
    s_dir = dsh_root / "sessions" / "--E-Work-AgentHub--" / "session-sub-1"
    s_dir.mkdir(parents=True)
    concatenated_sub = b"".join(
        [
            compress_frame(
                {
                    "type": "session",
                    "version": 1,
                    "id": "session-sub-1",
                    "createdAt": 1760000003000,
                    "cwd": "E:\\Work\\AgentHub",
                    "origin": "subagent",
                    "parentSession": "session-primary-1",
                    "delegationDepth": 1,
                    "agentPreset": "verifier",
                }
            ),
            compress_frame(
                {
                    "type": "assistant/message",
                    "seq": 1,
                    "time": 1760000004000,
                    "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": "Verified!"}]}},
                }
            ),
        ]
    )
    (s_dir / "session.jsonl.zstd").write_bytes(concatenated_sub)

    snaps = discover_dsh_sessions([dsh_root])
    by_id = {s.session_id: s for s in snaps}

    assert by_id["session-primary-1"].title == "DSH Primary Task"
    assert by_id["session-primary-1"].last_message == "DSH multi-frame reply"
    assert by_id["session-primary-1"].session_role == "primary"

    sub_snap = by_id["session-sub-1"]
    assert sub_snap.session_role == "subagent"
    assert sub_snap.parent_session_id == "session-primary-1"
    assert sub_snap.subagent_role == "verifier"
    assert sub_snap.last_message == "Verified!"


def test_grok_gemini_qwen_pi_and_buddy_session_scanners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Grok
    grok_sdir = tmp_path / ".grok" / "sessions" / "E%3A%5CWork%5CAgentHub" / "grok-uuid-1"
    grok_sdir.mkdir(parents=True)
    (grok_sdir / "summary.json").write_text(
        json.dumps(
            {
                "info": {"id": "grok-uuid-1", "cwd": "E:\\Work\\AgentHub"},
                "session_summary": "Grok Build Fix",
                "updated_at": "2026-12-02T14:00:00Z",
                "current_model_id": "grok-4",
            }
        ),
        encoding="utf-8",
    )
    (grok_sdir / "chat_history.jsonl").write_text(
        json.dumps({"type": "system", "content": "sys"})
        + "\n"
        + json.dumps({"type": "user", "content": [{"type": "text", "text": "Fix grok scanner"}]})
        + "\n"
        + json.dumps({"type": "assistant", "content": "Fixed grok scanner."})
        + "\n",
        encoding="utf-8",
    )
    (grok_sdir / "events.jsonl").write_text(
        json.dumps({"ts": "2026-12-02T14:01:00Z", "type": "turn_started"}) + "\n",
        encoding="utf-8",
    )
    grok_snaps = discover_grok_sessions([tmp_path / ".grok" / "sessions"])
    assert len(grok_snaps) == 1
    assert grok_snaps[0].workspace_root == "E:/Work/AgentHub"
    assert grok_snaps[0].title == "Grok Build Fix"
    assert grok_snaps[0].last_message == "Fixed grok scanner."

    # 2. Gemini ($set & $push state materialization) & Qwen
    gem_home = tmp_path / ".gemini"
    gem_chats = gem_home / "tmp" / "agenthub-slug" / "chats"
    gem_chats.mkdir(parents=True)
    (gem_home / "projects.json").write_text(
        json.dumps({"projects": {"e:\\Work\\AgentHub": "agenthub-slug"}}),
        encoding="utf-8",
    )
    (gem_chats / "session-2026-12-02-gem1.jsonl").write_text(
        json.dumps({"sessionId": "gem-ses-1", "startTime": "2026-12-02T12:00:00Z", "kind": "main"})
        + "\n"
        + json.dumps(
            {
                "$set": {
                    "messages": [{"id": "m1", "type": "user", "timestamp": "2026-12-02T12:00:01Z", "content": "Hi Gemini"}],
                    "lastUpdated": "2026-12-02T12:00:01Z",
                }
            }
        )
        + "\n"
        + json.dumps(
            {
                "$push": {
                    "messages": {"id": "m2", "type": "gemini", "timestamp": "2026-12-02T12:00:05Z", "content": "Hello back!"}
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    gem_snaps = discover_gemini_family_sessions("gemini", [gem_home])
    assert len(gem_snaps) == 1
    assert gem_snaps[0].session_id == "gem-ses-1"
    assert gem_snaps[0].workspace_root == "E:/Work/AgentHub"
    assert gem_snaps[0].last_message == "Hello back!"

    qwen_home = tmp_path / ".qwen"
    qwen_chats = qwen_home / "tmp" / "agenthub" / "chats"
    qwen_chats.mkdir(parents=True)
    (qwen_home / "projects.json").write_text(json.dumps({"projects": {"E:/Work/AgentHub": "agenthub"}}), encoding="utf-8")
    (qwen_chats / "session-qwen1.jsonl").write_text(
        json.dumps({"sessionId": "qwen-1", "messages": [{"type": "user", "content": "Qwen check"}, {"type": "assistant", "content": "Qwen ok"}]})
        + "\n",
        encoding="utf-8",
    )
    qwen_snaps = discover_gemini_family_sessions("qwen", [qwen_home])
    assert len(qwen_snaps) == 1 and qwen_snaps[0].backend == "qwen" and qwen_snaps[0].last_message == "Qwen ok"

    # 3. Pi, CodeBuddy, WorkBuddy (and verify unified OS discovery picks all of them up!)
    pi_dir = tmp_path / ".pi" / "agent" / "sessions" / "proj"
    pi_dir.mkdir(parents=True)
    (pi_dir / "pi-1.jsonl").write_text(
        json.dumps({"type": "session", "id": "pi-1", "cwd": "E:/Work/AgentHub"})
        + "\n"
        + json.dumps({"type": "message", "message": {"role": "assistant", "content": "Pi ready"}})
        + "\n",
        encoding="utf-8",
    )
    cb_dir = tmp_path / ".codebuddy" / "projects" / "E--Work-AgentHub"
    cb_dir.mkdir(parents=True)
    (cb_dir / "cb-1.jsonl").write_text(
        json.dumps({"sessionId": "cb-1", "cwd": "E:/Work/AgentHub", "type": "assistant", "message": {"role": "assistant", "content": "CodeBuddy ready"}})
        + "\n",
        encoding="utf-8",
    )
    wb_dir = tmp_path / ".workbuddy" / "projects" / "E--Work-AgentHub"
    wb_dir.mkdir(parents=True)
    (wb_dir / "wb-1.jsonl").write_text(
        json.dumps({"sessionId": "wb-1", "cwd": "E:/Work/AgentHub", "type": "assistant", "message": {"role": "assistant", "content": "WorkBuddy ready"}})
        + "\n",
        encoding="utf-8",
    )

    pb_snaps = discover_pi_and_buddy_sessions([tmp_path])
    assert {s.backend for s in pb_snaps} == {"pi", "codebuddy", "workbuddy"}

    # Unified OS discovery across Windows, Linux, and macOS finds all extended backends
    for os_disc in (windows_discovery, linux_discovery, macos_discovery):
        monkeypatch.setattr(os_disc, "discover_opencode_sessions", lambda _r: [])
        found = os_disc.discover_sessions([tmp_path])
        found_backends = {item["backend"] for item in found}
        assert {"grok", "gemini", "qwen", "pi", "codebuddy", "workbuddy"}.issubset(found_backends)


# ---------------------------------------------------------------------------
# 5. Gateway Virtual Profiles (`.cc-switch`, `zai`, `qcode`) & Zero Secret Leakage
# ---------------------------------------------------------------------------


def test_cc_switch_virtual_gateways_per_process_env_and_zero_secret_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    ccs_dir = fake_home / ".cc-switch"
    ccs_dir.mkdir(parents=True)
    ccs_db = ccs_dir / "cc-switch.db"

    secret_zai_token = "sk-zai-SUPER-SECRET-TOKEN-DO-NOT-LEAK-999"
    secret_qcode_token = "sk-qcode-SUPER-SECRET-TOKEN-DO-NOT-LEAK-888"
    secret_gem_token = "AIzaSy-GEMINI-SUPER-SECRET-777"

    conn = sqlite3.connect(ccs_db)
    conn.execute(
        "CREATE TABLE providers (id TEXT, name TEXT, app_type TEXT, settings_config TEXT, website_url TEXT)"
    )
    conn.execute(
        "INSERT INTO providers VALUES (?, ?, ?, ?, ?)",
        (
            "zai-glm",
            "Z.AI GLM Coding",
            "claude",
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": "https://user:pass@api.z.ai/api/anthropic?token=leak",
                        "ANTHROPIC_AUTH_TOKEN": secret_zai_token,
                        "ANTHROPIC_MODEL": "glm-5",
                    }
                }
            ),
            "https://z.ai",
        ),
    )
    conn.execute(
        "INSERT INTO providers VALUES (?, ?, ?, ?, ?)",
        (
            "qcode-pro",
            "QCode Pro",
            "claude",
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": "https://api.qcode.example/anthropic",
                        "ANTHROPIC_API_KEY": secret_qcode_token,
                    }
                }
            ),
            "https://qcode.example",
        ),
    )
    conn.execute(
        "INSERT INTO providers VALUES (?, ?, ?, ?, ?)",
        (
            "vertex-proxy",
            "Vertex Gemini",
            "gemini",
            json.dumps(
                {
                    "env": {
                        "GOOGLE_GEMINI_BASE_URL": "https://gem-proxy.example",
                        "GEMINI_API_KEY": secret_gem_token,
                        "GEMINI_MODEL": "gemini-2.5-pro",
                    }
                }
            ),
            "https://gem-proxy.example",
        ),
    )
    # Also ensure non-JSON settings_config rows in cc-switch.db never crash discovery
    conn.execute("INSERT INTO providers VALUES ('broken', 'Broken TOML', 'codex', 'model = \"\\invalid\"', '')")
    conn.commit()
    conn.close()

    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("AGENTHUB_CC_SWITCH_DB", str(ccs_db))
    monkeypatch.delenv("AGENTHUB_DISABLE_CC_SWITCH", raising=False)
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.delenv("QCODE_API_KEY", raising=False)

    profiles = discover_gateway_profiles()
    assert "claude:zai-glm" in profiles
    assert "zai" in profiles
    assert "claude:qcode-pro" in profiles
    assert "qcode" in profiles
    assert "gemini:vertex-proxy" in profiles

    # Verify snapshots contain ZERO secret values or URL userinfo/query tokens!
    snapshots = provider_snapshots_from_capabilities(
        {
            "codex": True,
            "claude": True,
            "gemini": True,
            "zai": True,
            "qcode": True,
            "claude:zai-glm": True,
            "gemini:vertex-proxy": True,
        }
    )
    serialized = json.dumps(snapshots, ensure_ascii=False)
    for forbidden in (secret_zai_token, secret_qcode_token, secret_gem_token, "user:pass", "token=leak"):
        assert forbidden not in serialized
        assert forbidden not in repr(profiles)

    # Verify per-subprocess env injection executes `claude` with gateway env without mutating ~/.claude/settings.json
    claude_settings = fake_home / ".claude" / "settings.json"
    captured_env: dict[str, str] = {}
    captured_args: list[str] = []

    class _FakeProc:
        pid = 4321
        returncode = 0

        def __init__(self, args: list[str], **kwargs: Any) -> None:
            captured_args.extend(args)
            captured_env.update(kwargs.get("env") or {})

        def communicate(self, timeout: int | None = None) -> tuple[str, str]:
            return ("Gateway GLM reply", "")

        def poll(self) -> int:
            return 0

    monkeypatch.setattr(executor, "resolve_backend_executable", lambda name, **_kw: [f"/mock/{name}"])
    monkeypatch.setattr(executor.subprocess, "Popen", _FakeProc)

    workspace = tmp_path / "work"
    workspace.mkdir()
    reply = execute_job(
        {
            "job_id": "job-zai-1",
            "kind": "session_input",
            "backend": "zai",
            "target_session_id": "ses-zai-1",
            "workspace_root": str(workspace),
            "payload": {"prompt": "Hello Z.AI", "controls": {"model": "glm-5"}},
        },
        registered_workspace_roots=(workspace,),
    )
    assert reply == "Gateway GLM reply"
    assert captured_args[0] == "/mock/claude"
    assert captured_env["ANTHROPIC_AUTH_TOKEN"] == secret_zai_token
    assert captured_env["ANTHROPIC_API_KEY"] == ""
    assert not claude_settings.exists()


# ---------------------------------------------------------------------------
# 6. Open Adapter Plugin System (`~/.agenthub/adapters/*.json`: `aoap-jsonl` & `acp`)
#    & Subagent Defense-in-Depth
# ---------------------------------------------------------------------------


def test_declarative_open_adapters_aoap_jsonl_and_acp_live_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    adapters_dir = fake_home / ".agenthub" / "adapters"
    adapters_dir.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("AGENTHUB_ADAPTERS_DIR", str(adapters_dir))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_RUNTIME_DIR", str(tmp_path / "runtime"))

    # 1. Write live echo AOAP v1 agent script
    aoap_script = tmp_path / "echo_aoap.py"
    aoap_script.write_text(
        "import json, os, sys\n"
        "req = json.loads(sys.stdin.readline())\n"
        "sid = req.get('session_id') or 'aoap-gen-1'\n"
        "print(json.dumps({'type': 'session', 'session_id': sid}), flush=True)\n"
        "print(json.dumps({'type': 'delta', 'text': 'AOAP[' + req['action'] + ']: '}), flush=True)\n"
        "print(json.dumps({'type': 'delta', 'text': req['prompt']}), flush=True)\n",
        encoding="utf-8",
    )
    (adapters_dir / "echo-agent.json").write_text(
        json.dumps(
            {
                "id": "echo-agent",
                "display_name": "Echo AOAP Agent",
                "protocol": "aoap-jsonl",
                "command": ["python", str(aoap_script)],
                "env": {"ECHO_PLUGIN_SECRET": "never-expose-this-plugin-secret"},
                "models": ["echo-v1"],
            }
        ),
        encoding="utf-8",
    )

    # 2. Write live ACP JSON-RPC 2.0 stdio agent script
    acp_script = tmp_path / "echo_acp.py"
    acp_script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    mid = msg.get('id')\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}}), flush=True)\n"
        "    elif method in ('session/new', 'session/load'):\n"
        "        sid = (msg.get('params') or {}).get('sessionId') or 'acp-live-session-1'\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': sid}}), flush=True)\n"
        "    elif method == 'session/prompt':\n"
        "        params = msg.get('params') or {}\n"
        "        sid = params.get('sessionId')\n"
        "        text = params['prompt'][0]['text']\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ACP: ' + text}}}}), flush=True)\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}), flush=True)\n",
        encoding="utf-8",
    )
    (adapters_dir / "acp-agent.json").write_text(
        json.dumps(
            {
                "id": "acp-agent",
                "display_name": "Echo ACP Agent",
                "protocol": "acp",
                "command": ["python", str(acp_script)],
                "models": ["acp-v1"],
            }
        ),
        encoding="utf-8",
    )

    plugins = discover_open_adapter_plugins()
    assert {"echo-agent", "acp-agent"}.issubset(plugins.keys())

    # Ensure plugin env secrets never leak into ProviderSnapshot
    snaps = provider_snapshots_from_capabilities({"echo-agent": True, "acp-agent": True})
    assert "never-expose-this-plugin-secret" not in json.dumps(snaps)

    workspace = tmp_path / "work"
    workspace.mkdir()
    capture_client = _CaptureClient()

    # Execute AOAP start + resume live subprocess
    aoap_start_out = execute_job(
        {
            "job_id": "j-aoap-1",
            "kind": "session_start",
            "backend": "echo-agent",
            "workspace_root": str(workspace),
            "payload": {"prompt": "ping aoap"},
        },
        client=capture_client,
        worker_id="w-local",
        registered_workspace_roots=(workspace,),
    )
    assert "created_session_id=" in aoap_start_out
    assert "AOAP[start]: ping aoap" in aoap_start_out

    aoap_resume_out = execute_job(
        {
            "job_id": "j-aoap-2",
            "kind": "session_input",
            "backend": "echo-agent",
            "target_session_id": "aoap-ses-1",
            "workspace_root": str(workspace),
            "payload": {"prompt": "followup aoap"},
        },
        client=capture_client,
        worker_id="w-local",
        registered_workspace_roots=(workspace,),
    )
    assert aoap_resume_out == "AOAP[resume]: followup aoap"

    # Execute ACP start + resume live subprocess
    acp_start_out = execute_job(
        {
            "job_id": "j-acp-1",
            "kind": "session_start",
            "backend": "acp-agent",
            "workspace_root": str(workspace),
            "payload": {"prompt": "hello acp"},
        },
        client=capture_client,
        worker_id="w-local",
        registered_workspace_roots=(workspace,),
    )
    assert "created_session_id=acp-live-session-1" in acp_start_out
    assert "ACP: hello acp" in acp_start_out

    acp_resume_out = execute_job(
        {
            "job_id": "j-acp-2",
            "kind": "session_input",
            "backend": "acp-agent",
            "target_session_id": "acp-live-session-1",
            "workspace_root": str(workspace),
            "payload": {"prompt": "second turn"},
        },
        client=capture_client,
        worker_id="w-local",
        registered_workspace_roots=(workspace,),
    )
    assert acp_resume_out == "ACP: second turn"


def test_subagent_defense_in_depth_strips_yolo_and_bypass_flags() -> None:
    forbidden_flags = {
        "--dangerously-skip-permissions",
        "--dangerously-bypass-approvals-and-sandbox",
        "--always-approve",
        "--yolo",
        "-y",
        "--yes-always",
        "--allow-all-tools",
        "--force",
    }
    for backend in ("codex", "claude", "kimi", "opencode", "agy", "grok", "gemini", "codebuddy", "cursor", "copilot", "aider"):
        cmd = build_backend_command(
            {
                "kind": "session_input",
                "backend": backend,
                "target_session_id": "sub-1",
                "workspace_root": "E:/Work/AgentHub",
                "payload": {
                    "session_role": "subagent",
                    "prompt": "inspect safely",
                    "controls": {
                        "yolo": True,
                        "always_approve": True,
                        "permission_mode": "bypassPermissions",
                        "approval_mode": "never",
                        "sandbox_mode": "danger-full-access",
                    },
                },
            }
        )
        assert forbidden_flags.isdisjoint(set(cmd)), f"{backend} leaked dangerous flag in {cmd}"
        assert "bypassPermissions" not in cmd


def test_remediation_findings_2_3_4_5_6_8_13_worker_security_and_plugin_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    import httpx
    from agenthub_worker.adapters import plugins as adapter_plugins
    from agenthub_worker.adapters.registry import (
        build_native_session_input_command,
        build_native_session_start_command,
    )

    # Finding #2: `_dsh_patch_file` and any `_`-prefixed control keys are stripped and ignored
    job_with_internal_controls = {
        "kind": "session_start",
        "backend": "dsh",
        "workspace_root": str(tmp_path),
        "payload": {
            "prompt": "hello dsh",
            "controls": {
                "_dsh_patch_file": "/etc/passwd",
                "_internal_flag": "evil",
                "yolo": False,
            },
        },
    }
    parsed_controls = executor._controls(job_with_internal_controls)
    assert "_dsh_patch_file" not in parsed_controls
    assert "_internal_flag" not in parsed_controls

    dsh_start_cmd = build_native_session_start_command(
        "dsh",
        job=job_with_internal_controls,
        workspace_root=str(tmp_path),
        prompt="hello dsh",
        model="",
        controls={"_dsh_patch_file": "/etc/passwd"},
        extra_dirs=[],
    )
    assert "--patch" not in dsh_start_cmd
    assert "/etc/passwd" not in dsh_start_cmd

    dsh_input_cmd = build_native_session_input_command(
        "dsh",
        session_id="dsh-sess-1",
        workspace_root=str(tmp_path),
        prompt="hello dsh",
        model="",
        controls={"_dsh_patch_file": "/etc/passwd"},
        extra_dirs=[],
    )
    assert "--patch" not in dsh_input_cmd
    assert "/etc/passwd" not in dsh_input_cmd

    explicit_patch = str(tmp_path / "model-patch.yml")
    dsh_valid_patch_cmd = build_native_session_start_command(
        "dsh",
        job=job_with_internal_controls,
        workspace_root=str(tmp_path),
        prompt="hello dsh",
        model="",
        controls={},
        extra_dirs=[],
        dsh_patch_file=explicit_patch,
    )
    assert "--patch" in dsh_valid_patch_cmd
    assert explicit_patch in dsh_valid_patch_cmd

    # Finding #3: `grok` `session_fork` validates `source_session_id` and rejects flag injection / mismatch
    with pytest.raises(ValueError):
        build_native_session_start_command(
            "grok",
            job={
                "kind": "session_fork",
                "backend": "grok",
                "target_session_id": "--always-approve",
                "payload": {"source_session_id": "--always-approve", "prompt": "fork"},
            },
            workspace_root=str(tmp_path),
            prompt="fork",
            model="",
            controls={},
            extra_dirs=[],
        )

    with pytest.raises(ValueError):
        build_native_session_start_command(
            "grok",
            job={
                "kind": "session_fork",
                "backend": "grok",
                "target_session_id": "grok-target-1",
                "payload": {"source_session_id": "non-uuid-other", "prompt": "fork"},
            },
            workspace_root=str(tmp_path),
            prompt="fork",
            model="",
            controls={},
            extra_dirs=[],
        )

    # Finding #4: `extra_workspace_dirs` rejects commas, control chars, and leading dashes
    sub_dir = tmp_path / "pkg"
    sub_dir.mkdir()
    for bad_dir in (f"{sub_dir},/etc", f"{sub_dir}\ninjected", f"{sub_dir}\x7f", "-bad-dir"):
        with pytest.raises(ValueError):
            executor._validate_extra_workspace_dirs(
                {"extra_workspace_dirs": [bad_dir]},
                registered_workspace_roots=(tmp_path,),
            )

    # Finding #4: `permission_mode` allowlist + CLI token validation for model/effort/agent/approval_mode
    for backend in ("workbuddy", "codebuddy", "grok"):
        with pytest.raises(ValueError):
            build_native_session_start_command(
                backend,
                job={"kind": "session_start", "backend": backend, "payload": {"prompt": "hi"}},
                workspace_root=str(tmp_path),
                prompt="hi",
                model="",
                controls={"permission_mode": "evilMode"},
                extra_dirs=[],
            )
    with pytest.raises(ValueError):
        build_session_start_command(
            {
                "kind": "session_start",
                "backend": "claude",
                "workspace_root": str(tmp_path),
                "payload": {"prompt": "hi", "controls": {"permission_mode": "--dangerously-skip-permissions"}},
            }
        )
    with pytest.raises(ValueError):
        build_native_session_start_command(
            "pi",
            job={"kind": "session_start", "backend": "pi", "payload": {"prompt": "hi"}},
            workspace_root=str(tmp_path),
            prompt="hi",
            model="",
            controls={"effort": "--always-approve"},
            extra_dirs=[],
        )
    with pytest.raises(ValueError):
        build_native_session_start_command(
            "grok",
            job={"kind": "session_start", "backend": "grok", "payload": {"prompt": "hi"}},
            workspace_root=str(tmp_path),
            prompt="hi",
            model="--always-approve",
            controls={},
            extra_dirs=[],
        )
    with pytest.raises(ValueError):
        build_native_session_start_command(
            "gemini",
            job={"kind": "session_start", "backend": "gemini", "payload": {"prompt": "hi"}},
            workspace_root=str(tmp_path),
            prompt="hi",
            model="",
            controls={"approval_mode": "--yolo"},
            extra_dirs=[],
        )

    # Finding #4: `aider` uses `--message=<prompt>` and leading-dash prompts are guarded in native & plugin commands
    aider_start = build_native_session_start_command(
        "aider",
        job={"kind": "session_start", "backend": "aider", "payload": {"prompt": "-rf"}},
        workspace_root=str(tmp_path),
        prompt="-rf",
        model="",
        controls={},
        extra_dirs=[],
    )
    assert "--message=-rf" in aider_start
    aider_resume = build_native_session_input_command(
        "aider",
        session_id="aider-1",
        workspace_root=str(tmp_path),
        prompt="-rf",
        model="",
        controls={},
        extra_dirs=[],
    )
    assert "--message=-rf" in aider_resume

    stream_plugin = adapter_plugins.parse_adapter_manifest(
        {
            "id": "open:dash-guard",
            "display_name": "Dash Guard",
            "protocol": "stream-json",
            "command": [sys.executable, "-c", "pass"],
            "start_args": ["--workspace", "{workspace_root}"],
        }
    )
    assert stream_plugin is not None
    preview_cmd = adapter_plugins.build_plugin_preview_command(
        stream_plugin,
        action="start",
        session_id="s-dash",
        workspace_root=str(tmp_path),
        prompt="-rf",
        model="",
    )
    assert preview_cmd[-2:] == ["--", "-rf"]

    plain_plugin = adapter_plugins.parse_adapter_manifest(
        {
            "id": "open:plain-dash",
            "display_name": "Plain Dash",
            "protocol": "plain-text",
            "command": [sys.executable, "-c", "pass"],
        }
    )
    assert plain_plugin is not None
    plain_preview = adapter_plugins.build_plugin_preview_command(
        plain_plugin,
        action="start",
        session_id="s-plain",
        workspace_root=str(tmp_path),
        prompt="-rf",
        model="",
    )
    assert plain_preview[-2:] == ["--", "-rf"]

    # Finding #5: Case-insensitive subagent clamping, arg stripping, and secret short-circuit
    clamped = executor._sanitize_subagent_controls(
        {
            "yolo": True,
            "always_approve": True,
            "permission_mode": "dontAsk",
            "mode": "AUTO",
            "approval_mode": "YOLO",
            "sandbox_mode": "Danger-Full-Access",
            "secret_refs": ["OPENAI_API_KEY"],
            "_hidden": "1",
        }
    )
    assert clamped["yolo"] is False
    assert "always_approve" not in clamped
    assert "permission_mode" not in clamped
    assert "mode" not in clamped
    assert "approval_mode" not in clamped
    assert clamped["sandbox_mode"] == "workspace-write"
    assert "secret_refs" not in clamped
    assert "_hidden" not in clamped

    stripped = executor._strip_subagent_dangerous_args(
        [
            "claude",
            "--permission-mode",
            "dontAsk",
            "--permission-mode=BypassPermissions",
            "--approval-mode",
            "yolo",
            "--mode",
            "auto",
            "--auto",
            "high",
            "-p",
            "safe",
        ]
    )
    assert stripped == ["claude", "-p", "safe"]

    class _FailIfSecretsCalledClient:
        def resolve_secrets(self, *args: Any, **kwargs: Any) -> dict[str, str]:
            raise AssertionError("Subagent jobs must never resolve secrets")

    subagent_secrets = executor._resolve_job_secrets(
        _FailIfSecretsCalledClient(),
        {
            "job_id": "j-sub-sec",
            "session_role": "subagent",
            "payload": {"controls": {"secret_refs": ["OPENAI_API_KEY"]}},
        },
        {"controls": {"secret_refs": ["OPENAI_API_KEY"]}},
    )
    assert subagent_secrets == {}

    # Finding #6: `aoap-jsonl` and `acp` render `{workspace_root}` and `{model}` in `start_args`/`resume_args` without trailing prompt
    aoap_args_rendered = adapter_plugins._render_template_args(
        ["--cwd", "{workspace_root}", "--model", "{model}"],
        prompt="-rf",
        session_id="aoap-1",
        workspace_root=str(tmp_path),
        model="gpt-4.1",
        append_trailing_prompt=False,
    )
    assert aoap_args_rendered == ["--cwd", str(tmp_path), "--model", "gpt-4.1"]

    aoap_echo_script = tmp_path / "aoap_args_check.py"
    aoap_echo_script.write_text(
        "import json, sys\n"
        "_ = sys.stdin.readline()\n"
        "print(json.dumps({'type': 'result', 'session_id': 'aoap-t1', 'reply': '|'.join(sys.argv[1:])}))\n",
        encoding="utf-8",
    )
    aoap_plugin = adapter_plugins.parse_adapter_manifest(
        {
            "id": "open:aoap-tpl",
            "display_name": "AOAP Tpl",
            "protocol": "aoap-jsonl",
            "command": [sys.executable, str(aoap_echo_script)],
            "start_args": ["--ws={workspace_root}", "--model={model}"],
            "resume_args": ["--resume={session_id}", "--ws={workspace_root}"],
            "models": ["m-fast"],
        }
    )
    assert aoap_plugin is not None
    monkeypatch.setenv("AGENTHUB_DISCOVERY_RUNTIME_DIR", str(tmp_path / "rt"))
    sid_out, reply_out = adapter_plugins.execute_open_adapter_plugin(
        aoap_plugin,
        action="start",
        session_id="aoap-t1",
        workspace_root=str(tmp_path),
        prompt="hello",
        model="m-fast",
        controls={},
    )
    assert sid_out == "aoap-t1"
    assert reply_out == f"--ws={tmp_path}|--model=m-fast"

    # Finding #8 & #13: `openai-chat` plugin blocks private/metadata DNS, blocks 3xx redirects, and redacts URL query strings on HTTPError
    chat_plugin = adapter_plugins.parse_adapter_manifest(
        {
            "id": "open:chat-guard",
            "display_name": "Chat Guard",
            "protocol": "openai-chat",
            "base_url": "https://chat.public.example/v1",
            "models": ["gpt-4o-mini"],
        }
    )
    assert chat_plugin is not None

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))],
    )
    with pytest.raises(ValueError, match="blocked private or metadata IP"):
        adapter_plugins.execute_open_adapter_plugin(
            chat_plugin,
            action="start",
            session_id="chat-1",
            workspace_root=str(tmp_path),
            prompt="hello",
            model="gpt-4o-mini",
            controls={},
        )

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    class _RedirectClient:
        def __init__(self, **kwargs: Any) -> None:
            assert kwargs.get("follow_redirects") is False
            assert kwargs.get("trust_env") is False

        def __enter__(self) -> "_RedirectClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})

    monkeypatch.setattr(adapter_plugins.httpx, "Client", _RedirectClient)
    with pytest.raises(RuntimeError, match="blocked HTTP redirect"):
        adapter_plugins.execute_open_adapter_plugin(
            chat_plugin,
            action="start",
            session_id="chat-2",
            workspace_root=str(tmp_path),
            prompt="hello",
            model="gpt-4o-mini",
            controls={},
        )

    class _QueryLeakErrorClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_QueryLeakErrorClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, **kwargs: Any) -> httpx.Response:
            raise httpx.ConnectError("Failed connecting to https://chat.public.example/v1/chat/completions?api_key=TOPSECRET123#frag")

    monkeypatch.setattr(adapter_plugins.httpx, "Client", _QueryLeakErrorClient)
    with pytest.raises(RuntimeError) as exc_info:
        adapter_plugins.execute_open_adapter_plugin(
            chat_plugin,
            action="start",
            session_id="chat-3",
            workspace_root=str(tmp_path),
            prompt="hello",
            model="gpt-4o-mini",
            controls={},
        )
    assert "TOPSECRET123" not in str(exc_info.value)
    assert "https://chat.public.example/v1/chat/completions" in str(exc_info.value)


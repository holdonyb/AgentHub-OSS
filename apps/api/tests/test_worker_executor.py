from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from pathlib import Path
import time

import pytest

from agenthub_protocol.workspace_snapshot import (
    SnapshotObject,
    build_workspace_snapshot_manifest,
)

from agenthub_worker import (
    codex_app_server,
    codex_owner_bridge,
    executor,
    workspace_materialization,
)
from agenthub_worker.executor import build_backend_command, build_session_start_command, execute_job


VALID_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


def fake_popen_factory(
    *,
    stdout: str = "ok",
    stderr: str = "",
    returncode: int = 0,
    calls: list[list[str]] | None = None,
    captured: dict[str, object] | None = None,
):
    class FakeProcess:
        pid = 1234

        def __init__(self, args: list[str], **kwargs: object) -> None:
            self.args = args
            self.returncode = returncode
            if calls is not None:
                calls.append(args)
            if captured is not None:
                captured.update(kwargs)

        def communicate(self, timeout: int | None = None) -> tuple[str, str]:
            return stdout, stderr

        def poll(self) -> int | None:
            return self.returncode

        def kill(self) -> None:
            self.returncode = -9

    return FakeProcess


def discovered_session(
    *,
    session_id: str,
    backend: str,
    workspace_root: str,
    project_name: str,
    runtime_session_ref: str,
    user_text: str,
    assistant_text: str = "",
) -> dict[str, object]:
    messages: list[dict[str, str]] = [{"role": "user", "text": user_text}]
    if assistant_text:
        messages.append({"role": "assistant", "text": assistant_text})
    return {
        "session_id": session_id,
        "backend": backend,
        "worker_id": "",
        "workspace_root": workspace_root,
        "project_name": project_name,
        "runtime_session_ref": runtime_session_ref,
        "last_activity_at": "2026-01-02T00:00:00",
        "runtime_metadata": {"messages": messages},
    }


def test_session_input_builds_backend_specific_commands() -> None:
    codex = build_backend_command(
        {
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "继续执行", "controls": {"model": "gpt-5.2", "sandbox_mode": "workspace-write"}},
        }
    )
    assert codex[:3] == ["codex", "-C", "E:/work/AgentHub"]
    assert codex[-3:] == ["--skip-git-repo-check", "codex-session", "继续执行"]
    assert codex.index("exec") < codex.index("resume")
    assert codex.index("--skip-git-repo-check") > codex.index("resume")
    assert "--model" in codex
    assert "--sandbox" in codex
    assert "--ask-for-approval" not in codex

    claude = build_backend_command(
        {
            "kind": "session_input",
            "backend": "claude",
            "target_session_id": "claude-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "继续执行", "controls": {"model": "sonnet"}},
        }
    )
    assert claude[:3] == ["claude", "-p", "--resume"]
    assert "--model" in claude

    kimi = build_backend_command(
        {
            "kind": "session_input",
            "backend": "kimi",
            "target_session_id": "kimi-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "继续执行", "controls": {"model": "kimi-k2.5", "yolo": True, "thinking": True}},
        }
    )
    assert kimi[:5] == ["kimi", "--quiet", "--work-dir", "E:/work/AgentHub", "-S"]
    assert "--yolo" in kimi
    assert "--thinking" in kimi

    opencode = build_backend_command(
        {
            "kind": "session_input",
            "backend": "opencode",
            "target_session_id": "opencode-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "继续执行",
                "controls": {"model": "anthropic/claude-sonnet-4", "agent": "plan", "yolo": True},
            },
        },
        attachment_paths=["C:/Temp/mock.png"],
    )
    assert opencode[:6] == ["opencode", "run", "--dir", "E:/work/AgentHub", "--session", "opencode-session"]
    assert "--model" in opencode
    assert "--agent" in opencode
    assert "--dangerously-skip-permissions" in opencode
    assert "--file" in opencode
    assert opencode[-1] == "继续执行"


def test_session_input_preserves_http_url_prompt_as_single_backend_argument() -> None:
    prompt = (
        "检查链接 http://example.com/a?x=1&next=https%3A%2F%2Fagenthub.example.com%2Fcb#frag\n"
        "第二行 https://agenthub.example.com/path?q=http%3A%2F%2Fnested.local%2Fa%3Fb%3D1&ok=true"
    )

    codex = build_backend_command(
        {
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": prompt, "controls": {"sandbox_mode": "danger-full-access", "approval_mode": "never"}},
        }
    )
    claude = build_backend_command(
        {
            "kind": "session_input",
            "backend": "claude",
            "target_session_id": "claude-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": prompt},
        }
    )
    kimi = build_backend_command(
        {
            "kind": "session_input",
            "backend": "kimi",
            "target_session_id": "kimi-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": prompt},
        }
    )
    opencode = build_backend_command(
        {
            "kind": "session_input",
            "backend": "opencode",
            "target_session_id": "opencode-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": prompt},
        }
    )

    assert codex[-1] == prompt
    assert claude[-1] == prompt
    assert kimi[-1] == prompt
    assert opencode[-1] == prompt


def test_provider_auth_supports_opencode_cli_handoff() -> None:
    login = executor._provider_handoff_command("opencode", "login")
    logout = executor._provider_handoff_command("opencode", "logout")

    assert login == ["opencode", "auth", "login"]
    assert logout == ["opencode", "auth", "logout"]


def test_claude_session_input_uses_resume_prompt_path() -> None:
    prompt = "Continue until all mobile inbox checks pass and the APK is published"

    claude = build_backend_command(
        {
            "kind": "session_input",
            "backend": "claude",
            "target_session_id": "claude-goal-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": prompt,
                "controls": {"model": "sonnet", "permission_mode": "auto"},
            },
        }
    )

    assert claude[:3] == ["claude", "-p", "--resume"]
    assert claude[3] == "claude-goal-session"
    assert "--model" in claude
    assert "--permission-mode" in claude
    assert claude[-1] == prompt


def test_claude_session_input_maps_legacy_approval_never_to_bypass_permissions() -> None:
    claude = build_backend_command(
        {
            "kind": "session_input",
            "backend": "claude",
            "target_session_id": "claude-legacy-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "继续执行",
                "controls": {"approval_mode": "never"},
            },
        }
    )

    assert claude == [
        "claude",
        "-p",
        "--resume",
        "claude-legacy-session",
        "--permission-mode",
        "bypassPermissions",
        "继续执行",
    ]


def test_claude_session_input_can_use_tmux_interactive_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    observed_calls: list[list[str]] = []

    monkeypatch.setenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE", "tmux")
    monkeypatch.setattr(executor, "_supports_tmux_interactive_bridge", lambda: True)
    monkeypatch.setattr(executor, "_supports_psmux_interactive_bridge", lambda: False)

    def fake_run_control_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        observed_calls.append(args)
        if args[:2] == ["tmux", "has-session"]:
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(executor, "_run_control_command", fake_run_control_command)
    monkeypatch.setattr(executor.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(executor, "_run_backend_command", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not use -p path")))

    result = execute_job(
        {
            "job_id": "job-claude-bridge",
            "kind": "session_input",
            "backend": "claude",
            "target_session_id": "claude-interactive-session",
            "workspace_root": "/srv/work",
            "payload": {
                "prompt": "继续执行\n第二行",
                "runtime_session_ref": "/root/.claude/projects/srv--work/claude-interactive-session.jsonl",
            },
        }
    )

    assert "已送达 Claude 交互会话" in result
    assert observed_calls[0][:2] == ["tmux", "has-session"]
    assert observed_calls[1][:6] == ["tmux", "new-session", "-d", "-s", observed_calls[1][4], "-c"]
    assert observed_calls[1][-3:] == ["claude", "--resume", "claude-interactive-session"]
    assert observed_calls[2][:3] == ["tmux", "load-buffer", "-b"]
    assert observed_calls[3][:3] == ["tmux", "paste-buffer", "-d"]
    assert observed_calls[4][:3] == ["tmux", "send-keys", "-t"]


def test_claude_session_input_interactive_bridge_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE", "tmux")
    monkeypatch.setattr(executor, "_supports_tmux_interactive_bridge", lambda: True)
    monkeypatch.setattr(executor, "_supports_psmux_interactive_bridge", lambda: False)

    result = execute_job(
        {
            "job_id": "job-claude-bridge-dry-run",
            "kind": "session_input",
            "backend": "claude",
            "target_session_id": "claude-interactive-session",
            "workspace_root": "/srv/work",
            "payload": {
                "prompt": "继续执行",
                "dry_run": True,
            },
        }
    )

    assert result == "dry_run: claude interactive bridge (tmux) --resume claude-interactive-session"


def test_claude_session_input_bridge_flag_falls_back_to_p_path_when_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    monkeypatch.setenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE", "1")
    monkeypatch.setattr(executor, "_supports_tmux_interactive_bridge", lambda: False)
    monkeypatch.setattr(executor, "_supports_psmux_interactive_bridge", lambda: False)

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        captured["args"] = args
        captured["cwd"] = cwd
        return "ok"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-claude-windows-fallback",
            "kind": "session_input",
            "backend": "claude",
            "target_session_id": "claude-session",
            "workspace_root": "E:/work",
            "payload": {"prompt": "say hi"},
        }
    )

    assert result == "ok"
    assert captured["cwd"] == "E:/work"
    assert captured["args"] == ["claude", "-p", "--resume", "claude-session", "say hi"]


def test_claude_session_input_can_use_psmux_interactive_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    observed_calls: list[list[str]] = []

    monkeypatch.setenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE", "psmux")
    monkeypatch.setattr(executor, "_supports_tmux_interactive_bridge", lambda: False)
    monkeypatch.setattr(executor, "_supports_psmux_interactive_bridge", lambda: True)

    def fake_run_control_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        observed_calls.append(args)
        if args[:2] == ["psmux", "has-session"]:
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="")
        if args[:2] == ["psmux", "list-panes"]:
            return subprocess.CompletedProcess(args, 0, stdout="0: [120x30] %7 (active)\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(executor, "_run_control_command", fake_run_control_command)
    monkeypatch.setattr(executor.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(executor, "_run_backend_command", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not use -p path")))

    result = execute_job(
        {
            "job_id": "job-claude-bridge-psmux",
            "kind": "session_input",
            "backend": "claude",
            "target_session_id": "claude-interactive-session",
            "workspace_root": "E:/work",
            "payload": {
                "prompt": "继续执行\n第二行",
                "runtime_session_ref": "C:/Users/holdo/.claude/projects/E--work/claude-interactive-session.jsonl",
            },
        }
    )

    assert "已送达 Claude 交互会话" in result
    assert "psmux:" in result
    assert observed_calls[0][:2] == ["psmux", "has-session"]
    assert observed_calls[1][:4] == ["psmux", "new-session", "-d", "-s"]
    assert observed_calls[1][5] == "--"
    assert observed_calls[1][6:10] == ["powershell", "-NoLogo", "-NoProfile", "-NoExit"]
    assert observed_calls[2][:2] == ["psmux", "list-panes"]
    assert observed_calls[3][:2] == ["psmux", "load-buffer"]
    assert observed_calls[4][:2] == ["psmux", "paste-buffer"]
    assert observed_calls[5][:2] == ["psmux", "send-keys"]


def test_codex_session_input_adds_image_paths_to_exec_resume() -> None:
    codex = build_backend_command(
        {
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "看截图继续", "controls": {"sandbox_mode": "danger-full-access"}},
        },
        attachment_paths=["C:/Temp/agenthub-screen.png"],
    )

    assert codex[codex.index("resume") + 1 : codex.index("codex-session")] == [
        "--skip-git-repo-check",
        "-i",
        "C:/Temp/agenthub-screen.png",
    ]
    assert codex[-2:] == ["codex-session", "看截图继续"]


def test_codex_approval_flag_is_global_before_exec() -> None:
    codex = build_backend_command(
        {
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "继续执行", "controls": {"approval_mode": "never"}},
        }
    )

    assert codex[:3] == ["codex", "-C", "E:/work/AgentHub"]
    assert codex.index("--ask-for-approval") < codex.index("exec")
    assert codex.index("--skip-git-repo-check") > codex.index("resume")
    assert codex[-3:] == ["--skip-git-repo-check", "codex-session", "继续执行"]


def test_codex_yolo_omits_conflicting_sandbox_and_approval_flags() -> None:
    codex = build_backend_command(
        {
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "继续执行",
                "controls": {
                    "approval_mode": "never",
                    "sandbox_mode": "danger-full-access",
                    "yolo": True,
                },
            },
        }
    )

    assert "--dangerously-bypass-approvals-and-sandbox" in codex
    assert "--ask-for-approval" not in codex
    assert "--sandbox" not in codex


def test_session_fast_state_refresh_reads_native_codex_state(monkeypatch: pytest.MonkeyPatch) -> None:
    observed_calls: list[tuple[str, dict[str, object]]] = []

    def fake_read(job: dict[str, object], *, timeout_seconds: int) -> dict[str, object]:
        observed_calls.append(("read", {"timeout_seconds": timeout_seconds, "job_id": job.get("job_id")}))
        return {
            "state": "enabled",
            "service_tier": "priority",
            "reasoning_effort": "minimal",
            "raw": {"settings": {"serviceTier": "priority", "reasoningEffort": "minimal"}},
        }

    monkeypatch.setattr(executor, "read_codex_fast_mode", fake_read)

    result = execute_job(
        {
            "job_id": "job-fast-refresh",
            "kind": "session_fast_state_refresh",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"timeout_seconds": 42},
        }
    )

    payload = json.loads(result)
    assert payload["state"] == "enabled"
    assert payload["service_tier"] == "priority"
    assert payload["reasoning_effort"] == "minimal"
    assert observed_calls == [("read", {"timeout_seconds": 60, "job_id": "job-fast-refresh"})]


def test_session_fast_toggle_updates_native_codex_state(monkeypatch: pytest.MonkeyPatch) -> None:
    observed_calls: list[tuple[str, dict[str, object]]] = []

    def fake_toggle(job: dict[str, object], *, enabled: bool, timeout_seconds: int) -> dict[str, object]:
        observed_calls.append(
            (
                "toggle",
                {
                    "enabled": enabled,
                    "timeout_seconds": timeout_seconds,
                    "job_id": job.get("job_id"),
                },
            )
        )
        return {
            "state": "disabled",
            "service_tier": "default",
            "reasoning_effort": None,
            "raw": {"settings": {"serviceTier": "default"}},
        }

    monkeypatch.setattr(executor, "toggle_codex_fast_mode", fake_toggle)

    result = execute_job(
        {
            "job_id": "job-fast-toggle",
            "kind": "session_fast_toggle",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"enabled": False, "timeout_seconds": 33},
        }
    )

    payload = json.loads(result)
    assert payload["state"] == "disabled"
    assert payload["service_tier"] == "default"
    assert observed_calls == [("toggle", {"enabled": False, "timeout_seconds": 60, "job_id": "job-fast-toggle"})]


def test_codex_fast_toggle_uses_resolved_thread_id_from_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    client = codex_app_server.CodexAppServerClient(executable="codex")
    observed_calls: list[tuple[str, dict[str, object]]] = []

    monkeypatch.setattr(client, "initialize", lambda: None)

    def fake_request(method: str, params: dict[str, object] | None, *, timeout_seconds: int) -> dict[str, object]:
        observed_calls.append((method, dict(params or {})))
        if method == "thread/resume" and len(observed_calls) == 1:
            return {
                "thread": {
                    "id": "native-thread-123",
                    "settings": {"serviceTier": "default"},
                }
            }
        if method == "thread/settings/update":
            return {"ok": True}
        if method == "thread/resume" and len(observed_calls) == 3:
            return {
                "thread": {
                    "id": "native-thread-123",
                    "settings": {"serviceTier": "priority", "reasoningEffort": "minimal"},
                }
            }
        raise AssertionError(f"unexpected request call: {method} #{len(observed_calls)}")

    monkeypatch.setattr(client, "request", fake_request)

    result = client.toggle_fast_mode(
        {
            "job_id": "job-fast-toggle",
            "kind": "session_fast_toggle",
            "backend": "codex",
            "target_session_id": "agenthub-session-id",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"enabled": True, "runtime_session_ref": "codex/sess-fast.jsonl"},
        },
        enabled=True,
        timeout_seconds=45,
    )

    assert result["state"] == "enabled"
    assert observed_calls == [
        (
            "thread/resume",
            {
                "threadId": "agenthub-session-id",
                "cwd": "E:/work/AgentHub",
                "persistExtendedHistory": True,
            },
        ),
        (
            "thread/settings/update",
            {
                "threadId": "native-thread-123",
                "cwd": "E:/work/AgentHub",
                "serviceTier": "fast",
            },
        ),
        (
            "thread/resume",
            {
                "threadId": "native-thread-123",
                "cwd": "E:/work/AgentHub",
                "persistExtendedHistory": True,
            },
        ),
    ]


def test_codex_fast_toggle_falls_back_to_runtime_session_ref_when_resume_has_no_thread_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = codex_app_server.CodexAppServerClient(executable="codex")
    observed_calls: list[tuple[str, dict[str, object]]] = []

    monkeypatch.setattr(client, "initialize", lambda: None)

    def fake_request(method: str, params: dict[str, object] | None, *, timeout_seconds: int) -> dict[str, object]:
        observed_calls.append((method, dict(params or {})))
        if method == "thread/resume" and len(observed_calls) == 1:
            return {"settings": {"serviceTier": "default"}}
        if method == "thread/settings/update":
            return {"ok": True}
        if method == "thread/resume" and len(observed_calls) == 3:
            return {"settings": {"serviceTier": "default"}}
        raise AssertionError(f"unexpected request call: {method} #{len(observed_calls)}")

    monkeypatch.setattr(client, "request", fake_request)

    client.toggle_fast_mode(
        {
            "job_id": "job-fast-toggle",
            "kind": "session_fast_toggle",
            "backend": "codex",
            "target_session_id": "agenthub-session-id",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"enabled": False, "runtime_session_ref": "codex-native-thread-id"},
        },
        enabled=False,
        timeout_seconds=45,
    )

    assert observed_calls[1][1]["threadId"] == "codex-native-thread-id"


def test_file_list_returns_workspace_entries_without_shell(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# AgentHub\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")

    result = execute_job(
        {
            "job_id": "job-file-list",
            "kind": "file_list",
            "workspace_root": str(tmp_path),
            "payload": {"path": "."},
        }
    )

    payload = json.loads(result)
    assert payload["path"] == "."
    assert [entry["name"] for entry in payload["entries"]] == ["src", "README.md"]
    assert payload["entries"][0]["kind"] == "directory"
    assert payload["entries"][1]["kind"] == "file"
    assert payload["entries"][1]["path"] == "README.md"


def test_file_search_returns_bounded_recursive_workspace_matches(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# AgentHub\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "release-notes.md").write_text("ready\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "release-secret.md").write_text("skip\n", encoding="utf-8")
    (tmp_path / ".env.release").write_text("TOKEN=secret\n", encoding="utf-8")

    payload = json.loads(
        execute_job(
            {
                "job_id": "job-file-search",
                "kind": "file_search",
                "workspace_root": str(tmp_path),
                "payload": {"path": ".", "query": "release", "max_results": 20},
            }
        )
    )

    assert payload["query"] == "release"
    assert [entry["path"] for entry in payload["entries"]] == ["docs/release-notes.md"]
    assert payload["truncated"] is False


def test_file_search_can_include_hidden_files_without_following_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "secret.env").write_text("outside\n", encoding="utf-8")
    (tmp_path / ".env.local").write_text("inside\n", encoding="utf-8")
    try:
        (tmp_path / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")

    payload = json.loads(
        execute_job(
            {
                "kind": "file_search",
                "workspace_root": str(tmp_path),
                "payload": {"path": ".", "query": "env", "include_hidden": True},
            }
        )
    )

    assert [entry["path"] for entry in payload["entries"]] == [".env.local"]


def test_file_read_returns_bounded_text_preview(tmp_path: Path) -> None:
    target = tmp_path / "notes.md"
    target.write_text("第一行\n第二行\n第三行\n", encoding="utf-8")

    result = execute_job(
        {
            "job_id": "job-file-read",
            "kind": "file_read",
            "workspace_root": str(tmp_path),
            "payload": {"path": "notes.md", "max_bytes": 18},
        }
    )

    payload = json.loads(result)
    assert payload["path"] == "notes.md"
    assert payload["truncated"] is True
    assert payload["text"].startswith("第一行")
    assert payload["size_bytes"] > 18


def test_file_read_requires_explicit_reveal_for_sensitive_files(tmp_path: Path) -> None:
    secret = tmp_path / ".env"
    secret.write_text("API_KEY=secret\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Sensitive file requires explicit reveal"):
        execute_job(
            {
                "kind": "file_read",
                "workspace_root": str(tmp_path),
                "payload": {"path": ".env"},
            }
        )

    payload = json.loads(
        execute_job(
            {
                "kind": "file_read",
                "workspace_root": str(tmp_path),
                "payload": {"path": ".env", "reveal_sensitive": True},
            }
        )
    )

    assert payload["text"].splitlines() == ["API_KEY=secret"]


def test_file_read_does_not_load_the_entire_file_with_read_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "large.log"
    target.write_bytes(b"a" * 2_000_000)

    def reject_unbounded_read(_path: Path) -> bytes:
        raise AssertionError("file_read must use a bounded stream read")

    monkeypatch.setattr(Path, "read_bytes", reject_unbounded_read)

    result = execute_job(
        {
            "job_id": "job-file-read-bounded-stream",
            "kind": "file_read",
            "workspace_root": str(tmp_path),
            "payload": {"path": "large.log", "max_bytes": 64},
        }
    )

    payload = json.loads(result)
    assert payload["truncated"] is True
    assert payload["text"] == "a" * 64
    assert payload["size_bytes"] == 2_000_000


def test_file_read_returns_offset_and_next_page_metadata(tmp_path: Path) -> None:
    target = tmp_path / "paged.log"
    target.write_bytes(b"0123456789")

    result = execute_job(
        {
            "job_id": "job-file-read-page",
            "kind": "file_read",
            "workspace_root": str(tmp_path),
            "payload": {"path": "paged.log", "offset_bytes": 3, "max_bytes": 4},
        }
    )

    payload = json.loads(result)
    assert payload["text"] == "3456"
    assert payload["offset_bytes"] == 3
    assert payload["length_bytes"] == 4
    assert payload["next_offset_bytes"] == 7
    assert payload["truncated"] is True
    assert payload["downloadable"] is False
    assert "data_base64" not in payload


def test_file_read_does_not_inline_oversized_binary_results(tmp_path: Path) -> None:
    target = tmp_path / "large.bin"
    target.write_bytes(b"\x00" * 600_000)

    result = execute_job(
        {
            "job_id": "job-file-read-large-binary",
            "kind": "file_read",
            "workspace_root": str(tmp_path),
            "payload": {"path": "large.bin", "max_bytes": 1_000_000},
        }
    )

    payload = json.loads(result)
    assert payload["preview_kind"] == "download"
    assert payload["downloadable"] is False
    assert payload["length_bytes"] == 600_000
    assert "data_base64" not in payload


def test_file_transfer_prepare_streams_file_through_worker_client(tmp_path: Path) -> None:
    target = tmp_path / "renders" / "preview.png"
    target.parent.mkdir()
    target.write_bytes(VALID_PNG_BYTES)

    class TransferClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Path, str, str, str]] = []

        def upload_transfer(
            self,
            transfer_id: str,
            path: Path,
            *,
            content_type: str,
            filename: str,
            modified_at: str,
        ) -> dict:
            self.calls.append((transfer_id, path, content_type, filename, modified_at))
            return {"transfer_id": transfer_id, "status": "ready", "size_bytes": path.stat().st_size}

    client = TransferClient()
    result = execute_job(
        {
            "job_id": "job-transfer-prepare",
            "kind": "file_transfer_prepare",
            "workspace_root": str(tmp_path),
            "payload": {"transfer_id": "xfr-demo", "path": "renders/preview.png"},
        },
        client=client,
    )

    payload = json.loads(result)
    assert payload == {"transfer_id": "xfr-demo", "status": "ready", "size_bytes": len(VALID_PNG_BYTES)}
    assert client.calls[0][0] == "xfr-demo"
    assert client.calls[0][1] == target
    assert client.calls[0][2] == "image/png"
    assert client.calls[0][3] == "preview.png"
    assert client.calls[0][4].endswith("Z")


def test_workspace_snapshot_prepare_captures_uploads_and_registers_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_commit = "a" * 40
    head_commit = "b" * 40
    report_sha = hashlib.sha256(b"report").hexdigest()
    commit_sha = hashlib.sha256(b"commit").hexdigest()
    patch_sha = hashlib.sha256(b"patch").hexdigest()

    def fake_capture(*, source: Path, output_dir: Path, base_commit: str):
        output_dir.mkdir()
        commit = output_dir / "commit.bundle"
        patch = output_dir / "working.patch"
        report = output_dir / "report.blob"
        commit.write_bytes(b"commit")
        patch.write_bytes(b"patch")
        report.write_bytes(b"report")
        return workspace_materialization.WorkspaceSnapshotCaptureResult(
            source,
            output_dir,
            base_commit,
            head_commit,
            (
                workspace_materialization.CapturedWorkspaceSnapshotObject(
                    "commit-bundle", "commit_bundle", commit, commit_sha, 6
                ),
                workspace_materialization.CapturedWorkspaceSnapshotObject(
                    "working-tree-patch", "patch_bundle", patch, patch_sha, 5
                ),
                workspace_materialization.CapturedWorkspaceSnapshotObject(
                    "untracked-report",
                    "untracked_file",
                    report,
                    report_sha,
                    6,
                    "reports/result.txt",
                ),
            ),
        )

    monkeypatch.setattr(
        executor, "capture_workspace_snapshot", fake_capture, raising=False
    )

    class SnapshotClient:
        def __init__(self) -> None:
            self.file_refs: list[dict] = []
            self.allocations: list[dict] = []
            self.uploads: list[tuple[str, bytes]] = []
            self.registrations: list[dict] = []

        def capture_workspace_file_ref(self, project_id: str, payload: dict) -> dict:
            assert project_id == "project-1"
            self.file_refs.append(payload)
            return {"file_ref_id": "frf-report"}

        def allocate_workspace_snapshot_transfers(
            self, project_id: str, payload: dict
        ) -> dict:
            assert project_id == "project-1"
            self.allocations.append(payload)
            return {
                "objects": [
                    {
                        "capture_id": "commit-bundle",
                        "transfer_id": "xfr-commit",
                        "status": "ready",
                        "sha256": commit_sha,
                        "size_bytes": 6,
                    },
                    {
                        "capture_id": "working-tree-patch",
                        "transfer_id": "xfr-patch",
                        "status": "queued",
                        "sha256": "",
                        "size_bytes": None,
                    },
                    {
                        "capture_id": "untracked-report",
                        "transfer_id": "xfr-report",
                        "status": "queued",
                        "sha256": "",
                        "size_bytes": None,
                    },
                ]
            }

        def upload_transfer(
            self,
            transfer_id: str,
            path: Path,
            *,
            content_type: str,
            filename: str,
            modified_at: str,
        ) -> dict:
            del content_type, filename, modified_at
            self.uploads.append((transfer_id, path.read_bytes()))
            return {
                "transfer_id": transfer_id,
                "status": "ready",
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "size_bytes": path.stat().st_size,
            }

        def register_workspace_snapshot(self, project_id: str, payload: dict) -> dict:
            assert project_id == "project-1"
            self.registrations.append(payload)
            return {"snapshot_id": "snapshot-1", "manifest_sha256": "f" * 64}

    client = SnapshotClient()
    result = execute_job(
        {
            "job_id": "job-snapshot-prepare",
            "kind": "workspace_snapshot_prepare",
            "workspace_root": str(tmp_path),
            "payload": {
                "project_id": "project-1",
                "repository_ref_id": "repository-1",
                "source_workspace_binding_id": "binding-source",
                "handoff_id": "handoff-1",
                "source_execution_link_id": "execution-link-1",
                "expected_version": 1,
                "base_commit": base_commit,
            },
        },
        client=client,
    )

    assert json.loads(result) == {
        "manifest_sha256": "f" * 64,
        "snapshot_id": "snapshot-1",
    }
    assert len(client.file_refs) == 1
    assert client.file_refs[0]["mutation_id"].endswith(":file:untracked-report")
    assert client.allocations[0]["objects"][2]["file_ref_id"] == "frf-report"
    assert client.uploads == [("xfr-patch", b"patch"), ("xfr-report", b"report")]
    registered = client.registrations[0]
    assert registered["mutation_id"] == "job-snapshot-prepare:register"
    assert [item["object_id"] for item in registered["objects"]] == [
        "xfr-commit",
        "xfr-patch",
        "xfr-report",
    ]


def test_workspace_snapshot_apply_restores_receipts_and_acknowledges_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"commit bundle"
    digest = hashlib.sha256(content).hexdigest()
    envelope = build_workspace_snapshot_manifest(
        repository_ref_id="repository-1",
        remote_fingerprint="d" * 64,
        base_commit="a" * 40,
        head_commit="b" * 40,
        source_execution_link_id="execution-link-1",
        objects=(
            SnapshotObject(
                object_id="xfr-commit",
                kind="commit_bundle",
                sha256=digest,
                size_bytes=len(content),
            ),
        ),
    )
    restored: list[dict] = []

    def fake_restore(**kwargs):
        restored.append(
            {
                "destination": kwargs["destination"],
                "objects": {
                    object_id: path.read_bytes()
                    for object_id, path in kwargs["object_paths"].items()
                },
            }
        )
        return workspace_materialization.WorkspaceSnapshotRestoreResult(
            kwargs["destination"], envelope.manifest_sha256, envelope.head_commit, 1
        )

    monkeypatch.setattr(
        executor, "restore_workspace_snapshot", fake_restore, raising=False
    )

    class ReceiverClient:
        def __init__(self) -> None:
            self.snapshot_receipts: list[dict] = []
            self.handoff_receipts: list[dict] = []

        def get_workspace_snapshot_pull_tickets(
            self, snapshot_id: str, binding_id: str, version: int
        ) -> dict:
            assert (snapshot_id, binding_id, version) == (
                "snapshot-1",
                "binding-receiver",
                1,
            )
            return {
                "canonical_manifest_json": envelope.canonical_json,
                "manifest_sha256": envelope.manifest_sha256,
                "objects": [
                    {
                        "object_id": "xfr-commit",
                        "sha256": digest,
                        "size_bytes": len(content),
                        "download_url": (
                            "/api/workspaces/files/transfers/xfr-commit/"
                            "download?expires=1&signature=signed"
                        ),
                    }
                ],
            }

        def get_workspace_snapshot_object_pull_ticket(
            self,
            snapshot_id: str,
            object_id: str,
            binding_id: str,
            version: int,
        ) -> dict:
            assert (snapshot_id, object_id, binding_id, version) == (
                "snapshot-1",
                "xfr-commit",
                "binding-receiver",
                1,
            )
            return {
                "manifest_sha256": envelope.manifest_sha256,
                "object": {
                    "object_id": "xfr-commit",
                    "sha256": digest,
                    "size_bytes": len(content),
                    "download_url": (
                        "/api/workspaces/files/transfers/xfr-commit/"
                        "download?expires=2&signature=fresh"
                    ),
                },
            }

        def download_workspace_snapshot_object(
            self,
            download_url: str,
            destination: Path,
            *,
            expected_sha256: str,
            expected_size_bytes: int,
        ) -> dict:
            assert "xfr-commit" in download_url
            assert "signature=fresh" in download_url
            assert expected_sha256 == digest
            assert expected_size_bytes == len(content)
            destination.write_bytes(content)
            return {"sha256": digest, "size_bytes": len(content)}

        def acknowledge_workspace_snapshot(
            self, project_id: str, payload: dict
        ) -> dict:
            assert project_id == "project-1"
            self.snapshot_receipts.append(payload)
            return {"workspace_snapshot_receipt_id": "receipt-1"}

        def acknowledge_work_handoff(self, handoff_id: str, payload: dict) -> dict:
            assert handoff_id == "handoff-1"
            self.handoff_receipts.append(payload)
            return {"handoff_receipt_id": "handoff-receipt-1"}

    client = ReceiverClient()
    result = execute_job(
        {
            "job_id": "job-snapshot-apply",
            "kind": "workspace_snapshot_apply",
            "workspace_root": str(tmp_path),
            "payload": {
                "project_id": "project-1",
                "snapshot_id": "snapshot-1",
                "snapshot_version": 1,
                "handoff_id": "handoff-1",
                "handoff_envelope_sha256": "e" * 64,
                "receiver_workspace_binding_id": "binding-receiver",
                "base_commit": "a" * 40,
            },
        },
        client=client,
    )

    assert json.loads(result) == {
        "handoff_id": "handoff-1",
        "manifest_sha256": envelope.manifest_sha256,
        "snapshot_id": "snapshot-1",
    }
    assert len(restored) == 1
    assert restored[0]["objects"]["xfr-commit"] == content
    snapshot_receipt = client.snapshot_receipts[0]
    assert snapshot_receipt["mutation_id"] == "job-snapshot-apply:snapshot-receipt"
    assert snapshot_receipt["observations"] == [
        {
            "object_id": "xfr-commit",
            "sha256": digest,
            "size_bytes": len(content),
            "complete": True,
        }
    ]
    assert client.handoff_receipts[0] == {
        "mutation_id": "job-snapshot-apply:handoff-ack",
        "observed_envelope_sha256": "e" * 64,
        "decision": "accepted",
        "reason_classification": "workspace_snapshot_verified",
        "receiver_runtime_id": None,
        "receiver_runtime_generation": None,
    }


def test_file_transfer_prepare_requires_explicit_reveal_for_private_keys(tmp_path: Path) -> None:
    private_key = tmp_path / "deploy.key"
    private_key.write_text("private", encoding="utf-8")

    class TransferClient:
        def upload_transfer(self, *_args, **_kwargs):
            raise AssertionError("sensitive file must not be uploaded before explicit reveal")

    with pytest.raises(ValueError, match="Sensitive file requires explicit reveal"):
        execute_job(
            {
                "kind": "file_transfer_prepare",
                "workspace_root": str(tmp_path),
                "payload": {"path": "deploy.key", "transfer_id": "xfr-secret"},
            },
            client=TransferClient(),
        )


def test_file_transfer_apply_streams_to_a_temp_file_then_moves_into_workspace(tmp_path: Path) -> None:
    target_dir = tmp_path / "assets"
    target_dir.mkdir()

    class TransferClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Path]] = []

        def download_transfer(self, transfer_id: str, destination: Path) -> dict:
            self.calls.append((transfer_id, destination))
            destination.write_bytes(b"streamed from AgentHub")
            return {"size_bytes": destination.stat().st_size, "sha256": "demo-sha"}

    client = TransferClient()
    result = execute_job(
        {
            "job_id": "job-transfer-apply",
            "kind": "file_transfer_apply",
            "workspace_root": str(tmp_path),
            "payload": {
                "transfer_id": "xfr-upload",
                "path": "assets",
                "filename": "diagram.png",
                "content_type": "image/png",
                "overwrite": False,
            },
        },
        client=client,
    )

    payload = json.loads(result)
    target = target_dir / "diagram.png"
    assert target.read_bytes() == b"streamed from AgentHub"
    assert payload["path"] == "assets/diagram.png"
    assert payload["filename"] == "diagram.png"
    assert payload["size_bytes"] == len(b"streamed from AgentHub")
    assert payload["preview_capability"] == "image"
    assert client.calls[0][0] == "xfr-upload"
    assert client.calls[0][1] != target
    assert not client.calls[0][1].exists()


def test_file_transfer_apply_does_not_overwrite_a_file_created_during_download(tmp_path: Path) -> None:
    target_dir = tmp_path / "assets"
    target_dir.mkdir()
    target = target_dir / "diagram.png"

    class RacingTransferClient:
        def download_transfer(self, _transfer_id: str, destination: Path) -> dict:
            destination.write_bytes(b"downloaded content")
            target.write_bytes(b"created by another process")
            return {"size_bytes": destination.stat().st_size}

    with pytest.raises(ValueError, match="File already exists"):
        execute_job(
            {
                "job_id": "job-transfer-apply-race",
                "kind": "file_transfer_apply",
                "workspace_root": str(tmp_path),
                "payload": {
                    "transfer_id": "xfr-race",
                    "path": "assets",
                    "filename": "diagram.png",
                    "content_type": "image/png",
                    "overwrite": False,
                },
            },
            client=RacingTransferClient(),
        )

    assert target.read_bytes() == b"created by another process"
    assert not list(target_dir.glob("*.part"))


def test_file_read_returns_inline_download_data_for_small_images(tmp_path: Path) -> None:
    target = tmp_path / "diagram.png"
    target.write_bytes(VALID_PNG_BYTES)

    result = execute_job(
        {
            "job_id": "job-file-read-image",
            "kind": "file_read",
            "workspace_root": str(tmp_path),
            "payload": {"path": "diagram.png", "max_bytes": 200_000},
        }
    )

    payload = json.loads(result)
    assert payload["path"] == "diagram.png"
    assert payload["content_type"] == "image/png"
    assert payload["preview_kind"] == "image"
    assert payload["downloadable"] is True
    assert payload["data_base64"] == base64.b64encode(VALID_PNG_BYTES).decode("ascii")
    assert "text" not in payload


def test_file_read_rejects_paths_outside_workspace(tmp_path: Path) -> None:
    outside = tmp_path.parent / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    with pytest.raises(ValueError, match="outside workspace"):
        execute_job(
            {
                "job_id": "job-file-read-outside",
                "kind": "file_read",
                "workspace_root": str(tmp_path),
                "payload": {"path": "../secret.txt"},
            }
        )


def test_file_read_rejects_symlink_escape_from_workspace(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-symlink-target.txt"
    outside.write_text("secret", encoding="utf-8")
    link = tmp_path / "linked-secret.txt"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    with pytest.raises(ValueError, match="outside workspace"):
        execute_job(
            {
                "job_id": "job-file-read-symlink-outside",
                "kind": "file_read",
                "workspace_root": str(tmp_path),
                "payload": {"path": "linked-secret.txt"},
            }
        )


def test_file_write_updates_existing_text_file(tmp_path: Path) -> None:
    target = tmp_path / "notes.md"
    target.write_text("旧内容\n", encoding="utf-8")

    preview = json.loads(
        execute_job(
            {
                "job_id": "job-file-read-before-write",
                "kind": "file_read",
                "workspace_root": str(tmp_path),
                "payload": {"path": "notes.md", "max_bytes": 200_000},
            }
        )
    )
    result = execute_job(
        {
            "job_id": "job-file-write",
            "kind": "file_write",
            "workspace_root": str(tmp_path),
            "payload": {
                "path": "notes.md",
                "text": "新内容\n第二行\n",
                "expected_modified_at": preview["modified_at"],
            },
        }
    )

    payload = json.loads(result)
    assert payload["path"] == "notes.md"
    assert payload["text"] == "新内容\n第二行\n"
    assert target.read_text(encoding="utf-8") == "新内容\n第二行\n"


def test_file_write_rejects_stale_preview_timestamp(tmp_path: Path) -> None:
    target = tmp_path / "notes.md"
    target.write_text("初始内容\n", encoding="utf-8")

    with pytest.raises(ValueError, match="reload before saving"):
        execute_job(
            {
                "job_id": "job-file-write-stale",
                "kind": "file_write",
                "workspace_root": str(tmp_path),
                "payload": {
                    "path": "notes.md",
                    "text": "覆盖内容\n",
                    "expected_modified_at": "2000-01-01T00:00:00Z",
                },
            }
        )


def test_file_list_reports_preview_capability(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# AgentHub\n", encoding="utf-8")
    (tmp_path / "preview.mp3").write_bytes(b"ID3demo-audio")

    result = execute_job(
        {
            "job_id": "job-file-list-capability",
            "kind": "file_list",
            "workspace_root": str(tmp_path),
            "payload": {"path": "."},
        }
    )

    payload = json.loads(result)
    by_name = {entry["name"]: entry for entry in payload["entries"]}
    assert by_name["README.md"]["preview_capability"] == "markdown"
    assert by_name["README.md"]["is_editable"] is True
    assert by_name["preview.mp3"]["preview_capability"] == "audio"


def test_file_read_returns_inline_audio_preview(tmp_path: Path) -> None:
    target = tmp_path / "voice.mp3"
    target.write_bytes(b"ID3demo-audio")

    result = execute_job(
        {
            "job_id": "job-file-read-audio",
            "kind": "file_read",
            "workspace_root": str(tmp_path),
            "payload": {"path": "voice.mp3", "max_bytes": 200_000},
        }
    )

    payload = json.loads(result)
    assert payload["preview_kind"] == "audio"
    assert payload["is_editable"] is False
    assert payload["downloadable"] is True
    assert payload["data_base64"] == base64.b64encode(b"ID3demo-audio").decode("ascii")


def test_file_read_reports_whether_the_preview_is_editable(tmp_path: Path) -> None:
    target = tmp_path / "README.md"
    target.write_text("# AgentHub\n", encoding="utf-8")

    result = execute_job(
        {
            "job_id": "job-file-read-editable",
            "kind": "file_read",
            "workspace_root": str(tmp_path),
            "payload": {"path": "README.md", "max_bytes": 200_000},
        }
    )

    assert json.loads(result)["is_editable"] is True


def test_file_upload_writes_into_existing_directory(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()

    result = execute_job(
        {
            "job_id": "job-file-upload",
            "kind": "file_upload",
            "workspace_root": str(tmp_path),
            "payload": {
                "path": "docs",
                "filename": "hello.txt",
                "content_type": "text/plain",
                "data_base64": base64.b64encode("你好".encode("utf-8")).decode("ascii"),
                "overwrite": False,
            },
        }
    )

    payload = json.loads(result)
    assert payload["path"] == "docs/hello.txt"
    assert (tmp_path / "docs" / "hello.txt").read_text(encoding="utf-8") == "你好"


def test_file_create_mkdir_and_rename_support_safe_workspace_mutations(tmp_path: Path) -> None:
    mkdir_payload = json.loads(
        execute_job(
            {
                "job_id": "job-file-mkdir",
                "kind": "file_mkdir",
                "workspace_root": str(tmp_path),
                "payload": {"path": "notes"},
            }
        )
    )
    assert mkdir_payload["path"] == "notes"
    assert (tmp_path / "notes").is_dir()

    create_payload = json.loads(
        execute_job(
            {
                "job_id": "job-file-create",
                "kind": "file_create",
                "workspace_root": str(tmp_path),
                "payload": {"path": "notes/today.md", "text": "# today\n", "overwrite": False},
            }
        )
    )
    assert create_payload["path"] == "notes/today.md"
    assert (tmp_path / "notes" / "today.md").read_text(encoding="utf-8") == "# today\n"

    renamed = json.loads(
        execute_job(
            {
                "job_id": "job-file-rename",
                "kind": "file_rename",
                "workspace_root": str(tmp_path),
                "payload": {"path": "notes/today.md", "new_path": "notes/tomorrow.md"},
            }
        )
    )
    assert renamed["path"] == "notes/tomorrow.md"
    assert not (tmp_path / "notes" / "today.md").exists()
    assert (tmp_path / "notes" / "tomorrow.md").exists()


def test_session_input_dry_run_returns_command_without_shell_execution() -> None:
    result = execute_job(
        {
            "job_id": "job-1",
            "kind": "session_input",
            "backend": "kimi",
            "target_session_id": "kimi-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "继续执行", "dry_run": True, "controls": {"yolo": True}},
        }
    )

    assert result.startswith("dry_run:")
    assert "kimi" in result
    assert "继续执行" in result


def test_session_input_default_timeout_supports_long_coding_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.delenv("AGENTHUB_JOB_TIMEOUT_SECONDS", raising=False)

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
    ) -> str:
        captured["args"] = args
        captured["cwd"] = cwd
        captured["timeout"] = timeout_seconds
        captured["output_file"] = output_file
        return "KIMI_OK"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-long",
            "kind": "session_input",
            "backend": "kimi",
            "target_session_id": "kimi-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "完整实现并测试"},
        }
    )

    assert result == "KIMI_OK"
    assert captured["timeout"] == 3600
    assert captured["args"] == ["kimi", "--quiet", "--work-dir", "E:/work/AgentHub", "-S", "kimi-session", "-p", "完整实现并测试"]


def test_backend_command_timeout_is_reported_as_job_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeProcess:
        pid = 1234
        returncode: int | None = None

        def __init__(self, args: list[str], **kwargs: object) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs
            self.args = args
            self.communicate_calls = 0

        def poll(self) -> int | None:
            return self.returncode

        def kill(self) -> None:
            self.returncode = -9

        def communicate(self, timeout: int | None = None) -> tuple[str, str]:
            self.communicate_calls += 1
            if self.communicate_calls == 1:
                raise subprocess.TimeoutExpired(self.args, timeout)
            self.returncode = -9
            return "", "still running"

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    monkeypatch.setattr(executor.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(
        executor.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr=""),
    )

    with pytest.raises(RuntimeError, match="python timed out after 1 seconds"):
        executor._run_backend_command(
            ["python", "-c", "import time; time.sleep(5)"],
            ".",
            1,
        )
    assert captured["args"] == ["C:/bin/python.exe", "-c", "import time; time.sleep(5)"]


def test_codex_plan_session_input_uses_native_app_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    client = object()

    def fake_run_codex_plan_turn(
        job: dict[str, object],
        *,
        client: object | None = None,
        worker_id: str = "",
        timeout_seconds: int = 0,
    ) -> str:
        calls.append(
            {
                "job": job,
                "client": client,
                "worker_id": worker_id,
                "timeout_seconds": timeout_seconds,
            }
        )
        return "PLAN_OK"

    monkeypatch.setattr(executor, "run_codex_plan_turn", fake_run_codex_plan_turn, raising=False)
    monkeypatch.setattr(
        executor,
        "_run_backend_command",
        lambda *args, **kwargs: pytest.fail("native codex plan must not use the CLI exec resume path"),
    )

    result = execute_job(
        {
            "job_id": "job-plan",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "先规划 UI 改造",
                "reply_mode": "plan",
                "native_plan_mode": True,
                "timeout_seconds": 123,
                "controls": {"model": "gpt-5.4", "sandbox_mode": "danger-full-access", "approval_mode": "never", "yolo": True},
            },
        },
        client=client,
        worker_id="win-main",
    )

    assert result == "PLAN_OK"
    assert calls[0]["client"] is client
    assert calls[0]["worker_id"] == "win-main"
    assert calls[0]["timeout_seconds"] == 123
    payload = calls[0]["job"]["payload"]  # type: ignore[index]
    assert payload["prompt"] == "先规划 UI 改造"  # type: ignore[index]
    assert payload["controls"]["sandbox_mode"] == "danger-full-access"  # type: ignore[index]


def test_codex_default_turn_uses_native_app_server_to_exit_plan_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    client = object()

    def fake_run_codex_turn(
        job: dict[str, object],
        *,
        collaboration_mode: str,
        client: object | None = None,
        worker_id: str = "",
        timeout_seconds: int = 0,
    ) -> str:
        calls.append(
            {
                "job": job,
                "collaboration_mode": collaboration_mode,
                "client": client,
                "worker_id": worker_id,
                "timeout_seconds": timeout_seconds,
            }
        )
        return "DIRECT_OK"

    monkeypatch.setattr(executor, "run_codex_turn", fake_run_codex_turn, raising=False)
    monkeypatch.setattr(
        executor,
        "_run_backend_command",
        lambda *args, **kwargs: pytest.fail("native codex default turn must not fall back to CLI resume"),
    )

    result = execute_job(
        {
            "job_id": "job-implement-plan",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "Implement the plan.",
                "raw_prompt": "Implement the plan.",
                "reply_mode": "direct",
                "native_turn_mode": "default",
                "timeout_seconds": 321,
                "controls": {"sandbox_mode": "danger-full-access", "approval_mode": "never"},
            },
        },
        client=client,
        worker_id="win-main",
    )

    assert result == "DIRECT_OK"
    assert calls[0]["collaboration_mode"] == "default"
    assert calls[0]["client"] is client
    assert calls[0]["worker_id"] == "win-main"
    assert calls[0]["timeout_seconds"] == 321
    payload = calls[0]["job"]["payload"]  # type: ignore[index]
    assert payload["prompt"] == "Implement the plan."  # type: ignore[index]


def test_codex_default_turn_routes_active_writer_to_owner_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: dict[str, object] = {}

    def fake_run_codex_turn(*args: object, **kwargs: object) -> str:
        raise RuntimeError(
            "codex app-server thread/resume failed: {'code': -32600, "
            "'message': 'thread codex-session already has an active writer'}"
        )

    def fake_run_codex_owner_turn(
        job: dict[str, object],
        *,
        collaboration_mode: str,
        client: object | None,
        worker_id: str,
        timeout_seconds: int,
    ) -> str:
        observed.update(
            job=job,
            collaboration_mode=collaboration_mode,
            client=client,
            worker_id=worker_id,
            timeout_seconds=timeout_seconds,
        )
        return "OWNER_BRIDGE_OK"

    client = object()
    monkeypatch.setattr(executor, "run_codex_turn", fake_run_codex_turn)
    monkeypatch.setattr(executor, "run_codex_owner_turn", fake_run_codex_owner_turn, raising=False)
    monkeypatch.setattr(
        executor,
        "_execute_session_input_cli",
        lambda *args, **kwargs: pytest.fail("active writer must not fall back to CLI resume"),
    )

    result = execute_job(
        {
            "job_id": "job-owner-default",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "继续执行",
                "native_turn_mode": "default",
                "timeout_seconds": 91,
            },
        },
        client=client,
        worker_id="win-main",
    )

    assert result == "OWNER_BRIDGE_OK"
    assert observed["collaboration_mode"] == "default"
    assert observed["client"] is client
    assert observed["worker_id"] == "win-main"
    assert observed["timeout_seconds"] == 91


def test_codex_plan_turn_routes_active_writer_to_owner_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: dict[str, object] = {}

    def fake_run_codex_plan_turn(*args: object, **kwargs: object) -> str:
        raise RuntimeError(
            "codex app-server thread/resume failed: {'code': -32600, "
            "'message': 'thread codex-session already has an active writer'}"
        )

    def fake_run_codex_owner_turn(
        job: dict[str, object],
        *,
        collaboration_mode: str,
        client: object | None,
        worker_id: str,
        timeout_seconds: int,
    ) -> str:
        observed.update(
            job=job,
            collaboration_mode=collaboration_mode,
            client=client,
            worker_id=worker_id,
            timeout_seconds=timeout_seconds,
        )
        return "OWNER_PLAN_OK"

    client = object()
    monkeypatch.setattr(executor, "run_codex_plan_turn", fake_run_codex_plan_turn)
    monkeypatch.setattr(executor, "run_codex_owner_turn", fake_run_codex_owner_turn, raising=False)
    monkeypatch.setattr(
        executor,
        "_execute_codex_native_plan_cli_fallback",
        lambda *args, **kwargs: pytest.fail("active writer must not fall back to CLI resume"),
    )

    result = execute_job(
        {
            "job_id": "job-owner-plan",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "先列计划",
                "reply_mode": "plan",
                "native_plan_mode": True,
                "timeout_seconds": 92,
            },
        },
        client=client,
        worker_id="win-main",
    )

    assert result == "OWNER_PLAN_OK"
    assert observed["collaboration_mode"] == "plan"
    assert observed["client"] is client
    assert observed["worker_id"] == "win-main"
    assert observed["timeout_seconds"] == 92


def test_codex_desktop_pipe_path_is_extracted_from_encoded_command_line() -> None:
    command_line = (
        'codex.exe --env-json "{\\"CODEX_APP_TOOLS_PIPE_PATH\\":'
        '\\"\\\\\\\\.\\\\pipe\\\\codex-app-tools-test\\",\\"OTHER\\":\\"value\\"}"'
    )

    assert codex_owner_bridge.extract_desktop_pipe_path(command_line) == r"\\.\pipe\codex-app-tools-test"


def test_codex_desktop_send_capability_accepts_additive_schema() -> None:
    tool = {
        "namespace": "codex_app",
        "name": "send_message_to_thread",
        "inputSchema": {
            "type": "object",
            "required": ["threadId", "prompt"],
            "properties": {
                "threadId": {"type": "string"},
                "prompt": {"type": "string"},
                "model": {"type": "string"},
                "thinking": {"type": "string", "enum": ["low", "medium", "high"]},
                "futureField": {"type": "boolean"},
            },
        },
        "futureMetadata": {"version": 2},
    }

    capability = codex_owner_bridge.parse_send_message_capability([tool])

    assert capability.accepts_model is True
    assert capability.thinking_values == frozenset({"low", "medium", "high"})


@pytest.mark.parametrize(
    "tools",
    [
        [],
        [
            {
                "namespace": "codex_app",
                "name": "send_message_to_thread",
                "inputSchema": {
                    "type": "object",
                    "required": ["threadId"],
                    "properties": {"threadId": {"type": "string"}},
                },
            }
        ],
    ],
)
def test_codex_desktop_send_capability_rejects_missing_required_contract(tools: list[dict[str, object]]) -> None:
    with pytest.raises(codex_owner_bridge.CodexOwnerBridgeUnavailable, match="send_message_to_thread"):
        codex_owner_bridge.parse_send_message_capability(tools)


def test_codex_owner_bridge_delivers_to_same_thread_and_returns_only_new_completed_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_turn = {
        "id": "turn-old",
        "status": "completed",
        "items": [
            {"type": "userMessage", "content": [{"type": "inputText", "text": "旧请求"}]},
            {"type": "agentMessage", "text": "OLD_RESULT"},
        ],
    }
    running_turn = {
        "id": "turn-new",
        "status": "inProgress",
        "items": [{"type": "userMessage", "content": [{"type": "inputText", "text": "继续实现"}]}],
    }
    completed_turn = {
        **running_turn,
        "status": "completed",
        "items": [
            *running_turn["items"],
            {"type": "agentMessage", "text": "NEW_RESULT"},
        ],
    }
    turn_snapshots = [[old_turn], [old_turn, running_turn], [old_turn, completed_turn]]
    pipe_calls: list[dict[str, object]] = []

    class FakeObserverClient:
        def __enter__(self) -> "FakeObserverClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def initialize(self) -> dict[str, object]:
            return {}

        def request(self, method: str, params: dict[str, object], *, timeout_seconds: int) -> dict[str, object]:
            assert method == "thread/turns/list"
            assert params["threadId"] == "codex-session"
            return {"data": turn_snapshots.pop(0)}

    def fake_invoke_desktop_pipe(
        pipe_path: str,
        request: dict[str, object],
        *,
        timeout_seconds: int,
    ) -> dict[str, object]:
        pipe_calls.append(request)
        if request["method"] == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {
                    "tools": [
                        {
                            "namespace": "codex_app",
                            "name": "send_message_to_thread",
                            "inputSchema": {
                                "type": "object",
                                "required": ["threadId", "prompt"],
                                "properties": {
                                    "threadId": {"type": "string"},
                                    "prompt": {"type": "string"},
                                },
                            },
                        }
                    ]
                },
            }
        params = request["params"]
        assert isinstance(params, dict)
        arguments = params["arguments"]
        assert isinstance(arguments, dict)
        assert params["threadId"] == "codex-session"
        assert arguments["threadId"] == "codex-session"
        assert arguments["prompt"] == "继续实现"
        return {"jsonrpc": "2.0", "id": request["id"], "result": {"success": True}}

    monkeypatch.setattr(codex_owner_bridge, "CodexAppServerClient", FakeObserverClient, raising=False)
    monkeypatch.setattr(codex_owner_bridge, "discover_desktop_pipe_paths", lambda: [r"\\.\pipe\codex-test"])
    monkeypatch.setattr(codex_owner_bridge, "invoke_desktop_pipe", fake_invoke_desktop_pipe)
    monkeypatch.setattr(codex_owner_bridge.time, "sleep", lambda seconds: None, raising=False)

    result = codex_owner_bridge.run_codex_owner_turn(
        {
            "job_id": "job-owner-read",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "继续实现"},
        },
        collaboration_mode="default",
        timeout_seconds=30,
    )

    assert result == "NEW_RESULT"
    assert [call["method"] for call in pipe_calls] == ["tools/list", "tools/call"]


def test_codex_owner_bridge_falls_back_to_correlated_durable_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[tuple[str, dict[str, object]]] = []
    baseline_turn = {"id": "turn-old", "status": "completed", "items": []}
    queue_turn = {
        "id": "turn-queued",
        "status": "completed",
        "items": [
            {
                "type": "userMessage",
                "clientId": "agenthub:job-queue",
                "content": [{"type": "inputText", "text": "队列继续"}],
            },
            {"type": "agentMessage", "text": "QUEUE_RESULT"},
        ],
    }
    snapshots = [[baseline_turn], [baseline_turn, queue_turn]]

    class FakeObserverClient:
        def __enter__(self) -> "FakeObserverClient":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def initialize(self) -> dict[str, object]:
            return {}

        def request(self, method: str, params: dict[str, object], *, timeout_seconds: int) -> dict[str, object]:
            requests.append((method, params))
            if method == "thread/turns/list":
                return {"data": snapshots.pop(0)}
            assert method == "thread/queue/add"
            return {"queued": True}

    monkeypatch.setattr(codex_owner_bridge, "CodexAppServerClient", FakeObserverClient)
    monkeypatch.setattr(codex_owner_bridge, "discover_desktop_pipe_paths", lambda: [])
    monkeypatch.setattr(codex_owner_bridge.time, "sleep", lambda seconds: None)

    result = codex_owner_bridge.run_codex_owner_turn(
        {
            "job_id": "job-queue",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "队列继续"},
        },
        collaboration_mode="default",
        timeout_seconds=30,
    )

    assert result == "QUEUE_RESULT"
    queue_params = next(params for method, params in requests if method == "thread/queue/add")
    assert queue_params == {
        "threadId": "codex-session",
        "input": [{"type": "text", "text": "队列继续"}],
        "clientUserMessageId": "agenthub:job-queue",
    }


def test_codex_owner_bridge_turn_history_uses_thread_read_compatibility_fallback() -> None:
    methods: list[str] = []

    class FakeObserverClient:
        def request(self, method: str, params: dict[str, object], *, timeout_seconds: int) -> dict[str, object]:
            methods.append(method)
            if method == "thread/turns/list":
                raise RuntimeError("codex app-server thread/turns/list failed: method not found")
            assert method == "thread/read"
            assert params == {"threadId": "codex-session", "includeTurns": True}
            return {"thread": {"turns": [{"id": "turn-fallback", "status": "completed", "items": []}]}}

    turns = codex_owner_bridge._read_turns(FakeObserverClient(), "codex-session", timeout_seconds=10)

    assert [turn["id"] for turn in turns] == ["turn-fallback"]
    assert methods == ["thread/turns/list", "thread/read"]


def test_codex_default_turn_falls_back_to_cli_resume_for_legacy_provider_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_run_codex_turn(*args: object, **kwargs: object) -> str:
        raise RuntimeError(
            "codex app-server thread/resume failed: {'code': -32600, "
            "'message': 'failed to load configuration: Model provider `codex` not found'}"
        )

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        calls.append(
            {
                "args": args,
                "cwd": cwd,
                "timeout_seconds": timeout_seconds,
                "output_file": output_file,
                "env": env,
            }
        )
        return "legacy resume fallback"

    monkeypatch.setattr(executor, "run_codex_turn", fake_run_codex_turn, raising=False)
    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-legacy-default",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "legacy-codex-session",
            "workspace_root": "E:/work",
            "payload": {
                "prompt": "认真研究客户反馈",
                "raw_prompt": "认真研究客户反馈",
                "reply_mode": "direct",
                "native_turn_mode": "default",
                "timeout_seconds": 77,
                "controls": {"sandbox_mode": "danger-full-access", "approval_mode": "never"},
            },
        },
        client=object(),
        worker_id="win-main",
    )

    assert result == "legacy resume fallback"
    assert calls[0]["cwd"] == "E:/work"
    assert calls[0]["timeout_seconds"] == 77
    args = calls[0]["args"]  # type: ignore[assignment]
    assert args[:3] == ["codex", "-C", "E:/work"]
    assert "exec" in args
    assert "resume" in args
    assert args[-2:] == ["legacy-codex-session", "认真研究客户反馈"]
    assert "AgentHub native plan fallback" not in args[-1]


def test_codex_default_turn_falls_back_to_cli_resume_for_invalid_thread_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_run_codex_turn(*args: object, **kwargs: object) -> str:
        raise RuntimeError(
            "codex app-server thread/resume failed: {'code': -32600, "
            "'message': 'invalid thread id: invalid character: expected an optional prefix of `urn:uuid:`'}"
        )

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        calls.append(
            {
                "args": args,
                "cwd": cwd,
                "timeout_seconds": timeout_seconds,
                "output_file": output_file,
                "env": env,
            }
        )
        return "resume invalid-thread fallback"

    monkeypatch.setattr(executor, "run_codex_turn", fake_run_codex_turn, raising=False)
    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-invalid-thread-default",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "autopilot-cockpit-2026-06-13",
            "workspace_root": "E:/work",
            "payload": {
                "prompt": "继续执行",
                "raw_prompt": "继续执行",
                "reply_mode": "direct",
                "native_turn_mode": "default",
                "timeout_seconds": 66,
            },
        },
        client=object(),
        worker_id="vm-openaitest",
    )

    assert result == "resume invalid-thread fallback"
    assert calls[0]["cwd"] == "E:/work"
    assert calls[0]["timeout_seconds"] == 66
    assert calls[0]["args"][-2:] == ["autopilot-cockpit-2026-06-13", "继续执行"]


def test_codex_default_turn_falls_back_to_cli_resume_for_missing_rollout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_run_codex_turn(*args: object, **kwargs: object) -> str:
        raise RuntimeError(
            "codex app-server thread/resume failed: {'code': -32600, "
            "'message': 'no rollout found for thread id 019d44a7-836c-7343-aec0-8157ec130512'}"
        )

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        calls.append(
            {
                "args": args,
                "cwd": cwd,
                "timeout_seconds": timeout_seconds,
                "output_file": output_file,
                "env": env,
            }
        )
        return "resume missing-rollout fallback"

    monkeypatch.setattr(executor, "run_codex_turn", fake_run_codex_turn, raising=False)
    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-missing-rollout-default",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "019d44a7-836c-7343-aec0-8157ec130512",
            "workspace_root": "E:/work",
            "payload": {
                "prompt": "继续执行",
                "raw_prompt": "继续执行",
                "reply_mode": "direct",
                "native_turn_mode": "default",
                "timeout_seconds": 66,
            },
        },
        client=object(),
        worker_id="vm-openaitest",
    )

    assert result == "resume missing-rollout fallback"
    assert calls[0]["cwd"] == "E:/work"
    assert calls[0]["timeout_seconds"] == 66
    assert calls[0]["args"][-2:] == ["019d44a7-836c-7343-aec0-8157ec130512", "继续执行"]


def test_codex_native_plan_falls_back_to_cli_plan_prompt_when_app_server_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def fake_run_codex_plan_turn(*args: object, **kwargs: object) -> str:
        raise RuntimeError("codex app-server error: {'willRetry': True, 'message': 'Reconnecting... 2/5'}")

    def fake_run_backend_command(args: list[str], cwd: str, timeout_seconds: int, *, output_file: str | None = None) -> str:
        calls.append({"args": args, "cwd": cwd, "timeout_seconds": timeout_seconds, "output_file": output_file})
        return "fallback plan"

    monkeypatch.setattr(executor, "run_codex_plan_turn", fake_run_codex_plan_turn, raising=False)
    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-plan-fallback",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "先规划 UI 改造",
                "raw_prompt": "先规划 UI 改造",
                "reply_mode": "plan",
                "native_plan_mode": True,
                "timeout_seconds": 123,
                "controls": {"sandbox_mode": "danger-full-access", "approval_mode": "never", "yolo": True},
            },
        },
        client=object(),
        worker_id="win-main",
    )

    assert result == "fallback plan"
    assert calls[0]["cwd"] == "E:/work/AgentHub"
    assert calls[0]["timeout_seconds"] == 123
    args = calls[0]["args"]  # type: ignore[assignment]
    assert args[:4] == ["codex", "-C", "E:/work/AgentHub", "--dangerously-bypass-approvals-and-sandbox"]
    assert "resume" in args
    assert args[-2] == "codex-session"
    assert "AgentHub native plan fallback" in args[-1]
    assert "先规划 UI 改造" in args[-1]


def test_codex_native_plan_falls_back_to_cli_plan_prompt_for_invalid_thread_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_run_codex_plan_turn(*args: object, **kwargs: object) -> str:
        raise RuntimeError(
            "codex app-server thread/resume failed: {'code': -32600, "
            "'message': 'invalid thread id: invalid character: expected an optional prefix of `urn:uuid:`'}"
        )

    def fake_run_backend_command(args: list[str], cwd: str, timeout_seconds: int, *, output_file: str | None = None) -> str:
        calls.append({"args": args, "cwd": cwd, "timeout_seconds": timeout_seconds, "output_file": output_file})
        return "fallback invalid thread plan"

    monkeypatch.setattr(executor, "run_codex_plan_turn", fake_run_codex_plan_turn, raising=False)
    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-plan-invalid-thread",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "autopilot-cockpit-2026-06-13",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "先列计划",
                "raw_prompt": "先列计划",
                "reply_mode": "plan",
                "native_plan_mode": True,
                "timeout_seconds": 88,
            },
        },
        client=object(),
        worker_id="vm-openaitest",
    )

    assert result == "fallback invalid thread plan"
    assert calls[0]["cwd"] == "E:/work/AgentHub"
    assert calls[0]["timeout_seconds"] == 88
    assert "AgentHub native plan fallback" in calls[0]["args"][-1]
    assert "先列计划" in calls[0]["args"][-1]


def test_codex_native_plan_with_image_attachment_uses_cli_fallback_to_preserve_image(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")
    monkeypatch.setattr(
        executor,
        "run_codex_plan_turn",
        lambda *args, **kwargs: pytest.fail("native app-server plan path cannot preserve image attachments"),
        raising=False,
    )

    def fake_run_backend_command(args: list[str], cwd: str, timeout_seconds: int, *, output_file: str | None = None) -> str:
        image_path = Path(args[args.index("-i") + 1])
        captured["args"] = args
        captured["cwd"] = cwd
        captured["timeout_seconds"] = timeout_seconds
        captured["image_bytes"] = image_path.read_bytes()
        if output_file:
            Path(output_file).write_text("Codex saw plan image", encoding="utf-8")
        return "Codex saw plan image"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-plan-image",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "看顶栏截图，先列计划",
                "raw_prompt": "看顶栏截图，先列计划",
                "reply_mode": "plan",
                "native_plan_mode": True,
                "timeout_seconds": 123,
                "controls": {"sandbox_mode": "danger-full-access", "approval_mode": "never", "yolo": True},
                "attachments": [
                    {
                        "filename": "topbar.png",
                        "content_type": "image/png",
                        "size_bytes": len(VALID_PNG_BYTES),
                        "data_base64": base64.b64encode(VALID_PNG_BYTES).decode("ascii"),
                    }
                ],
            },
        },
        client=object(),
        worker_id="win-main",
    )

    assert result == "Codex saw plan image"
    assert captured["cwd"] == "E:/work/AgentHub"
    assert captured["timeout_seconds"] == 123
    assert captured["image_bytes"] == VALID_PNG_BYTES
    args = captured["args"]
    assert isinstance(args, list)
    assert "-i" in args
    assert "AgentHub native plan fallback" in args[-1]
    assert "看顶栏截图，先列计划" in args[-1]


def test_codex_app_server_plan_params_preserve_full_access_controls() -> None:
    from agenthub_worker.codex_app_server import build_thread_resume_params, build_turn_start_params

    job = {
        "kind": "session_input",
        "backend": "codex",
        "target_session_id": "codex-session",
        "workspace_root": "E:/work/AgentHub",
        "payload": {
            "prompt": "只列计划",
            "controls": {
                "model": "gpt-5.4",
                "reasoning_effort": "high",
                "sandbox_mode": "danger-full-access",
                "approval_mode": "never",
                "yolo": True,
            },
        },
    }

    resume_params = build_thread_resume_params(job)
    turn_params = build_turn_start_params(job)

    assert resume_params["threadId"] == "codex-session"
    assert resume_params["cwd"] == "E:/work/AgentHub"
    assert resume_params["approvalPolicy"] == "never"
    assert resume_params["sandbox"] == "danger-full-access"
    assert turn_params["threadId"] == "codex-session"
    assert turn_params["input"] == [{"type": "text", "text": "只列计划", "text_elements": []}]
    assert turn_params["cwd"] == "E:/work/AgentHub"
    assert turn_params["approvalPolicy"] == "never"
    assert turn_params["sandboxPolicy"] == {"type": "dangerFullAccess"}
    assert turn_params["collaborationMode"] == {
        "mode": "plan",
        "settings": {"model": "gpt-5.4", "reasoning_effort": "high", "developer_instructions": None},
    }


def test_codex_app_server_retryable_turn_error_does_not_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    from agenthub_worker.codex_app_server import CodexAppServerClient

    app_server = CodexAppServerClient(executable="codex")
    messages = iter(
        [
            {
                "method": "error",
                "params": {
                    "error": {"message": "Reconnecting... 2/5", "codexErrorInfo": {"responseStreamDisconnected": {}}},
                    "willRetry": True,
                    "additionalDetails": "timeout waiting for child process to exit",
                },
            },
            {
                "method": "turn/plan/updated",
                "params": {"plan": [{"step": "修复附件", "status": "pending"}, {"step": "修复计划模式", "status": "pending"}]},
            },
            {"method": "turn/completed", "params": {}},
        ]
    )

    monkeypatch.setattr(app_server, "_read_message", lambda deadline, use_backlog=True: next(messages))

    result = app_server._wait_for_turn(
        {
            "job_id": "job-plan",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "列计划"},
        },
        collaboration_mode="plan",
        client=None,
        worker_id="win-main",
        timeout_seconds=5,
    )

    assert "修复附件" in result.text
    assert result.timeline_items[0]["payload"]["source"] == "codex_app_server"


def test_codex_app_server_request_ignores_notifications_while_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    from agenthub_worker.codex_app_server import CodexAppServerClient

    app_server = CodexAppServerClient(executable="codex")
    messages = iter(
        [
            {"method": "remoteControl/status/changed", "params": {"status": "disabled"}},
            {"id": 1, "result": {"data": [{"name": "Plan", "mode": "plan"}]}},
        ]
    )
    read_flags: list[bool] = []

    monkeypatch.setattr(app_server, "_write", lambda message: None)

    def fake_read_message(deadline: float, *, use_backlog: bool = True) -> dict[str, object]:
        read_flags.append(use_backlog)
        return next(messages)

    monkeypatch.setattr(app_server, "_read_message", fake_read_message)

    result = app_server.request("collaborationMode/list", {}, timeout_seconds=5)

    assert result == {"data": [{"name": "Plan", "mode": "plan"}]}
    assert read_flags == [False, False]


def test_codex_app_server_request_user_input_round_trips_agenthub_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    from agenthub_worker.codex_app_server import CodexAppServerClient

    class FakeClient:
        def __init__(self) -> None:
            self.requested: dict[str, object] | None = None

        def request_permission(self, permission: dict[str, object]) -> dict[str, object]:
            self.requested = permission
            return {**permission, "status": "pending", "response": {}}

        def get_permission(self, permission_id: str) -> dict[str, object]:
            assert permission_id == "prm_codex_job-plan_item-1"
            return {
                "permission_id": permission_id,
                "status": "answered",
                "response": {"action": "answer", "response": {"choice": "direction:0", "label": "先做 UI"}},
            }

    app_server = CodexAppServerClient(executable="codex")
    writes: list[dict[str, object]] = []
    fake_client = FakeClient()
    monkeypatch.setattr(app_server, "_write", lambda message: writes.append(message))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    app_server._handle_user_input_request(
        {
            "job_id": "job-plan",
            "target_session_id": "codex-session",
            "payload": {"prompt": "先规划", "controls": {}},
        },
        {"id": 7},
        {
            "threadId": "codex-session",
            "turnId": "turn-1",
            "itemId": "item-1",
            "questions": [
                {
                    "id": "direction",
                    "header": "选择方向",
                    "question": "下一步怎么做？",
                    "isOther": False,
                    "isSecret": False,
                    "options": [{"label": "先做 UI", "description": "调整布局"}],
                }
            ],
        },
        client=fake_client,
        worker_id="win-main",
        deadline=time.monotonic() + 5,
    )

    assert fake_client.requested is not None
    assert fake_client.requested["permission_id"] == "prm_codex_job-plan_item-1"
    assert fake_client.requested["detail"]["source"] == "codex_request_user_input"  # type: ignore[index]
    assert fake_client.requested["actions"] == {
        "choices": [{"id": "direction:0", "label": "先做 UI", "description": "调整布局", "question_id": "direction"}]
    }
    assert writes[-1] == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {"answers": {"direction": {"answers": ["先做 UI"]}}},
    }


def test_codex_app_server_request_user_input_supports_multiple_questions(monkeypatch: pytest.MonkeyPatch) -> None:
    from agenthub_worker.codex_app_server import CodexAppServerClient

    class FakeClient:
        def __init__(self) -> None:
            self.requested: dict[str, object] | None = None

        def request_permission(self, permission: dict[str, object]) -> dict[str, object]:
            self.requested = permission
            return {**permission, "status": "pending", "response": {}}

        def get_permission(self, permission_id: str) -> dict[str, object]:
            return {
                "permission_id": permission_id,
                "status": "answered",
                "response": {
                    "action": "answer",
                    "response": {
                        "answers": {
                            "maintenance_window": {"choice": "maintenance_window:1", "label": "只允许关应用"},
                            "docker_scope": {"choice": "docker_scope:0", "label": "迁到 E 盘"},
                        }
                    },
                },
            }

    app_server = CodexAppServerClient(executable="codex")
    writes: list[dict[str, object]] = []
    fake_client = FakeClient()
    monkeypatch.setattr(app_server, "_write", lambda message: writes.append(message))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    questions = [
        {
            "id": "maintenance_window",
            "header": "维护窗口",
            "question": "接受哪种维护窗口？",
            "options": [
                {"label": "今晚可重启", "description": "允许重启"},
                {"label": "只允许关应用", "description": "不重启"},
            ],
        },
        {
            "id": "docker_scope",
            "header": "Docker/WSL",
            "question": "Docker/WSL 怎么处理？",
            "options": [
                {"label": "迁到 E 盘", "description": "长期最稳"},
                {"label": "先不动 Docker", "description": "风险更低"},
            ],
        },
    ]

    app_server._handle_user_input_request(
        {"job_id": "job-plan", "target_session_id": "codex-session", "payload": {"prompt": "先规划", "controls": {}}},
        {"id": 7},
        {"threadId": "codex-session", "turnId": "turn-1", "itemId": "item-1", "questions": questions},
        client=fake_client,
        worker_id="win-main",
        deadline=time.monotonic() + 5,
    )

    assert fake_client.requested is not None
    assert fake_client.requested["actions"] == {
        "choices": [
            {"id": "maintenance_window:0", "label": "今晚可重启", "description": "允许重启", "question_id": "maintenance_window"},
            {"id": "maintenance_window:1", "label": "只允许关应用", "description": "不重启", "question_id": "maintenance_window"},
            {"id": "docker_scope:0", "label": "迁到 E 盘", "description": "长期最稳", "question_id": "docker_scope"},
            {"id": "docker_scope:1", "label": "先不动 Docker", "description": "风险更低", "question_id": "docker_scope"},
        ]
    }
    assert writes[-1] == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {
            "answers": {
                "maintenance_window": {"answers": ["只允许关应用"]},
                "docker_scope": {"answers": ["迁到 E 盘"]},
            }
        },
    }


def test_codex_app_server_request_user_input_prefers_freeform_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from agenthub_worker.codex_app_server import CodexAppServerClient

    class FakeClient:
        def request_permission(self, permission: dict[str, object]) -> dict[str, object]:
            return {**permission, "status": "pending", "response": {}}

        def get_permission(self, permission_id: str) -> dict[str, object]:
            return {
                "permission_id": permission_id,
                "status": "answered",
                "response": {
                    "action": "answer",
                    "response": {
                        "answers": {
                            "object_store": {
                                "choice": "object_store:other",
                                "label": "其他：Cloudflare R2",
                                "text": "Cloudflare R2",
                            }
                        }
                    },
                },
            }

    app_server = CodexAppServerClient(executable="codex")
    writes: list[dict[str, object]] = []
    monkeypatch.setattr(app_server, "_write", lambda message: writes.append(message))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    app_server._handle_user_input_request(
        {"job_id": "job-plan", "target_session_id": "codex-session", "payload": {"prompt": "先规划", "controls": {}}},
        {"id": 7},
        {
            "threadId": "codex-session",
            "turnId": "turn-1",
            "itemId": "item-1",
            "questions": [
                {
                    "id": "object_store",
                    "header": "对象存储",
                    "question": "上传服务优先适配哪类对象存储？",
                    "options": [{"label": "S3兼容/MinIO"}],
                }
            ],
        },
        client=FakeClient(),
        worker_id="win-main",
        deadline=time.monotonic() + 5,
    )

    assert writes[-1] == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {"answers": {"object_store": {"answers": ["Cloudflare R2"]}}},
    }


def test_codex_app_server_returns_goal_updates_in_timeline(monkeypatch: pytest.MonkeyPatch) -> None:
    from agenthub_worker.codex_app_server import CodexAppServerClient

    class FakeClient:
        def __init__(self) -> None:
            self.timeline_items: list[dict[str, object]] = []

        def publish_timeline(self, session_id: str, items: list[dict[str, object]], *, replace: bool = False) -> None:
            assert session_id == "codex-session"
            assert replace is False
            self.timeline_items.extend(items)

    app_server = CodexAppServerClient(executable="codex")
    monkeypatch.setattr(app_server, "initialize", lambda: {})
    monkeypatch.setattr(app_server, "request", lambda *args, **kwargs: {})
    messages = iter(
        [
            {
                "method": "thread/goal/updated",
                "params": {
                    "threadId": "codex-session",
                    "turnId": "turn-1",
                    "goal": {
                        "threadId": "codex-session",
                        "objective": "完成移动端收件箱打磨",
                        "status": "active",
                        "createdAt": 1,
                        "updatedAt": 2,
                        "tokensUsed": 128,
                        "tokenBudget": 1000,
                        "timeUsedSeconds": 15,
                    },
                },
            },
            {"method": "turn/completed", "params": {"threadId": "codex-session", "turnId": "turn-1"}},
        ]
    )
    monkeypatch.setattr(app_server, "_read_message", lambda deadline: next(messages))

    result = app_server.run_turn(
        {
            "job_id": "job-goal",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "/goal 完成移动端收件箱打磨", "controls": {}},
        },
        collaboration_mode="default",
        client=FakeClient(),
        worker_id="win-main",
        timeout_seconds=30,
    )

    assert "完成移动端收件箱打磨" in result.text
    assert result.timeline_items[0]["item_type"] == "goal"
    assert result.timeline_items[0]["status"] == "active"
    assert "完成移动端收件箱打磨" in result.timeline_items[0]["text"]
    assert result.timeline_items[0]["payload"]["source"] == "codex_goal"  # type: ignore[index]


def test_codex_app_server_command_approval_round_trips_agenthub_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    from agenthub_worker.codex_app_server import CodexAppServerClient

    class FakeClient:
        def __init__(self) -> None:
            self.requested: dict[str, object] | None = None

        def request_permission(self, permission: dict[str, object]) -> dict[str, object]:
            self.requested = permission
            return {**permission, "status": "pending", "response": {}}

        def get_permission(self, permission_id: str) -> dict[str, object]:
            return {
                "permission_id": permission_id,
                "status": "answered",
                "response": {
                    "action": "answer",
                    "response": {"choice": "approved_for_session", "label": "本会话批准"},
                },
            }

    app_server = CodexAppServerClient(executable="codex")
    fake_client = FakeClient()
    writes: list[dict[str, object]] = []
    monkeypatch.setattr(app_server, "_write", lambda message: writes.append(message))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    app_server._handle_approval_request(
        {"job_id": "job-plan", "target_session_id": "codex-session", "payload": {"prompt": "执行测试", "controls": {}}},
        {
            "id": 8,
            "method": "item/commandExecution/requestApproval",
            "params": {
                "callId": "call-1",
                "approvalId": "approval-1",
                "conversationId": "codex-session",
                "cwd": "E:/work/AgentHub",
                "command": ["npm", "run", "api:test"],
                "reason": "需要运行测试验证修改",
            },
        },
        {
            "callId": "call-1",
            "approvalId": "approval-1",
            "conversationId": "codex-session",
            "cwd": "E:/work/AgentHub",
            "command": ["npm", "run", "api:test"],
            "reason": "需要运行测试验证修改",
        },
        client=fake_client,
        worker_id="win-main",
        deadline=time.monotonic() + 5,
    )

    assert fake_client.requested is not None
    assert fake_client.requested["kind"] == "command_approval"
    assert fake_client.requested["title"] == "批准执行命令"
    assert fake_client.requested["detail"]["source"] == "codex_command_approval"  # type: ignore[index]
    assert fake_client.requested["detail"]["command"] == ["npm", "run", "api:test"]  # type: ignore[index]
    assert writes[-1] == {"jsonrpc": "2.0", "id": 8, "result": {"decision": "approved_for_session"}}


def test_codex_backend_execution_uses_native_binary_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")
    monkeypatch.setattr(
        executor,
        "resolve_codex_executable",
        lambda: "C:/Users/holdo/AppData/Roaming/npm/node_modules/@openai/codex/vendor/codex.exe",
    )

    monkeypatch.setattr(executor.subprocess, "Popen", fake_popen_factory(stdout="ok", calls=calls))

    result = executor._run_backend_command(["codex", "resume", "session-id", "继续"], "E:/Work", 30)

    assert result == "ok"
    assert calls[0][0].endswith("codex.exe")


def test_backend_execution_decodes_cli_output_as_utf8_with_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    monkeypatch.setattr(executor.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")

    monkeypatch.setattr(executor.subprocess, "Popen", fake_popen_factory(stdout="ok", captured=captured))

    result = executor._run_backend_command(["codex", "exec", "resume", "session-id", "继续"], "E:/Work", 30)

    assert result == "ok"
    assert captured["encoding"] == "utf-8"
    assert captured["errors"] == "replace"
    assert captured["creationflags"] == 0x08000000


def test_codex_session_input_returns_output_last_message(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
    ) -> str:
        calls.append(args)
        if output_file:
            Path(output_file).write_text("AGENTHUB_REMOTE_OK", encoding="utf-8")
        return "AGENTHUB_REMOTE_OK"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-remote-reply",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "remote smoke"},
        }
    )

    assert result == "AGENTHUB_REMOTE_OK"
    assert "--output-last-message" in calls[0]
    assert calls[0].index("--output-last-message") > calls[0].index("resume")


def test_codex_session_input_materializes_uploaded_image_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
    ) -> str:
        image_path = Path(args[args.index("-i") + 1])
        captured["image_path"] = image_path
        captured["image_bytes"] = image_path.read_bytes()
        if output_file:
            Path(output_file).write_text("Codex saw image", encoding="utf-8")
        return "Codex saw image"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-image",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "看截图继续",
                "attachments": [
                    {
                        "filename": "screen.png",
                        "content_type": "image/png",
                        "size_bytes": len(VALID_PNG_BYTES),
                        "data_base64": base64.b64encode(VALID_PNG_BYTES).decode("ascii"),
                    }
                ],
            },
        }
    )

    assert result == "Codex saw image"
    assert captured["image_bytes"] == VALID_PNG_BYTES
    assert isinstance(captured["image_path"], Path)
    assert not captured["image_path"].exists()


def test_codex_session_input_rejects_invalid_uploaded_image_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")
    monkeypatch.setattr(executor, "_run_backend_command", lambda *args, **kwargs: "unexpected")

    with pytest.raises(ValueError, match="Invalid image attachment data"):
        execute_job(
            {
                "job_id": "job-invalid-image",
                "kind": "session_input",
                "backend": "codex",
                "target_session_id": "codex-session",
                "workspace_root": "E:/work/AgentHub",
                "payload": {
                    "prompt": "看截图继续",
                    "attachments": [
                        {
                            "filename": "screen.png",
                            "content_type": "image/png",
                            "size_bytes": len(b"fake-png-bytes"),
                            "data_base64": base64.b64encode(b"fake-png-bytes").decode("ascii"),
                        }
                    ],
                },
            }
        )


def test_codex_session_input_materializes_file_attachment_as_prompt_context(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
    ) -> str:
        prompt = str(args[-1])
        captured["prompt"] = prompt
        assert "-i" not in args
        marker = "config.txt (text/plain): "
        file_path = Path(prompt.split(marker, 1)[1].splitlines()[0])
        captured["file_path"] = file_path
        captured["file_bytes"] = file_path.read_bytes()
        if output_file:
            Path(output_file).write_text("Codex saw file", encoding="utf-8")
        return "Codex saw file"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-file",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "用这个配置测试",
                "attachments": [
                    {
                        "filename": "config.txt",
                        "content_type": "text/plain",
                        "size_bytes": len(b"OPENAI_API_KEY=test"),
                        "data_base64": base64.b64encode(b"OPENAI_API_KEY=test").decode("ascii"),
                    }
                ],
            },
        }
    )

    assert result == "Codex saw file"
    assert "AgentHub attachments" in str(captured["prompt"])
    assert captured["file_bytes"] == b"OPENAI_API_KEY=test"
    assert isinstance(captured["file_path"], Path)
    assert not captured["file_path"].exists()


def test_codex_context_full_falls_back_to_compact_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
    ) -> str:
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("codex exited 1: ERROR: Codex ran out of room in the model's context window.")
        if output_file:
            Path(output_file).write_text("AGENTHUB_COMPACT_FALLBACK_OK", encoding="utf-8")
        return "AGENTHUB_COMPACT_FALLBACK_OK"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-context-full",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "继续执行",
                "handoff_context": {
                    "session_id": "codex-session",
                    "title": "旧会话",
                    "activity_summary": "之前完成了 API、worker 和部署排查",
                    "timeline": [
                        {"role": "user", "item_type": "user_message", "text": "请完整测试远程控制"},
                        {"role": "system", "item_type": "tool_call", "text": "noisy tool output"},
                        {"role": "assistant", "item_type": "assistant_message", "text": "已定位到 Codex 上下文满"},
                    ],
                },
                "controls": {"approval_mode": "never", "sandbox_mode": "read-only"},
            },
        }
    )

    assert result == "AGENTHUB_COMPACT_FALLBACK_OK"
    assert "resume" in calls[0]
    assert "resume" not in calls[1]
    assert calls[1].index("exec") < calls[1].index("--skip-git-repo-check")
    fallback_prompt = calls[1][-1]
    assert "AgentHub compact handoff" in fallback_prompt
    assert "继续执行" in fallback_prompt
    assert "之前完成了 API、worker 和部署排查" in fallback_prompt
    assert "请完整测试远程控制" in fallback_prompt
    assert "noisy tool output" not in fallback_prompt


def test_codex_model_capacity_retries_with_configured_fallback_model(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    monkeypatch.setenv("AGENTHUB_CODEX_CAPACITY_FALLBACK_MODELS", "gpt-5.4-mini,gpt-5.2")
    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("codex exited 1: ⚠ Selected model is at capacity. Please try a different model.")
        if output_file:
            Path(output_file).write_text("AGENTHUB_CODEX_CAPACITY_FALLBACK_OK", encoding="utf-8")
        return "AGENTHUB_CODEX_CAPACITY_FALLBACK_OK"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-capacity",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "继续执行",
                "controls": {"model": "gpt-5.4", "sandbox_mode": "danger-full-access", "approval_mode": "never"},
            },
        }
    )

    assert result == "AGENTHUB_CODEX_CAPACITY_FALLBACK_OK"
    assert calls[0][calls[0].index("--model") + 1] == "gpt-5.4"
    assert calls[1][calls[1].index("--model") + 1] == "gpt-5.4-mini"
    assert calls[1].count("--model") == 1


def test_codex_model_capacity_retries_without_model_when_no_fallback_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    monkeypatch.delenv("AGENTHUB_CODEX_CAPACITY_FALLBACK_MODELS", raising=False)
    monkeypatch.delenv("AGENTHUB_CODEX_MODELS", raising=False)
    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("codex exited 1: Selected model is at capacity. Please try a different model.")
        if output_file:
            Path(output_file).write_text("AGENTHUB_CODEX_DEFAULT_MODEL_FALLBACK_OK", encoding="utf-8")
        return "AGENTHUB_CODEX_DEFAULT_MODEL_FALLBACK_OK"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-capacity-default",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "继续执行", "controls": {"model": "gpt-5.4"}},
        }
    )

    assert result == "AGENTHUB_CODEX_DEFAULT_MODEL_FALLBACK_OK"
    assert "--model" in calls[0]
    assert "--model" not in calls[1]


def test_codex_native_default_capacity_falls_back_to_cli_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run_codex_turn(*args: object, **kwargs: object) -> str:
        raise RuntimeError("codex app-server error: {'message': 'Selected model is at capacity. Please try a different model.'}")

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        calls.append(args)
        return "native capacity cli fallback"

    monkeypatch.setattr(executor, "run_codex_turn", fake_run_codex_turn, raising=False)
    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-native-capacity",
            "kind": "session_input",
            "backend": "codex",
            "target_session_id": "codex-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "继续执行",
                "reply_mode": "direct",
                "native_turn_mode": "default",
                "controls": {"model": "gpt-5.4"},
            },
        },
        client=object(),
        worker_id="win-main",
    )

    assert result == "native capacity cli fallback"
    assert calls[0][-2:] == ["codex-session", "继续执行"]


def test_backend_failure_includes_combined_cli_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")

    monkeypatch.setattr(
        executor.subprocess,
        "Popen",
        fake_popen_factory(stderr="ERROR: Codex ran out of room in the model's context window.", returncode=1),
    )

    with pytest.raises(RuntimeError) as exc_info:
        executor._run_backend_command(["codex", "exec", "resume", "session-id", "继续"], "E:/Work", 30)

    message = str(exc_info.value)
    assert "codex exited 1" in message
    assert "上下文已满" in message
    assert "ran out of room" in message


def test_backend_auth_error_is_reported_even_when_cli_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/Users/holdo/AppData/Roaming/npm/{name}.cmd")
    monkeypatch.setattr(
        executor.subprocess,
        "Popen",
        fake_popen_factory(stdout="Error: invalid x-api-key", returncode=0),
    )

    with pytest.raises(RuntimeError) as exc_info:
        executor._run_backend_command(["opencode", "run", "hello"], "E:/Work", 30)

    message = str(exc_info.value)
    assert "opencode exited 0" in message
    assert "invalid x-api-key" in message


def test_session_start_builds_non_interactive_backend_commands() -> None:
    codex = build_session_start_command(
        {
            "kind": "session_start",
            "backend": "codex",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "新建会话",
                "controls": {"model": "gpt-5.4", "sandbox_mode": "danger-full-access", "approval_mode": "never"},
            },
        },
        output_file="C:/Temp/codex-last.txt",
    )
    assert codex[:3] == ["codex", "-C", "E:/work/AgentHub"]
    assert codex.index("--model") < codex.index("exec")
    assert codex.index("--sandbox") < codex.index("exec")
    assert codex.index("--ask-for-approval") < codex.index("exec")
    assert "resume" not in codex
    assert codex[codex.index("exec") + 1 : -1] == [
        "--skip-git-repo-check",
        "--output-last-message",
        "C:/Temp/codex-last.txt",
    ]
    assert codex[-1] == "新建会话"

    claude = build_session_start_command(
        {
            "kind": "session_start",
            "backend": "claude",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "新建 Claude", "controls": {"model": "sonnet", "permission_mode": "plan"}},
        }
    )
    assert claude == ["claude", "-p", "--model", "sonnet", "--permission-mode", "plan", "新建 Claude"]

    kimi = build_session_start_command(
        {
            "kind": "session_start",
            "backend": "kimi",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "新建 Kimi", "controls": {"thinking": True, "yolo": True}},
        }
    )
    assert kimi[:4] == ["kimi", "--quiet", "--work-dir", "E:/work/AgentHub"]
    assert "--thinking" in kimi
    assert "--yolo" in kimi
    assert kimi[-2:] == ["-p", "新建 Kimi"]

    opencode = build_session_start_command(
        {
            "kind": "session_start",
            "backend": "opencode",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "新建 OpenCode",
                "controls": {"model": "openai/gpt-5", "agent": "build", "yolo": True},
            },
        }
    )
    assert opencode[:4] == ["opencode", "run", "--dir", "E:/work/AgentHub"]
    assert "--model" in opencode
    assert "--agent" in opencode
    assert "--dangerously-skip-permissions" in opencode
    assert opencode[-1] == "新建 OpenCode"


def test_opencode_session_start_uses_worker_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTHUB_OPENCODE_MODEL", "opencode/deepseek-v4-flash-free")

    opencode = build_session_start_command(
        {
            "kind": "session_start",
            "backend": "opencode",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "新建 OpenCode", "controls": {"yolo": True}},
        }
    )

    assert opencode[:4] == ["opencode", "run", "--dir", "E:/work/AgentHub"]
    assert opencode[opencode.index("--model") + 1] == "opencode/deepseek-v4-flash-free"
    assert "--dangerously-skip-permissions" in opencode
    assert opencode[-1] == "新建 OpenCode"


def test_session_fork_dry_run_uses_bounded_handoff_prompt() -> None:
    result = execute_job(
        {
            "job_id": "job-fork",
            "kind": "session_fork",
            "backend": "codex",
            "target_session_id": "source-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "继续做新建 session",
                "dry_run": True,
                "handoff_context": {
                    "session_id": "source-session",
                    "title": "AgentHub UI",
                    "workspace_root": "E:/work/AgentHub",
                    "activity_summary": "已经修过移动端回复区",
                    "timeline": [
                        {"role": "user", "item_type": "user_message", "text": "先改 UI"},
                        {"role": "assistant", "item_type": "assistant_message", "text": "回复区已经上移"},
                    ],
                },
            },
        }
    )

    assert result.startswith("dry_run:")
    assert "AgentHub fork handoff" in result
    assert "source-session" in result
    assert "继续做新建 session" in result
    assert "回复区已经上移" in result


def test_session_fork_dry_run_does_not_scan_local_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_discovery(_roots: list[Path]) -> list[dict[str, object]]:
        raise AssertionError("dry-run session forks should not scan local session stores")

    monkeypatch.setattr(executor, "_discover_local_sessions", fail_discovery)

    result = execute_job(
        {
            "job_id": "job-fork",
            "kind": "session_fork",
            "backend": "codex",
            "target_session_id": "source-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "继续做新建 session", "dry_run": True},
        }
    )

    assert result.startswith("dry_run:")


def test_session_btw_dry_run_uses_one_shot_handoff_without_resuming_source() -> None:
    result = execute_job(
        {
            "job_id": "job-btw",
            "kind": "session_btw",
            "backend": "codex",
            "target_session_id": "source-session",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "quickly compare two storage options",
                "dry_run": True,
                "handoff_context": {
                    "session_id": "source-session",
                    "title": "AgentHub mainline",
                    "workspace_root": "E:/work/AgentHub",
                    "project_name": "AgentHub",
                    "activity_summary": "main session is still running",
                    "timeline": [
                        {"role": "user", "item_type": "user_message", "text": "build the interaction bus"},
                        {"role": "assistant", "item_type": "assistant_message", "text": "implemented plan choices"},
                    ],
                },
                "controls": {"sandbox_mode": "read-only", "approval_mode": "never"},
            },
        }
    )

    assert result.startswith("dry_run:")
    assert "AgentHub BTW side question" in result
    assert "Do not resume or mutate the source runtime session" in result
    assert "source-session" in result
    assert "implemented plan choices" in result
    assert "quickly compare two storage options" in result
    assert " exec resume " not in result


def test_claude_session_btw_can_use_tmux_interactive_bridge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fixture = [
        [],
        [
            {
                "session_id": "claude-btw-sidecar",
                "backend": "claude",
                "worker_id": "",
                "workspace_root": "/srv/work",
                "project_name": "srv",
                "runtime_session_ref": str(tmp_path / "claude-btw-sidecar.jsonl"),
                "last_activity_at": "2026-01-02T00:00:00",
                "runtime_metadata": {
                    "messages": [
                        {"role": "user", "text": "AgentHub BTW side question"},
                    ]
                },
                "status": "running",
            }
        ],
        [
            {
                "session_id": "claude-btw-sidecar",
                "backend": "claude",
                "worker_id": "",
                "workspace_root": "/srv/work",
                "project_name": "srv",
                "runtime_session_ref": str(tmp_path / "claude-btw-sidecar.jsonl"),
                "last_activity_at": "2026-01-02T00:00:01",
                "runtime_metadata": {
                    "messages": [
                        {"role": "user", "text": "AgentHub BTW side question"},
                        {"role": "assistant", "text": "先按 namespace/environment 隔离 secrets。"},
                    ]
                },
                "status": "running",
            }
        ],
        [
            {
                "session_id": "claude-btw-sidecar",
                "backend": "claude",
                "worker_id": "",
                "workspace_root": "/srv/work",
                "project_name": "srv",
                "runtime_session_ref": str(tmp_path / "claude-btw-sidecar.jsonl"),
                "last_activity_at": "2026-01-02T00:00:02",
                "runtime_metadata": {
                    "messages": [
                        {"role": "user", "text": "AgentHub BTW side question"},
                        {"role": "assistant", "text": "先按 namespace/environment 隔离 secrets。"},
                    ]
                },
                "status": "ready",
            }
        ],
    ]
    captured: dict[str, object] = {}
    sidecar_file = tmp_path / "claude-btw-sidecar.jsonl"
    sidecar_file.write_text("temp", encoding="utf-8")

    monkeypatch.setenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE", "tmux")
    monkeypatch.setattr(executor, "_supports_tmux_interactive_bridge", lambda: True)
    monkeypatch.setattr(executor, "_supports_psmux_interactive_bridge", lambda: False)
    monkeypatch.setattr(executor, "_discover_local_sessions", lambda roots: fixture.pop(0) if fixture else [])
    monkeypatch.setattr(executor.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(executor, "_start_interactive_command_session", lambda *args, **kwargs: None)

    def fake_paste_prompt_into_bridge(*, session_name: str, prompt: str, cwd: str, env: dict[str, str] | None, bridge_mode: str) -> None:
        captured["prompt"] = prompt
        captured["session_name"] = session_name
        captured["bridge_mode"] = bridge_mode

    monkeypatch.setattr(executor, "_paste_prompt_into_interactive_bridge", fake_paste_prompt_into_bridge)
    monkeypatch.setattr(executor, "_run_control_command", lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout="", stderr=""))

    result = execute_job(
        {
            "job_id": "job-claude-btw",
            "kind": "session_btw",
            "backend": "claude",
            "target_session_id": "source-session",
            "workspace_root": "/srv/work",
            "payload": {
                "prompt": "顺便分析一下 Secrets 应该怎么接入",
                "handoff_context": {
                    "session_id": "source-session",
                    "title": "Source Claude",
                    "workspace_root": "/srv/work",
                    "project_name": "srv",
                    "activity_summary": "主线正在继续跑",
                    "timeline": [
                        {"role": "user", "item_type": "user_message", "text": "先把主线跑通"},
                        {"role": "assistant", "item_type": "assistant_message", "text": "主线已经跑通一半"},
                    ],
                },
            },
        }
    )

    assert result == "先按 namespace/environment 隔离 secrets。"
    assert "AgentHub BTW side question" in str(captured["prompt"])
    assert "Do not resume or mutate the source runtime session" in str(captured["prompt"])
    assert captured["bridge_mode"] == "tmux"
    assert not sidecar_file.exists()


def test_session_input_resolves_secret_refs_into_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeClient:
        def resolve_secrets(self, refs: list[str], *, environment: str, namespace: str, job_id: str) -> dict[str, str]:
            captured["secret_request"] = {"refs": refs, "environment": environment, "namespace": namespace, "job_id": job_id}
            return {"OPENAI_API_KEY": "sk-test", "KIMI_API_KEY": "kimi-test"}

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        captured["args"] = args
        captured["env"] = env
        return "ok"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-secret-input",
            "kind": "session_input",
            "target_session_id": "sess-secret",
            "backend": "kimi",
            "workspace_root": "E:/work/AgentHub",
            "payload": {
                "prompt": "use configured api",
                "controls": {
                    "secret_refs": ["OPENAI_API_KEY", "KIMI_API_KEY"],
                    "secret_environment": "test",
                    "secret_namespace": "agenthub",
                },
            },
        },
        client=FakeClient(),
    )

    assert result == "ok"
    assert captured["secret_request"] == {
        "refs": ["OPENAI_API_KEY", "KIMI_API_KEY"],
        "environment": "test",
        "namespace": "agenthub",
        "job_id": "job-secret-input",
    }
    assert captured["env"] == {"OPENAI_API_KEY": "sk-test", "KIMI_API_KEY": "kimi-test"}


def test_claude_session_input_clears_inherited_anthropic_api_key_when_no_secret_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        captured["args"] = args
        captured["env"] = env
        return "ok"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-bad-inherited")

    result = execute_job(
        {
            "job_id": "job-claude-subscription",
            "kind": "session_input",
            "target_session_id": "sess-claude-subscription",
            "backend": "claude",
            "workspace_root": "E:/work",
            "payload": {"prompt": "say hi"},
        }
    )

    assert result == "ok"
    assert captured["env"] == {"ANTHROPIC_API_KEY": ""}


def test_claude_session_input_uses_runtime_ref_bucket_as_workspace_root(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        captured["args"] = args
        captured["cwd"] = cwd
        return "ok"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-claude-runtime-ref",
            "kind": "session_input",
            "target_session_id": "05c07e97-bb7a-44a2-9849-98fb2d831bed",
            "backend": "claude",
            "workspace_root": "E:/work/开创力/课程创建Agent/.worktrees/courseagent-v2-foundation",
            "payload": {
                "prompt": "continue",
                "runtime_session_ref": r"C:\Users\holdo\.claude\projects\E--work\05c07e97-bb7a-44a2-9849-98fb2d831bed.jsonl",
            },
        }
    )

    assert result == "ok"
    assert captured["cwd"] == "E:/work"


def test_claude_session_input_preserves_explicit_anthropic_api_key_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeClient:
        def resolve_secrets(self, refs: list[str], *, environment: str, namespace: str, job_id: str) -> dict[str, str]:
            return {"ANTHROPIC_API_KEY": "sk-explicit"}

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        captured["env"] = env
        return "ok"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-bad-inherited")

    result = execute_job(
        {
            "job_id": "job-claude-explicit-key",
            "kind": "session_input",
            "target_session_id": "sess-claude-explicit-key",
            "backend": "claude",
            "workspace_root": "E:/work",
            "payload": {
                "prompt": "say hi",
                "controls": {"secret_refs": ["ANTHROPIC_API_KEY"]},
            },
        },
        client=FakeClient(),
    )

    assert result == "ok"
    assert captured["env"] == {"ANTHROPIC_API_KEY": "sk-explicit"}


def test_session_start_publishes_newly_discovered_session(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[list[dict[str, object]]] = []
    calls: list[list[str]] = []

    class FakeClient:
        def publish_sessions(self, sessions: list[dict[str, object]]) -> None:
            published.append(sessions)

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/bin/{name}.cmd")
    monkeypatch.setattr(executor, "resolve_codex_executable", lambda: "C:/bin/codex.cmd")
    monkeypatch.setattr(executor, "_discover_local_sessions", lambda roots: list(executor._DISCOVERY_FIXTURE))
    executor._DISCOVERY_FIXTURE = [
        {"session_id": "old", "backend": "codex", "workspace_root": "E:/work/AgentHub", "last_activity_at": "2026-01-01T00:00:00"},
    ]

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
    ) -> str:
        calls.append(args)
        executor._DISCOVERY_FIXTURE = [
            {"session_id": "old", "backend": "codex", "workspace_root": "E:/work/AgentHub", "last_activity_at": "2026-01-01T00:00:00"},
            discovered_session(
                session_id="new-session",
                backend="codex",
                workspace_root="E:/work/AgentHub",
                project_name="AgentHub",
                runtime_session_ref="codex/new-session.jsonl",
                user_text="新建会话",
                assistant_text="created",
            ),
        ]
        if output_file:
            Path(output_file).write_text("created", encoding="utf-8")
        return "created"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-start",
            "kind": "session_start",
            "backend": "codex",
            "worker_id": "win-main",
            "workspace_root": "E:/work/AgentHub",
            "payload": {"prompt": "新建会话", "project_name": "AgentHub", "namespace": "default", "title": "新会话"},
        },
        client=FakeClient(),
        worker_id="win-main",
    )

    assert "created_session_id=new-session" in result
    assert published[0][0]["session_id"] == "new-session"
    assert published[0][0]["worker_id"] == "win-main"
    assert published[0][0]["runtime_metadata"]["created_by_job_id"] == "job-start"
    assert calls[0][:3] == ["codex", "-C", "E:/work/AgentHub"]


def test_task_session_start_materializes_workspace_and_prefers_report(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    task_id = "tsk_0123456789abcdef0123456789abcdef"
    task_directory = tmp_path / ".agenthub" / "tasks" / task_id
    captured: dict[str, object] = {}
    fixture: list[dict[str, object]] = []

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/bin/{name}.cmd")
    monkeypatch.setattr(executor, "resolve_codex_executable", lambda: "C:/bin/codex.cmd")
    monkeypatch.setattr(executor, "_discover_local_sessions", lambda roots: list(fixture))

    def fake_run_backend_command(
        args: list[str],
        cwd: str,
        timeout_seconds: int,
        *,
        output_file: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        captured["prompt"] = args[-1]
        captured["cwd"] = cwd
        assert (task_directory / "task.md").exists()
        assert (task_directory / "agenthub.task.json").exists()
        assert (task_directory / "status.md").exists()
        (task_directory / "report.md").write_text(
            "# Worker report\n\nUsed the task workspace contract.",
            encoding="utf-8",
        )
        fixture.append(
            discovered_session(
                session_id="task-session",
                backend="codex",
                workspace_root=str(tmp_path),
                project_name=tmp_path.name,
                runtime_session_ref="codex/task-session.jsonl",
                user_text="execute task",
                assistant_text="assistant final fallback",
            )
        )
        if output_file:
            Path(output_file).write_text("assistant final fallback", encoding="utf-8")
        return "assistant final fallback"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)

    result = execute_job(
        {
            "job_id": "job-task-start",
            "kind": "session_start",
            "backend": "codex",
            "worker_id": "win-main",
            "workspace_root": str(tmp_path),
            "payload": {
                "task_id": task_id,
                "prompt": "execute task",
                "controls": {
                    "sandbox_mode": "workspace-write",
                    "approval_mode": "on-request",
                    "yolo": False,
                },
                "task_workspace": {
                    "schema_version": 1,
                    "task_id": task_id,
                    "relative_path": f".agenthub/tasks/{task_id}",
                    "title": "Worker task",
                    "brief_markdown": "Use the task workspace.",
                    "success_criteria_markdown": "- report.md exists",
                    "template_key": "implement_feature",
                    "authority_preset": "feature",
                    "relevant_paths": ["workers/shared"],
                    "attempt_number": 1,
                    "review_note": "",
                    "authority": {
                        "read_paths": ["workers/shared"],
                        "write_paths": ["workers/shared"],
                        "runtime_controls": {
                            "sandbox_mode": "workspace-write",
                            "approval_mode": "on-request",
                            "yolo": False,
                        },
                        "enforcement": {
                            "runtime_controls": "mapped",
                            "command_level": "declared_only",
                        },
                    },
                },
            },
        },
        worker_id="win-main",
    )

    assert captured["cwd"] == str(tmp_path)
    assert ".agenthub/tasks/" in str(captured["prompt"])
    assert "write the final delivery to report.md" in str(captured["prompt"])
    assert result == "created_session_id=task-session\n# Worker report\n\nUsed the task workspace contract."


@pytest.mark.parametrize(
    ("mode", "sandbox_mode"),
    [
        ("isolated_write", "workspace-write"),
        ("independent_review", "read-only"),
    ],
)
def test_work_attempt_session_start_uses_isolated_git_workspace_and_safe_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
    sandbox_mode: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init"], cwd=source, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "worker@example.test"],
        cwd=source,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "AgentHub Worker"],
        cwd=source,
        check=True,
    )
    (source / "README.md").write_text("baseline\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=source, check=True)
    subprocess.run(
        ["git", "commit", "-m", "baseline"], cwd=source, check=True,
        capture_output=True,
    )
    base_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source, check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    fixture: list[dict[str, object]] = []
    captured: dict[str, object] = {}
    published: list[list[dict[str, object]]] = []

    class FakeClient:
        def publish_sessions(self, sessions: list[dict[str, object]]) -> None:
            published.append(sessions)

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/bin/{name}.cmd")
    monkeypatch.setattr(executor, "resolve_codex_executable", lambda: "C:/bin/codex.cmd")
    monkeypatch.setattr(executor, "_discover_local_sessions", lambda roots: list(fixture))

    def fake_run_backend_command(
        args: list[str], cwd: str, timeout_seconds: int, *,
        output_file: str | None = None, env: dict[str, str] | None = None,
    ) -> str:
        captured["args"] = args
        captured["cwd"] = cwd
        task_directory = Path(cwd) / ".agenthub" / "tasks" / "tsk_0123456789abcdef0123456789abcdef"
        captured["task_metadata"] = json.loads(
            (task_directory / "agenthub.task.json").read_text(encoding="utf-8")
        )
        (task_directory / "report.md").write_text("isolated report", encoding="utf-8")
        fixture.append(
            discovered_session(
                session_id=f"attempt-{mode}", backend="codex",
                workspace_root=cwd, project_name=Path(cwd).name,
                runtime_session_ref=f"codex/attempt-{mode}.jsonl",
                user_text="execute", assistant_text="done",
            )
        )
        if output_file:
            Path(output_file).write_text("done", encoding="utf-8")
        return "done"

    monkeypatch.setattr(executor, "_run_backend_command", fake_run_backend_command)
    result = execute_job(
        {
            "job_id": f"job-{mode}",
            "kind": "session_start",
            "backend": "codex",
            "worker_id": "win-main",
            "workspace_root": str(source),
            "payload": {
                "task_id": "tsk_0123456789abcdef0123456789abcdef",
                "prompt": "execute",
                "controls": {
                    "sandbox_mode": "danger-full-access",
                    "yolo": True,
                    "approval_mode": "never",
                    "permission_mode": "bypassPermissions",
                    "extra_workspace_dirs": [str(tmp_path / "outside")],
                },
                "attempt_workspace": {
                    "schema": "work-attempt-workspace.v1",
                    "execution_link_id": f"wel-{mode}",
                    "base_commit": base_commit,
                    "mode": mode,
                },
                "task_workspace": {
                    "task_id": "tsk_0123456789abcdef0123456789abcdef",
                    "template_key": "code_review" if mode == "independent_review" else "implement_feature",
                    "authority_preset": "review_only" if mode == "independent_review" else "feature",
                    "attempt_number": 1,
                },
            },
        },
        client=FakeClient(),
        worker_id="win-main",
        registered_workspace_roots=(tmp_path,),
        attempt_materialization_root=tmp_path / "attempts",
    )

    effective_root = Path(str(captured["cwd"]))
    assert effective_root != source
    assert effective_root.parent == tmp_path / "attempts"
    assert subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=effective_root, check=True,
        capture_output=True, text=True,
    ).stdout.strip() == base_commit
    args = captured["args"]
    assert isinstance(args, list)
    assert args[args.index("--sandbox") + 1] == sandbox_mode
    assert "--dangerously-bypass-approvals-and-sandbox" not in args
    assert "--ask-for-approval" not in args
    task_controls = captured["task_metadata"]["authority"]["runtime_controls"]
    assert "extra_workspace_dirs" not in task_controls
    assert "permission_mode" not in task_controls
    assert (source / "README.md").read_text(encoding="utf-8") == "baseline\n"
    assert published[0][0]["project_name"] == "source"
    assert published[0][0]["runtime_metadata"]["work_execution_link_id"] == f"wel-{mode}"
    assert result.endswith("isolated report")


def test_session_start_rejects_created_session_without_assistant_output(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[list[dict[str, object]]] = []

    class FakeClient:
        def publish_sessions(self, sessions: list[dict[str, object]]) -> None:
            published.append(sessions)

    created = discovered_session(
        session_id="new-user-only-session",
        backend="codex",
        workspace_root="E:/work/AgentHub",
        project_name="AgentHub",
        runtime_session_ref="codex/new-user-only-session.jsonl",
        user_text="AgentHub smoke",
    )

    monkeypatch.setattr(executor.shutil, "which", lambda name: f"C:/bin/{name}.cmd")
    monkeypatch.setattr(executor, "resolve_codex_executable", lambda: "C:/bin/codex.cmd")
    monkeypatch.setattr(executor, "_discover_local_sessions", lambda roots: [created])
    monkeypatch.setattr(executor, "_select_created_session", lambda before, after, backend, workspace_root: created)
    monkeypatch.setattr(executor, "_poll_session_result_text", lambda session_id, roots, timeout_seconds: (created, ""))
    monkeypatch.setattr(executor, "_run_backend_command", lambda *args, **kwargs: "created_session_id=new-user-only-session")

    with pytest.raises(RuntimeError, match="did not produce assistant output"):
        execute_job(
            {
                "job_id": "job-start-user-only",
                "kind": "session_start",
                "backend": "codex",
                "worker_id": "win-main",
                "workspace_root": "E:/work/AgentHub",
                "payload": {"prompt": "AgentHub smoke", "project_name": "AgentHub", "namespace": "default", "title": "Smoke"},
            },
            client=FakeClient(),
            worker_id="win-main",
        )

    assert published == []


def test_backend_auth_error_detects_unsupported_region_refresh_failure() -> None:
    assert executor._looks_like_backend_auth_error(
        "Failed to refresh token: 403 Forbidden: unsupported_country_region_territory"
    )


def test_claude_session_start_can_use_tmux_interactive_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[list[dict[str, object]]] = []
    started: list[dict[str, object]] = []
    prompts: list[str] = []
    claude_created = discovered_session(
        session_id="claude-new-session",
        backend="claude",
        workspace_root="/srv/work",
        project_name="srv",
        runtime_session_ref="/root/.claude/projects/srv--work/claude-new-session.jsonl",
        user_text="新建 Claude 会话",
        assistant_text="Claude 会话已创建",
    )
    fixture = [[], [claude_created], [claude_created], [claude_created]]

    class FakeClient:
        def publish_sessions(self, sessions: list[dict[str, object]]) -> None:
            published.append(sessions)

    monkeypatch.setenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE", "tmux")
    monkeypatch.setattr(executor, "_supports_tmux_interactive_bridge", lambda: True)
    monkeypatch.setattr(executor, "_supports_psmux_interactive_bridge", lambda: False)
    monkeypatch.setattr(executor, "_discover_local_sessions", lambda roots: fixture.pop(0) if fixture else [])

    def fake_start_interactive_command_session(
        session_name: str,
        command_args: list[str],
        cwd: str,
        env: dict[str, str] | None,
        bridge_mode: str,
    ) -> None:
        started.append({"session_name": session_name, "command_args": command_args, "cwd": cwd, "env": env, "bridge_mode": bridge_mode})

    def fake_paste_prompt_into_bridge(*, session_name: str, prompt: str, cwd: str, env: dict[str, str] | None, bridge_mode: str) -> None:
        prompts.append(prompt)
        started.append({"prompt_bridge_mode": bridge_mode})

    monkeypatch.setattr(executor, "_start_interactive_command_session", fake_start_interactive_command_session)
    monkeypatch.setattr(executor, "_paste_prompt_into_interactive_bridge", fake_paste_prompt_into_bridge)
    monkeypatch.setattr(executor.time, "sleep", lambda _seconds: None)

    result = execute_job(
        {
            "job_id": "job-claude-start",
            "kind": "session_start",
            "backend": "claude",
            "worker_id": "linux-main",
            "workspace_root": "/srv/work",
            "payload": {
                "prompt": "新建 Claude 会话",
                "project_name": "srv",
                "namespace": "default",
                "title": "Claude 新会话",
                "controls": {"model": "sonnet", "permission_mode": "plan"},
            },
        },
        client=FakeClient(),
        worker_id="linux-main",
    )

    assert "created_session_id=claude-new-session" in result
    assert published[0][0]["session_id"] == "claude-new-session"
    assert published[0][0]["worker_id"] == "linux-main"
    assert published[0][0]["runtime_metadata"]["created_by_job_id"] == "job-claude-start"
    assert started[0]["command_args"] == ["claude", "--model", "sonnet", "--permission-mode", "plan"]
    assert started[0]["cwd"] == "/srv/work"
    assert started[0]["bridge_mode"] == "tmux"
    assert prompts == ["新建 Claude 会话"]


def test_claude_session_fork_can_use_tmux_interactive_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    fork_created = discovered_session(
        session_id="claude-fork-session",
        backend="claude",
        workspace_root="/srv/work",
        project_name="srv",
        runtime_session_ref="/root/.claude/projects/srv--work/claude-fork-session.jsonl",
        user_text="继续推进修复",
        assistant_text="fork 会话已创建",
    )
    fixture = [[], [fork_created], [fork_created], [fork_created]]
    prompts: list[str] = []

    monkeypatch.setenv("AGENTHUB_CLAUDE_INTERACTIVE_BRIDGE", "tmux")
    monkeypatch.setattr(executor, "_supports_tmux_interactive_bridge", lambda: True)
    monkeypatch.setattr(executor, "_supports_psmux_interactive_bridge", lambda: False)
    monkeypatch.setattr(executor, "_discover_local_sessions", lambda roots: fixture.pop(0) if fixture else [])
    monkeypatch.setattr(executor, "_start_interactive_command_session", lambda *args, **kwargs: None)
    monkeypatch.setattr(executor, "_paste_prompt_into_interactive_bridge", lambda **kwargs: None)
    monkeypatch.setattr(executor.time, "sleep", lambda _seconds: None)

    captured_prompt: dict[str, str] = {}

    def capture_prompt(*, session_name: str, prompt: str, cwd: str, env: dict[str, str] | None, bridge_mode: str) -> None:
        captured_prompt["value"] = prompt
        captured_prompt["bridge_mode"] = bridge_mode

    monkeypatch.setattr(executor, "_paste_prompt_into_interactive_bridge", capture_prompt)

    result = execute_job(
        {
            "job_id": "job-claude-fork",
            "kind": "session_fork",
            "backend": "claude",
            "worker_id": "linux-main",
            "target_session_id": "source-session",
            "workspace_root": "/srv/work",
            "payload": {
                "prompt": "继续推进修复",
                "handoff_context": {
                    "session_id": "source-session",
                    "title": "Source Claude",
                    "workspace_root": "/srv/work",
                    "project_name": "srv",
                    "activity_summary": "已经定位到 claude -p 风险",
                    "timeline": [
                        {"role": "user", "item_type": "user_message", "text": "换一种非官方实现"},
                        {"role": "assistant", "item_type": "assistant_message", "text": "准备用交互桥实现"},
                    ],
                },
            },
        },
        client=None,
        worker_id="linux-main",
    )

    assert "created_session_id=claude-fork-session" in result
    assert "AgentHub fork handoff" in captured_prompt["value"]
    assert "source-session" in captured_prompt["value"]
    assert "继续推进修复" in captured_prompt["value"]
    assert captured_prompt["bridge_mode"] == "tmux"


def test_session_start_matches_windows_workspace_case_insensitively() -> None:
    created = executor._select_created_session(
        before=[
            {
                "session_id": "old",
                "backend": "opencode",
                "workspace_root": "E:/Work/AgentHub",
                "last_activity_at": "2026-01-01T00:00:00",
            }
        ],
        after=[
            {
                "session_id": "old",
                "backend": "opencode",
                "workspace_root": "E:/Work/AgentHub",
                "last_activity_at": "2026-01-01T00:00:00",
            },
            {
                "session_id": "new",
                "backend": "opencode",
                "workspace_root": "E:/Work/AgentHub",
                "last_activity_at": "2026-01-02T00:00:00",
            },
        ],
        backend="opencode",
        workspace_root="E:/work/AgentHub",
    )

    assert created is not None
    assert created["session_id"] == "new"


def test_provider_auth_jobs_are_whitelisted_and_non_blocking() -> None:
    login_result = execute_job({"job_id": "job-login", "kind": "provider_login", "backend": "claude", "payload": {"backend": "claude"}})
    assert "请在 worker 本机运行" in login_result
    assert "claude auth login" in login_result

    logout_result = execute_job(
        {"job_id": "job-logout", "kind": "provider_logout", "backend": "kimi", "payload": {"backend": "kimi", "dry_run": True}}
    )
    assert logout_result.startswith("dry_run:")
    assert "kimi logout" in logout_result

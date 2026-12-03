from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agenthub_worker import assistant_inference as inference
from agenthub_worker import executor as worker_executor
from agenthub_worker.adapters import plugins as adapter_plugins
from agenthub_worker.adapters.registry import (
    IncrementalCliStreamParser,
    ThrottledProgressReporter,
    is_stream_json_executable,
    parse_cli_json_output,
    upgrade_command_for_streaming,
)
from agenthub_worker.runtime import WorkerRuntime
from agenthub_worker.strict_process import WorkExecutionCancelled


def _create_cc_switch_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE providers (
                id TEXT PRIMARY KEY,
                name TEXT,
                app_type TEXT,
                settings_config TEXT,
                website_url TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO providers (id, name, app_type, settings_config, website_url) VALUES (?, ?, ?, ?, ?)",
            (
                "openrouter-pro",
                "OpenRouter Pro",
                "claude",
                json.dumps(
                    {
                        "env": {
                            "ANTHROPIC_BASE_URL": "https://gateway.example.test/anthropic",
                            "ANTHROPIC_AUTH_TOKEN": "test-cc-claude-token-placeholder",
                            "ANTHROPIC_MODEL": "anthropic/claude-sonnet-4",
                        }
                    }
                ),
                "https://gateway.example.test",
            ),
        )
        conn.execute(
            "INSERT INTO providers (id, name, app_type, settings_config, website_url) VALUES (?, ?, ?, ?, ?)",
            (
                "proxy-flash",
                "Proxy Flash",
                "gemini",
                json.dumps(
                    {
                        "env": {
                            "GOOGLE_GEMINI_BASE_URL": "https://gemini-proxy.example.test/v1beta",
                            "GEMINI_API_KEY": "test-cc-gemini-key-placeholder",
                            "GEMINI_MODEL": "gemini-2.5-flash",
                        }
                    }
                ),
                "https://gemini-proxy.example.test",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_upgrade_command_for_streaming_handles_all_stream_json_clis() -> None:
    for exe in ("agy", "grok", "gemini", "qwen", "pi", "claude", "workbuddy", "codebuddy"):
        assert is_stream_json_executable(exe) is True
    assert is_stream_json_executable("codex") is False
    assert is_stream_json_executable("aider") is False

    assert upgrade_command_for_streaming(["agy", "chat", "--output-format", "json", "hello"]) == [
        "agy",
        "chat",
        "--output-format",
        "stream-json",
        "hello",
    ]
    grok_cmd = upgrade_command_for_streaming(["grok", "-p", "hello", "--output-format", "json"])
    assert grok_cmd == [
        "grok",
        "-p",
        "hello",
        "--output-format",
        "streaming-messages-json",
        "--include-partial-messages",
    ]

    assert upgrade_command_for_streaming(["gemini", "-o", "json", "-p", "hello"]) == [
        "gemini",
        "-o",
        "stream-json",
        "-p",
        "hello",
    ]
    assert upgrade_command_for_streaming(["qwen", "--output-format", "json", "-p", "hello"]) == [
        "qwen",
        "--output-format",
        "stream-json",
        "-p",
        "hello",
    ]
    # Pi already emits NDJSON in `--mode json`
    assert upgrade_command_for_streaming(["pi", "--mode", "json", "-p", "hello"]) == [
        "pi",
        "--mode",
        "json",
        "-p",
        "hello",
    ]
    claude_cmd = upgrade_command_for_streaming(["claude", "-p", "hello"])
    assert "--output-format" in claude_cmd
    assert claude_cmd[claude_cmd.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in claude_cmd

    wb_cmd = upgrade_command_for_streaming(["workbuddy", "-p", "--output-format", "json", "hello"])
    assert wb_cmd == ["workbuddy", "-p", "--output-format", "stream-json", "hello"]

    cb_cmd = upgrade_command_for_streaming(["codebuddy", "-p", "hello"])
    assert "--output-format" in cb_cmd
    assert cb_cmd[cb_cmd.index("--output-format") + 1] == "stream-json"


def test_incremental_stream_parser_and_throttled_reporter_coalesce_and_flush_on_tool_boundary() -> None:
    now_box = [10.0]
    emitted: list[tuple[float, dict[str, Any]]] = []
    reporter = ThrottledProgressReporter(
        lambda ev: emitted.append((now_box[0], dict(ev))),
        min_interval_seconds=0.25,
        clock=lambda: now_box[0],
    )
    parser = IncrementalCliStreamParser()

    # 1. First Claude stream_event delta emits immediately at t=10.00
    for ev in parser.feed_line(
        json.dumps(
            {
                "type": "stream_event",
                "session_id": "sess-stream-1",
                "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}},
            }
        )
    ):
        reporter.emit(ev)
    assert len(emitted) == 1
    assert emitted[0][1]["text"] == "Hel"

    # 2. Rapid deltas within <0.25s are buffered, not spammed
    now_box[0] = 10.05
    for ev in parser.feed_line(
        json.dumps(
            {
                "type": "stream_event",
                "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "lo "}},
            }
        )
    ):
        reporter.emit(ev)
    now_box[0] = 10.12
    for ev in parser.feed_line(
        json.dumps(
            {
                "type": "stream_event",
                "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "world"}},
            }
        )
    ):
        reporter.emit(ev)
    assert len(emitted) == 1

    # 3. Tool boundary at t=10.15 immediately flushes pending assistant delta AND emits tool_call!
    now_box[0] = 10.15
    for ev in parser.feed_line(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "README.md"}}
                    ],
                },
            }
        )
    ):
        reporter.emit(ev)
    assert len(emitted) == 3
    assert emitted[1][1]["item_type"] == "assistant_message"
    assert emitted[1][1]["text"] == "Hello world"
    assert emitted[2][1]["item_type"] == "tool_call"
    assert emitted[2][1]["tool_name"] == "Read"

    # 4. Final result snapshot replaces cleanly without duplicating delta text
    now_box[0] = 10.50
    for ev in parser.feed_line(json.dumps({"type": "result", "result": "Hello world — summary complete."})):
        reporter.emit(ev)
    reporter.flush()
    assert parser.final_text() == "Hello world — summary complete."
    assert emitted[-1][1]["text"] == "Hello world — summary complete."

    # Verify Gemini delta NDJSON works in both IncrementalCliStreamParser and parse_cli_json_output
    gemini_ndjson = "\n".join(
        [
            json.dumps({"type": "init", "session_id": "gem-1"}),
            json.dumps({"type": "message", "role": "user", "content": "hi"}),
            json.dumps({"type": "message", "role": "assistant", "content": "Part A ", "delta": True}),
            json.dumps({"type": "tool_use", "tool_name": "grep", "tool_id": "call-9", "parameters": {"q": "foo"}}),
            json.dumps({"type": "message", "role": "assistant", "content": "Part B", "delta": True}),
            json.dumps({"type": "result", "status": "success"}),
        ]
    )
    gem_parser = IncrementalCliStreamParser()
    gem_events: list[dict[str, Any]] = []
    for line in gemini_ndjson.splitlines():
        gem_events.extend(gem_parser.feed_line(line))
    assert gem_parser.session_id == "gem-1"
    assert gem_parser.final_text() == "Part A Part B"
    assert [e["item_type"] for e in gem_events] == ["assistant_message", "tool_call", "assistant_message"]
    assert parse_cli_json_output(gemini_ndjson) == "Part A Part B"


@pytest.mark.parametrize("backend", ["agy", "grok", "gemini", "qwen", "pi", "claude", "workbuddy", "codebuddy"])
def test_multi_cli_adapters_stream_progressively_before_process_exit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend: str,
) -> None:
    cli_script = tmp_path / "fake_stream_cli.py"
    argv_dump = tmp_path / f"argv-{backend}.json"
    cli_script.write_text(
        """
import json, os, pathlib, sys, time

dump_path = os.environ.get("FAKE_ARGV_DUMP")
if dump_path:
    pathlib.Path(dump_path).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")

# Emit noisy stderr concurrently to verify background stderr reader prevents pipe deadlocks
for idx in range(20):
    sys.stderr.write(f"diagnostic line {idx}\\n")
sys.stderr.flush()

sys.stdout.write(json.dumps({"type": "delta", "delta": "Chunk-1 "}) + "\\n")
sys.stdout.flush()
time.sleep(0.35)
sys.stdout.write(json.dumps({"type": "tool_call", "id": "tc-1", "name": "search_code", "input": {"q": "router"}}) + "\\n")
sys.stdout.flush()
time.sleep(0.35)
sys.stdout.write(json.dumps({"type": "result", "result": "Chunk-1 Chunk-2 final"}) + "\\n")
sys.stdout.flush()
""",
        encoding="utf-8",
    )

    monkeypatch.setenv("FAKE_ARGV_DUMP", str(argv_dump))
    monkeypatch.setattr(
        worker_executor,
        "resolve_backend_executable",
        lambda name, which=None: [sys.executable, str(cli_script)],
    )

    arrivals: list[tuple[float, dict[str, Any]]] = []
    result = worker_executor.execute_job(
        {
            "job_id": f"job-{backend}",
            "kind": "session_input",
            "backend": backend,
            "target_session_id": "sess-123",
            "workspace_root": str(tmp_path),
            "payload": {"prompt": "run check", "controls": {"interaction_bridge": "none"}},
        },
        registered_workspace_roots=(tmp_path,),
        progress_callback=lambda ev: arrivals.append((time.monotonic(), dict(ev))),
    )
    finished_at = time.monotonic()

    assert result == "Chunk-1 Chunk-2 final"
    assert len(arrivals) >= 3
    # First chunk and tool call MUST arrive well before process exit (~0.7s total sleep)
    assert arrivals[0][0] < finished_at - 0.45
    assert any(ev["item_type"] == "tool_call" and ev["tool_name"] == "search_code" for _, ev in arrivals)

    recorded_argv = json.loads(argv_dump.read_text(encoding="utf-8"))
    if backend == "grok":
        assert "streaming-messages-json" in recorded_argv
        assert "--include-partial-messages" in recorded_argv
    elif backend == "pi":
        assert "--mode" in recorded_argv and "json" in recorded_argv
    elif backend == "claude":
        assert "stream-json" in recorded_argv and "--verbose" in recorded_argv
    else:
        assert "stream-json" in recorded_argv


def test_open_adapter_plugins_aoap_and_acp_stream_progress_and_support_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    adapters_dir = tmp_path / "adapters"
    adapters_dir.mkdir(parents=True)
    monkeypatch.setenv("AGENTHUB_ADAPTERS_DIR", str(adapters_dir))
    monkeypatch.setenv("AGENTHUB_DISCOVERY_RUNTIME_DIR", str(tmp_path / "runtime"))

    aoap_script = tmp_path / "aoap_agent.py"
    aoap_script.write_text(
        """
import json, sys, time
req = json.loads(sys.stdin.readline())
if req.get("prompt") == "hang":
    sys.stdout.write(json.dumps({"type": "delta", "text": "starting..."}) + "\\n")
    sys.stdout.flush()
    time.sleep(30)
    sys.exit(0)
sys.stdout.write(json.dumps({"type": "session", "session_id": "aoap-sid-1"}) + "\\n")
sys.stdout.write(json.dumps({"type": "delta", "text": "AOAP part 1 "}) + "\\n")
sys.stdout.flush()
time.sleep(0.35)
sys.stdout.write(json.dumps({"type": "tool_call", "id": "aoap-t1", "name": "list_files", "input": {"dir": "."}}) + "\\n")
sys.stdout.flush()
time.sleep(0.25)
sys.stdout.write(json.dumps({"type": "message", "role": "assistant", "text": "AOAP part 1 + part 2"}) + "\\n")
sys.stdout.flush()
""",
        encoding="utf-8",
    )

    acp_script = tmp_path / "acp_agent.py"
    acp_script.write_text(
        """
import json, sys, time
for raw in sys.stdin:
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}) + "\\n")
        sys.stdout.flush()
    elif method in ("session/new", "session/load"):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "acp-sid-9"}}) + "\\n")
        sys.stdout.flush()
    elif method == "session/prompt":
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "acp-sid-9", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ACP hello "}}}
        }) + "\\n")
        sys.stdout.flush()
        time.sleep(0.35)
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "acp-sid-9", "update": {"sessionUpdate": "tool_call", "toolCallId": "acp-tc-1", "title": "read_config", "rawInput": {"path": "cfg.toml"}}}
        }) + "\\n")
        sys.stdout.flush()
        time.sleep(0.25)
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "acp-sid-9", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "done"}}}
        }) + "\\n")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}) + "\\n")
        sys.stdout.flush()
        break
""",
        encoding="utf-8",
    )

    (adapters_dir / "custom-aoap.json").write_text(
        json.dumps(
            {
                "id": "custom-aoap",
                "display_name": "Custom AOAP",
                "protocol": "aoap-jsonl",
                "command": [sys.executable, str(aoap_script)],
            }
        ),
        encoding="utf-8",
    )
    (adapters_dir / "custom-acp.json").write_text(
        json.dumps(
            {
                "id": "custom-acp",
                "display_name": "Custom ACP",
                "protocol": "acp",
                "command": [sys.executable, str(acp_script)],
            }
        ),
        encoding="utf-8",
    )

    aoap_events: list[tuple[float, dict[str, Any]]] = []
    aoap_reply = worker_executor.execute_job(
        {
            "job_id": "job-aoap-1",
            "kind": "session_input",
            "backend": "custom-aoap",
            "target_session_id": "aoap-sid-1",
            "workspace_root": str(tmp_path),
            "payload": {"prompt": "hello aoap"},
        },
        registered_workspace_roots=(tmp_path,),
        progress_callback=lambda ev: aoap_events.append((time.monotonic(), dict(ev))),
    )
    aoap_done_at = time.monotonic()
    assert aoap_reply == "AOAP part 1 + part 2"
    assert aoap_events[0][0] < aoap_done_at - 0.35
    assert any(ev["item_type"] == "tool_call" and ev["tool_name"] == "list_files" for _, ev in aoap_events)

    acp_events: list[tuple[float, dict[str, Any]]] = []
    acp_reply = worker_executor.execute_job(
        {
            "job_id": "job-acp-1",
            "kind": "session_input",
            "backend": "custom-acp",
            "target_session_id": "acp-sid-9",
            "workspace_root": str(tmp_path),
            "payload": {"prompt": "hello acp"},
        },
        registered_workspace_roots=(tmp_path,),
        progress_callback=lambda ev: acp_events.append((time.monotonic(), dict(ev))),
    )
    acp_done_at = time.monotonic()
    assert acp_reply == "ACP hello done"
    assert acp_events[0][0] < acp_done_at - 0.35
    assert any(ev["item_type"] == "tool_call" and ev["tool_name"] == "read_config" for _, ev in acp_events)

    # Verify mid-stream cancellation terminates the child process promptly without hanging 30s
    cancel_event = threading.Event()

    def _trigger_cancel_on_first_chunk(_ev: dict[str, Any]) -> None:
        cancel_event.set()

    started = time.monotonic()
    with pytest.raises(WorkExecutionCancelled):
        worker_executor.execute_job(
            {
                "job_id": "job-aoap-cancel",
                "kind": "session_input",
                "backend": "custom-aoap",
                "target_session_id": "aoap-sid-1",
                "workspace_root": str(tmp_path),
                "payload": {"prompt": "hang"},
            },
            registered_workspace_roots=(tmp_path,),
            cancellation_event=cancel_event,
            progress_callback=_trigger_cancel_on_first_chunk,
        )
    assert (time.monotonic() - started) < 5.0


def test_worker_runtime_publishes_live_tool_call_events_during_streaming_job(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cli_script = tmp_path / "runtime_stream_cli.py"
    cli_script.write_text(
        """
import json, sys
sys.stdout.write(json.dumps({"type": "delta", "delta": "Checking..."}) + "\\n")
sys.stdout.write(json.dumps({"type": "tool_call", "id": "tc-live-1", "name": "run_tests", "input": {"suite": "unit"}}) + "\\n")
sys.stdout.write(json.dumps({"type": "result", "result": "All unit tests passed."}) + "\\n")
sys.stdout.flush()
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        worker_executor,
        "resolve_backend_executable",
        lambda name, which=None: [sys.executable, str(cli_script)],
    )

    published_batches: list[list[dict[str, Any]]] = []
    published_timelines: list[tuple[str, list[dict[str, Any]], bool]] = []
    completed_jobs: list[tuple[str, str]] = []

    class FakeControlClient:
        def open_runtime(
            self,
            payload: dict[str, Any],
            *,
            previous_lease_token: str | None = None,
        ) -> dict[str, Any]:
            return {
                "runtime_id": "rt-live-1",
                "generation": 1,
                "reattached": True,
                "producer_epoch": payload["producer_epoch"],
                "lease_token": "lease-tok-1",
                "lease_expires_at": "2099-01-01T00:00:00Z",
                "last_committed_seq": 0,
                "conversation_id": "conv-live-1",
            }

        def publish_runtime_events(self, payload: dict[str, Any], *, lease_token: str = "") -> dict[str, Any]:
            events = list(payload.get("events") or [])
            published_batches.append(events)
            return {
                "status": "ok",
                "acked_through": events[-1]["seq"] if events else 0,
                "lease_expires_at": "2099-01-01T00:00:00Z",
            }

        def publish_timeline(self, session_id: str, items: list[dict[str, Any]], *, replace: bool = False) -> None:
            published_timelines.append((session_id, list(items), replace))

        def complete_job(self, job_id: str, result_summary: str) -> None:
            completed_jobs.append((job_id, result_summary))

    runtime = WorkerRuntime(
        client=FakeControlClient(),
        worker_id="worker-live",
        workspace_roots=[tmp_path],
        discover_capabilities=lambda: {"gemini": True},
        discover_sessions=lambda _roots: [],
        runtime_event_state_dir=tmp_path / "rt-state",
    )
    runtime._apply_runtime_fabric_advertisement(
        {
            "enabled": True,
            "protocol_version": "1",
            "ttl_seconds": {"lease": 60},
            "supported_payload_schemas": ["timeline.item.v1", "execution.changed.v1"],
            "limits": {
                "max_events_per_batch": 50,
                "max_event_bytes": 65536,
                "max_batch_bytes": 262144,
                "max_pending_events": 1024,
                "max_pending_bytes": 4194304,
            },
        }
    )

    runtime._run_job_and_report(
        {
            "job_id": "job-live-stream",
            "kind": "session_input",
            "backend": "gemini",
            "target_session_id": "gem-sess-1",
            "workspace_root": str(tmp_path),
            "payload": {"prompt": "run unit tests"},
        }
    )

    assert completed_jobs == [("job-live-stream", "All unit tests passed.")]
    assert len(published_timelines) == 1
    assert published_timelines[0][0] == "gem-sess-1"
    assert published_timelines[0][1][0]["item_type"] == "tool_call"
    assert published_timelines[0][1][0]["tool_name"] == "run_tests"

    all_events = [ev for batch in published_batches for ev in batch]
    assert any(
        ev["event_type"] == "timeline.item" and ":assistant" in ev["payload"]["provider_item_id"]
        for ev in all_events
    )
    assert any(
        ev["event_type"] == "timeline.item" and ":tool:" in ev["payload"]["provider_item_id"]
        for ev in all_events
    )


def test_expanded_assistant_inference_commands_are_read_only_and_tool_free(tmp_path: Path) -> None:
    gemini_cmd = inference.command("gemini", "gemini", tmp_path, "gemini-2.5-pro")
    assert "--skip-trust" in gemini_cmd
    assert gemini_cmd[gemini_cmd.index("--approval-mode") + 1] == "plan"
    assert gemini_cmd[gemini_cmd.index("--allowed-mcp-server-names") + 1] == ""
    assert gemini_cmd[gemini_cmd.index("-e") + 1] == ""
    assert gemini_cmd[gemini_cmd.index("-o") + 1] == "json"
    assert gemini_cmd[gemini_cmd.index("-m") + 1] == "gemini-2.5-pro"

    qwen_cmd = inference.command("qwen", "qwen", tmp_path, "qwen3-coder-plus")
    assert "--skip-trust" not in qwen_cmd
    assert qwen_cmd[qwen_cmd.index("--approval-mode") + 1] == "plan"
    assert qwen_cmd[qwen_cmd.index("-o") + 1] == "json"
    assert qwen_cmd[qwen_cmd.index("-m") + 1] == "qwen3-coder-plus"

    for buddy in ("workbuddy", "codebuddy"):
        b_cmd = inference.command(buddy, buddy, tmp_path, "deepseek-v3")
        assert "-p" in b_cmd
        assert b_cmd[b_cmd.index("--tools") + 1] == ""
        assert "--no-session-persistence" in b_cmd
        assert b_cmd[b_cmd.index("--permission-mode") + 1] == "plan"
        assert json.loads(b_cmd[b_cmd.index("--json-schema") + 1]) == inference.OUTPUT_SCHEMA

    dsh_dir = tmp_path / "dsh-dir"
    dsh_dir.mkdir()
    inference._write_dsh_manager_patch(dsh_dir, "deepseek/deepseek-reasoner", prompt_text="SECRET_USER_CONTEXT")
    dsh_cmd = inference.command("dsh", "dsh", dsh_dir, "deepseek/deepseek-reasoner")
    assert "--profile" in dsh_cmd and "headless" in dsh_cmd
    assert "--patch" in dsh_cmd
    assert all("SECRET_USER_CONTEXT" not in arg for arg in dsh_cmd)
    patch_text = (dsh_dir / "dsh-manager-patch.yml").read_text(encoding="utf-8")
    assert 'mode: "read-only"' in patch_text
    assert "tool-bash" in patch_text and "disabled: true" in patch_text
    assert "session-persistence-jsonl" in patch_text
    assert "SECRET_USER_CONTEXT" in patch_text

    # Virtual gateway profiles use their base CLI's safe manager flags
    claude_gw_cmd = inference.command("claude:openrouter-pro", "claude", tmp_path, "anthropic/claude-sonnet-4")
    assert "--safe-mode" in claude_gw_cmd and "--no-session-persistence" in claude_gw_cmd
    gemini_gw_cmd = inference.command("gemini:proxy-flash", "gemini", tmp_path, "gemini-2.5-flash")
    assert "--skip-trust" in gemini_gw_cmd and gemini_gw_cmd[gemini_gw_cmd.index("--approval-mode") + 1] == "plan"


@pytest.mark.parametrize(
    "backend,mock_stdout",
    [
        (
            "gemini",
            json.dumps(
                {
                    "response": "```json\n{\"content\": \"gemini plan ready\", \"tool_calls\": []}\n```",
                    "stats": {"models": {"gemini-2.5-pro": {"tokens": {"total": 42}}}},
                }
            ),
        ),
        (
            "qwen",
            json.dumps({"result": "{\"content\": \"qwen ready\", \"tool_calls\": []}"}),
        ),
        (
            "dsh",
            json.dumps(
                {
                    "content": "dsh ready",
                    "tool_calls": [{"id": "c1", "name": "list_sessions", "arguments": "{}"}],
                }
            ),
        ),
        (
            "workbuddy",
            json.dumps({"structured_output": {"content": "workbuddy ready", "tool_calls": []}}),
        ),
        (
            "codebuddy",
            json.dumps({"structured_output": {"content": "codebuddy ready", "tool_calls": []}}),
        ),
        (
            "claude:openrouter-pro",
            json.dumps({"structured_output": {"content": "claude gateway ready", "tool_calls": []}}),
        ),
        (
            "gemini:proxy-flash",
            json.dumps({"response": "{\"content\": \"gemini gateway ready\", \"tool_calls\": []}"}),
        ),
        (
            "zai",
            json.dumps({"structured_output": {"content": "zai gateway ready", "tool_calls": []}}),
        ),
    ],
)
def test_expanded_assistant_inference_executes_with_isolated_gateway_env_and_zero_disk_mutation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend: str,
    mock_stdout: str,
) -> None:
    cc_db = tmp_path / ".cc-switch" / "cc-switch.db"
    _create_cc_switch_db(cc_db)
    claude_settings = tmp_path / ".claude" / "settings.json"
    claude_settings.parent.mkdir(parents=True, exist_ok=True)
    claude_settings.write_text('{"untouched": true}', encoding="utf-8")
    gemini_settings = tmp_path / ".gemini" / "settings.json"
    gemini_settings.parent.mkdir(parents=True, exist_ok=True)
    gemini_settings.write_text('{"untouched": true}', encoding="utf-8")

    monkeypatch.setenv("AGENTHUB_CC_SWITCH_DB", str(cc_db))
    monkeypatch.setenv("ZAI_API_KEY", "test-zai-token-placeholder")
    monkeypatch.setenv("ZAI_ANTHROPIC_BASE_URL", "https://zai.example.test/anthropic")
    monkeypatch.setenv("GOOGLE_API_KEY", "ambient-google-key-should-not-override-gateway")
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-gemini-key-should-be-stripped")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://ambient-gemini-base.example.test")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-openai-key-should-be-stripped")

    env_capture_path = tmp_path / f"captured-env-{backend.replace(':', '_')}.json"
    runner_script = tmp_path / "fake_inference_cli.py"
    runner_script.write_text(
        """
import json, os, pathlib, sys
_stdin = sys.stdin.read()
pathlib.Path(os.environ["TEST_ENV_CAPTURE"]).write_text(
    json.dumps({
        "ANTHROPIC_BASE_URL": os.environ.get("ANTHROPIC_BASE_URL"),
        "ANTHROPIC_AUTH_TOKEN": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
        "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY"),
        "GOOGLE_GEMINI_BASE_URL": os.environ.get("GOOGLE_GEMINI_BASE_URL"),
        "GEMINI_API_KEY": os.environ.get("GEMINI_API_KEY"),
        "GOOGLE_API_KEY": os.environ.get("GOOGLE_API_KEY"),
        "GOOGLE_GENAI_USE_VERTEXAI": os.environ.get("GOOGLE_GENAI_USE_VERTEXAI"),
        "OPENAI_API_KEY": os.environ.get("OPENAI_API_KEY"),
        "DSH_PERMISSION_MODE": os.environ.get("DSH_PERMISSION_MODE"),
        "ARGV": sys.argv[1:],
    }),
    encoding="utf-8",
)
sys.stdout.write(os.environ["TEST_MOCK_STDOUT"])
sys.stdout.flush()
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_ENV_CAPTURE", str(env_capture_path))
    monkeypatch.setenv("TEST_MOCK_STDOUT", mock_stdout)

    monkeypatch.setattr(inference, "resolve_backend_executable", lambda _name: [sys.executable, str(runner_script)])
    monkeypatch.setattr(inference, "claude_executable", lambda: [sys.executable, str(runner_script)])
    # If check_subscription were mistakenly called for gateway profiles or non-codex/claude backends, fail immediately
    monkeypatch.setattr(
        inference,
        "check_subscription",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("check_subscription should not run here")),
    )

    job = {
        "job_id": f"inf-{backend}",
        "worker_id": "worker-1",
        "backend": backend,
        "claimed_at": "2026-12-03T00:00:00Z",
        "payload": {
            "schema": "assistant-inference.v1",
            "model": "deepseek/deepseek-reasoner" if backend == "dsh" else "gemini-2.5-flash",
            "messages": [{"role": "user", "content": "Summarize active runs"}],
            "tools": [{"name": "list_sessions"}],
        },
    }
    raw_result = inference.execute(job, SimpleNamespace(assistant_lease=lambda *_args: True))
    parsed = json.loads(raw_result)
    assert parsed["source"]["backend"] == backend
    assert "ready" in parsed["message"]["content"]
    if backend == "dsh":
        assert parsed["message"]["tool_calls"][0]["function"]["name"] == "list_sessions"

    captured = json.loads(env_capture_path.read_text(encoding="utf-8"))
    assert captured["OPENAI_API_KEY"] is None
    assert captured["DSH_PERMISSION_MODE"] == "read-only"
    assert all("Summarize active runs" not in token for token in captured["ARGV"])

    if backend == "claude:openrouter-pro":
        assert captured["ANTHROPIC_BASE_URL"] == "https://gateway.example.test/anthropic"
        assert captured["ANTHROPIC_AUTH_TOKEN"] == "test-cc-claude-token-placeholder"
        assert captured["ANTHROPIC_API_KEY"] == ""
    elif backend == "gemini:proxy-flash":
        assert captured["GOOGLE_GEMINI_BASE_URL"] == "https://gemini-proxy.example.test/v1beta"
        assert captured["GEMINI_API_KEY"] == "test-cc-gemini-key-placeholder"
        assert captured["GOOGLE_API_KEY"] is None
        assert captured["GOOGLE_GENAI_USE_VERTEXAI"] is None
    elif backend == "gemini":
        assert captured["GEMINI_API_KEY"] is None
        assert captured["GOOGLE_API_KEY"] is None
        assert captured["GOOGLE_GEMINI_BASE_URL"] is None
        assert captured["GOOGLE_GENAI_USE_VERTEXAI"] is None
    elif backend == "zai":
        assert captured["ANTHROPIC_BASE_URL"] == "https://zai.example.test/anthropic"
        assert captured["ANTHROPIC_AUTH_TOKEN"] == "test-zai-token-placeholder"

    # Zero disk and parent process env mutation
    assert claude_settings.read_text(encoding="utf-8") == '{"untouched": true}'
    assert gemini_settings.read_text(encoding="utf-8") == '{"untouched": true}'
    assert os.environ.get("ANTHROPIC_AUTH_TOKEN") is None


def test_posix_process_group_killpg_async_stdin_and_stream_buffer_caps(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import signal

    # 1) IncrementalCliStreamParser caps plain_lines and delta_chunks at 2_000_000 chars
    delta_parser = IncrementalCliStreamParser()
    chunk_100k = "d" * 100_000
    for _ in range(25):
        delta_parser.feed_line(json.dumps({"type": "delta", "delta": chunk_100k}))
    assert len("".join(delta_parser.delta_chunks)) == 2_000_000
    assert len(delta_parser.final_text()) == 2_000_000

    plain_parser = IncrementalCliStreamParser()
    line_100k = "p" * 100_000
    for _ in range(25):
        plain_parser.feed_line(line_100k)
    assert len("\n".join(plain_parser.plain_lines)) <= 2_000_000
    assert len(plain_parser.final_text()) <= 2_000_000

    # 2) _run_streaming_plugin_popen writes >64 KiB stdin on a helper thread (never deadlocking timeout)
    #    and caps stdout_chunks at 2_000_000 chars
    ignore_stdin_script = tmp_path / "ignore_stdin.py"
    ignore_stdin_script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out"):
        adapter_plugins._run_streaming_plugin_popen(
            [sys.executable, str(ignore_stdin_script)],
            cwd=str(tmp_path),
            env=dict(os.environ),
            timeout_seconds=1,
            adapter_label="DeadlockCheck",
            stdin_text="X" * (512 * 1024),
        )
    assert (time.monotonic() - started) < 5.0

    flood_script = tmp_path / "flood_stdout.py"
    flood_script.write_text(
        "import sys\nchunk = 'A' * 100000 + '\\n'\nfor _ in range(25):\n    sys.stdout.write(chunk)\nsys.stdout.flush()\n",
        encoding="utf-8",
    )
    rc, capped_stdout, _ = adapter_plugins._run_streaming_plugin_popen(
        [sys.executable, str(flood_script)],
        cwd=str(tmp_path),
        env=dict(os.environ),
        timeout_seconds=15,
        adapter_label="FloodCheck",
    )
    assert rc == 0
    assert len(capped_stdout) == 2_000_000

    # 3) POSIX start_new_session + killpg(SIGTERM -> SIGKILL) + fallback on PermissionError
    killpg_calls: list[tuple[int, int]] = []
    fake_posix_os = SimpleNamespace(
        **{
            **os.__dict__,
            "name": "posix",
            "killpg": lambda pgid, sig: killpg_calls.append((pgid, int(sig))),
        }
    )
    monkeypatch.setattr(worker_executor, "os", fake_posix_os)
    monkeypatch.setattr(adapter_plugins, "os", fake_posix_os)

    class StubPosixProc:
        pid = 42420
        returncode = None

        def __init__(self) -> None:
            self.terminated = False
            self.killed = False

        def poll(self):
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            raise worker_executor.subprocess.TimeoutExpired(cmd="stub", timeout=timeout or 0.5)

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

    stub1 = StubPosixProc()
    worker_executor._terminate_process_tree(stub1)  # type: ignore[arg-type]
    assert killpg_calls == [
        (42420, int(getattr(signal, "SIGTERM", 15))),
        (42420, int(getattr(signal, "SIGKILL", 9))),
    ]

    killpg_calls.clear()
    stub2 = StubPosixProc()
    adapter_plugins._terminate_plugin_process(stub2)  # type: ignore[arg-type]
    assert killpg_calls == [
        (42420, int(getattr(signal, "SIGTERM", 15))),
        (42420, int(getattr(signal, "SIGKILL", 9))),
    ]

    # PermissionError in killpg falls back cleanly to process.terminate() + process.kill()
    def deny_killpg(_pgid: int, _sig: int) -> None:
        raise PermissionError("not permitted")

    fake_posix_os.killpg = deny_killpg
    stub3 = StubPosixProc()
    worker_executor._terminate_process_tree(stub3)  # type: ignore[arg-type]
    assert stub3.terminated is True
    assert stub3.killed is True


def test_assistant_inference_normalizes_malformed_tool_calls_without_crashing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner_script = tmp_path / "malformed_tools_cli.py"
    runner_script.write_text(
        """
import json, sys
_ = sys.stdin.read()
sys.stdout.write(json.dumps({
    "content": "checked tools",
    "tool_calls": [
        "not-a-dict",
        {"id": "missing-name", "arguments": "{}"},
        {"name": "list_sessions", "arguments": {"limit": 3}},
        {"id": 99, "function": {"name": "get_worker", "arguments": None}},
    ],
}))
sys.stdout.flush()
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(inference, "resolve_backend_executable", lambda _name: [sys.executable, str(runner_script)])
    raw_res = inference.execute(
        {
            "job_id": "inf-malformed-tools",
            "worker_id": "worker-1",
            "backend": "gemini",
            "claimed_at": "2026-12-03T00:00:00Z",
            "payload": {
                "schema": "assistant-inference.v1",
                "model": "gemini-2.5-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"name": "list_sessions"}, {"name": "get_worker"}],
            },
        },
        SimpleNamespace(assistant_lease=lambda *_args: True),
    )
    parsed = json.loads(raw_res)
    assert parsed["message"]["content"] == "checked tools"
    assert parsed["message"]["tool_calls"] == [
        {
            "id": "call_3",
            "type": "function",
            "function": {"name": "list_sessions", "arguments": '{"limit":3}'},
        },
        {
            "id": "call_99",
            "type": "function",
            "function": {"name": "get_worker", "arguments": "{}"},
        },
    ]


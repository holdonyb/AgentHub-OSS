"""Offline checks for the hosted deployment tooling.

Nothing here needs Docker, root or a network: the tool is driven against
temporary paths with synthetic values, and HTTP is replaced by canned answers.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL = REPO_ROOT / "scripts" / "hosted-deploy.py"
BASE_COMPOSE = REPO_ROOT / "deploy" / "docker-compose.hosted.yml"
TLS_COMPOSE = REPO_ROOT / "deploy" / "docker-compose.hosted-tls.yml"
SELFHOST_COMPOSE = REPO_ROOT / "deploy" / "docker-compose.selfhost.yml"
WEB_EDGE = REPO_ROOT / "deploy" / "docker" / "nginx-hosted.conf"
TLS_EDGE = REPO_ROOT / "deploy" / "docker" / "Caddyfile.hosted"
URL_FIXTURES = REPO_ROOT / "packages" / "client-core" / "hosted-app-url.fixtures.json"
RUNBOOK = REPO_ROOT / "docs" / "HOSTED_DEPLOYMENT.md"

HOSTED_URL = "https://app.myagenthub.dev"
HOSTED_HOST = "app.myagenthub.dev"
WEBSITE_URL = "https://myagenthub.dev"
# Synthetic values that only satisfy the length rules.
BOOTSTRAP_TOKEN = "b" * 40
ENCRYPTION_KEY = "k" * 48


@pytest.fixture(scope="module")
def tool() -> Any:
    spec = importlib.util.spec_from_file_location("agenthub_hosted_deploy", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def write_env(directory: Path, **overrides: str | None) -> Path:
    values: dict[str, str | None] = {
        "AGENTHUB_HOSTED_APP_URL": HOSTED_URL,
        "AGENTHUB_DOMAIN": HOSTED_HOST,
        "AGENTHUB_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
        "AGENTHUB_SECRET_ENCRYPTION_KEY": ENCRYPTION_KEY,
    }
    values.update(overrides)
    path = directory / "hosted.env"
    path.write_text(
        "".join(f"{key}={value}\n" for key, value in values.items() if value is not None),
        encoding="utf-8",
    )
    if os.name != "nt":
        path.chmod(0o600)
    return path


def run_tool(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOL), *arguments],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def paths(env_file: Path, state_dir: Path) -> list[str]:
    return ["--env-file", str(env_file), "--state-dir", str(state_dir)]


def planned_steps(result: subprocess.CompletedProcess[str]) -> list[str]:
    marker = "DRY-RUN  "
    return [line[len(marker):] for line in result.stdout.splitlines() if line.startswith(marker)]


def position(steps: list[str], fragment: str) -> int:
    matches = [index for index, step in enumerate(steps) if fragment in step]
    assert matches, f"no planned step contains {fragment!r}:\n" + "\n".join(steps)
    return matches[0]


def evaluate(tool: Any, tmp_path: Path, edge: str = "caddy", **overrides: str | None) -> tuple[dict[str, Any], dict[str, str]]:
    env_file = write_env(tmp_path, **overrides)
    plan, findings = tool.evaluate(
        tool.parse_env_file(env_file),
        project="agenthub-hosted",
        edge=edge,
        env_path=env_file,
        repo_root=REPO_ROOT,
    )
    return plan, {finding.code: finding.level for finding in findings}


def assert_nginx_shape(text: str) -> None:
    """A structural check for files that cannot be passed to nginx -t here."""
    depth = 0
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        assert line.endswith((";", "{", "}")), f"line {number} is not a complete directive: {raw_line!r}"
        depth += line.count("{") - line.count("}")
        assert depth >= 0, f"line {number} closes a block that is not open"
    assert depth == 0, "a block is never closed"


# --- One trusted origin across the deployment and every client ---------------


def test_hosted_app_url_rules_match_the_clients(tool: Any) -> None:
    accepted = [
        [HOSTED_URL, HOSTED_URL],
        [" https://App.MyAgentHub.dev/ ", HOSTED_URL],
        ["https://app.myagenthub.dev:443", HOSTED_URL],
        ["https://app.myagenthub.dev:8443/", "https://app.myagenthub.dev:8443"],
    ]
    rejected = [
        ["", "empty"],
        ["app.myagenthub.dev", "invalid_url"],
        ["https:app.myagenthub.dev", "invalid_url"],
        ["http://app.myagenthub.dev", "https_required"],
        ["https://owner:pass@app.myagenthub.dev", "origin_only"],
        ["https://app.myagenthub.dev/?mode=register", "origin_only"],
        ["https://app.myagenthub.dev/console", "origin_only"],
        ["https://127.0.0.1", "public_hostname_required"],
        ["https://localhost", "public_hostname_required"],
        ["https://agenthub.example.com", "reserved_domain"],
        ["https://agenthub.test", "reserved_domain"],
    ]
    if URL_FIXTURES.is_file():
        # The fixtures that the Web, desktop and mobile validators are tested with.
        shared = json.loads(URL_FIXTURES.read_text(encoding="utf-8"))
        accepted += shared["accepted"]
        rejected += shared["rejected"]

    for value, expected in accepted:
        assert tool.inspect_hosted_app_url(value) == (expected, None), value
        assert tool.normalize_hosted_app_url(value) == expected
    for value, reason in rejected:
        assert tool.inspect_hosted_app_url(value) == (None, reason), value
        with pytest.raises(tool.HostedDeployError):
            tool.normalize_hosted_app_url(value)
    for value in (None, 42, True, {}, [HOSTED_URL]):
        assert tool.inspect_hosted_app_url(value) == (None, "empty")


def test_normalize_url_prints_the_origin_and_never_echoes_a_rejected_value() -> None:
    accepted = run_tool("normalize-url", " https://App.MyAgentHub.dev/ ")
    assert accepted.returncode == 0
    assert accepted.stdout.strip() == HOSTED_URL

    rejected = run_tool("normalize-url", "https://owner:hunter2@app.myagenthub.dev")
    assert rejected.returncode == 1
    assert rejected.stdout == ""
    assert "bare origin" in rejected.stderr
    assert "hunter2" not in rejected.stderr


# --- Configuration -----------------------------------------------------------


def test_init_writes_private_settings_once_and_they_pass_the_check(tmp_path: Path) -> None:
    env_file = tmp_path / "private" / "hosted.env"
    state_dir = tmp_path / "state"

    preview = run_tool("init", "--hosted-app-url", HOSTED_URL, "--dry-run", *paths(env_file, state_dir))
    assert preview.returncode == 0
    assert not env_file.exists()

    created = run_tool("init", "--hosted-app-url", "https://App.MyAgentHub.dev/", *paths(env_file, state_dir))
    assert created.returncode == 0, created.stderr
    settings = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )
    assert settings["AGENTHUB_HOSTED_APP_URL"] == HOSTED_URL
    assert settings["AGENTHUB_DOMAIN"] == HOSTED_HOST
    assert settings["AGENTHUB_HOSTED_REGISTRATION_ENABLED"] == "false"
    assert settings["AGENTHUB_CLOUD_RUNTIME_ENABLED"] == "false"
    assert len(settings["AGENTHUB_BOOTSTRAP_TOKEN"]) >= 24
    assert len(settings["AGENTHUB_SECRET_ENCRYPTION_KEY"]) >= 32
    assert settings["AGENTHUB_BOOTSTRAP_TOKEN"] != settings["AGENTHUB_SECRET_ENCRYPTION_KEY"]
    for secret in (settings["AGENTHUB_BOOTSTRAP_TOKEN"], settings["AGENTHUB_SECRET_ENCRYPTION_KEY"]):
        assert secret not in created.stdout + created.stderr
    if os.name != "nt":
        assert env_file.stat().st_mode & 0o777 == 0o600

    before = env_file.read_bytes()
    again = run_tool("init", "--hosted-app-url", HOSTED_URL, *paths(env_file, state_dir))
    assert again.returncode == 1
    assert "never overwritten" in again.stderr
    assert env_file.read_bytes() == before

    checked = run_tool("check", "--json", *paths(env_file, state_dir))
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert json.loads(checked.stdout)["ok"] is True
    assert not state_dir.exists()


def test_check_describes_a_fail_closed_instance_without_any_secret(tmp_path: Path) -> None:
    env_file = write_env(tmp_path)
    result = run_tool("check", "--json", *paths(env_file, tmp_path / "state"))
    assert result.returncode == 0, result.stdout + result.stderr
    document = json.loads(result.stdout)
    plan = document["plan"]

    assert plan["hosted_app_url"] == HOSTED_URL
    assert plan["domain"] == HOSTED_HOST
    assert plan["entry_urls"] == {
        "register": f"{HOSTED_URL}/?mode=register",
        "login": f"{HOSTED_URL}/?mode=login",
    }
    assert plan["client_build_env"] == {"AGENTHUB_HOSTED_APP_URL": HOSTED_URL}
    assert plan["compose_files"] == ["deploy/docker-compose.hosted.yml", "deploy/docker-compose.hosted-tls.yml"]
    assert plan["database"] == "sqlite"
    assert plan["registration_open"] is False
    assert plan["cloud_runtime"]["enabled"] is False
    assert plan["local_health_url"] == "http://127.0.0.1:8090/healthz"
    assert plan["network"] == {
        "subnet": "172.30.253.0/28",
        "gateway": "172.30.253.1",
        "edge": "172.30.253.2",
        "web": "172.30.253.3",
        "api": "172.30.253.4",
    }
    assert all("169.254.169.254" in rule for rule in plan["host_hardening"])

    warnings = {finding["code"] for finding in document["findings"] if finding["level"] == "warning"}
    assert {"signup.closed", "cloud.disabled"} <= warnings
    assert not [finding for finding in document["findings"] if finding["level"] == "error"]
    assert BOOTSTRAP_TOKEN not in result.stdout
    assert ENCRYPTION_KEY not in result.stdout


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"AGENTHUB_HOSTED_APP_URL": "http://app.myagenthub.dev"}, "hosted_url"),
        ({"AGENTHUB_HOSTED_APP_URL": "https://agenthub.example.com"}, "hosted_url"),
        ({"AGENTHUB_HOSTED_APP_URL": None}, "hosted_url"),
        ({"AGENTHUB_HOSTED_APP_URL": f"{HOSTED_URL}/"}, "hosted_url.canonical"),
        ({"AGENTHUB_DOMAIN": "other.myagenthub.dev"}, "edge.domain"),
        ({"AGENTHUB_DOMAIN": None}, "edge.domain"),
        ({"AGENTHUB_PUBLIC_HTTPS_PORT": "8443"}, "edge.port"),
        ({"AGENTHUB_SECRET_ENCRYPTION_KEY": None}, "secret.encryption_key"),
        ({"AGENTHUB_SECRET_ENCRYPTION_KEY": "change-me-" + "x" * 40}, "secret.encryption_key"),
        ({"AGENTHUB_BOOTSTRAP_TOKEN": "short"}, "secret.bootstrap_token"),
        ({"AGENTHUB_BOOTSTRAP_TOKEN": ENCRYPTION_KEY}, "secret.reuse"),
        ({"AGENTHUB_ENVIRONMENT": "development"}, "pinned.environment"),
        ({"AGENTHUB_COOKIE_SECURE": "false"}, "pinned.flag"),
        ({"AGENTHUB_RATE_LIMIT_ENABLED": "0"}, "pinned.flag"),
        ({"AGENTHUB_HOSTED_ENABLED": "false"}, "pinned.flag"),
        ({"AGENTHUB_CORS_ORIGINS": "https://other.myagenthub.dev"}, "pinned.origin"),
        ({"AGENTHUB_CLOUD_RUNTIME_PUBLIC_BASE_URL": "http://10.0.0.5:8080"}, "pinned.origin"),
        ({"AGENTHUB_DATABASE_URL": "sqlite+pysqlite:///./agenthub.db"}, "database.path"),
        ({"AGENTHUB_DATABASE_URL": "postgresql+psycopg://agenthub:pw@localhost:5432/agenthub"}, "database.host"),
        ({"AGENTHUB_DATABASE_URL": "mysql://agenthub@db.internal/agenthub"}, "database.scheme"),
        ({"AGENTHUB_CLOUD_RUNTIME_ENABLED": "true"}, "cloud.project"),
        ({"AGENTHUB_CLOUD_RUNTIME_ENABLED": "maybe"}, "cloud.flag"),
        (
            {
                "AGENTHUB_CLOUD_RUNTIME_ENABLED": "true",
                "AGENTHUB_CLOUD_RUNTIME_PROJECT_ID": "agenthub-runtime-test",
                "AGENTHUB_CLOUD_RUNTIME_BACKEND": "claude",
            },
            "cloud.hosted_backend",
        ),
        ({"AGENTHUB_HOSTED_REGISTRATION_ENABLED": "true"}, "signup.mail"),
        (
            {
                "AGENTHUB_HOSTED_REGISTRATION_ENABLED": "true",
                "AGENTHUB_SMTP_HOST": "smtp.myagenthub.dev",
                "AGENTHUB_SMTP_FROM": "AgentHub <no-reply@myagenthub.dev>",
                "AGENTHUB_SMTP_SECURITY": "none",
            },
            "signup.mail_security",
        ),
        (
            {
                "AGENTHUB_HOSTED_REGISTRATION_ENABLED": "true",
                "AGENTHUB_SMTP_HOST": "smtp.myagenthub.dev",
                "AGENTHUB_SMTP_FROM": "AgentHub <no-reply@myagenthub.dev>",
                "AGENTHUB_SMTP_USERNAME": "mailer",
            },
            "signup.mail_login",
        ),
        ({"AGENTHUB_SMTP_PASSWORD": "pa$$word"}, "env.interpolation"),
        ({"AGENTHUB_HTTP_PORT": "http"}, "stack.http_port"),
        ({"AGENTHUB_HOSTED_NETWORK_PREFIX": "8.8.8"}, "stack.network"),
    ],
)
def test_unsafe_settings_are_rejected(tool: Any, tmp_path: Path, overrides: dict[str, str | None], code: str) -> None:
    _, findings = evaluate(tool, tmp_path, **overrides)
    assert findings.get(code) == "error", findings


def test_complete_settings_for_real_usage_are_accepted(tool: Any, tmp_path: Path) -> None:
    plan, findings = evaluate(
        tool,
        tmp_path,
        AGENTHUB_DATABASE_URL="postgresql+psycopg://agenthub:pw@db.internal:5432/agenthub",
        AGENTHUB_HOSTED_REGISTRATION_ENABLED="true",
        AGENTHUB_SMTP_HOST="smtp.myagenthub.dev",
        AGENTHUB_SMTP_USERNAME="mailer",
        AGENTHUB_SMTP_PASSWORD="synthetic",
        AGENTHUB_SMTP_FROM="AgentHub <no-reply@myagenthub.dev>",
        AGENTHUB_CLOUD_RUNTIME_ENABLED="true",
        AGENTHUB_CLOUD_RUNTIME_PROJECT_ID="agenthub-runtime-test",
        AGENTHUB_CLOUD_RUNTIME_ZONE="europe-west4-b",
        AGENTHUB_HOSTED_GATEWAY_PROVIDER="vertex",
        AGENTHUB_CLOUD_RUNTIME_NETWORK="global/networks/agenthub-runtime",
        AGENTHUB_CLOUD_RUNTIME_BACKEND="claude",
        AGENTHUB_HOSTED_CLOUD_BACKENDS='["codex", "claude"]',
    )
    assert "error" not in findings.values(), findings
    assert findings == {}
    assert plan["database"] == "postgresql"
    assert plan["registration_open"] is True
    assert plan["cloud_runtime"]["enabled"] is True
    assert plan["cloud_runtime"]["project_id"] == "agenthub-runtime-test"


@pytest.mark.parametrize("key", [None, "short", "ab" * 32, "cc" * 32])
def test_local_gateway_needs_a_separate_key(tool: Any, tmp_path: Path, key: str | None) -> None:
    plan, findings = evaluate(
        tool, tmp_path, AGENTHUB_CLOUD_RUNTIME_ENABLED="true",
        AGENTHUB_CLOUD_RUNTIME_PROJECT_ID="agenthub-runtime-test",
        AGENTHUB_CLOUD_RUNTIME_NETWORK="global/networks/agenthub-runtime",
        AGENTHUB_HOSTED_GATEWAY_PROVIDER="local", AGENTHUB_HOSTED_LOCAL_KEY=key,
        AGENTHUB_SECRET_ENCRYPTION_KEY="ab" * 32,
    )
    if key == "cc" * 32:
        assert "error" not in findings.values(), findings
        assert "credentials.shared" not in findings
        assert key not in str(plan)
    else:
        assert findings["cloud.local_key"] == "error"


def test_operator_is_warned_about_risky_but_valid_choices(tool: Any, tmp_path: Path) -> None:
    _, findings = evaluate(
        tool,
        tmp_path,
        AGENTHUB_HOSTED_REGISTRATION_ENABLED="true",
        AGENTHUB_SMTP_HOST="smtp.myagenthub.dev",
        AGENTHUB_SMTP_FROM="no-reply@myagenthub.dev",
        AGENTHUB_CLOUD_RUNTIME_ENABLED="true",
        AGENTHUB_CLOUD_RUNTIME_PROJECT_ID="agenthub-runtime-test",
        AGENTHUB_HOSTED_GLOBAL_TURN_LIMIT="0",
        AGENTHUB_VOICE_AGENT_API_KEY="synthetic",
        AGENTHUB_WORKER_REGISTRATION_TOKEN="synthetic",
        AGENTHUB_TRUSTED_PROXY_IPS='["10.0.0.9"]',
    )
    assert "error" not in findings.values(), findings
    assert {
        "database.sqlite",
        "credentials.shared",
        "cloud.paused",
        "cloud.network",
        "worker.legacy_token",
        "pinned.ignored",
    } <= set(findings)


def test_external_edge_needs_no_domain_and_drops_the_tls_overlay(tool: Any, tmp_path: Path) -> None:
    plan, findings = evaluate(tool, tmp_path, edge="external", AGENTHUB_DOMAIN=None)
    assert "error" not in findings.values(), findings
    assert plan["compose_files"] == ["deploy/docker-compose.hosted.yml"]


def test_env_file_must_be_unambiguous_and_private(tool: Any, tmp_path: Path) -> None:
    env_file = write_env(tmp_path)
    original = env_file.read_text(encoding="utf-8")

    env_file.write_text(original + "AGENTHUB_DOMAIN=second.myagenthub.dev\n", encoding="utf-8")
    with pytest.raises(tool.HostedDeployError, match="more than once"):
        tool.parse_env_file(env_file)

    env_file.write_text(original + "AGENTHUB_CLOUD_RUNTIME_ENABLED=false # later\n", encoding="utf-8")
    with pytest.raises(tool.HostedDeployError, match="its own line"):
        tool.parse_env_file(env_file)

    env_file.write_text(original + "export AGENTHUB_HTTP_PORT=8090\n", encoding="utf-8")
    with pytest.raises(tool.HostedDeployError, match="KEY=VALUE"):
        tool.parse_env_file(env_file)

    env_file.write_text(original + "\n# note\nAGENTHUB_SMTP_FROM='AgentHub <no-reply@myagenthub.dev>'\n", encoding="utf-8")
    assert tool.parse_env_file(env_file)["AGENTHUB_SMTP_FROM"] == "AgentHub <no-reply@myagenthub.dev>"

    missing = run_tool("check", *paths(tmp_path / "absent.env", tmp_path / "state"))
    assert missing.returncode == 1
    assert "not found" in missing.stderr

    if os.name != "nt":
        env_file.write_text(original, encoding="utf-8")
        env_file.chmod(0o644)
        exposed = run_tool("check", *paths(env_file, tmp_path / "state"))
        assert exposed.returncode == 1
        assert "chmod 600" in exposed.stderr
        assert BOOTSTRAP_TOKEN not in exposed.stdout + exposed.stderr


def test_compose_never_inherits_ambient_settings(tool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = write_env(tmp_path)
    monkeypatch.setenv("AGENTHUB_HOSTED_APP_URL", "https://stale.myagenthub.dev")
    monkeypatch.setenv("AGENTHUB_COOKIE_SECURE", "false")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "someone-else")
    monkeypatch.setenv("COMPOSE_FILE", "elsewhere.yml")
    arguments = tool.build_parser().parse_args(["status", *paths(env_file, tmp_path / "state"), "--dry-run"])

    environment = tool.compose_env(tool.Context(arguments))

    assert environment["AGENTHUB_HOSTED_ENV_FILE"] == str(env_file)
    assert [key for key in environment if key.upper().startswith(("AGENTHUB_", "COMPOSE_"))] == [
        "AGENTHUB_HOSTED_ENV_FILE"
    ]


# --- Upgrade, backup, rollback and retirement ---------------------------------


def test_archive_source_revision_is_validated_and_does_not_consult_parent_git(
    tool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    revision = "abcde12345" * 4
    marker = tmp_path / ".source-revision"
    git_revision = "1" * 40
    monkeypatch.setattr(tool.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, git_revision))
    assert tool.source_revision(tmp_path) == "unknown"
    for invalid in (b"HEAD", b"a" * 39, b"b" * 41, b"c" * 67, b"\xff", b"c" * 40 + b"\nuntrusted"):
        marker.write_bytes(invalid)
        assert tool.source_revision(tmp_path) == "unknown"
    marker.write_text(revision + "\n", encoding="ascii")
    assert tool.source_revision(tmp_path) == revision
    (tmp_path / ".git").write_text("gitdir: separate", encoding="ascii")
    assert tool.source_revision(tmp_path) == git_revision


def test_worker_digest_is_measured_before_switch_and_on_rollback(tmp_path: Path) -> None:
    env_file = write_env(tmp_path, AGENTHUB_CLOUD_RUNTIME_ENABLED="true",
                         AGENTHUB_CLOUD_RUNTIME_PROJECT_ID="agenthub-runtime-test")
    for action, extra, tag in (("deploy", [], "latest"), ("apply", [], "latest"),
                               ("rollback", ["--data", "keep"], "rollback")):
        result = run_tool(action, "--dry-run", *extra, *paths(env_file, tmp_path / "state"))
        assert result.returncode == 0, result.stdout + result.stderr
        steps = planned_steps(result)
        pin = position(steps, f"--entrypoint sha256sum agenthub-hosted-web:{tag}")
        assert "--network none" in steps[pin] and "--read-only" in steps[pin]
        assert pin < position(steps, " up -d --no-build api web")
        if action != "apply":
            assert pin < position(steps, " stop caddy web api")


def test_worker_digest_rejects_mismatch_and_ignores_shell_values(
    tool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "AGENTHUB_CLOUD_RUNTIME_WORKER_PACKAGE_SHA256"
    monkeypatch.setenv(name, "b" * 64)
    ctx = tool.Context(tool.build_parser().parse_args(["apply", "--env-file", str(write_env(tmp_path))]))
    runner = tool.Runner(False)
    observed = "a" * 64
    monkeypatch.setattr(runner, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, observed + "  path", ""))
    plan = {"cloud_runtime": {"enabled": True}}
    assert name not in tool.compose_env(ctx)
    ctx.worker_pin = tool.bundled_worker_pin(ctx, runner, plan)
    assert tool.compose_env(ctx)[name] == observed
    plan["cloud_runtime"]["expected_worker_sha256"] = "b" * 64
    with pytest.raises(tool.HostedDeployError, match="explicitly configured"):
        tool.bundled_worker_pin(ctx, runner, plan)
    observed = "not-a-checksum"
    with pytest.raises(tool.HostedDeployError, match="Could not measure"):
        tool.bundled_worker_pin(ctx, runner, plan)


def test_deploy_keeps_the_public_edge_closed_until_the_new_version_passes(tmp_path: Path) -> None:
    env_file = write_env(tmp_path)
    state_dir = tmp_path / "state"
    result = run_tool("deploy", "--dry-run", *paths(env_file, state_dir))
    assert result.returncode == 0, result.stdout + result.stderr
    steps = planned_steps(result)

    assert all(step.startswith(("docker ", "# ")) for step in steps)
    for step in steps:
        if step.startswith("docker compose "):
            assert " -p agenthub-hosted " in step
            assert "docker-compose.hosted.yml" in step
            assert "docker-compose.hosted-tls.yml" in step
            assert "hosted.env" in step

    validate = position(steps, " config --quiet")
    keep_previous = position(steps, "image tag agenthub-hosted-api:latest agenthub-hosted-api:rollback")
    build = position(steps, " build api web")
    close = position(steps, " stop caddy web api")
    backup = position(steps, "<sqlite-backup>")
    migrate = position(steps, "<database-migration>")
    start = position(steps, " up -d --no-build api web")
    healthy = position(steps, "# wait until http://127.0.0.1:8090/healthz")
    gates = [index for index, step in enumerate(steps) if step.startswith("# gate:")]
    open_edge = max(index for index, step in enumerate(steps) if step.endswith(" up -d --no-build"))
    assert validate < keep_previous < build < close < backup < migrate < start < healthy
    assert len(gates) == 4
    assert healthy < min(gates) and max(gates) < open_edge
    assert "agenthub-hosted_hosted-data:/var/lib/agenthub" in steps[backup]
    assert "--network none" in steps[backup]
    assert "compose" in steps[migrate] and " run --rm --no-deps " in steps[migrate]

    # A dry run changes nothing and never shows a secret.
    assert not state_dir.exists()
    assert BOOTSTRAP_TOKEN not in result.stdout + result.stderr
    assert ENCRYPTION_KEY not in result.stdout + result.stderr


def test_deploy_with_an_external_edge_only_manages_the_loopback_stack(tmp_path: Path) -> None:
    env_file = write_env(tmp_path, AGENTHUB_DOMAIN=None)
    result = run_tool("deploy", "--dry-run", "--edge", "external", *paths(env_file, tmp_path / "state"))
    assert result.returncode == 0, result.stdout + result.stderr
    steps = planned_steps(result)

    assert not [step for step in steps if "caddy" in step or "hosted-tls" in step]
    assert position(steps, " stop web api") < position(steps, " up -d --no-build api web")
    assert not [step for step in steps if step.endswith(" up -d --no-build")]


def test_deploy_refuses_an_unsafe_configuration_and_an_unconfirmed_external_database(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    unsafe = run_tool("deploy", "--dry-run", *paths(write_env(tmp_path, AGENTHUB_COOKIE_SECURE="false"), state_dir))
    assert unsafe.returncode == 1
    assert "Nothing was changed" in unsafe.stderr
    assert planned_steps(unsafe) == []

    database = "postgresql+psycopg://agenthub:pw@db.internal:5432/agenthub"
    env_file = write_env(tmp_path, AGENTHUB_DATABASE_URL=database)
    unconfirmed = run_tool("deploy", "--dry-run", *paths(env_file, state_dir))
    assert unconfirmed.returncode == 1
    assert "--confirm-external-db-backup" in unconfirmed.stderr
    assert "db.internal" not in unconfirmed.stdout + unconfirmed.stderr
    assert planned_steps(unconfirmed) == []

    confirmed = run_tool("deploy", "--dry-run", "--confirm-external-db-backup", *paths(env_file, state_dir))
    assert confirmed.returncode == 0, confirmed.stderr
    steps = planned_steps(confirmed)
    assert not [step for step in steps if "<sqlite-backup>" in step]
    assert position(steps, "<database-migration>") < position(steps, " up -d --no-build api web")
    assert "db.internal" not in confirmed.stdout


def test_render_writes_a_plan_that_can_be_reviewed_before_any_change(tmp_path: Path) -> None:
    env_file = write_env(tmp_path)
    output_dir = tmp_path / "review"
    result = run_tool("render", "--output-dir", str(output_dir), *paths(env_file, tmp_path / "state"))
    assert result.returncode == 0, result.stdout + result.stderr

    text = (output_dir / "plan.json").read_text(encoding="utf-8")
    document = json.loads(text)
    assert document["ok"] is True
    assert document["plan"]["hosted_app_url"] == HOSTED_URL
    assert any("<database-migration>" in step for step in document["deploy_steps"])
    assert any(step.startswith("# gate:") for step in document["deploy_steps"])
    assert BOOTSTRAP_TOKEN not in text and ENCRYPTION_KEY not in text
    assert not (tmp_path / "state").exists()

    broken = run_tool(
        "render",
        "--output-dir",
        str(output_dir),
        *paths(write_env(tmp_path, AGENTHUB_BOOTSTRAP_TOKEN="short"), tmp_path / "state"),
    )
    assert broken.returncode == 1
    rejected = json.loads((output_dir / "plan.json").read_text(encoding="utf-8"))
    assert rejected["ok"] is False and rejected["deploy_steps"] == []


def test_apply_restarts_without_building_or_migrating(tmp_path: Path) -> None:
    result = run_tool("apply", "--dry-run", *paths(write_env(tmp_path), tmp_path / "state"))
    assert result.returncode == 0, result.stdout + result.stderr
    steps = planned_steps(result)
    assert position(steps, " up -d --no-build api web") < position(steps, "# gate:")
    assert not [step for step in steps if " build " in step or "<database-migration>" in step]


def test_rollback_requires_an_explicit_decision_about_data(tmp_path: Path) -> None:
    common = paths(write_env(tmp_path), tmp_path / "state")

    undecided = run_tool("rollback", "--dry-run", *common)
    assert undecided.returncode == 2
    assert "--data" in undecided.stderr

    restore = run_tool("rollback", "--data", "restore", "--dry-run", *common)
    assert restore.returncode == 0, restore.stdout + restore.stderr
    steps = planned_steps(restore)
    assert (
        position(steps, " stop caddy web api")
        < position(steps, "<sqlite-restore>")
        < position(steps, "image tag agenthub-hosted-api:rollback agenthub-hosted-api:latest")
        < position(steps, " up -d --no-build api web")
    )
    assert ":/backup:ro" in steps[position(steps, "<sqlite-restore>")]

    keep = run_tool("rollback", "--data", "keep", "--dry-run", *common)
    assert keep.returncode == 0, keep.stdout + keep.stderr
    assert not [step for step in planned_steps(keep) if "<sqlite-restore>" in step]


def test_retirement_is_staged_and_never_deletes_data_by_default(tmp_path: Path) -> None:
    env_file = write_env(
        tmp_path,
        AGENTHUB_CLOUD_RUNTIME_ENABLED="true",
        AGENTHUB_CLOUD_RUNTIME_PROJECT_ID="agenthub-runtime-test",
        AGENTHUB_CLOUD_RUNTIME_NETWORK="global/networks/agenthub-runtime",
    )
    common = paths(env_file, tmp_path / "state")

    drain = run_tool("decommission", "--stage", "drain", "--dry-run", *common)
    assert drain.returncode == 0, drain.stdout + drain.stderr
    steps = planned_steps(drain)
    assert position(steps, " stop caddy web") < position(steps, " exec -T api python -m app.cloud_runtime_reaper drain")
    assert not [step for step in steps if " stop caddy web api" in step or " down" in step]
    assert 'gcloud compute instances list --project agenthub-runtime-test --filter="labels.managed-by=agenthub"' in drain.stdout
    assert 'gcloud compute disks list --project agenthub-runtime-test --filter="labels.managed-by=agenthub"' in drain.stdout

    unconfirmed = run_tool("decommission", "--stage", "stop", "--dry-run", *common)
    assert unconfirmed.returncode == 1
    assert "--confirm-no-cloud-machines" in unconfirmed.stderr
    assert planned_steps(unconfirmed) == []

    stop = run_tool("decommission", "--stage", "stop", "--confirm-no-cloud-machines", "--dry-run", *common)
    assert stop.returncode == 0, stop.stdout + stop.stderr
    steps = planned_steps(stop)
    assert (
        position(steps, "app.cloud_runtime_reaper drain")
        < position(steps, "<sqlite-backup>")
        < max(index for index, step in enumerate(steps) if step.endswith(" down"))
    )
    assert not [step for step in steps if "--volumes" in step]

    refused = run_tool("decommission", "--stage", "purge", "--dry-run", *common)
    assert refused.returncode == 1
    assert "--confirm-project agenthub-hosted" in refused.stderr
    assert planned_steps(refused) == []

    purge = run_tool("decommission", "--stage", "purge", "--confirm-project", "agenthub-hosted", "--dry-run", *common)
    assert purge.returncode == 0, purge.stdout + purge.stderr
    assert planned_steps(purge)[-1].endswith(" down --volumes")


def test_a_second_instance_on_the_same_host_stays_separate(tmp_path: Path) -> None:
    result = run_tool("deploy", "--dry-run", "--project", "agenthub-staging", *paths(write_env(tmp_path), tmp_path / "state"))
    assert result.returncode == 0, result.stdout + result.stderr
    steps = planned_steps(result)
    assert "agenthub-staging_hosted-data:/var/lib/agenthub" in steps[position(steps, "<sqlite-backup>")]
    assert not [step for step in steps if "agenthub-hosted-api" in step or "agenthub-hosted_" in step]

    invalid = run_tool("status", "--dry-run", "--project", "Agent Hub", *paths(write_env(tmp_path), tmp_path / "state"))
    assert invalid.returncode == 1
    assert "--project" in invalid.stderr


# --- Go-live gates -------------------------------------------------------------


def edge_responses(**hosted: bool) -> dict[tuple[str, str], tuple[int, dict[str, str], bytes]]:
    status = {"enabled": True, "registration_enabled": False, "cloud_enabled": False, "verification_required": True}
    status.update(hosted)
    page = {"content-type": "text/html", "x-frame-options": "SAMEORIGIN", "x-content-type-options": "nosniff"}
    return {
        ("GET", f"{HOSTED_URL}/healthz"): (200, {"strict-transport-security": "max-age=31536000"}, b'{"status":"ok"}'),
        ("GET", f"http://{HOSTED_HOST}/"): (308, {"location": f"{HOSTED_URL}/"}, b""),
        ("GET", f"{HOSTED_URL}/?mode=register"): (200, page, b"<!doctype html>"),
        ("GET", f"{HOSTED_URL}/?mode=login"): (200, page, b"<!doctype html>"),
        ("GET", f"{HOSTED_URL}/api/auth/hosted"): (200, {}, json.dumps(status).encode("utf-8")),
        ("GET", f"{HOSTED_URL}/api/auth/me"): (401, {}, b"{}"),
        ("POST", f"{HOSTED_URL}/api/internal/jobs/claim"): (403, {}, b""),
        ("POST", f"{HOSTED_URL}/api/workers/register"): (403, {}, b""),
        ("POST", f"{HOSTED_URL}/api/worker/enroll"): (403, {}, b"{}"),
        ("GET", f"{HOSTED_URL}/downloads/workers/worker-bundles-manifest.json"): (200, {}, b'{"bundles":[{"platform":"linux"}]}'),
        ("HEAD", f"{HOSTED_URL}/downloads/workers/agenthub-worker-linux.tar.gz"): (200, {}, b""),
        ("GET", f"{WEBSITE_URL}/site-release.json"): (200, {}, json.dumps({"hosted_app_url": HOSTED_URL}).encode("utf-8")),
    }


def run_verify(
    tool: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    responses: dict[tuple[str, str], tuple[int, dict[str, str], bytes]],
    *extra: str,
) -> tuple[int, dict[str, Any], list[tuple[str, str]]]:
    calls: list[tuple[str, str]] = []

    def http_call(url: str, *, method: str = "GET", **_: Any) -> tuple[int, dict[str, str], bytes]:
        calls.append((method, url))
        return responses[(method, url)]

    monkeypatch.setattr(tool, "http_call", http_call)
    monkeypatch.setattr(tool, "_certificate_days", lambda host, port: 60.0)
    capsys.readouterr()
    code = tool.main(["verify", "--json", "--website-url", WEBSITE_URL, *extra, *paths(write_env(tmp_path), tmp_path / "state")])
    return code, json.loads(capsys.readouterr().out), calls


def test_verify_passes_only_when_every_real_usage_gate_holds(
    tool: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, report, calls = run_verify(tool, monkeypatch, capsys, tmp_path, edge_responses())
    assert code == 0, report
    assert report["ok"] is True and report["hosted_app_url"] == HOSTED_URL
    assert [gate["gate"] for gate in report["gates"]] == [
        "tls-certificate",
        "https-health",
        "http-redirect",
        "entry-register",
        "entry-login",
        "hosted-status",
        "auth-required",
        "internal-api-blocked",
        "legacy-worker-register-blocked",
        "worker-relay-rejects-invalid-enrollment",
        "worker-bundle-manifest",
        "worker-bundle-linux",
        "website-consistency",
    ]
    assert all(gate["ok"] is True for gate in report["gates"])
    assert ("GET", f"{HOSTED_URL}/?mode=register") in calls
    assert ("GET", f"{HOSTED_URL}/?mode=login") in calls
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(
    ("change", "failed_gate"),
    [
        ({("POST", f"{HOSTED_URL}/api/internal/jobs/claim"): (401, {}, b"")}, "internal-api-blocked"),
        ({("POST", f"{HOSTED_URL}/api/workers/register"): (200, {}, b"{}")}, "legacy-worker-register-blocked"),
        ({("POST", f"{HOSTED_URL}/api/worker/enroll"): (200, {}, b"{}")}, "worker-relay-rejects-invalid-enrollment"),
        ({("GET", f"{HOSTED_URL}/healthz"): (200, {}, b'{"status":"ok"}')}, "https-health"),
        ({("GET", f"http://{HOSTED_HOST}/"): (200, {}, b"")}, "http-redirect"),
        ({("GET", f"{HOSTED_URL}/?mode=register"): (200, {"content-type": "text/html"}, b"")}, "entry-register"),
        ({("GET", f"{HOSTED_URL}/api/auth/hosted"): (404, {}, b"{}")}, "hosted-status"),
        ({("GET", f"{HOSTED_URL}/api/auth/me"): (200, {}, b"{}")}, "auth-required"),
        ({("GET", f"{HOSTED_URL}/downloads/workers/worker-bundles-manifest.json"): (200, {}, b"<html>")}, "worker-bundle-manifest"),
        ({("HEAD", f"{HOSTED_URL}/downloads/workers/agenthub-worker-linux.tar.gz"): (404, {}, b"")}, "worker-bundle-linux"),
        (
            {("GET", f"{WEBSITE_URL}/site-release.json"): (200, {}, b'{"hosted_app_url":"https://old.myagenthub.dev"}')},
            "website-consistency",
        ),
    ],
)
def test_verify_fails_closed_on_each_gate(
    tool: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    change: dict[tuple[str, str], tuple[int, dict[str, str], bytes]],
    failed_gate: str,
) -> None:
    code, report, _ = run_verify(tool, monkeypatch, capsys, tmp_path, {**edge_responses(), **change})
    assert code == 1
    assert [gate["gate"] for gate in report["gates"] if gate["ok"] is False] == [failed_gate]


def test_verify_can_require_open_sign_up_and_cloud_machines(
    tool: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, report, _ = run_verify(
        tool, monkeypatch, capsys, tmp_path, edge_responses(), "--require-registration", "--require-cloud"
    )
    assert code == 1
    assert [gate["gate"] for gate in report["gates"] if gate["ok"] is False] == ["hosted-status"]

    code, report, _ = run_verify(
        tool,
        monkeypatch,
        capsys,
        tmp_path,
        edge_responses(registration_enabled=True, cloud_enabled=True),
        "--require-registration",
        "--require-cloud",
    )
    assert code == 0, report


def test_verify_reports_an_unreachable_instance_as_a_failure(
    tool: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def unreachable(url: str, **_: Any) -> tuple[int, dict[str, str], bytes]:
        raise OSError("connection refused")

    def no_certificate(host: str, port: int) -> float:
        raise OSError("connection refused")

    monkeypatch.setattr(tool, "http_call", unreachable)
    monkeypatch.setattr(tool, "_certificate_days", no_certificate)
    capsys.readouterr()
    code = tool.main(["verify", "--json", *paths(write_env(tmp_path), tmp_path / "state")])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["ok"] is False
    assert all(gate["ok"] is False for gate in report["gates"])


# --- The stack itself ----------------------------------------------------------


def test_hosted_stack_is_isolated_and_closed_by_default() -> None:
    yaml = pytest.importorskip("yaml")
    base = yaml.safe_load(BASE_COMPOSE.read_text(encoding="utf-8"))
    overlay = yaml.safe_load(TLS_COMPOSE.read_text(encoding="utf-8"))
    selfhost = yaml.safe_load(SELFHOST_COMPOSE.read_text(encoding="utf-8"))
    api, web, caddy = base["services"]["api"], base["services"]["web"], overlay["services"]["caddy"]
    environment = api["environment"]
    prefix = "${AGENTHUB_HOSTED_NETWORK_PREFIX:-172.30.253}"
    origin = "${AGENTHUB_HOSTED_APP_URL:?set AGENTHUB_HOSTED_APP_URL to the public https origin}"

    # Its own project, volumes and network.
    assert base["name"] == "agenthub-hosted"
    assert set(base["services"]) == {"api", "web"}
    assert set(overlay["services"]) == {"caddy"}
    assert not (set(base["volumes"]) | set(overlay["volumes"])) & set(selfhost["volumes"])
    assert selfhost.get("name") != base["name"]
    assert api["image"] == "${COMPOSE_PROJECT_NAME}-api" and web["image"] == "${COMPOSE_PROJECT_NAME}-web"

    # Settings that cannot be weakened, and nothing optional switched on.
    assert environment["AGENTHUB_ENVIRONMENT"] == "production"
    for key in ("AGENTHUB_HOSTED_ENABLED", "AGENTHUB_COOKIE_SECURE", "AGENTHUB_RATE_LIMIT_ENABLED"):
        assert environment[key] == "true"
    for key in ("AGENTHUB_BOOTSTRAP_TOKEN", "AGENTHUB_SECRET_ENCRYPTION_KEY"):
        assert environment[key].startswith("${" + key + ":?")
    for key in (
        "AGENTHUB_HOSTED_APP_URL",
        "AGENTHUB_PUBLIC_BASE_URL",
        "AGENTHUB_CORS_ORIGINS",
        "AGENTHUB_CLOUD_RUNTIME_PUBLIC_BASE_URL",
    ):
        assert environment[key] == origin
    assert environment["AGENTHUB_CLOUD_RUNTIME_ENABLED"] == "${AGENTHUB_CLOUD_RUNTIME_ENABLED:-false}"
    assert "AGENTHUB_HOSTED_REGISTRATION_ENABLED" not in environment
    assert environment["AGENTHUB_DATABASE_URL"].endswith(":-sqlite+pysqlite:////var/lib/agenthub/agenthub.db}")

    # Credentials reach the API container only.
    assert api["env_file"] == [
        {
            "path": "${AGENTHUB_HOSTED_ENV_FILE:?run scripts/hosted-deploy.py or set AGENTHUB_HOSTED_ENV_FILE to the hosted env file}",
            "required": True,
        }
    ]
    assert "env_file" not in web and "env_file" not in caddy
    assert set(web["environment"]) == {"AGENTHUB_API_HOST", "AGENTHUB_API_PORT", "AGENTHUB_API_WAIT_ATTEMPTS"}
    assert set(caddy["environment"]) == {"AGENTHUB_DOMAIN"}
    assert caddy["environment"]["AGENTHUB_DOMAIN"].startswith("${AGENTHUB_DOMAIN:?")

    # The API is never published, the Web tier only on loopback, the edge on 80 and 443.
    assert "ports" not in api
    assert web["ports"] == ["127.0.0.1:${AGENTHUB_HTTP_PORT:-8090}:80"]
    assert caddy["ports"] == ["${AGENTHUB_PUBLIC_HTTP_PORT:-80}:80", "${AGENTHUB_PUBLIC_HTTPS_PORT:-443}:443"]
    assert "./docker/nginx-hosted.conf:/etc/nginx/conf.d/default.conf:ro" in web["volumes"]
    assert "./docker/Caddyfile.hosted:/etc/caddy/Caddyfile:ro" in caddy["volumes"]

    # Fixed addresses, so the API trusts exactly the Web container for client addresses.
    assert api["networks"]["hosted"]["ipv4_address"] == f"{prefix}.4"
    assert web["networks"]["hosted"]["ipv4_address"] == f"{prefix}.3"
    assert caddy["networks"]["hosted"]["ipv4_address"] == f"{prefix}.2"
    assert environment["AGENTHUB_TRUSTED_PROXY_IPS"] == f'["{prefix}.3"]'
    assert base["networks"]["hosted"]["ipam"]["config"] == [{"subnet": f"{prefix}.0/28", "gateway": f"{prefix}.1"}]

    for service in (api, web, caddy):
        assert service["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in service["security_opt"]
        assert service["restart"] == "unless-stopped"
        assert service["logging"]["options"] == {"max-size": "10m", "max-file": "5"}
    assert api["read_only"] is True and web["read_only"] is True
    assert api["volumes"] == ["hosted-data:/var/lib/agenthub"]

    # The self-hosted stack does not turn hosted mode on.
    selfhost_flag = str(selfhost["services"]["api"]["environment"].get("AGENTHUB_HOSTED_ENABLED", "false"))
    assert selfhost_flag.lower() != "true" and ":-true" not in selfhost_flag


def test_hosted_stack_files_fail_closed_without_a_yaml_parser() -> None:
    base = BASE_COMPOSE.read_text(encoding="utf-8")
    overlay = TLS_COMPOSE.read_text(encoding="utf-8")

    assert "\nname: agenthub-hosted\n" in base
    assert 'AGENTHUB_HOSTED_ENABLED: "true"' in base
    assert 'AGENTHUB_COOKIE_SECURE: "true"' in base
    assert '"127.0.0.1:${AGENTHUB_HTTP_PORT:-8090}:80"' in base
    assert "0.0.0.0" not in base and "AGENTHUB_HTTP_BIND" not in base
    assert "${AGENTHUB_CLOUD_RUNTIME_ENABLED:-false}" in base
    assert "profiles:" not in base and "profiles:" not in overlay
    assert "${AGENTHUB_DOMAIN:?" in overlay and "localhost" not in overlay
    for text in (base, overlay):
        assert not re.search(r"(TOKEN|KEY|PASSWORD)\s*:\s*[A-Za-z0-9]", text), "no literal secret belongs in the stack files"


def test_hosted_edge_validates_clients_and_blocks_private_worker_apis() -> None:
    web_edge = WEB_EDGE.read_text(encoding="utf-8")
    tls_edge = TLS_EDGE.read_text(encoding="utf-8")
    assert_nginx_shape(web_edge)

    # Client addresses come from the edge, never from the browser.
    assert "real_ip_header X-Forwarded-For;" in web_edge
    assert "real_ip_recursive off;" in web_edge
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in web_edge
    assert "$proxy_add_x_forwarded_for" not in web_edge
    assert "proxy_set_header X-Forwarded-Proto https;" in web_edge
    assert "trusted_proxies" not in tls_edge
    assert "{$AGENTHUB_DOMAIN} {" in tls_edge
    assert "reverse_proxy web:80" in tls_edge

    # Private-network worker APIs are refused; the relay stays reachable.
    assert re.search(r"location \^~ /api/internal/ \{\s*return 403;", web_edge)
    assert re.search(r"location = /api/workers/register \{\s*return 403;", web_edge)
    assert re.search(r"location ~ \^/api/workers/\[\^/\]\+/heartbeat\$ \{\s*return 403;", web_edge)
    assert "location /api/worker/ {" in web_edge

    # Per-client throttling answers with 429, and sign-in writes have their own zone.
    assert "limit_req_status 429;" in web_edge
    assert "limit_req_zone $agenthub_hosted_auth_client zone=agenthub_hosted_auth" in web_edge
    assert re.search(r"location /api/auth/ \{\s*limit_req zone=agenthub_hosted_auth ", web_edge)
    assert re.search(r"location = /api/invites/accept \{\s*limit_req zone=agenthub_hosted_auth ", web_edge)

    assert 'add_header Strict-Transport-Security "max-age=31536000" always;' in web_edge
    assert 'add_header X-Frame-Options "SAMEORIGIN" always;' in web_edge
    assert 'add_header X-Content-Type-Options "nosniff" always;' in web_edge
    assert "try_files $uri /index.html;" in web_edge
    assert "proxy_pass http://api:8019;" in web_edge


def test_tool_and_runbook_cover_the_whole_lifecycle() -> None:
    script = TOOL.read_text(encoding="utf-8")
    help_text = run_tool("--help")
    assert help_text.returncode == 0
    commands = ("init", "check", "render", "deploy", "apply", "backup", "rollback", "verify", "status", "decommission")
    for command in commands:
        assert command in help_text.stdout

    assert '"apps/api/alembic.ini", "upgrade", "head"' in script
    assert "app.cloud_runtime_reaper" in script
    for forbidden in ("verify=False", "CERT_NONE", "_create_unverified_context", "shell=True"):
        assert forbidden not in script

    runbook = RUNBOOK.read_text(encoding="utf-8")
    for command in commands:
        assert f"hosted-deploy.py {command}" in runbook
    for reference in (
        "docker-compose.hosted.yml",
        "docker-compose.hosted-tls.yml",
        "AGENTHUB_HOSTED_APP_URL",
        "?mode=register",
        "?mode=login",
        "HOSTED_IDENTITY.md",
        "HOSTED_RUNTIME.md",
        "WEBSITE_DEPLOYMENT.md",
        "managed-by=agenthub",
    ):
        assert reference in runbook

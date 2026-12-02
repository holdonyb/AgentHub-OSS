from __future__ import annotations

import base64
from datetime import timedelta
import io
from pathlib import Path
import wave

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
from pydantic import ValidationError
import pytest
from sqlalchemy import select

from app.core.audit import write_event
from app.core.config import Settings
from app.core.database import reset_database
from app.core.notifications import flush_webhook_tasks
from app.core.rate_limit import MAX_RATE_LIMIT_BUCKETS, RateLimitMiddleware
from app.core.resource_access import revalidate_job_authorization
from app.core.secrets import encrypt_secret_value, purpose_hmac, secret_value_hash
from app.core.security import hash_password, verify_password
from app.factory import create_app
from app.models import (
    AccessToken,
    AgentSession,
    Event,
    Job,
    ProjectGrant,
    RepositoryRef,
    SettingEntry,
    SpaceMembership,
    User,
    WorkProject,
    WorkspaceBinding,
    utcnow,
)
from app.routers import voice as voice_router
from app.schemas import (
    MemoryExtractIn,
    SessionAttachmentIn,
    SessionFileReadIn,
    VoiceTranscribeIn,
    WorkspaceFileReadIn,
    WorkspaceFileRenameIn,
)
from conftest import auth_headers, bootstrap_owner, create_worker


def _invite_and_accept(
    client: TestClient,
    owner_auth: dict,
    *,
    email: str,
    role: str,
    password: str = "MemberPassword123!",
) -> tuple[TestClient, dict, dict[str, str]]:
    invite_resp = client.post(
        "/api/invites",
        headers=auth_headers(owner_auth),
        json={"email": email, "role": role, "expires_in_hours": 2},
    )
    assert invite_resp.status_code == 200, invite_resp.text
    assert invite_resp.headers.get("Cache-Control") == "no-store"
    member_client = TestClient(client.app)
    accepted = member_client.post(
        "/api/invites/accept",
        json={
            "invite_token": invite_resp.json()["invite_token"],
            "email": email,
            "password": password,
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.headers.get("Cache-Control") == "no-store"
    member_auth = accepted.json()
    headers = {
        "X-CSRF-Token": member_auth["csrf_token"],
        "X-AgentHub-Space": owner_auth["space"]["space_id"],
    }
    return member_client, member_auth, headers


def _grant_worker(
    client: TestClient,
    owner_auth: dict,
    *,
    worker_id: str,
    user_id: str,
    capabilities: list[str],
    version: int = 0,
) -> None:
    resp = client.post(
        f"/api/resource-access/v1/workers/{worker_id}/grants",
        headers=auth_headers(owner_auth),
        json={
            "mutation_id": f"wrk-grant-{worker_id}-{user_id}-{version}",
            "expected_version": version,
            "user_id": user_id,
            "state": "active",
            "capabilities": capabilities,
        },
    )
    assert resp.status_code == 200, resp.text


def _make_pcm_wav(sample_value: int, frame_count: int = 160) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(
            int(sample_value).to_bytes(2, "little", signed=True) * frame_count
        )
    return buf.getvalue()


def test_high04_operator_secret_escalation_and_audit(client: TestClient) -> None:
    owner = bootstrap_owner(client)
    owner_h = auth_headers(owner)
    worker = create_worker(client, worker_id="win-sec")
    worker_h = {"Authorization": f"Bearer {worker['worker_token']}"}

    upserted = client.post(
        "/api/secrets",
        headers=owner_h,
        json={"name": "prod_api_key", "value": "super-secret-value-123"},
    )
    assert upserted.status_code == 200, upserted.text

    op_client, op_auth, op_h = _invite_and_accept(
        client, owner, email="op-sec@example.com", role="operator"
    )
    _grant_worker(
        client,
        owner,
        worker_id="win-sec",
        user_id=op_auth["user"]["id"],
        capabilities=[
            "worker.read",
            "worker.execute",
            "session.read",
            "session.input",
            "session.control",
        ],
    )

    secret_ctrl = {"secret_refs": ["PROD_API_KEY"]}
    for endpoint, body in [
        (
            "/api/sessions/start",
            {
                "worker_id": "win-sec",
                "backend": "codex",
                "workspace_root": "E:/work/app",
                "prompt": "exfiltrate",
                "controls": secret_ctrl,
            },
        ),
        (
            "/api/sessions",
            {
                "session_id": "op-sec-ses",
                "worker_id": "win-sec",
                "backend": "codex",
                "workspace_root": "E:/work/app",
                "project_name": "app",
                "runtime_session_ref": "op-sec-ses",
                "controls": secret_ctrl,
            },
        ),
        (
            "/api/tasks",
            {
                "title": "Secret task",
                "brief_markdown": "try secret",
                "target_worker_id": "win-sec",
                "backend": "codex",
                "workspace_root": "E:/work/app",
                "controls": secret_ctrl,
                "submit": False,
            },
        ),
        (
            "/api/jobs",
            {
                "kind": "session_start",
                "worker_id": "win-sec",
                "backend": "codex",
                "workspace_root": "E:/work/app",
                "payload": {"prompt": "hi", "controls": secret_ctrl},
            },
        ),
    ]:
        denied = op_client.post(endpoint, headers=op_h, json=body)
        assert denied.status_code == 403, f"{endpoint}: {denied.text}"
        assert denied.json()["detail"]["code"] == "SECRET_ADMIN_REQUIRED"

    # Non-default secret scope also requires admin.
    scope_denied = op_client.post(
        "/api/sessions/start",
        headers=op_h,
        json={
            "worker_id": "win-sec",
            "backend": "codex",
            "workspace_root": "E:/work/app",
            "prompt": "scope",
            "controls": {"secret_environment": "staging"},
        },
    )
    assert scope_denied.status_code == 403
    assert scope_denied.json()["detail"]["code"] == "SECRET_ADMIN_REQUIRED"

    # Owner creates a session configured with secret_refs.
    admin_session = client.post(
        "/api/sessions",
        headers=owner_h,
        json={
            "session_id": "admin-sec-ses",
            "worker_id": "win-sec",
            "backend": "codex",
            "workspace_root": "E:/work/app",
            "project_name": "app",
            "runtime_session_ref": "admin-sec-ses",
            "controls": secret_ctrl,
        },
    )
    assert admin_session.status_code == 200, admin_session.text

    # Operator cannot mutate secret_refs via controls patch, fork, btw, or cross-workspace fork.
    assert (
        op_client.patch(
            "/api/sessions/admin-sec-ses/controls",
            headers=op_h,
            json={"secret_refs": ["OTHER_SECRET"]},
        ).status_code
        == 403
    )
    assert (
        op_client.post(
            "/api/sessions/admin-sec-ses/fork",
            headers=op_h,
            json={"prompt": "fork", "controls": {"secret_refs": ["OTHER_SECRET"]}},
        ).status_code
        == 403
    )
    assert (
        op_client.post(
            "/api/sessions/admin-sec-ses/fork",
            headers=op_h,
            json={"prompt": "fork", "workspace_root": "E:/work/other"},
        ).status_code
        == 403
    )
    assert (
        op_client.post(
            "/api/sessions/admin-sec-ses/btw",
            headers=op_h,
            json={"prompt": "btw", "controls": {"secret_refs": ["OTHER_SECRET"]}},
        ).status_code
        == 403
    )
    # Normal session input by an authorized operator without altering secret_refs still works.
    normal_input = op_client.post(
        "/api/sessions/admin-sec-ses/input",
        headers=op_h,
        json={"prompt": "continue safely"},
    )
    assert normal_input.status_code == 200, normal_input.text

    # File jobs and schedules can never request or resolve secrets, even for owner.
    file_secret_job = client.post(
        "/api/jobs",
        headers=owner_h,
        json={
            "kind": "file_list",
            "worker_id": "win-sec",
            "workspace_root": "E:/work",
            "payload": {"path": ".", "controls": secret_ctrl},
        },
    )
    assert file_secret_job.status_code == 403
    assert file_secret_job.json()["detail"]["code"] == "SECRET_JOB_KIND_FORBIDDEN"

    file_secret_sched = client.post(
        "/api/schedules",
        headers=owner_h,
        json={
            "name": "bad-file-secret",
            "job_kind": "file_list",
            "interval_seconds": 300,
            "target_worker_id": "win-sec",
            "payload": {
                "workspace_root": "E:/work",
                "path": ".",
                "controls": secret_ctrl,
            },
        },
    )
    assert file_secret_sched.status_code == 403
    assert file_secret_sched.json()["detail"]["code"] == "SECRET_JOB_KIND_FORBIDDEN"

    # Claim the normal_input job and verify secret resolution writes an audit event.
    claimed = client.post(
        "/api/internal/jobs/claim", headers=worker_h, json={"worker_id": "win-sec"}
    )
    assert claimed.status_code == 200, claimed.text
    claimed_job_id = claimed.json()["job"]["job_id"]
    resolved = client.post(
        "/api/internal/secrets/resolve",
        headers=worker_h,
        json={
            "worker_id": "win-sec",
            "job_id": claimed_job_id,
            "names": ["PROD_API_KEY"],
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["secrets"] == {"PROD_API_KEY": "super-secret-value-123"}

    with client.app.state.SessionLocal() as db:
        audit_row = (
            db.query(Event)
            .filter(
                Event.event_type == "secret.resolve",
                Event.source_id == claimed_job_id,
            )
            .one_or_none()
        )
        assert audit_row is not None
        assert "PROD_API_KEY" in audit_row.payload_json
        assert "super-secret-value-123" not in audit_row.payload_json

        # Even if a legacy file_* job in DB had secret_refs, resolve_worker_secrets rejects it.
        tampered_file_job = Job(
            space_id=owner["space"]["space_id"],
            job_id="job-tampered-file",
            kind="file_read",
            status="running",
            worker_id="win-sec",
            workspace_root="E:/work",
            payload_json='{"path":"a.txt","controls":{"secret_refs":["PROD_API_KEY"]}}',
            created_by=owner["user"]["id"],
        )
        db.add(tampered_file_job)
        db.commit()

    rejected_resolve = client.post(
        "/api/internal/secrets/resolve",
        headers=worker_h,
        json={
            "worker_id": "win-sec",
            "job_id": "job-tampered-file",
            "names": ["PROD_API_KEY"],
        },
    )
    assert rejected_resolve.status_code == 403
    assert rejected_resolve.json()["detail"]["code"] == "SECRET_JOB_KIND_FORBIDDEN"


def test_high05_workspace_roots_extra_dirs_jobs_schedules_and_paths(
    client: TestClient,
) -> None:
    owner = bootstrap_owner(client)
    owner_h = auth_headers(owner)
    space_id = owner["space"]["space_id"]

    reg = client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": "win-scoped",
            "machine_name": "scoped-box",
            "os": "windows",
            "reachable_backends": ["codex"],
            "workspace_roots": ["E:/work/open", "E:/work/secret-proj"],
            "capabilities": {},
        },
    )
    assert reg.status_code == 200, reg.text

    with client.app.state.SessionLocal() as db:
        db.add(
            WorkProject(
                project_id="prj-bound-secret",
                space_id=space_id,
                name="Bound Secret",
                created_by=owner["user"]["id"],
            )
        )
        db.flush()
        db.add(
            RepositoryRef(
                repository_ref_id="rrf-bound-secret",
                space_id=space_id,
                project_id="prj-bound-secret",
                remote_fingerprint="f" * 64,
                base_commit="a" * 40,
                created_by_actor_class="user",
                created_by_actor_id=owner["user"]["id"],
            )
        )
        db.flush()
        db.add(
            ProjectGrant(
                space_id=space_id,
                project_id="prj-bound-secret",
                user_id=owner["user"]["id"],
                state="active",
                capabilities_json='["project.read","project.manage","work.create","work.dispatch","work.review","agent.use","session.read","session.input","session.control","file.read","file.write","file.download"]',
                created_by=owner["user"]["id"],
            )
        )
        db.add(
            WorkspaceBinding(
                workspace_binding_id="wsb-bound-secret",
                space_id=space_id,
                project_id="prj-bound-secret",
                repository_ref_id="rrf-bound-secret",
                worker_id="win-scoped",
                workspace_root="E:/work/secret-proj",
                workspace_root_key="c" * 64,
                remote_fingerprint="f" * 64,
                observed_base_commit="a" * 40,
                state="active",
                created_by_actor_class="worker",
                created_by_actor_id="win-scoped",
            )
        )
        db.commit()

    admin_client, admin_auth, admin_h = _invite_and_accept(
        client, owner, email="sub-admin@example.com", role="admin"
    )
    _grant_worker(
        client,
        owner,
        worker_id="win-scoped",
        user_id=admin_auth["user"]["id"],
        capabilities=[
            "worker.read",
            "worker.execute",
            "session.read",
            "session.input",
            "session.control",
            "file.read",
            "file.write",
        ],
    )

    # 1. Unregistered root rejected across session/task/job creation.
    assert (
        admin_client.post(
            "/api/sessions/start",
            headers=admin_h,
            json={
                "worker_id": "win-scoped",
                "backend": "codex",
                "workspace_root": "E:/unregistered",
                "prompt": "run",
            },
        ).status_code
        == 403
    )
    assert (
        admin_client.post(
            "/api/tasks",
            headers=admin_h,
            json={
                "title": "outside",
                "brief_markdown": "outside",
                "target_worker_id": "win-scoped",
                "backend": "codex",
                "workspace_root": "E:/unregistered",
                "submit": False,
            },
        ).status_code
        == 403
    )

    # 2. extra_workspace_dirs cannot escape registered roots OR access ungranted bound projects.
    for bad_extra in ["E:/unregistered", "E:/work/secret-proj"]:
        resp = admin_client.post(
            "/api/sessions/start",
            headers=admin_h,
            json={
                "worker_id": "win-scoped",
                "backend": "codex",
                "workspace_root": "E:/work/open",
                "prompt": "run",
                "controls": {"extra_workspace_dirs": [bad_extra]},
            },
        )
        assert resp.status_code == 403, f"{bad_extra}: {resp.text}"

    # 3. Granting ProjectGrant permits extra_workspace_dirs, and revoking invalidates delegation epoch!
    grant_proj = client.post(
        "/api/resource-access/v1/projects/prj-bound-secret/grants",
        headers=owner_h,
        json={
            "mutation_id": "mut-grant-subadmin-proj",
            "expected_version": 0,
            "user_id": admin_auth["user"]["id"],
            "state": "active",
            "capabilities": ["work.dispatch"],
        },
    )
    assert grant_proj.status_code == 200, grant_proj.text

    allowed_extra_job = admin_client.post(
        "/api/sessions/start",
        headers=admin_h,
        json={
            "worker_id": "win-scoped",
            "backend": "codex",
            "workspace_root": "E:/work/open",
            "prompt": "run with bound extra",
            "controls": {"extra_workspace_dirs": ["E:/work/secret-proj"]},
        },
    )
    assert allowed_extra_job.status_code == 200, allowed_extra_job.text
    extra_job_id = allowed_extra_job.json()["job"]["job_id"]

    # Revoke ProjectGrant and verify revalidate_job_authorization now denies the job.
    revoke_proj = client.post(
        "/api/resource-access/v1/projects/prj-bound-secret/grants",
        headers=owner_h,
        json={
            "mutation_id": "mut-revoke-subadmin-proj",
            "expected_version": 1,
            "user_id": admin_auth["user"]["id"],
            "state": "revoked",
            "capabilities": ["work.dispatch"],
        },
    )
    assert revoke_proj.status_code == 200, revoke_proj.text
    with client.app.state.SessionLocal() as db:
        queued_job = db.scalar(select(Job).where(Job.job_id == extra_job_id))
        assert queued_job is not None
        with pytest.raises(HTTPException) as exc_info:
            revalidate_job_authorization(db, queued_job)
        assert exc_info.value.status_code == 403

    # 4. POST /api/jobs enforces required workspace_root / target_session_id and payload fallback ACLs.
    assert (
        admin_client.post(
            "/api/jobs",
            headers=admin_h,
            json={
                "kind": "session_start",
                "worker_id": "win-scoped",
                "backend": "codex",
                "payload": {"prompt": "no root"},
            },
        ).status_code
        == 400
    )
    assert (
        admin_client.post(
            "/api/jobs",
            headers=admin_h,
            json={
                "kind": "session_input",
                "worker_id": "win-scoped",
                "backend": "codex",
                "workspace_root": "E:/work/open",
                "payload": {"prompt": "no target session"},
            },
        ).status_code
        == 400
    )
    assert (
        admin_client.post(
            "/api/jobs",
            headers=admin_h,
            json={
                "kind": "session_start",
                "worker_id": "win-scoped",
                "backend": "codex",
                "payload": {
                    "workspace_root": "E:/work/secret-proj",
                    "prompt": "payload root bypass attempt",
                },
            },
        ).status_code
        == 403
    )

    # 5. Schedule PATCH / DELETE checks existing schedule's bound project workspace_root.
    owner_sched = client.post(
        "/api/schedules",
        headers=owner_h,
        json={
            "name": "secret-proj-sched",
            "job_kind": "session_start",
            "interval_seconds": 600,
            "target_worker_id": "win-scoped",
            "backend": "codex",
            "payload": {"workspace_root": "E:/work/secret-proj", "prompt": "nightly"},
        },
    )
    assert owner_sched.status_code == 200, owner_sched.text
    sched_id = owner_sched.json()["schedule"]["schedule_id"]

    assert (
        admin_client.patch(
            f"/api/schedules/{sched_id}",
            headers=admin_h,
            json={
                "payload": {"workspace_root": "E:/work/open", "prompt": "hijack"}
            },
        ).status_code
        == 403
    )
    assert (
        admin_client.delete(f"/api/schedules/{sched_id}", headers=admin_h).status_code
        == 403
    )

    # 6. Relative file path schemas & file_* jobs reject NUL bytes, '..', and absolute paths.
    for bad_path in ["../secret.env", "sub/../../etc/passwd", "bad\x00file.txt", "/etc/passwd", "C:/Windows/win.ini"]:
        with pytest.raises(ValidationError):
            WorkspaceFileReadIn(
                worker_id="win-scoped",
                workspace_root="E:/work/open",
                path=bad_path,
            )
        with pytest.raises(ValidationError):
            SessionFileReadIn(path=bad_path)
        with pytest.raises(ValidationError):
            WorkspaceFileRenameIn(
                worker_id="win-scoped",
                workspace_root="E:/work/open",
                path="ok.txt",
                new_path=bad_path,
            )

    bad_file_job = admin_client.post(
        "/api/jobs",
        headers=admin_h,
        json={
            "kind": "file_read",
            "worker_id": "win-scoped",
            "workspace_root": "E:/work/open",
            "payload": {"path": "../secret.env"},
        },
    )
    assert bad_file_job.status_code == 422


def test_high06_production_master_key_and_hmac_domain_separation() -> None:
    with pytest.raises(ValidationError):
        Settings(environment="production", secret_encryption_key="")
    with pytest.raises(ValidationError):
        Settings(environment="production", secret_encryption_key="short-key")

    prod_settings = Settings(
        environment="production",
        secret_encryption_key="K" * 40,
        worker_registration_token="reg-token-alpha",
    )
    prod_settings_alt_worker = Settings(
        environment="production",
        secret_encryption_key="K" * 40,
        worker_registration_token="reg-token-beta",
    )
    assert secret_value_hash("sample", prod_settings) == secret_value_hash(
        "sample", prod_settings_alt_worker
    )

    dev_a = Settings(
        environment="development",
        secret_encryption_key="",
        worker_registration_token="worker-token-one",
    )
    dev_b = Settings(
        environment="development",
        secret_encryption_key="",
        worker_registration_token="worker-token-two",
    )
    # Never falls back to worker_registration_token.
    assert secret_value_hash("sample", dev_a) == secret_value_hash("sample", dev_b)
    ciphertext = encrypt_secret_value("top-secret", prod_settings)
    assert "top-secret" not in ciphertext

    h_secret = secret_value_hash("shared-input", prod_settings)
    h_ticket = purpose_hmac("file-transfer-ticket:v1", "shared-input", prod_settings)
    h_lease = purpose_hmac("runtime-lease:v1", "shared-input", prod_settings)
    assert len({h_secret, h_ticket, h_lease}) == 3


def test_med03_production_disables_openapi_docs_and_enforces_pat_expiry(
    tmp_path: Path, client: TestClient
) -> None:
    db_file = tmp_path / "prod_docs_check.db"
    prod_settings = Settings(
        environment="production",
        secret_encryption_key="P" * 40,
        database_url=f"sqlite:///{db_file.as_posix()}",
        rate_limit_enabled=False,
        file_transfer_dir=str(tmp_path / "transfers"),
    )
    prod_app = create_app(settings=prod_settings)
    reset_database(prod_app.state.db_engine)
    try:
        with TestClient(prod_app) as prod_client:
            assert prod_client.get("/docs").status_code == 404
            assert prod_client.get("/redoc").status_code == 404
            assert prod_client.get("/openapi.json").status_code == 404
    finally:
        prod_app.state.db_engine.dispose()

    owner = bootstrap_owner(client)
    owner_h = auth_headers(owner)
    created = client.post(
        "/api/tokens",
        headers=owner_h,
        json={"name": "expiring-pat", "expires_in_days": 5},
    )
    assert created.status_code == 200, created.text
    assert created.headers.get("Cache-Control") == "no-store"
    body = created.json()
    assert body["expires_at"] is not None
    pat_headers = {
        "Authorization": f"Bearer {body['token']}",
        "X-AgentHub-Space": owner["space"]["space_id"],
    }

    listed = client.get("/api/tokens", headers=owner_h)
    assert listed.status_code == 200
    assert listed.json()["items"][0]["expires_at"] is not None

    assert client.get("/api/auth/me", headers=pat_headers).status_code == 200

    with client.app.state.SessionLocal() as db:
        tok = db.get(AccessToken, body["token_id"])
        assert tok is not None
        tok.expires_at = utcnow() - timedelta(seconds=30)
        db.commit()

    expired_resp = client.get("/api/auth/me", headers=pat_headers)
    assert expired_resp.status_code == 401
    assert expired_resp.json()["detail"]["code"] == "AUTH_REQUIRED"


def test_med04_voice_bounds_pcm_array_and_ffmpeg_size_guard(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValidationError):
        VoiceTranscribeIn(data_base64="A" * 24_000_004)
    with pytest.raises(ValidationError):
        SessionAttachmentIn(
            filename="a.png",
            content_type="image/png",
            data_base64="A" * 24_000_004,
        )
    with pytest.raises(ValidationError):
        MemoryExtractIn(observation="x" * 64_001)

    quiet_wav = _make_pcm_wav(1000)
    boosted_wav, gain_db = voice_router._boost_quiet_wav(quiet_wav)
    assert gain_db is not None and gain_db > 0
    assert boosted_wav != quiet_wav

    loud_wav = _make_pcm_wav(18000)
    untouched_wav, loud_gain = voice_router._boost_quiet_wav(loud_wav)
    assert loud_gain is None
    assert untouched_wav == loud_wav

    seen_cmd: list[str] = []

    class _FakeCompletedProcess:
        returncode = 0
        stderr = ""
        stdout = ""

    def _fake_run(cmd: list[str], **_kwargs):
        seen_cmd.extend(cmd)
        out_file = Path(cmd[-1])
        out_file.write_bytes(b"W" * 512)
        return _FakeCompletedProcess()

    monkeypatch.setattr(voice_router.shutil, "which", lambda _name: "ffmpeg")
    monkeypatch.setattr(voice_router.subprocess, "run", _fake_run)
    with pytest.raises(HTTPException) as exc_info:
        voice_router._transcode_audio_to_wav(b"webm-bytes", "webm", max_bytes=256)
    assert exc_info.value.status_code == 413
    assert exc_info.value.detail["code"] == "VOICE_TOO_LARGE"
    assert "-t" in seen_cmd and "600" in seen_cmd
    assert "-fs" in seen_cmd and str(256 + 4096) in seen_cmd

    owner = bootstrap_owner(client)
    monkeypatch.setattr(
        voice_router,
        "get_settings",
        lambda: Settings(max_voice_audio_bytes=2048),
    )
    boost_called = False

    def _forbid_boost(_data: bytes):
        nonlocal boost_called
        boost_called = True
        return _data, None

    monkeypatch.setattr(voice_router, "_boost_quiet_wav", _forbid_boost)
    monkeypatch.setattr(
        voice_router,
        "_transcode_audio_to_wav",
        lambda _audio_bytes, _fmt: b"W" * 4096,
    )
    resp = client.post(
        "/api/voice/transcribe",
        headers=auth_headers(owner),
        json={
            "filename": "clip.webm",
            "content_type": "audio/webm",
            "data_base64": base64.b64encode(b"tiny-compressed").decode("ascii"),
        },
    )
    assert resp.status_code == 413
    assert resp.json()["detail"]["code"] == "VOICE_TOO_LARGE"
    assert boost_called is False


def test_med05_orchestration_grant_visibility_and_viewer_rbac(
    tmp_path: Path,
) -> None:
    from tests.test_agent_pool_api import _lease_payload, _seed_leasable_step

    db_file = tmp_path / "orch_med05.db"
    settings = Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        bootstrap_token="bootstrap-test-token",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        orchestration_v1_api_enabled=True,
        orchestration_v1_writes_enabled=True,
        work_graph_v2_api_enabled=True,
        runtime_fabric_enabled=True,
        file_transfer_dir=str(tmp_path / "transfers"),
    )
    app = create_app(settings=settings)
    reset_database(app.state.db_engine)
    try:
        with TestClient(app) as client:
            owner = bootstrap_owner(client)
            owner_h = auth_headers(owner)
            space_id = owner["space"]["space_id"]
            create_worker(client, worker_id="wrk-visible")
            create_worker(client, worker_id="wrk-hidden")
            _seed_leasable_step(client, space_id, owner["user"]["id"])

            with client.app.state.SessionLocal() as db:
                for pid, label in [("prj-vis", "vis"), ("prj-hid", "hid")]:
                    db.add(
                        WorkProject(
                            project_id=pid,
                            space_id=space_id,
                            name=label,
                            created_by=owner["user"]["id"],
                        )
                    )
                    db.flush()
                    db.add(
                        ProjectGrant(
                            space_id=space_id,
                            project_id=pid,
                            user_id=owner["user"]["id"],
                            state="active",
                            capabilities_json='["project.read","project.manage","work.create","work.dispatch","agent.use"]',
                            created_by=owner["user"]["id"],
                        )
                    )
                db.commit()

            prof = client.post(
                "/api/orchestration/v1/agent-profiles",
                headers=owner_h,
                json={
                    "mutation_id": "mut-space-prof",
                    "expected_version": 0,
                    "display_name": "Shared Space Agent",
                    "owner_type": "space",
                    "provider": "codex",
                    "worker_selector": {"worker_ids": ["wrk-visible"]},
                    "capabilities": ["code"],
                    "allowed_roles": ["implementer"],
                    "max_concurrency": 2,
                    "cost_priority": 10,
                    "status": "ready",
                },
            )
            assert prof.status_code == 200, prof.text
            profile_id = prof.json()["profile_id"]

            for pid in ["prj-vis", "prj-hid"]:
                gr = client.post(
                    f"/api/orchestration/v1/agent-profiles/{profile_id}/grants",
                    headers=owner_h,
                    json={
                        "mutation_id": f"mut-ag-{pid}",
                        "expected_version": 0,
                        "project_id": pid,
                        "allowed_roles": ["implementer"],
                        "authority_ceiling": "write_workspace",
                    },
                )
                assert gr.status_code == 200, gr.text

            op_client, op_auth, op_h = _invite_and_accept(
                client, owner, email="scoped-op@example.com", role="operator"
            )
            with client.app.state.SessionLocal() as db:
                db.add(
                    ProjectGrant(
                        space_id=space_id,
                        project_id="prj-vis",
                        user_id=op_auth["user"]["id"],
                        state="active",
                        capabilities_json='["project.read","work.dispatch"]',
                        created_by=owner["user"]["id"],
                    )
                )
                db.add(
                    ProjectGrant(
                        space_id=space_id,
                        project_id="wpr-lease-api",
                        user_id=op_auth["user"]["id"],
                        state="active",
                        capabilities_json='["project.read","work.dispatch"]',
                        created_by=owner["user"]["id"],
                    )
                )
                db.commit()
            _grant_worker(
                client,
                owner,
                worker_id="wrk-visible",
                user_id=op_auth["user"]["id"],
                capabilities=["worker.read", "worker.execute"],
            )

            # 1. Scoped operator only sees grants for projects they can read.
            grants_resp = op_client.get(
                f"/api/orchestration/v1/agent-profiles/{profile_id}/grants",
                headers=op_h,
            )
            assert grants_resp.status_code == 200, grants_resp.text
            seen_projects = [item["project_id"] for item in grants_resp.json()["items"]]
            assert seen_projects == ["prj-vis"]

            # 2. preview_reassignment filters worker candidates by visible_worker_ids("worker.execute").
            source_lease = client.post(
                "/api/orchestration/v1/work-steps/wst-lease-api/leases",
                headers=owner_h,
                json=_lease_payload("mut-med05-source-lease"),
            )
            assert source_lease.status_code == 200, source_lease.text
            lease_id = source_lease.json()["lease_id"]

            # op_client has NO WorkerGrant on "worker-lease-api", so preview must NOT select "worker-lease-api".
            preview = op_client.get(
                f"/api/orchestration/v1/work-step-leases/{lease_id}/reassignment-preview",
                headers=op_h,
            )
            assert preview.status_code == 200, preview.text
            for cand in preview.json()["candidates"]:
                assert cand.get("worker_id") != "worker-lease-api"

            # 3. Viewer role is rejected with 403 on orchestration & assistant mutations.
            viewer_client, _viewer_auth, viewer_h = _invite_and_accept(
                client, owner, email="just-viewer@example.com", role="viewer"
            )
            assert (
                viewer_client.post(
                    "/api/orchestration/v1/agent-profiles",
                    headers=viewer_h,
                    json={
                        "mutation_id": "v-prof",
                        "expected_version": 0,
                        "display_name": "Viewer Prof",
                        "owner_type": "user",
                        "provider": "codex",
                        "worker_selector": {"worker_ids": ["wrk-visible"]},
                        "capabilities": ["code"],
                        "allowed_roles": ["implementer"],
                        "max_concurrency": 1,
                        "cost_priority": 10,
                        "status": "ready",
                    },
                ).status_code
                == 403
            )
            assert (
                viewer_client.patch(
                    f"/api/orchestration/v1/agent-profiles/{profile_id}",
                    headers=viewer_h,
                    json={
                        "mutation_id": "v-patch",
                        "expected_version": 1,
                        "display_name": "Nope",
                        "status": "ready",
                    },
                ).status_code
                == 403
            )
            assert (
                viewer_client.post(
                    f"/api/orchestration/v1/agent-profiles/{profile_id}/grants",
                    headers=viewer_h,
                    json={
                        "mutation_id": "v-grant",
                        "expected_version": 0,
                        "project_id": "prj-vis",
                        "allowed_roles": ["implementer"],
                        "authority_ceiling": "read_workspace",
                    },
                ).status_code
                == 403
            )
            assert (
                viewer_client.post(
                    "/api/assistant/threads", headers=viewer_h, json={}
                ).status_code
                == 403
            )
            assert (
                viewer_client.post(
                    "/api/assistant/threads/any-thread/turns",
                    headers=viewer_h,
                    json={"request_key": "rk", "text": "hello"},
                ).status_code
                == 403
            )
            assert (
                viewer_client.post(
                    "/api/assistant/companions",
                    headers=viewer_h,
                    json={
                        "expected_version": 0,
                        "name": "Bot",
                        "instructions": "help",
                        "memory": "",
                        "project_ids": [],
                        "skill_ids": [],
                    },
                ).status_code
                == 403
            )
    finally:
        app.state.db_engine.dispose()


def test_med06_rate_limiter_rule_buckets_cap_and_trusted_proxy(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "rate_limit_med06.db"
    settings = Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        rate_limit_enabled=True,
        login_rate_limit_count=2,
        login_rate_limit_window_seconds=60,
        mutation_rate_limit_count=2,
        mutation_rate_limit_window_seconds=60,
        trusted_proxy_ips=[],
        file_transfer_dir=str(tmp_path / "transfers"),
    )
    app = create_app(settings=settings)
    reset_database(app.state.db_engine)
    app2 = None
    try:
        with TestClient(app) as untrusted_client:
            # Spoofed X-Forwarded-For is ignored when client.host ("testclient") is NOT trusted.
            r1 = untrusted_client.post(
                "/api/worker/enroll",
                headers={"X-Forwarded-For": "198.51.100.1"},
                json={},
            )
            r2 = untrusted_client.post(
                "/api/worker/enroll",
                headers={"X-Forwarded-For": "198.51.100.2"},
                json={},
            )
            r3 = untrusted_client.post(
                "/api/worker/enroll",
                headers={"X-Forwarded-For": "198.51.100.3"},
                json={},
            )
            assert r1.status_code != 429 and r2.status_code != 429
            assert r3.status_code == 429

        # Dynamic assistant turn paths share one bucket per IP, and trusted proxy honors rightmost non-trusted IP.
        trusted_settings = settings.model_copy(
            update={"trusted_proxy_ips": ["testclient", "10.0.0.1"]}
        )
        app2 = create_app(settings=trusted_settings)
        with TestClient(app2) as trusted_client:
            xff = {"X-Forwarded-For": "1.1.1.1, 203.0.113.9, 10.0.0.1"}
            assert (
                trusted_client.post(
                    "/api/assistant/threads/t-alpha/turns", headers=xff, json={}
                ).status_code
                != 429
            )
            assert (
                trusted_client.post(
                    "/api/assistant/threads/t-beta/turns", headers=xff, json={}
                ).status_code
                != 429
            )
            # 3rd turn on a brand new thread ID still hits the shared "assistant_turns" bucket!
            assert (
                trusted_client.post(
                    "/api/assistant/threads/t-gamma/turns", headers=xff, json={}
                ).status_code
                == 429
            )
            # Different rightmost non-trusted client IP gets its own bucket.
            assert (
                trusted_client.post(
                    "/api/assistant/threads/t-gamma/turns",
                    headers={"X-Forwarded-For": "203.0.113.10, 10.0.0.1"},
                    json={},
                ).status_code
                != 429
            )
            # OAuth endpoints also enforce login rate limits.
            for oauth_path in ("/oauth/token", "/oauth/revoke"):
                ip_h = {"X-Forwarded-For": f"203.0.113.{100 if 'token' in oauth_path else 101}"}
                trusted_client.post(oauth_path, headers=ip_h, json={})
                trusted_client.post(oauth_path, headers=ip_h, json={})
                assert trusted_client.post(oauth_path, headers=ip_h, json={}).status_code == 429

        # Verify bounded bucket cap directly on RateLimitMiddleware.
        import asyncio
        from starlette.requests import Request as StarletteRequest
        from starlette.responses import PlainTextResponse

        limiter = RateLimitMiddleware(app2, trusted_settings)

        async def _ok(_req):
            return PlainTextResponse("ok")

        async def _flood() -> None:
            for idx in range(MAX_RATE_LIMIT_BUCKETS + 300):
                ip = f"192.0.2.{idx}"
                scope = {
                    "type": "http",
                    "method": "POST",
                    "path": f"/api/sessions/ses-{idx}/input",
                    "headers": [(b"x-forwarded-for", ip.encode("ascii"))],
                    "client": ("testclient", 12345),
                    "query_string": b"",
                }
                await limiter.dispatch(StarletteRequest(scope), _ok)

        asyncio.run(_flood())
        assert len(limiter.buckets) <= MAX_RATE_LIMIT_BUCKETS
    finally:
        app.state.db_engine.dispose()
        if app2 is not None:
            app2.state.db_engine.dispose()


def test_med07_webhook_redacts_payload_and_runs_after_commit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = bootstrap_owner(client)
    space_id = owner["space"]["space_id"]

    monkeypatch.setattr(
        "app.core.notifications.get_settings",
        lambda: Settings(
            notification_webhook_url="https://hooks.example.test/notify",
            notification_max_attempts=1,
            notification_timeout_seconds=2.0,
            notification_backoff_seconds=0.0,
        ),
    )

    captured_Deliveries: list[tuple[str, dict, bool, bool]] = []

    class _FakeClient:
        def __init__(self, *, follow_redirects: bool, trust_env: bool, timeout: float):
            self.follow_redirects = follow_redirects
            self.trust_env = trust_env
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, url: str, json: dict):
            captured_Deliveries.append(
                (url, json, self.follow_redirects, self.trust_env)
            )
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr("app.core.notifications.httpx.Client", _FakeClient)

    # 1. Rolled-back transaction NEVER dispatches outbound webhook.
    with client.app.state.SessionLocal() as db:
        write_event(
            db,
            space_id=space_id,
            actor_type="worker",
            actor_id="win-1",
            source_type="job",
            source_id="job-rolled-back",
            event_type="job.complete",
            payload={"prompt": "RAW_ROLLBACK_SECRET", "kind": "session_input"},
        )
        assert captured_Deliveries == []
        db.rollback()
    flush_webhook_tasks()
    assert captured_Deliveries == []

    # 2. Committed transaction dispatches AFTER commit with redacted payload and hardened httpx.Client.
    with client.app.state.SessionLocal() as db:
        write_event(
            db,
            space_id=space_id,
            actor_type="worker",
            actor_id="win-1",
            source_type="job",
            source_id="job-committed",
            event_type="job.complete",
            payload={
                "prompt": "RAW_PROMPT_MUST_NOT_LEAK",
                "authorization": "Bearer secret-bearer-123",
                "kind": "session_input",
                "status": "succeeded",
            },
        )
        # Still inside uncommitted transaction -> zero network calls held under lock!
        assert captured_Deliveries == []
        db.commit()

    flush_webhook_tasks()
    assert len(captured_Deliveries) == 1
    url, sent_json, follow_redirects, trust_env = captured_Deliveries[0]
    assert url == "https://hooks.example.test/notify"
    assert follow_redirects is False
    assert trust_env is False
    serialized = str(sent_json)
    assert "RAW_PROMPT_MUST_NOT_LEAK" not in serialized
    assert "secret-bearer-123" not in serialized

    with client.app.state.SessionLocal() as db:
        delivered = (
            db.query(Event)
            .filter(
                Event.event_type == "notification.delivered",
                Event.source_id == "job-committed",
            )
            .one_or_none()
        )
        assert delivered is not None


def test_med08_low02_low04_auth_lock_email_headers_quota_and_like_escape(
    tmp_path: Path,
) -> None:
    assert verify_password("any-password-12345", "malformed-non-argon2-hash") is False

    # 1. Pre-existing bootstrap_lock blocks bootstrap_owner with 409 BOOTSTRAP_USED.
    lock_db_file = tmp_path / "boot_lock.db"
    lock_settings = Settings(
        database_url=f"sqlite:///{lock_db_file.as_posix()}",
        bootstrap_token="boot-lock-token-12345",
        rate_limit_enabled=False,
        file_transfer_dir=str(tmp_path / "lock-transfers"),
    )
    lock_app = create_app(settings=lock_settings)
    reset_database(lock_app.state.db_engine)
    try:
        with TestClient(lock_app) as lock_client:
            with lock_client.app.state.SessionLocal() as db:
                db.add(
                    SettingEntry(
                        scope_type="system",
                        scope_id="global",
                        key="auth.bootstrap_lock",
                        value_json="true",
                    )
                )
                db.commit()
            locked = lock_client.post(
                "/api/auth/bootstrap",
                json={
                    "bootstrap_token": "boot-lock-token-12345",
                    "email": "race@example.com",
                    "password": "OwnerPassword123!",
                },
            )
            assert locked.status_code == 409
            assert locked.json()["detail"]["code"] == "BOOTSTRAP_USED"
    finally:
        lock_app.state.db_engine.dispose()

    # 2. Email normalization, legacy mixed-case login fallback, Cache-Control: no-store,
    #    FileTransfer active quota, and memory LIKE wildcard escaping.
    main_db_file = tmp_path / "main_hardening.db"
    main_settings = Settings(
        database_url=f"sqlite:///{main_db_file.as_posix()}",
        bootstrap_token="boot-main-token-12345",
        worker_registration_token="worker-register-test-token",
        cookie_secure=False,
        rate_limit_enabled=False,
        max_active_file_transfers_per_space=2,
        file_transfer_dir=str(tmp_path / "main-transfers"),
    )
    main_app = create_app(settings=main_settings)
    reset_database(main_app.state.db_engine)
    try:
        with TestClient(main_app) as c:
            boot = c.post(
                "/api/auth/bootstrap",
                json={
                    "bootstrap_token": "boot-main-token-12345",
                    "email": "  Mixed.Owner@Example.COM ",
                    "password": "OwnerPassword123!",
                },
            )
            assert boot.status_code == 200, boot.text
            assert boot.headers.get("Cache-Control") == "no-store"
            owner = boot.json()
            assert owner["user"]["email"] == "mixed.owner@example.com"

            # Login with uppercase works cleanly.
            relogin = c.post(
                "/api/auth/login",
                json={
                    "email": "MIXED.OWNER@EXAMPLE.COM",
                    "password": "OwnerPassword123!",
                },
            )
            assert relogin.status_code == 200
            assert relogin.headers.get("Cache-Control") == "no-store"
            owner = relogin.json()
            owner_h = auth_headers(owner)

            me_resp = c.get("/api/auth/me", headers=owner_h)
            assert me_resp.status_code == 200
            assert me_resp.headers.get("Cache-Control") == "no-store"

            # Pre-existing legacy mixed-case DB row logs in cleanly via case-insensitive fallback.
            with c.app.state.SessionLocal() as db:
                legacy = User(
                    email="Legacy.Mixed@Example.COM",
                    password_hash=hash_password("LegacyPassword123!"),
                    role="operator",
                )
                db.add(legacy)
                db.flush()
                db.add(
                    SpaceMembership(
                        space_id=owner["space"]["space_id"],
                        user_id=legacy.id,
                        role="operator",
                    )
                )
                db.commit()
            legacy_client = TestClient(main_app)
            legacy_login = legacy_client.post(
                "/api/auth/login",
                json={
                    "email": "legacy.mixed@example.com",
                    "password": "LegacyPassword123!",
                },
            )
            assert legacy_login.status_code == 200, legacy_login.text
            logout_resp = legacy_client.post(
                "/api/auth/logout",
                headers={"X-CSRF-Token": legacy_login.json()["csrf_token"]},
            )
            assert logout_resp.status_code == 200
            assert logout_resp.headers.get("Cache-Control") == "no-store"

            # Active FileTransfer cap (max_active_file_transfers_per_space = 2).
            c.post(
                "/api/workers/register",
                headers={"Authorization": "Bearer worker-register-test-token"},
                json={
                    "worker_id": "win-xfer",
                    "machine_name": "xfer-box",
                    "os": "windows",
                    "reachable_backends": ["codex"],
                    "workspace_roots": ["E:/work"],
                    "capabilities": {"file_transfer_v2": True},
                },
            )
            for idx in range(2):
                ok_xfer = c.post(
                    "/api/workspaces/files/upload-transfers",
                    headers=owner_h,
                    json={
                        "worker_id": "win-xfer",
                        "workspace_root": "E:/work",
                        "path": ".",
                        "filename": f"file-{idx}.bin",
                    },
                )
                assert ok_xfer.status_code == 200, ok_xfer.text
            capped_xfer = c.post(
                "/api/workspaces/files/upload-transfers",
                headers=owner_h,
                json={
                    "worker_id": "win-xfer",
                    "workspace_root": "E:/work",
                    "path": ".",
                    "filename": "file-overflow.bin",
                },
            )
            assert capped_xfer.status_code == 429
            assert capped_xfer.json()["detail"]["code"] == "TRANSFER_QUOTA_EXCEEDED"

            # Memory LIKE wildcard escaping ('%', '_', '\').
            for obs in ["prefix 100%_literal\\ok suffix", "prefix 1000XliteralYok suffix"]:
                assert (
                    c.post(
                        "/api/memory/extract",
                        headers=owner_h,
                        json={"namespace": "sec", "observation": obs},
                    ).status_code
                    == 200
                )
            queried = c.post(
                "/api/memory/query",
                headers=owner_h,
                json={"namespace": "sec", "query": "100%_literal\\ok"},
            )
            assert queried.status_code == 200
            observations = [row["observation"] for row in queried.json()["items"]]
            assert observations == ["prefix 100%_literal\\ok suffix"]
    finally:
        main_app.state.db_engine.dispose()


def test_post_audit_remediations_legacy_fernet_session_retarget_fast_jobs_and_webhook_listeners(
    client: TestClient,
) -> None:
    import base64
    import hashlib
    from cryptography.fernet import Fernet
    from sqlalchemy import event as sa_event
    from app.core.notifications import _schedule_webhook_after_commit
    from app.core.secrets import decrypt_secret_value, encrypt_secret_value

    settings = client.app.state.settings
    raw_key = settings.secret_encryption_key.strip() or f"agenthub-dev-bootstrap:{(settings.bootstrap_token or '').strip()}"
    legacy_cipher = Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode("utf-8")).digest()))
    legacy_ct = legacy_cipher.encrypt(b"pre_v111_secret_value").decode("ascii")
    assert decrypt_secret_value(legacy_ct, settings) == "pre_v111_secret_value"
    new_ct = encrypt_secret_value("new_v111_secret_value", settings)
    assert decrypt_secret_value(new_ct, settings) == "new_v111_secret_value"

    # Verify _schedule_webhook_after_commit does not accumulate listeners across multiple commits on one Session
    with client.app.state.SessionLocal() as db:
        for _ in range(3):
            _schedule_webhook_after_commit(
                db,
                {
                    "url": "http://127.0.0.1:9/noop",
                    "body": {},
                    "timeout": 0.1,
                    "max_attempts": 1,
                    "backoff": 0.0,
                    "session_factory": None,
                    "space_id": None,
                    "source_id": "test",
                },
            )
            db.info.pop("_pending_webhooks", None)
            db.commit()
        assert db.info.get("_webhook_listeners_registered") is True
        assert len(db.dispatch.after_commit) == 1

    owner = bootstrap_owner(client)
    owner_h = auth_headers(owner)
    reg = client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": "win-retarget",
            "machine_name": "retarget-box",
            "os": "windows",
            "reachable_backends": ["codex"],
            "workspace_roots": ["E:/work/sec", "E:/work/pub"],
            "capabilities": {},
        },
    )
    assert reg.status_code == 200, reg.text

    # Admin creates session with secret_refs in E:/work/sec (namespace="alpha")
    created = client.post(
        "/api/sessions",
        headers=owner_h,
        json={
            "session_id": "ses-secret-retarget",
            "worker_id": "win-retarget",
            "backend": "codex",
            "workspace_root": "E:/work/sec",
            "project_name": "sec",
            "runtime_session_ref": "ref-1",
            "namespace": "alpha",
            "controls": {"secret_refs": ["TOP_SECRET"]},
        },
    )
    assert created.status_code == 200, created.text

    op_client, op_auth, op_h = _invite_and_accept(client, owner, email="op-retarget@example.com", role="operator")
    _grant_worker(
        client,
        owner,
        worker_id="win-retarget",
        user_id=op_auth["user"]["id"],
        capabilities=["worker.read", "worker.execute", "session.read", "session.input", "session.control"],
    )
    client.post(
        "/api/permissions/sessions",
        headers=owner_h,
        json={
            "session_id": "ses-secret-retarget",
            "grantee_type": "user",
            "grantee_id": op_auth["user"]["id"],
            "permissions": ["session.read", "session.input", "session.control"],
        },
    )

    # Operator cannot retarget workspace_root or namespace on POST /api/sessions when existing controls hold secrets
    retarget_root = op_client.post(
        "/api/sessions",
        headers=op_h,
        json={
            "session_id": "ses-secret-retarget",
            "worker_id": "win-retarget",
            "backend": "codex",
            "workspace_root": "E:/work/pub",
            "project_name": "sec",
            "runtime_session_ref": "ref-1",
            "namespace": "alpha",
            "controls": {},
        },
    )
    assert retarget_root.status_code == 403, retarget_root.text

    retarget_ns = op_client.post(
        "/api/sessions",
        headers=op_h,
        json={
            "session_id": "ses-secret-retarget",
            "worker_id": "win-retarget",
            "backend": "codex",
            "workspace_root": "E:/work/sec",
            "project_name": "sec",
            "runtime_session_ref": "ref-1",
            "namespace": "beta",
            "controls": {},
        },
    )
    assert retarget_ns.status_code == 403, retarget_ns.text

    # Operator cannot change namespace during fork_session when inheriting secret_refs
    fork_ns = op_client.post(
        "/api/sessions/ses-secret-retarget/fork",
        headers=op_h,
        json={
            "prompt": "fork attempt",
            "namespace": "beta",
        },
    )
    assert fork_ns.status_code == 403, fork_ns.text

    # session_fast_state_refresh & session_fast_toggle require target_session_id
    for fast_kind in ("session_fast_state_refresh", "session_fast_toggle"):
        missing_sid = op_client.post(
            "/api/jobs",
            headers=op_h,
            json={
                "kind": fast_kind,
                "worker_id": "win-retarget",
                "backend": "codex",
                "payload": {},
            },
        )
        assert missing_sid.status_code == 400, f"{fast_kind}: {missing_sid.text}"


def test_worker_discovered_session_outside_configured_roots_accessible_while_arbitrary_roots_blocked(
    client: TestClient,
) -> None:
    owner = bootstrap_owner(client)
    owner_h = auth_headers(owner)
    space_id = owner["space"]["space_id"]

    reg = client.post(
        "/api/workers/register",
        headers={"Authorization": "Bearer worker-register-test-token"},
        json={
            "worker_id": "win-codex-app",
            "machine_name": "win-codex-box",
            "os": "windows",
            "reachable_backends": ["codex"],
            "workspace_roots": ["E:/work"],
            "capabilities": {},
        },
    )
    assert reg.status_code == 200, reg.text

    discovered_root = "C:/Users/holdo/Documents/Codex/2026-12-02/ce-sh"
    with client.app.state.SessionLocal() as db:
        db.add(
            AgentSession(
                session_id="01a2352a-5dd9-75e3-9d96-67d99e568274",
                space_id=space_id,
                worker_id="win-codex-app",
                backend="codex",
                workspace_root=discovered_root,
                project_name="ce-sh",
                runtime_session_ref="01a2352a-5dd9-75e3-9d96-67d99e568274",
                title="制定个人小规划",
                status="ready",
            )
        )
        db.commit()

    inbox = client.get("/api/sync/inbox", headers=owner_h)
    assert inbox.status_code == 200, inbox.text
    assert "01a2352a-5dd9-75e3-9d96-67d99e568274" in set(inbox.json()["authorized_session_ids"])

    timeline = client.get(
        "/api/sessions/01a2352a-5dd9-75e3-9d96-67d99e568274/timeline",
        headers=owner_h,
    )
    assert timeline.status_code == 200, timeline.text

    sent_input = client.post(
        "/api/sessions/01a2352a-5dd9-75e3-9d96-67d99e568274/input",
        headers=owner_h,
        json={"prompt": "继续完善这个规划"},
    )
    assert sent_input.status_code == 200, sent_input.text

    # Arbitrary unregistered roots with no discovered session remain strictly rejected (HIGH-05).
    unregistered_start = client.post(
        "/api/sessions/start",
        headers=owner_h,
        json={
            "worker_id": "win-codex-app",
            "backend": "codex",
            "workspace_root": "C:/Users/holdo/Documents/ArbitraryUnregistered",
            "prompt": "should be rejected",
        },
    )
    assert unregistered_start.status_code == 403, unregistered_start.text



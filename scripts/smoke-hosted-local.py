"""Run with the API requirements in a disposable checkout or the API image.

Verify the actual hosted local provider with synthetic content and an in-memory
machine. No production account, subscription, database or Compute API is used.
Pass the dedicated model key over stdin. The environment must be empty of
AGENTHUB_ variables so a live database or an alternate provider cannot leak in.
"""

from pathlib import Path
import argparse
import json
import os
import secrets
import sys
from tempfile import TemporaryDirectory


def main() -> None:
    if not __debug__:
        raise RuntimeError("inference checks require assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    args = parser.parse_args()
    if any(key.startswith("AGENTHUB_") for key in os.environ):
        parser.error("run in an isolated process, without a deployed environment file")
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "apps/api/tests"))
    import conftest
    from fastapi.testclient import TestClient
    from app.core.config import Settings
    from app.factory import create_app
    from app.cloud_runtime_local import LocalCloudProvider
    from app.hosted_models import HostedUsageLedger
    from app.models import CloudRuntimeLease
    import test_runtime_gateway as checks

    secret = sys.stdin.readline().strip()
    if len(secret) != 64:
        parser.error("supply the local model secret on stdin")
    with TemporaryDirectory() as tmp:
        db = (Path(tmp) / "smoke.sqlite").resolve()
        settings = Settings(
            _env_file=None, environment="test", database_url=f"sqlite+pysqlite:///{db.as_posix()}",
            file_transfer_dir=tmp, cookie_secure=False, bootstrap_token=secrets.token_hex(32),
            secret_encryption_key=secrets.token_hex(32), hosted_enabled=True,
            hosted_gateway_provider="local", hosted_local_key=secret,
            hosted_registration_enabled=True, hosted_registration_method="username",
            hosted_member_turn_limit=1, voice_agent_timeout_seconds=85,
            cloud_runtime_enabled=True, cloud_runtime_public_base_url=args.origin,
            cloud_runtime_project_id="agenthub-synthetic-only",
        )
        app = create_app(settings)
        app.state.cloud_runtime_provider = LocalCloudProvider()
        assert Path(app.state.db_engine.url.database).resolve() == db
        # Do not enter the application lifespan. Reconciliation runs only on the
        # in-memory provider when called explicitly from the test harness.
        client = TestClient(app)
        try:
            status = client.get("/api/auth/hosted").json()
            assert status["registration_enabled"] and status["cloud_enabled"]
            account = client.post("/api/auth/register", json={
                "username": "registration_test", "password": secrets.token_hex(18),
            })
            assert account.status_code == 200, account.status_code
            hosted = checks.Hosted(client, conftest.auth_headers(account.json()), checks.FakeProvider())
            thread = checks.new_thread(hosted)
            with app.state.SessionLocal() as session:
                assert session.query(CloudRuntimeLease).count() == 0
            print("Signup, workspace and thread opened with zero machines")
            assert checks.send_turn(hosted, thread).status_code == 200
            assert checks.send_turn(hosted, thread).status_code == 200
            machine, env = checks.boot_machine(hosted)
            assert secret not in json.dumps(env)
            os.environ.update(env)
            for step in range(4):
                job = checks.claim_round(hosted, machine)
                result = checks.inference.execute(job, machine)
                assert secret not in result + json.dumps(job)
                machine.complete_job(job["job_id"], result)
                checks.assistant_execution.tick(app)
                turn = checks.first_turn(hosted, thread)
                if turn["status"] != "processing":
                    break
            print("First task", turn["status"], "model rounds", step + 1)
            assert turn["status"] == "completed" and turn["answer"]
            assert turn["inference"]["source"]["model"] == settings.hosted_local_model
            assert step >= 1, "expected a project lookup before summarizing"
            assert any(word in turn["answer"] for word in ["没有", "暂无", "0", "无可", "空", "未找到"])
            assert secret not in json.dumps(turn)
            usage = client.get("/api/auth/usage", headers=hosted.headers).json()
            assert usage["turns_used"] == usage["active_machines"] == 1
            assert checks.send_turn(hosted, checks.new_thread(hosted)).status_code == 429
            with app.state.SessionLocal() as session:
                assert session.query(HostedUsageLedger).one().units == 1
                assert session.query(CloudRuntimeLease).count() == 1
            events = checks.gateway_events(hosted)
            assert len([e for e in events if e.event_type == checks.hosted_gateway.COMPLETED_EVENT]) == step + 1
            assert secret not in "".join(e.payload_json for e in events)
            print("Verified actual inference, one synthetic machine, one metered turn, duplicate reuse and quota rejection")
        finally:
            client.close()
            app.state.db_engine.dispose()


if __name__ == "__main__":
    main()

from datetime import timedelta

from sqlalchemy import select

from app.job_receipts import timestamp
from app.models import Event, Job, Worker, WorkerGrant, utcnow
from test_voice_actions import voice_setup


def queued(setup):
    client, headers, _ = setup
    response = client.post("/api/sessions/voice-session/input", headers=headers, json={"prompt": "check progress"})
    assert response.status_code == 200, response.text
    return response.json()["job"]["job_id"]


def worker_headers(client):
    from app.core.security import hash_token
    with client.app.state.SessionLocal() as db:
        db.scalar(select(Worker).where(Worker.worker_id == "win-main")).token_hash = hash_token("progress-worker")
        db.commit()
    return {"Authorization": "Bearer progress-worker"}


def test_receipt_distinguishes_claim_execution_delivery_and_result(voice_setup):
    client, headers, _ = voice_setup
    job_id = queued(voice_setup)
    url = f"/api/jobs/{job_id}/receipt"
    read = lambda: client.get(url, headers=headers).json()
    assert read()["stage"] == "queued"
    wh = worker_headers(client)
    claim = client.post("/api/internal/jobs/claim", headers=wh, json={"worker_id": "win-main"})
    assert claim.status_code == 200, claim.text
    assert read()["stage"] == "claimed"
    with client.app.state.SessionLocal() as db:
        attempt = timestamp(db.scalar(select(Job).where(Job.job_id == job_id)).claimed_at)
    progress_url = f"/api/internal/jobs/{job_id}/progress"
    payload = {"worker_id": "win-main", "attempt": attempt, "stage": "executing"}
    for _ in range(2):
        assert client.post(progress_url, headers=wh, json=payload).status_code == 200
    assert read()["stage"] == "executing"
    assert [m["stage"] for m in read()["milestones"]] == ["received", "claimed", "executing"]
    assert client.post(progress_url, headers=wh, json={**payload, "attempt": "old-attempt"}).status_code == 409
    assert client.post(progress_url, headers=wh, json={**payload, "stage": "returning_result"}).status_code == 200
    assert client.post(progress_url, headers=wh, json=payload).status_code == 200
    assert read()["stage"] == "returning_result"
    done = client.post(f"/api/internal/jobs/{job_id}/complete", headers=wh,
        json={"worker_id": "win-main", "result_text": "已送达后端 CLI，等待 transcript 同步"})
    assert done.status_code == 200, done.text
    assert read()["stage"] == "delivered"
    assert read()["completion_verified"] is False
    assert client.post(progress_url, headers=wh, json=payload).status_code == 409
    with client.app.state.SessionLocal() as db:
        job = db.scalar(select(Job).where(Job.job_id == job_id))
        job.result_text = "Actual final report"
        db.commit()
    assert read()["stage"] == "result_received"


def test_offline_and_resource_revocation_are_visible_without_leaking_receipt(voice_setup):
    client, headers, _ = voice_setup
    job_id = queued(voice_setup)
    url = f"/api/jobs/{job_id}/receipt"
    with client.app.state.SessionLocal() as db:
        worker = db.scalar(select(Worker).where(Worker.worker_id == "win-main"))
        worker.last_heartbeat_at = utcnow() - timedelta(minutes=10)
        db.commit()
    response = client.get(url, headers=headers)
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["reason"] == "worker_offline"
    with client.app.state.SessionLocal() as db:
        for grant in db.scalars(select(WorkerGrant)):
            grant.state = "revoked"
            grant.version += 1
        db.commit()
    assert client.get(url, headers=headers).status_code == 404

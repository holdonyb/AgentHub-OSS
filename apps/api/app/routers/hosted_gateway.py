"""Model gateway endpoint for elastic runtime machines. See ``app.hosted_gateway``.

The body carries the caller's identity for one claimed job and nothing else.
Extra fields are rejected, so a prompt, model or URL can never be supplied.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from app import hosted_gateway
from app.core.deps import Actor, DbSession, require_worker

router = APIRouter(tags=["hosted-gateway"])


class GatewayRoundIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    worker_id: str = Field(min_length=1, max_length=160)
    attempt: str = Field(min_length=1, max_length=64)


@router.post("/api/worker/jobs/{job_id}/assistant-gateway")
@router.post("/api/internal/jobs/{job_id}/assistant-gateway")
async def assistant_gateway(job_id: str, payload: GatewayRoundIn, request: Request, response: Response,
                            db: DbSession, actor: Actor = Depends(require_worker)):
    response.headers["Cache-Control"] = "no-store"
    if payload.worker_id != actor.actor_id:
        raise HTTPException(403, detail={"message": "Worker token is bound to another worker", "code": "WORKER_ID_MISMATCH"})
    space_id, worker_id = str(actor.space_id), actor.actor_id
    # The provider call can take a while and must not pin the connection that authenticated the Worker.
    await run_in_threadpool(db.close)
    return await hosted_gateway.run_inference(
        request.app, space_id=space_id, worker_id=worker_id, job_id=job_id, attempt=payload.attempt
    )

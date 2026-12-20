"""Elastic runtime status, the member's stop request and first-boot enrollment.

The router is mounted under ``/api/assistant`` by ``app.routers.assistant``.
None of these handlers calls the cloud provider on behalf of a member: status
is a database read and stop records intent for the background reconciler. Only
the machine-facing enrollment exchange asks the provider to confirm which
machine is calling.
"""

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app import cloud_runtime
from app.core.deps import Actor, DbSession, require_min_role

router = APIRouter(tags=["cloud-runtime"])


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CloudRuntimeStopIn(StrictInput):
    profile: str = Field(default="default", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")


class BootEnrollIn(StrictInput):
    instance: str = Field(min_length=1, max_length=63, pattern=r"^[a-z]([-a-z0-9]{0,61}[a-z0-9])?$")
    worker_id: str = Field(min_length=1, max_length=160, pattern=r"^[a-z0-9][a-z0-9-]{0,159}$")
    proof: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")


@router.get("/cloud-runtime")
def cloud_runtime_status(request: Request, response: Response, db: DbSession,
                         actor: Actor = Depends(require_min_role("viewer"))):
    response.headers["Cache-Control"] = "no-store"
    lease = cloud_runtime.lease_for(db, str(actor.space_id), actor.actor_id, "default")
    return {"enabled": request.app.state.settings.cloud_runtime_enabled,
            "lease": cloud_runtime.lease_summary(lease) if lease else None}


@router.post("/cloud-runtime/stop")
def stop_cloud_runtime(payload: CloudRuntimeStopIn, request: Request, response: Response, db: DbSession,
                       actor: Actor = Depends(require_min_role("operator"))):
    response.headers["Cache-Control"] = "no-store"
    lease = cloud_runtime.request_stop(db, space_id=str(actor.space_id), user_id=actor.actor_id, profile=payload.profile)
    db.commit()
    if lease is None:
        return {"ok": True, "lease": None}
    cloud_runtime.request_reconcile(request.app)
    return {"ok": True, "lease": cloud_runtime.lease_summary(lease)}


@router.post("/cloud-runtime/boot/enroll")
def boot_enroll(payload: BootEnrollIn, request: Request, response: Response, db: DbSession):
    response.headers["Cache-Control"] = "no-store"
    return cloud_runtime.issue_boot_enrollment(
        db,
        settings=request.app.state.settings,
        provider=getattr(request.app.state, "cloud_runtime_provider", None),
        instance=payload.instance,
        worker_id=payload.worker_id,
        proof=payload.proof,
    )

"""Elastic cloud execution leases.

The control plane owns a small, explicit state machine and delegates provider
operations to an adapter. The adapter is synchronous on purpose. Calls happen
from the existing background scheduler, while HTTP requests only enqueue or
observe durable lease state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import re
import shlex
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.audit import write_event
from app.core.config import Settings
from app.core.security import generate_token, hash_token
from app.models import CloudRuntimeLease, Worker, WorkerEnrollment, utcnow


@dataclass(frozen=True)
class ProviderInstance:
    name: str
    state: str
    address: str | None = None
    operation_id: str | None = None


class CloudRuntimeProvider(Protocol):
    def create(self, *, name: str, worker_id: str, enrollment_token: str, settings: Settings) -> ProviderInstance: ...
    def start(self, *, name: str, settings: Settings) -> ProviderInstance: ...
    def stop(self, *, name: str, settings: Settings) -> ProviderInstance: ...
    def delete(self, *, name: str, settings: Settings) -> ProviderInstance: ...
    def inspect(self, *, name: str, settings: Settings) -> ProviderInstance: ...


def _safe_name(value: str) -> str:
    value = re.sub(r"[^a-z0-9-]", "-", value.lower()).strip("-")
    return (value or "runtime")[:40]


def _rotate_worker_id(lease: CloudRuntimeLease, now) -> None:
    generation = hashlib.sha256(f"{lease.id}:{now.isoformat()}".encode()).hexdigest()[:18]
    lease.worker_id = _safe_name(f"cloud-{generation}")[:160]


def lease_summary(lease: CloudRuntimeLease) -> dict[str, Any]:
    return {
        "lease_id": lease.id,
        "profile": lease.profile,
        "provider": lease.provider,
        "provider_instance_name": lease.provider_instance_name,
        "worker_id": lease.worker_id,
        "backend": lease.backend,
        "lifecycle_state": lease.lifecycle_state,
        "provider_state": lease.provider_state,
        "idle_deadline": lease.idle_deadline,
        "retention_deadline": lease.retention_deadline,
        "last_activity_at": lease.last_activity_at,
        "provisioned_at": lease.provisioned_at,
        "stopped_at": lease.stopped_at,
        "deleted_at": lease.deleted_at,
        "last_error": lease.last_error,
    }


def _provider(settings: Settings, override: CloudRuntimeProvider | None = None) -> CloudRuntimeProvider:
    if override is not None:
        return override
    if settings.cloud_runtime_provider != "gcp":
        raise RuntimeError(f"Unsupported cloud runtime provider: {settings.cloud_runtime_provider}")
    return GcpComputeProvider()


def get_or_create_lease(
    db: Session,
    *,
    space_id: str,
    user_id: str,
    profile: str,
    backend: str,
    settings: Settings,
) -> CloudRuntimeLease:
    lease = db.scalar(
        select(CloudRuntimeLease).where(
            CloudRuntimeLease.space_id == space_id,
            CloudRuntimeLease.user_id == user_id,
            CloudRuntimeLease.profile == profile,
        ).with_for_update()
    )
    now = utcnow()
    if lease is None:
        stable = hashlib.sha256(f"{space_id}:{user_id}:{profile}".encode()).hexdigest()[:18]
        lease = CloudRuntimeLease(
            space_id=space_id,
            user_id=user_id,
            profile=profile,
            provider=settings.cloud_runtime_provider,
            provider_instance_name=_safe_name(f"ah-{stable}"),
            zone=settings.cloud_runtime_zone,
            machine_type=settings.cloud_runtime_machine_type,
            worker_id=_safe_name(f"cloud-{stable}")[:160],
            backend=backend,
            last_activity_at=now,
            idle_deadline=now + timedelta(seconds=settings.cloud_runtime_idle_seconds),
            retention_deadline=now + timedelta(seconds=settings.cloud_runtime_retention_seconds),
            updated_at=now,
        )
        db.add(lease)
        try:
            db.flush()
        except IntegrityError:
            # Two first-use requests may race before either sees the unique
            # lease row. Keep one durable row and let the losing request reuse
            # it instead of turning a harmless double click into a 500.
            db.rollback()
            lease = db.scalar(
                select(CloudRuntimeLease).where(
                    CloudRuntimeLease.space_id == space_id,
                    CloudRuntimeLease.user_id == user_id,
                    CloudRuntimeLease.profile == profile,
                ).with_for_update()
            )
            if lease is None:
                raise
    return lease


def touch_lease(db: Session, lease: CloudRuntimeLease, *, settings: Settings) -> None:
    now = utcnow()
    lease.last_activity_at = now
    lease.idle_deadline = now + timedelta(seconds=settings.cloud_runtime_idle_seconds)
    lease.retention_deadline = now + timedelta(seconds=settings.cloud_runtime_retention_seconds)
    lease.updated_at = now
    if lease.lifecycle_state in {"idle", "stopped"}:
        lease.lifecycle_state = "starting" if lease.lifecycle_state == "stopped" else "ready"


def reconcile_lease(
    db: Session,
    lease: CloudRuntimeLease,
    *,
    settings: Settings,
    actor_id: str,
    enrollment_token: str | None = None,
    provider: CloudRuntimeProvider | None = None,
) -> CloudRuntimeLease:
    if not settings.cloud_runtime_enabled:
        lease.last_error = "Cloud runtime provisioning is disabled"
        lease.lifecycle_state = "failed"
        lease.updated_at = utcnow()
        return lease
    locked = db.scalar(
        select(CloudRuntimeLease).where(CloudRuntimeLease.id == lease.id).with_for_update()
    )
    if locked is not None:
        lease = locked
    now = utcnow()
    provider = _provider(settings, provider)
    try:
        if lease.lifecycle_state in {"requested", "failed", "deleted"}:
            if lease.lifecycle_state == "deleted":
                _rotate_worker_id(lease, now)
            if not enrollment_token:
                enrollment_token = generate_token("ahe")
                db.add(WorkerEnrollment(
                    space_id=lease.space_id,
                    label=f"cloud:{lease.worker_id}",
                    token_hash=hash_token(enrollment_token),
                    created_by=actor_id,
                    expires_at=now + timedelta(hours=1),
                ))
                db.flush()
                # The VM receives this one-time enrollment token in its startup
                # script. Commit it before the provider call so a control-plane
                # restart cannot create a machine with a token that rolled back.
                db.commit()
            lease.lifecycle_state = "provisioning"
            lease.last_error = None
            lease.updated_at = now
            instance = provider.create(name=lease.provider_instance_name, worker_id=lease.worker_id, enrollment_token=enrollment_token, settings=settings)
        elif lease.lifecycle_state in {"stopped", "stopping", "idle"}:
            lease.lifecycle_state = "starting"
            lease.updated_at = now
            instance = provider.start(name=lease.provider_instance_name, settings=settings)
        else:
            instance = provider.inspect(name=lease.provider_instance_name, settings=settings)
        lease.provider_state = instance.state
        lease.provider_instance_url = instance.address
        lease.operation_id = instance.operation_id
        if instance.state == "DELETED" and lease.lifecycle_state not in {"requested", "failed"}:
            # A provider-side deletion can happen independently of the
            # reaper. Rotate the worker identity so the next enrollment cannot
            # collide with the old worker token, then provision a fresh VM.
            _rotate_worker_id(lease, now)
            lease.lifecycle_state = "requested"
            lease.last_error = None
            lease.updated_at = now
            db.commit()
            return reconcile_lease(db, lease, settings=settings, actor_id=actor_id, provider=provider)
        worker = db.scalar(select(Worker).where(Worker.space_id == lease.space_id, Worker.worker_id == lease.worker_id))
        worker_online = bool(worker and worker.last_heartbeat_at and worker.last_heartbeat_at >= now - timedelta(seconds=settings.heartbeat_offline_seconds))
        if instance.state in {"RUNNING", "PROVISIONING", "STAGING", "PENDING"}:
            lease.lifecycle_state = "ready" if instance.state == "RUNNING" and worker_online else "provisioning"
            if lease.provisioned_at is None and instance.state == "RUNNING" and worker_online:
                lease.provisioned_at = now
            if worker_online:
                touch_lease(db, lease, settings=settings)
        lease.updated_at = now
        write_event(db, space_id=lease.space_id, actor_type="user", actor_id=actor_id, source_type="cloud_runtime", source_id=lease.id, event_type="cloud_runtime.reconcile", payload={"state": lease.lifecycle_state, "provider_state": lease.provider_state})
        db.commit()
    except Exception as exc:
        db.rollback()
        fresh = db.get(CloudRuntimeLease, lease.id)
        if fresh is None:
            raise
        fresh.lifecycle_state = "failed"
        fresh.last_error = str(exc)[:1000]
        fresh.updated_at = now
        db.commit()
        raise
    return lease


def reap_expired_leases(db: Session, *, settings: Settings, provider: CloudRuntimeProvider | None = None) -> int:
    if not settings.cloud_runtime_enabled:
        return 0
    provider = _provider(settings, provider)
    now = utcnow()
    count = 0
    rows = db.scalars(select(CloudRuntimeLease).where(
        CloudRuntimeLease.lifecycle_state.in_(["requested", "provisioning", "starting", "ready", "idle", "stopped"])
    )).all()
    for lease in rows:
        try:
            provisioning_started_at = lease.last_activity_at or lease.created_at
            if (
                lease.lifecycle_state in {"requested", "provisioning", "starting"}
                and provisioning_started_at
                and provisioning_started_at <= now - timedelta(seconds=settings.cloud_runtime_provision_timeout_seconds)
            ):
                instance = provider.delete(name=lease.provider_instance_name, settings=settings)
                lease.lifecycle_state = "deleted"
                lease.deleted_at = now
                lease.provider_state = instance.state or "DELETED"
                lease.last_error = "Cloud runtime provisioning timed out"
                lease.updated_at = now
                count += 1
            elif lease.retention_deadline and lease.retention_deadline <= now and lease.lifecycle_state != "stopped":
                instance = provider.delete(name=lease.provider_instance_name, settings=settings)
                lease.lifecycle_state = "deleted"
                lease.deleted_at = now
                lease.provider_state = instance.state or "DELETED"
                lease.updated_at = now
                count += 1
            elif lease.lifecycle_state == "stopped" and lease.retention_deadline and lease.retention_deadline <= now:
                instance = provider.delete(name=lease.provider_instance_name, settings=settings)
                lease.lifecycle_state = "deleted"
                lease.deleted_at = now
                lease.provider_state = instance.state or "DELETED"
                lease.updated_at = now
                count += 1
            elif lease.lifecycle_state in {"ready", "idle"} and lease.idle_deadline and lease.idle_deadline <= now:
                instance = provider.stop(name=lease.provider_instance_name, settings=settings)
                if instance.state == "DELETED":
                    lease.lifecycle_state = "deleted"
                    lease.deleted_at = now
                else:
                    lease.lifecycle_state = "stopped"
                    lease.stopped_at = now
                lease.provider_state = instance.state or "TERMINATED"
                lease.updated_at = now
                count += 1
        except Exception as exc:
            lease.last_error = str(exc)[:1000]
            lease.updated_at = now
    if count or any(lease.last_error for lease in rows):
        db.commit()
    return count


def reconcile_pending_leases(db: Session, *, settings: Settings) -> int:
    if not settings.cloud_runtime_enabled:
        return 0
    rows = db.scalars(
        select(CloudRuntimeLease).where(
            CloudRuntimeLease.lifecycle_state.in_(["requested", "provisioning", "starting"]),
        ).order_by(CloudRuntimeLease.updated_at).limit(32)
    ).all()
    count = 0
    for lease in rows:
        try:
            reconcile_lease(db, lease, settings=settings, actor_id=lease.user_id)
            count += 1
        except Exception:
            # reconcile_lease records the failure durably. Keep other tenants
            # moving when one provider operation is unavailable.
            continue
    return count


class GcpComputeProvider:
    """Metadata-server authenticated Compute Engine adapter.

    It uses the VM's attached service account, so no service-account key is
    stored in the database or container environment.
    """

    def _request(self, method: str, url: str, *, settings: Settings, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        import httpx
        token_response = httpx.get("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token", headers={"Metadata-Flavor": "Google"}, timeout=5.0)
        token_response.raise_for_status()
        token = token_response.json()["access_token"]
        response = httpx.request(method, url, headers={"Authorization": f"Bearer {token}"}, json=payload, timeout=settings.cloud_runtime_request_timeout_seconds)
        response.raise_for_status()
        return response.json() if response.content else {}

    def _base(self, settings: Settings) -> str:
        return f"https://compute.googleapis.com/compute/v1/projects/{settings.cloud_runtime_project_id}/zones/{settings.cloud_runtime_zone}"

    def create(self, *, name: str, worker_id: str, enrollment_token: str, settings: Settings) -> ProviderInstance:
        import httpx
        package = "@openai/codex" if settings.cloud_runtime_backend == "codex" else "@anthropic-ai/claude-code"
        base_url = settings.cloud_runtime_public_base_url.rstrip("/")
        package_arg = shlex.quote(f"{package}@{settings.cloud_runtime_cli_version}")
        base_url_arg = shlex.quote(base_url)
        enrollment_arg = shlex.quote(enrollment_token)
        worker_id_arg = shlex.quote(worker_id)
        startup = (
            "#!/bin/bash\n"
            "set -Eeuo pipefail\n"
            "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y ca-certificates curl git rsync openssl python3-venv python3-pip\n"
            "curl -fsSL https://deb.nodesource.com/setup_22.x | bash -\n"
            "DEBIAN_FRONTEND=noninteractive apt-get install -y nodejs\n"
            f"npm install --global --no-audit --no-fund {package_arg}\n"
            "mkdir -p /opt/agenthub-worker /workspace\n"
            f"curl -fsSL {base_url_arg}/downloads/workers/agenthub-worker-linux.tar.gz | tar -xz -C /opt/agenthub-worker\n"
            f"cd /opt/agenthub-worker/agenthub-worker && bash scripts/install-linux-worker.sh --api-url {base_url_arg} --enrollment-token {enrollment_arg} --worker-id {worker_id_arg} --connection-mode public_relay --workspace-root /workspace --max-concurrent-jobs 1\n"
        )
        payload = {"name": name, "machineType": f"zones/{settings.cloud_runtime_zone}/machineTypes/{settings.cloud_runtime_machine_type}", "disks": [{"boot": True, "autoDelete": True, "initializeParams": {"sourceImage": settings.cloud_runtime_source_image, "diskSizeGb": "30", "diskType": f"zones/{settings.cloud_runtime_zone}/diskTypes/pd-balanced"}}], "networkInterfaces": [{"network": settings.cloud_runtime_network, "accessConfigs": [{"name": "External NAT", "type": "ONE_TO_ONE_NAT"}]}], "metadata": {"items": [{"key": "startup-script", "value": startup}]}, "labels": {"managed-by": "agenthub", "agenthub-runtime": "elastic", "worker-id": _safe_name(worker_id)[:63]}}
        try:
            data = self._request("POST", f"{self._base(settings)}/instances", settings=settings, payload=payload)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 409:
                # A concurrent request may have won the deterministic instance
                # name. Adopt the already-created VM instead of failing the
                # lease and leaving a usable machine orphaned.
                return self.inspect(name=name, settings=settings)
            raise
        return ProviderInstance(name=name, state="PROVISIONING", operation_id=str(data.get("name") or ""))

    def inspect(self, *, name: str, settings: Settings) -> ProviderInstance:
        try:
            data = self._request("GET", f"{self._base(settings)}/instances/{name}", settings=settings)
        except Exception as exc:
            if "404" in str(exc):
                return ProviderInstance(name=name, state="DELETED")
            raise
        address = None
        for interface in data.get("networkInterfaces", []):
            for access in interface.get("accessConfigs", []):
                address = access.get("natIP") or address
        return ProviderInstance(name=name, state=str(data.get("status") or "UNKNOWN"), address=address)

    def start(self, *, name: str, settings: Settings) -> ProviderInstance:
        import httpx
        try:
            data = self._request("POST", f"{self._base(settings)}/instances/{name}/start", settings=settings)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return ProviderInstance(name=name, state="DELETED")
            raise
        return ProviderInstance(name=name, state="PROVISIONING", operation_id=str(data.get("name") or ""))

    def stop(self, *, name: str, settings: Settings) -> ProviderInstance:
        import httpx
        try:
            data = self._request("POST", f"{self._base(settings)}/instances/{name}/stop", settings=settings)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return ProviderInstance(name=name, state="DELETED")
            raise
        return ProviderInstance(name=name, state="STOPPING", operation_id=str(data.get("name") or ""))

    def delete(self, *, name: str, settings: Settings) -> ProviderInstance:
        import httpx
        try:
            data = self._request("DELETE", f"{self._base(settings)}/instances/{name}", settings=settings)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return ProviderInstance(name=name, state="DELETED")
            raise
        return ProviderInstance(name=name, state="DELETED", operation_id=str(data.get("name") or ""))

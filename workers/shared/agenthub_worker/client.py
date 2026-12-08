from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import os
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx
from agenthub_protocol.workspace_snapshot import parse_workspace_snapshot_manifest


ConnectionMode = Literal["private", "public_relay"]


@dataclass
class AgentHubClient:
    base_url: str
    worker_id: str
    worker_token: str
    mode: ConnectionMode = "private"
    timeout: float = 30.0
    trust_env: bool = False
    _client: httpx.Client = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._client = httpx.Client(timeout=self.timeout, trust_env=self.trust_env)

    def _headers(self) -> dict[str, str]:
        if not self.worker_token.strip():
            return {}
        return {"Authorization": f"Bearer {self.worker_token}"}

    def _post(self, path: str, *, json: dict[str, Any], headers: dict[str, str] | None = None) -> httpx.Response:
        return self._client.post(
            f"{self.base_url}{path}",
            json=json,
            headers=headers if headers is not None else self._headers(),
        )

    def _get(self, path: str, *, headers: dict[str, str] | None = None) -> httpx.Response:
        return self._client.get(
            f"{self.base_url}{path}",
            headers=headers if headers is not None else self._headers(),
        )

    def close(self) -> None:
        self._client.close()

    def _worker_path(self, private_path: str, public_path: str) -> str:
        return public_path if self.mode == "public_relay" else private_path

    def register(self, payload: dict[str, Any], registration_token: str) -> dict[str, Any]:
        response = self._post(
            "/api/workers/register",
            json=payload,
            headers={"Authorization": f"Bearer {registration_token}"},
        )
        response.raise_for_status()
        return response.json()

    def enroll(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._post("/api/worker/enroll", json=payload)
        response.raise_for_status()
        return response.json()

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        path = self._worker_path(f"/api/workers/{self.worker_id}/heartbeat", "/api/worker/heartbeat")
        response = self._post(path, json=payload)
        response.raise_for_status()
        return response.json()

    def claim_job(self, *, deferred_job_ids: list[str] | None = None) -> dict[str, Any] | None:
        path = self._worker_path("/api/internal/jobs/claim", "/api/worker/jobs/claim")
        body: dict[str, Any] = {"worker_id": self.worker_id}
        if deferred_job_ids:
            body["deferred_job_ids"] = list(deferred_job_ids)
        response = self._post(path, json=body)
        if response.status_code == 204:
            return None
        response.raise_for_status()
        return response.json()["job"]

    def complete_job(self, job_id: str, result_text: str) -> None:
        path = self._worker_path(f"/api/internal/jobs/{job_id}/complete", f"/api/worker/jobs/{job_id}/complete")
        response = self._post(path, json={"worker_id": self.worker_id, "result_text": result_text})
        response.raise_for_status()

    def report_job_progress(self, job: dict[str, Any], stage: str) -> None:
        """Optional bounded telemetry; old servers remain executable."""
        from datetime import datetime
        claimed = job.get("claimed_at")
        if not claimed:
            return
        attempt = datetime.fromisoformat(str(claimed).replace("Z", "+00:00")).replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"
        path = self._worker_path(f'/api/internal/jobs/{job["job_id"]}/progress', f'/api/worker/jobs/{job["job_id"]}/progress')
        try:
            self._client.post(f"{self.base_url}{path}", json={"worker_id": self.worker_id,
                "attempt": attempt, "stage": stage}, headers=self._headers(), timeout=2.0)
        except httpx.HTTPError:
            # Execution/terminal reporting must not depend on progress support.
            pass

    def assistant_lease(self, job_id: str, attempt: str) -> bool:
        path = self._worker_path(f"/api/internal/jobs/{job_id}/assistant-lease", f"/api/worker/jobs/{job_id}/assistant-lease")
        try:
            response = self._client.get(f"{self.base_url}{path}", params={"attempt": attempt}, headers=self._headers(), timeout=2)
            return response.status_code == 200 and response.json().get("active") is True
        except (httpx.HTTPError, ValueError):
            return False

    def fail_job(self, job_id: str, error_text: str) -> None:
        path = self._worker_path(f"/api/internal/jobs/{job_id}/fail", f"/api/worker/jobs/{job_id}/fail")
        response = self._post(path, json={"worker_id": self.worker_id, "error_text": error_text})
        response.raise_for_status()

    def upload_transfer(
        self,
        transfer_id: str,
        path: Path,
        *,
        content_type: str,
        filename: str,
        modified_at: str,
    ) -> dict[str, Any]:
        endpoint = self._worker_path(
            f"/api/internal/transfers/{transfer_id}/content",
            f"/api/worker/transfers/{transfer_id}/content",
        )
        headers = {
            **self._headers(),
            "Content-Type": content_type,
            "Content-Length": str(path.stat().st_size),
            "X-AgentHub-Filename": quote(filename, safe=""),
            "X-AgentHub-Modified-At": modified_at,
        }
        with path.open("rb") as stream:
            response = self._client.put(f"{self.base_url}{endpoint}", content=stream, headers=headers)
        response.raise_for_status()
        payload = response.json().get("transfer", {})
        return payload if isinstance(payload, dict) else {}

    def download_transfer(self, transfer_id: str, destination: Path) -> dict[str, Any]:
        endpoint = self._worker_path(
            f"/api/internal/transfers/{transfer_id}/content",
            f"/api/worker/transfers/{transfer_id}/content",
        )
        digest = hashlib.sha256()
        size_bytes = 0
        with self._client.stream("GET", f"{self.base_url}{endpoint}", headers=self._headers()) as response:
            response.raise_for_status()
            expected_sha256 = response.headers.get("X-AgentHub-SHA256", "").strip().lower()
            if len(expected_sha256) != 64 or any(character not in "0123456789abcdef" for character in expected_sha256):
                raise ValueError("Downloaded file checksum metadata is missing or invalid")
            with destination.open("wb") as stream:
                for chunk in response.iter_bytes():
                    size_bytes += len(chunk)
                    digest.update(chunk)
                    stream.write(chunk)
        actual_sha256 = digest.hexdigest()
        if not hmac.compare_digest(actual_sha256, expected_sha256):
            destination.unlink(missing_ok=True)
            raise ValueError("Downloaded file checksum does not match transfer metadata")
        return {"size_bytes": size_bytes, "sha256": actual_sha256}

    def get_workspace_snapshot_pull_tickets(
        self,
        snapshot_id: str,
        receiver_workspace_binding_id: str,
        expected_version: int,
    ) -> dict[str, Any]:
        prefix = self._worker_path(
            "/api/internal/work-graph/v2", "/api/worker/work-graph/v2"
        )
        path = f"{prefix}/snapshots/{quote(snapshot_id, safe='')}/pull-tickets"
        response = self._client.get(
            f"{self.base_url}{path}",
            params={
                "receiver_workspace_binding_id": receiver_workspace_binding_id,
                "expected_version": expected_version,
            },
            headers=self._headers(),
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Workspace snapshot pull contract is invalid")
        try:
            parse_workspace_snapshot_manifest(
                payload["canonical_manifest_json"],
                expected_manifest_sha256=payload["manifest_sha256"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Workspace snapshot pull contract is invalid") from exc
        return payload

    def get_workspace_snapshot_object_pull_ticket(
        self,
        snapshot_id: str,
        object_id: str,
        receiver_workspace_binding_id: str,
        expected_version: int,
    ) -> dict[str, Any]:
        prefix = self._worker_path(
            "/api/internal/work-graph/v2", "/api/worker/work-graph/v2"
        )
        path = (
            f"{prefix}/snapshots/{quote(snapshot_id, safe='')}/objects/"
            f"{quote(object_id, safe='')}/pull-ticket"
        )
        response = self._client.get(
            f"{self.base_url}{path}",
            params={
                "receiver_workspace_binding_id": receiver_workspace_binding_id,
                "expected_version": expected_version,
            },
            headers=self._headers(),
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("object"), dict):
            raise ValueError("Workspace snapshot object pull contract is invalid")
        return payload

    def register_workspace_snapshot(
        self, project_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        prefix = self._worker_path(
            "/api/internal/work-graph/v2", "/api/worker/work-graph/v2"
        )
        path = f"{prefix}/projects/{quote(project_id, safe='')}/snapshots"
        response = self._post(path, json=payload)
        response.raise_for_status()
        result = response.json()
        return result if isinstance(result, dict) else {}

    def capture_workspace_file_ref(
        self, project_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        prefix = self._worker_path(
            "/api/internal/work-graph/v2", "/api/worker/work-graph/v2"
        )
        path = f"{prefix}/projects/{quote(project_id, safe='')}/file-refs"
        response = self._post(path, json=payload)
        response.raise_for_status()
        result = response.json()
        return result if isinstance(result, dict) else {}

    def allocate_workspace_snapshot_transfers(
        self, project_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        prefix = self._worker_path(
            "/api/internal/work-graph/v2", "/api/worker/work-graph/v2"
        )
        path = (
            f"{prefix}/projects/{quote(project_id, safe='')}"
            "/snapshot-transfer-allocations"
        )
        response = self._post(path, json=payload)
        response.raise_for_status()
        result = response.json()
        return result if isinstance(result, dict) else {}

    def acknowledge_workspace_snapshot(
        self, project_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        prefix = self._worker_path(
            "/api/internal/work-graph/v2", "/api/worker/work-graph/v2"
        )
        path = f"{prefix}/projects/{quote(project_id, safe='')}/snapshot-receipts"
        response = self._post(path, json=payload)
        response.raise_for_status()
        result = response.json()
        return result if isinstance(result, dict) else {}

    def acknowledge_work_handoff(
        self, handoff_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        prefix = self._worker_path(
            "/api/internal/work-graph/v2", "/api/worker/work-graph/v2"
        )
        path = f"{prefix}/handoffs/{quote(handoff_id, safe='')}/ack"
        response = self._post(path, json=payload)
        response.raise_for_status()
        result = response.json()
        return result if isinstance(result, dict) else {}

    def download_workspace_snapshot_object(
        self,
        download_url: str,
        destination: Path,
        *,
        expected_sha256: str,
        expected_size_bytes: int,
    ) -> dict[str, Any]:
        parsed = urlsplit(download_url)
        if (
            parsed.scheme
            or parsed.netloc
            or not parsed.path.startswith("/api/workspaces/files/transfers/")
            or not parsed.path.endswith("/download")
            or len(expected_sha256) != 64
            or any(character not in "0123456789abcdef" for character in expected_sha256)
            or type(expected_size_bytes) is not int
            or expected_size_bytes < 0
        ):
            raise ValueError("Workspace snapshot download contract is invalid")
        digest = hashlib.sha256()
        size_bytes = 0
        try:
            destination_fd = os.open(
                destination,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError as exc:
            raise ValueError("Workspace snapshot destination already exists") from exc
        try:
            with self._client.stream(
                "GET", f"{self.base_url}{download_url}", headers=self._headers()
            ) as response:
                response.raise_for_status()
                with os.fdopen(destination_fd, "wb") as stream:
                    for chunk in response.iter_bytes():
                        size_bytes += len(chunk)
                        digest.update(chunk)
                        stream.write(chunk)
        except Exception:
            try:
                os.close(destination_fd)
            except OSError:
                pass
            destination.unlink(missing_ok=True)
            raise
        actual_sha256 = digest.hexdigest()
        if (
            size_bytes != expected_size_bytes
            or not hmac.compare_digest(actual_sha256, expected_sha256)
        ):
            destination.unlink(missing_ok=True)
            raise ValueError("Downloaded workspace snapshot object does not match manifest")
        return {"size_bytes": size_bytes, "sha256": actual_sha256}

    def publish_sessions(self, sessions: list[dict[str, Any]]) -> None:
        path = self._worker_path("/api/internal/sessions/discovered", "/api/worker/sessions/discovered")
        response = self._post(path, json={"worker_id": self.worker_id, "sessions": sessions})
        response.raise_for_status()

    def publish_provider_snapshots(self, providers: list[dict[str, Any]]) -> None:
        path = self._worker_path("/api/internal/providers/snapshot", "/api/worker/providers/snapshot")
        response = self._post(path, json={"worker_id": self.worker_id, "providers": providers})
        response.raise_for_status()

    def publish_timeline(self, session_id: str, items: list[dict[str, Any]], *, replace: bool = False) -> None:
        path = self._worker_path(
            f"/api/internal/sessions/{session_id}/timeline",
            f"/api/worker/sessions/{session_id}/timeline",
        )
        response = self._post(path, json={"worker_id": self.worker_id, "items": items, "replace": replace})
        response.raise_for_status()

    def open_runtime(
        self,
        payload: dict[str, Any],
        *,
        previous_lease_token: str | None = None,
    ) -> dict[str, Any]:
        path = self._worker_path("/api/internal/runtime/v1/open", "/api/worker/runtime/v1/open")
        headers = self._headers()
        if previous_lease_token:
            headers["X-AgentHub-Runtime-Lease"] = previous_lease_token
        response = self._post(path, json=payload, headers=headers)
        response.raise_for_status()
        body = response.json()
        return body if isinstance(body, dict) else {}

    def publish_runtime_events(
        self,
        payload: dict[str, Any],
        *,
        lease_token: str,
    ) -> dict[str, Any]:
        path = self._worker_path("/api/internal/runtime/v1/events", "/api/worker/runtime/v1/events")
        response = self._post(
            path,
            json=payload,
            headers={**self._headers(), "X-AgentHub-Runtime-Lease": lease_token},
        )
        response.raise_for_status()
        body = response.json()
        return body if isinstance(body, dict) else {}

    def request_permission(self, permission: dict[str, Any]) -> dict[str, Any]:
        path = self._worker_path("/api/internal/permissions/requested", "/api/worker/permissions/requested")
        response = self._post(path, json={"worker_id": self.worker_id, "permission": permission})
        response.raise_for_status()
        return response.json()["permission"]

    def get_permission(self, permission_id: str) -> dict[str, Any]:
        path = self._worker_path(f"/api/internal/permissions/{permission_id}", f"/api/worker/permissions/{permission_id}")
        response = self._get(path)
        response.raise_for_status()
        return response.json()["permission"]

    def resolve_secrets(self, refs: list[str], *, environment: str, namespace: str, job_id: str) -> dict[str, str]:
        path = self._worker_path("/api/internal/secrets/resolve", "/api/worker/secrets/resolve")
        response = self._post(
            path,
            json={
                "worker_id": self.worker_id,
                "job_id": job_id,
                "names": refs,
                "environment": environment,
                "namespace": namespace,
            },
        )
        response.raise_for_status()
        payload = response.json().get("secrets", {})
        return {str(key): str(value) for key, value in payload.items()} if isinstance(payload, dict) else {}

    def get_remote_assist_directives(self) -> list[dict[str, Any]]:
        response = self._get("/api/worker/remote-assist/directives")
        response.raise_for_status()
        items = response.json().get("items", [])
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def issue_remote_assist_ws_ticket(self, assist_session_id: str) -> dict[str, Any]:
        safe_id = quote(assist_session_id, safe="")
        response = self._post(f"/api/worker/remote-assist/{safe_id}/ws-ticket", json={})
        response.raise_for_status()
        body = response.json()
        return body if isinstance(body, dict) else {}

    def submit_remote_assist_local_consent(self, assist_session_id: str, action: str) -> dict[str, Any]:
        safe_id = quote(assist_session_id, safe="")
        response = self._post(
            f"/api/worker/remote-assist/{safe_id}/local-consent",
            json={"action": action},
        )
        response.raise_for_status()
        body = response.json()
        return body if isinstance(body, dict) else {}


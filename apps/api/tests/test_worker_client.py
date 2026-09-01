from __future__ import annotations

from contextlib import contextmanager
import hashlib
from pathlib import Path
from typing import Any

import httpx
import pytest

from agenthub_protocol.workspace_snapshot import (
    SnapshotObject,
    build_workspace_snapshot_manifest,
)
from agenthub_worker.client import AgentHubClient


def test_worker_client_disables_environment_proxy_by_default(monkeypatch) -> None:
    created: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            created.append(kwargs)

        def post(self, *args, **kwargs) -> httpx.Response:
            calls.append({"args": args, "kwargs": kwargs})
            return httpx.Response(204)

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)

    client = AgentHubClient("http://100.99.254.119:8019", "win-pj-redmi", "worker-token")
    assert client.claim_job() is None

    assert created == [{"timeout": 30.0, "trust_env": False}]
    assert calls[0]["kwargs"]["headers"] == {"Authorization": "Bearer worker-token"}


def test_worker_client_omits_authorization_header_when_bootstrap_token_is_empty(monkeypatch) -> None:
    created: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            created.append(kwargs)

        def post(self, *args, **kwargs) -> httpx.Response:
            calls.append({"args": args, "kwargs": kwargs})
            return httpx.Response(
                200,
                request=httpx.Request("POST", "https://agenthub.example.com/api/worker/enroll"),
                json={
                    "worker": {"worker_id": "win-pj-redmi"},
                    "worker_token": "ahw_issued",
                },
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)

    client = AgentHubClient("https://agenthub.example.com", "win-pj-redmi", "")
    assert client.enroll({"worker_id": "win-pj-redmi"})["worker_token"] == "ahw_issued"

    assert created == [{"timeout": 30.0, "trust_env": False}]
    assert calls[0]["kwargs"]["headers"] == {}


def test_worker_client_reuses_one_http_connection_pool(monkeypatch) -> None:
    created: list[dict[str, Any]] = []
    posts: list[str] = []

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            created.append(kwargs)

        def post(self, url: str, **_kwargs) -> httpx.Response:
            posts.append(url)
            return httpx.Response(204)

        def get(self, url: str, **_kwargs) -> httpx.Response:
            return httpx.Response(200, request=httpx.Request("GET", url), json={})

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)
    monkeypatch.setattr(httpx, "post", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("one-shot HTTP used")))

    client = AgentHubClient("https://agenthub.example.com", "win-pj-redmi", "worker-token")
    assert client.claim_job() is None
    assert client.claim_job() is None

    assert created == [{"timeout": 30.0, "trust_env": False}]
    assert posts == [
        "https://agenthub.example.com/api/internal/jobs/claim",
        "https://agenthub.example.com/api/internal/jobs/claim",
    ]


@pytest.mark.parametrize(
    ("mode", "open_path", "events_path"),
    [
        ("private", "/api/internal/runtime/v1/open", "/api/internal/runtime/v1/events"),
        ("public_relay", "/api/worker/runtime/v1/open", "/api/worker/runtime/v1/events"),
    ],
)
def test_worker_client_runtime_transport_uses_mode_parity_and_lease_headers(
    monkeypatch,
    mode: str,
    open_path: str,
    events_path: str,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        def post(self, url: str, **kwargs) -> httpx.Response:
            calls.append((url, kwargs))
            payload = {"runtime_id": "rtm-1"} if url.endswith("/open") else {"acked_through": 1}
            return httpx.Response(200, request=httpx.Request("POST", url), json=payload)

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)
    client = AgentHubClient(
        "https://agenthub.example.com",
        "worker-1",
        "worker-token",
        mode=mode,  # type: ignore[arg-type]
    )

    assert client.open_runtime({"worker_id": "worker-1"}, previous_lease_token="previous-lease") == {
        "runtime_id": "rtm-1"
    }
    assert client.publish_runtime_events(
        {"worker_id": "worker-1"},
        lease_token="current-lease",
    ) == {"acked_through": 1}

    assert calls[0][0] == f"https://agenthub.example.com{open_path}"
    assert calls[0][1]["headers"]["X-AgentHub-Runtime-Lease"] == "previous-lease"
    assert calls[1][0] == f"https://agenthub.example.com{events_path}"
    assert calls[1][1]["headers"]["X-AgentHub-Runtime-Lease"] == "current-lease"


def test_worker_client_encodes_unicode_transfer_filename_header(monkeypatch, tmp_path: Path) -> None:
    captured_headers: dict[str, str] = {}

    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        def put(self, url: str, **kwargs) -> httpx.Response:
            captured_headers.update(kwargs["headers"])
            return httpx.Response(
                200,
                request=httpx.Request("PUT", url),
                json={"transfer": {"transfer_id": "xfr-test"}},
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)
    source = tmp_path / "设计 %.png"
    source.write_bytes(b"png")
    client = AgentHubClient("https://agenthub.example.com", "win-pj-redmi", "worker-token")

    client.upload_transfer(
        "xfr-test",
        source,
        content_type="image/png",
        filename=source.name,
        modified_at="2026-07-17T01:00:00Z",
    )

    assert captured_headers["X-AgentHub-Filename"] == "%E8%AE%BE%E8%AE%A1%20%25.png"


def test_worker_client_rejects_transfer_with_wrong_server_checksum(monkeypatch, tmp_path: Path) -> None:
    expected = hashlib.sha256(b"expected bytes").hexdigest()

    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        @contextmanager
        def stream(self, method: str, url: str, **_kwargs):
            yield httpx.Response(
                200,
                request=httpx.Request(method, url),
                headers={"X-AgentHub-SHA256": expected},
                content=b"tampered bytes",
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)
    destination = tmp_path / "download.part"
    client = AgentHubClient("https://agenthub.example.com", "win-pj-redmi", "worker-token")

    with pytest.raises(ValueError, match="checksum"):
        client.download_transfer("xfr-test", destination)

    assert not destination.exists()


@pytest.mark.parametrize("checksum", ["", "not-a-sha256"])
def test_worker_client_rejects_transfer_without_valid_server_checksum(
    monkeypatch,
    tmp_path: Path,
    checksum: str,
) -> None:
    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        @contextmanager
        def stream(self, method: str, url: str, **_kwargs):
            headers = {"X-AgentHub-SHA256": checksum} if checksum else {}
            yield httpx.Response(
                200,
                request=httpx.Request(method, url),
                headers=headers,
                content=b"downloaded bytes",
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)
    destination = tmp_path / "download.part"
    client = AgentHubClient("https://agenthub.example.com", "win-pj-redmi", "worker-token")

    with pytest.raises(ValueError, match="checksum"):
        client.download_transfer("xfr-test", destination)

    assert not destination.exists()


@pytest.mark.parametrize(
    ("mode", "prefix"),
    [
        ("private", "/api/internal/work-graph/v2"),
        ("public_relay", "/api/worker/work-graph/v2"),
    ],
)
def test_worker_client_requests_authorized_snapshot_pull_tickets(
    monkeypatch, mode: str, prefix: str
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    envelope = build_workspace_snapshot_manifest(
        repository_ref_id="repository-1",
        remote_fingerprint="d" * 64,
        base_commit="a" * 40,
        head_commit="b" * 40,
        source_execution_link_id="execution-link-1",
        objects=(
            SnapshotObject(
                object_id="bundle",
                kind="commit_bundle",
                sha256="c" * 64,
                size_bytes=1,
            ),
        ),
    )

    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        def get(self, url: str, **kwargs) -> httpx.Response:
            calls.append((url, kwargs))
            if "/objects/" in url:
                return httpx.Response(
                    200,
                    request=httpx.Request("GET", url),
                    json={
                        "manifest_sha256": envelope.manifest_sha256,
                        "object": {"object_id": "bundle", "download_url": "/fresh"},
                    },
                )
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                json={
                    "canonical_manifest_json": envelope.canonical_json,
                    "manifest_sha256": envelope.manifest_sha256,
                    "objects": [{"object_id": "bundle"}],
                },
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)
    client = AgentHubClient(
        "https://agenthub.example.com",
        "worker-1",
        "worker-token",
        mode=mode,  # type: ignore[arg-type]
    )

    result = client.get_workspace_snapshot_pull_tickets(
        "snapshot-1", "binding-1", 1
    )

    assert result["objects"][0]["object_id"] == "bundle"
    assert calls[0][0] == (
        f"https://agenthub.example.com{prefix}/snapshots/snapshot-1/pull-tickets"
    )
    assert calls[0][1]["params"] == {
        "receiver_workspace_binding_id": "binding-1",
        "expected_version": 1,
    }
    fresh = client.get_workspace_snapshot_object_pull_ticket(
        "snapshot-1", "bundle", "binding-1", 1
    )
    assert fresh["object"]["download_url"] == "/fresh"
    assert calls[1][0] == (
        f"https://agenthub.example.com{prefix}/snapshots/snapshot-1/"
        "objects/bundle/pull-ticket"
    )


@pytest.mark.parametrize(
    ("mode", "prefix"),
    [
        ("private", "/api/internal/work-graph/v2"),
        ("public_relay", "/api/worker/work-graph/v2"),
    ],
)
def test_worker_client_captures_allocates_registers_and_acknowledges_workspace_snapshots(
    monkeypatch, mode: str, prefix: str
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        def post(self, url: str, **kwargs) -> httpx.Response:
            calls.append((url, kwargs["json"]))
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={"ok": True},
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)
    client = AgentHubClient(
        "https://agenthub.example.com",
        "worker-1",
        "worker-token",
        mode=mode,  # type: ignore[arg-type]
    )

    assert client.capture_workspace_file_ref(
        "project-1", {"mutation_id": "m0"}
    ) == {"ok": True}
    assert client.allocate_workspace_snapshot_transfers(
        "project-1", {"mutation_id": "m1"}
    ) == {"ok": True}
    assert client.register_workspace_snapshot("project-1", {"mutation_id": "m2"}) == {
        "ok": True
    }
    assert client.acknowledge_workspace_snapshot(
        "project-1", {"mutation_id": "m3"}
    ) == {"ok": True}
    assert client.acknowledge_work_handoff(
        "handoff-1", {"mutation_id": "m4"}
    ) == {"ok": True}
    assert [url for url, _payload in calls] == [
        f"https://agenthub.example.com{prefix}/projects/project-1/file-refs",
        f"https://agenthub.example.com{prefix}/projects/project-1/snapshot-transfer-allocations",
        f"https://agenthub.example.com{prefix}/projects/project-1/snapshots",
        f"https://agenthub.example.com{prefix}/projects/project-1/snapshot-receipts",
        f"https://agenthub.example.com{prefix}/handoffs/handoff-1/ack",
    ]


def test_worker_client_downloads_snapshot_object_against_manifest_digest(
    monkeypatch, tmp_path: Path
) -> None:
    content = b"snapshot object"
    expected = hashlib.sha256(content).hexdigest()

    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        @contextmanager
        def stream(self, method: str, url: str, **_kwargs):
            assert url == (
                "https://agenthub.example.com/api/workspaces/files/transfers/"
                "xfr-one/download?expires=1&signature=signed"
            )
            yield httpx.Response(200, request=httpx.Request(method, url), content=content)

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)
    destination = tmp_path / "object.part"
    client = AgentHubClient(
        "https://agenthub.example.com", "worker-1", "worker-token"
    )

    result = client.download_workspace_snapshot_object(
        "/api/workspaces/files/transfers/xfr-one/download?expires=1&signature=signed",
        destination,
        expected_sha256=expected,
        expected_size_bytes=len(content),
    )

    assert destination.read_bytes() == content
    assert result == {"size_bytes": len(content), "sha256": expected}


def test_worker_client_never_overwrites_an_existing_snapshot_destination(
    monkeypatch, tmp_path: Path
) -> None:
    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        def close(self) -> None:
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)
    destination = tmp_path / "existing.bundle"
    destination.write_bytes(b"preserve me")
    client = AgentHubClient(
        "https://agenthub.example.com", "worker-1", "worker-token"
    )

    with pytest.raises(ValueError, match="already exists"):
        client.download_workspace_snapshot_object(
            "/api/workspaces/files/transfers/xfr-one/download?expires=1&signature=signed",
            destination,
            expected_sha256="0" * 64,
            expected_size_bytes=1,
        )

    assert destination.read_bytes() == b"preserve me"

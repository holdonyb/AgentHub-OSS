"""Boot hardening: the Compute Engine adapter, the startup script and first-boot enrollment."""

from __future__ import annotations

from datetime import timedelta
import hashlib
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest

import app as app_package
from app import cloud_runtime
from app.cloud_runtime import ABSENT, CloudProviderError, InstanceSpec
from app.cloud_runtime_gcp import (
    METADATA_TOKEN_URL,
    GcpComputeProvider,
    instance_body,
    public_base_url,
    render_boot_script,
)
from app.core.config import Settings
from app.models import Worker, WorkerEnrollment, utcnow
from test_elastic_support import ENROLL_PATH, Machine, elastic  # noqa: F401

ACCESS_TOKEN = "ya29.synthetic-control-plane-token"
ZONE_URL = "https://compute.googleapis.com/compute/v1/projects/project-test/zones/us-central1-a"
SPEC = InstanceSpec(
    name="ah-0123456789abcdef01",
    zone="us-central1-a",
    machine_type="e2-small",
    worker_id="cloud-0123456789abcdef0123",
    backend="codex",
    labels={"managed-by": "agenthub", "agenthub-runtime": "elastic",
            "agenthub-lease": "cld_0123456789abcdef0123456789abcdef",
            "agenthub-worker": "cloud-0123456789abcdef0123"},
)


class PinnedSettings(Settings):
    cloud_runtime_worker_package_sha256: str = "ab" * 32


def _settings(settings_class: type[Settings] = Settings, **changes) -> Settings:
    values = dict(environment="test", database_url="sqlite+pysqlite:///:memory:", bootstrap_token="bootstrap-test-token",
                  cookie_secure=False, cloud_runtime_enabled=True, cloud_runtime_project_id="project-test",
                  cloud_runtime_public_base_url="https://agenthub.test", cloud_runtime_zone="us-central1-a",
                  cloud_runtime_backend="codex", cloud_runtime_cli_version="0.167.0",
                  cloud_runtime_request_timeout_seconds=30.0)
    return settings_class(**{**values, **changes})


class FakeGoogle:
    """Answers the metadata token request and scripted Compute Engine calls."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict]] = []
        self.replies: dict[tuple[str, str], list[httpx.Response]] = {}

    def reply(self, method: str, suffix: str, status: int = 200, body: dict | None = None) -> None:
        self.replies.setdefault((method, suffix), []).append(httpx.Response(status, json=body if body is not None else {}))

    def __call__(self, method: str, url: str, **options) -> httpx.Response:
        self.requests.append((method, url, options))
        if url == METADATA_TOKEN_URL:
            assert options["headers"] == {"Metadata-Flavor": "Google"}
            return httpx.Response(200, json={"access_token": ACCESS_TOKEN, "expires_in": 3600})
        assert options["headers"] == {"Authorization": f"Bearer {ACCESS_TOKEN}"}
        for (expected_method, suffix), responses in self.replies.items():
            if method == expected_method and url == ZONE_URL + suffix and responses:
                return responses.pop(0) if len(responses) > 1 else responses[0]
        return httpx.Response(404, json={"error": {"code": 404, "message": "not found", "errors": [{"reason": "notFound"}]}})

    def compute_calls(self) -> list[tuple[str, str]]:
        return [(method, url.removeprefix(ZONE_URL)) for method, url, _ in self.requests if url != METADATA_TOKEN_URL]


def _provider(google: FakeGoogle) -> GcpComputeProvider:
    return GcpComputeProvider(http=google, sleep=lambda seconds: None)


def test_boot_script_carries_no_credential_and_downloads_only_over_verified_https():
    script = render_boot_script(SPEC, _settings())

    assert script.startswith("#!/bin/bash\nset -Eeuo pipefail\n")
    assert "@@" not in script
    assert "readonly API_URL=https://agenthub.test\n" in script
    assert "readonly WORKER_ID=cloud-0123456789abcdef0123\n" in script
    assert "readonly CLI_PACKAGE=@openai/codex@0.167.0\n" in script
    assert "readonly PACKAGE_SHA256=''\n" in script
    assert 'readonly ENROLL_URL="${API_URL}/api/assistant/cloud-runtime/boot/enroll"' in script

    assert "ahe_" not in script and "ahw_" not in script
    assert "--enrollment-token" not in script
    assert re.search(r"\|\s*(sudo\s+)?(ba)?sh\b", script) is None
    assert "setup_22.x" not in script
    plain = set(re.findall(r"http://[^\s\"'/]+", script))
    assert plain == {"http://metadata.google.internal"}
    assert "--proto '=https' --proto-redir '=https' --tlsv1.2" in script
    assert script.count('curl "${HTTPS[@]}"') == 4
    assert 'echo "${expected}  ${SCRATCH}/worker.tar.gz" | sha256sum --check --status' in script
    assert script.index("sha256sum --check") < script.index("tar -xzf")
    assert "signed-by=/etc/apt/keyrings/nodesource.gpg" in script
    assert "guest-attributes/agenthub" in script and "/enroll-proof" in script
    assert 'if [[ -f "${STATE_DIR}/enrolled" ]]; then' in script
    assert script.index('"${STATE_DIR}/enrolled" ]]') < script.index("STEP=packages")

    claude = render_boot_script(InstanceSpec(**{**SPEC.__dict__, "backend": "claude"}), _settings())
    assert "readonly CLI_PACKAGE=@anthropic-ai/claude-code@0.167.0\n" in claude
    pinned = render_boot_script(SPEC, _settings(PinnedSettings))
    assert f"readonly PACKAGE_SHA256={'ab' * 32}\n" in pinned


def test_boot_script_is_valid_bash():
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available")
    probe = subprocess.run([bash, "-c", "echo ok"], capture_output=True, timeout=30)
    if probe.returncode != 0 or probe.stdout.strip() != b"ok":
        pytest.skip("bash is not usable on this machine")
    checked = subprocess.run([bash, "-n"], input=render_boot_script(SPEC, _settings()).encode(),
                             capture_output=True, timeout=60)
    assert checked.returncode == 0, checked.stderr.decode(errors="replace")


def test_boot_configuration_is_validated_before_any_machine_is_described():
    for changes in ({"cloud_runtime_public_base_url": "http://agenthub.test"},
                    {"cloud_runtime_public_base_url": "https://user:secret@agenthub.test"},
                    {"cloud_runtime_public_base_url": "https://agenthub.test/?next=$(reboot)"},
                    {"cloud_runtime_cli_version": "1.0.0; reboot"}):
        with pytest.raises(CloudProviderError) as error:
            instance_body(SPEC, _settings(**changes))
        assert error.value.reason == "config_invalid"
    for changes in ({"worker_id": "cloud'; reboot #"}, {"backend": "gemini"}, {"zone": "us-central1-a/../.."},
                    {"name": "AH_bad"}, {"machine_type": "e2 small"}):
        with pytest.raises(CloudProviderError):
            instance_body(InstanceSpec(**{**SPEC.__dict__, **changes}), _settings())
    with pytest.raises(CloudProviderError):
        render_boot_script(SPEC, _settings(PinnedSettings, cloud_runtime_worker_package_sha256="not-a-digest"))
    assert public_base_url(_settings(cloud_runtime_public_base_url="https://agenthub.test/")) == "https://agenthub.test"


def test_machine_has_no_cloud_identity_and_its_metadata_holds_no_secret():
    body = instance_body(SPEC, _settings())

    assert body["name"] == SPEC.name
    assert body["machineType"] == "zones/us-central1-a/machineTypes/e2-small"
    assert body["serviceAccounts"] == []
    assert body["scheduling"] == {"maxRunDuration": {"seconds": "86400"}, "instanceTerminationAction": "DELETE"}
    assert body["shieldedInstanceConfig"] == {"enableSecureBoot": True, "enableVtpm": True,
                                              "enableIntegrityMonitoring": True}
    assert body["tags"] == {"items": ["agenthub-runtime"]}
    assert body["labels"] == dict(SPEC.labels)
    assert body["disks"][0]["autoDelete"] is True
    assert body["disks"][0]["initializeParams"]["labels"] == dict(SPEC.labels)
    metadata = {item["key"]: item["value"] for item in body["metadata"]["items"]}
    assert set(metadata) == {"startup-script", "enable-guest-attributes", "block-project-ssh-keys",
                             "enable-oslogin", "serial-port-enable"}
    assert metadata["enable-guest-attributes"] == "TRUE"
    assert metadata["block-project-ssh-keys"] == "TRUE"
    assert metadata["serial-port-enable"] == "FALSE"
    assert metadata["startup-script"] == render_boot_script(SPEC, _settings())


def test_gcp_adapter_maps_lifecycle_calls_and_reuses_its_token():
    google = FakeGoogle()
    provider = _provider(google)
    settings = _settings()
    instance = f"/instances/{SPEC.name}"
    google.reply("POST", "/instances", body={"name": "operation-create", "status": "DONE", "targetId": "4242"})
    google.reply("GET", instance, body={"status": "RUNNING", "id": "4242", "labels": dict(SPEC.labels),
                                        "networkInterfaces": [{"accessConfigs": [{"natIP": "203.0.113.9"}]}]})
    google.reply("POST", instance + "/stop", body={"name": "operation-stop"})
    google.reply("POST", instance + "/start", body={"name": "operation-start"})
    google.reply("DELETE", instance, body={"name": "operation-delete"})
    google.reply("GET", instance + "/getGuestAttributes", body={"queryValue": {"items": [
        {"namespace": "agenthub", "key": "enroll-proof", "value": "digest"},
        {"namespace": "other", "key": "enroll-proof", "value": "ignored"}]}})

    created = provider.create(spec=SPEC, settings=settings)
    assert (created.state, created.instance_id, created.operation_id) == ("PROVISIONING", "4242", "operation-create")
    assert created.labels == dict(SPEC.labels)
    assert google.requests[-1][2]["json"]["name"] == SPEC.name
    assert google.requests[-1][2]["json"]["serviceAccounts"] == []

    observed = provider.inspect(name=SPEC.name, zone=SPEC.zone, settings=settings)
    assert (observed.state, observed.instance_id, observed.address) == ("RUNNING", "4242", "203.0.113.9")
    assert observed.labels == dict(SPEC.labels)
    assert provider.stop(name=SPEC.name, zone=SPEC.zone, settings=settings).state == "STOPPING"
    assert provider.start(name=SPEC.name, zone=SPEC.zone, settings=settings).state == "PROVISIONING"
    assert provider.delete(name=SPEC.name, zone=SPEC.zone, settings=settings).state == "DELETING"
    assert provider.boot_attributes(name=SPEC.name, zone=SPEC.zone, settings=settings) == {"enroll-proof": "digest"}
    assert google.requests[-1][2]["params"] == {"queryPath": "agenthub/"}

    assert google.compute_calls() == [
        ("POST", "/instances"), ("GET", instance), ("POST", instance + "/stop"), ("POST", instance + "/start"),
        ("DELETE", instance), ("GET", instance + "/getGuestAttributes"),
    ]
    assert sum(url == METADATA_TOKEN_URL for _, url, _ in google.requests) == 1


def test_gcp_adapter_treats_missing_machines_as_absent_and_conflicts_as_existing():
    google = FakeGoogle()
    provider = _provider(google)
    settings = _settings()
    arguments = dict(name=SPEC.name, zone=SPEC.zone, settings=settings)

    assert provider.inspect(**arguments).state == ABSENT
    assert provider.start(**arguments).state == ABSENT
    assert provider.stop(**arguments).state == ABSENT
    assert provider.delete(**arguments).state == ABSENT
    assert provider.boot_attributes(**arguments) == {}

    google.reply("POST", "/instances", status=409, body={"error": {"code": 409, "message": "already exists",
                                                                  "errors": [{"reason": "alreadyExists"}]}})
    google.reply("GET", f"/instances/{SPEC.name}", body={"status": "RUNNING", "id": "9001", "labels": {"team": "billing"}})
    existing = provider.create(spec=SPEC, settings=settings)
    assert (existing.state, existing.instance_id, existing.labels) == ("RUNNING", "9001", {"team": "billing"})


def test_gcp_adapter_reports_failures_with_a_reason_and_without_its_token():
    google = FakeGoogle()
    provider = _provider(google)
    settings = _settings()
    google.reply("POST", "/instances", body={"name": "operation-create", "status": "RUNNING"})
    google.reply("GET", "/operations/operation-create", body={"status": "DONE", "error": {"errors": [
        {"code": "ZONE_RESOURCE_POOL_EXHAUSTED", "message": "The zone does not have enough resources."}]}})
    with pytest.raises(CloudProviderError) as exhausted:
        provider.create(spec=SPEC, settings=settings)
    assert exhausted.value.reason == "ZONE_RESOURCE_POOL_EXHAUSTED"
    assert ACCESS_TOKEN not in str(exhausted.value)

    google.reply("POST", f"/instances/{SPEC.name}/stop", status=403, body={"error": {
        "code": 403, "message": "Required 'compute.instances.stop' permission", "errors": [{"reason": "forbidden"}]}})
    with pytest.raises(CloudProviderError) as forbidden:
        provider.stop(name=SPEC.name, zone=SPEC.zone, settings=settings)
    assert forbidden.value.reason == "forbidden"
    assert ACCESS_TOKEN not in str(forbidden.value)

    def unreachable(method, url, **options):
        raise httpx.ConnectTimeout("timed out")

    with pytest.raises(CloudProviderError) as offline:
        GcpComputeProvider(http=unreachable).inspect(name=SPEC.name, zone=SPEC.zone, settings=settings)
    assert offline.value.reason == "credentials_unavailable"


def test_boot_proof_is_required_single_use_and_bound_to_the_lease_owner(elastic, monkeypatch):
    monkeypatch.setitem(sys.modules, "app.hosted_gateway", None)
    monkeypatch.delattr(app_package, "hosted_gateway", raising=False)
    owner = elastic.owner()
    assert owner.send(owner.thread()).status_code == 200
    elastic.reconcile()
    lease = elastic.lease(owner)
    machine = Machine(elastic, lease)
    body = {"instance": machine.name, "worker_id": machine.worker_id, "proof": "0" * 64}

    assert machine.http.post(ENROLL_PATH, json=body).status_code == 403
    elastic.provider.publish(machine.name, "enroll-proof", hashlib.sha256(("a" * 64).encode()).hexdigest())
    assert machine.http.post(ENROLL_PATH, json={**body, "proof": "b" * 64}).status_code == 403
    for forged in ({"instance": "ah-ffffffffffffffffff"}, {"worker_id": "cloud-ffffffffffffffffffff"}):
        refused = machine.http.post(ENROLL_PATH, json={**body, "proof": "a" * 64, **forged})
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "CLOUD_RUNTIME_ENROLLMENT_REJECTED"
    assert machine.http.post(ENROLL_PATH, json={**body, "proof": "short"}).status_code == 422
    with elastic.db() as db:
        assert db.query(WorkerEnrollment).count() == 0

    first = machine.exchange()
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    assert set(first.json()) == {"enrollment_token", "worker_id", "runtime_env"}
    assert first.json()["worker_id"] == machine.worker_id
    assert first.json()["runtime_env"] == {}
    with elastic.db() as db:
        issued = db.query(WorkerEnrollment).one()
        assert issued.label == f"cloud:{machine.worker_id}"
        assert issued.created_by == owner.user_id
        assert issued.space_id == owner.space_id
        assert issued.used_at is None
        assert issued.expires_at <= utcnow() + timedelta(seconds=cloud_runtime.ENROLLMENT_TTL_SECONDS)

    second = machine.exchange()
    assert second.status_code == 200
    assert second.json()["enrollment_token"] != first.json()["enrollment_token"]
    assert machine.enroll(first.json()["enrollment_token"]).status_code == 403
    assert machine.enroll(second.json()["enrollment_token"]).status_code == 200
    assert machine.exchange().status_code == 403
    assert machine.enroll(second.json()["enrollment_token"], worker_id="cloud-another").status_code == 403

    instance = elastic.provider.get(machine.name)
    exposed = repr((instance.labels, instance.attributes))
    assert first.json()["enrollment_token"] not in exposed and second.json()["enrollment_token"] not in exposed
    with elastic.db() as db:
        assert db.query(Worker).filter(Worker.worker_id == machine.worker_id).count() == 1
    assert elastic.resume() == 1
    assert elastic.lease(owner).lifecycle_state == "ready"


def test_enrollment_is_refused_for_replaced_stopped_or_unreachable_machines(elastic):
    owner = elastic.owner()
    assert owner.send(owner.thread()).status_code == 200
    elastic.reconcile()
    lease = elastic.lease(owner)
    machine = Machine(elastic, lease)

    elastic.provider.fail_next("inspect")
    unavailable = machine.exchange()
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"]["code"] == "CLOUD_RUNTIME_ENROLLMENT_UNAVAILABLE"

    elastic.provider.halt(machine.name)
    assert machine.exchange().status_code == 403

    elastic.provider.remove(machine.name)
    elastic.provider.seed(machine.name, zone=lease.zone, labels=cloud_runtime.instance_labels(lease))
    assert machine.exchange().status_code == 403

    elastic.provider.remove(machine.name)
    elastic.provider.seed(machine.name, zone=lease.zone, labels={"managed-by": "agenthub"})
    assert machine.exchange().status_code == 403
    with elastic.db() as db:
        assert db.query(WorkerEnrollment).count() == 0
        assert db.query(Worker).count() == 0


def test_repeated_enrollment_attempts_are_throttled_per_lease(elastic):
    owner = elastic.owner()
    assert owner.send(owner.thread()).status_code == 200
    elastic.reconcile()
    machine = Machine(elastic, elastic.lease(owner))
    body = {"instance": machine.name, "worker_id": machine.worker_id, "proof": "0" * 64}

    statuses = [machine.http.post(ENROLL_PATH, json=body).status_code
                for _ in range(cloud_runtime.ENROLLMENT_ATTEMPTS + 1)]
    assert statuses == [403] * cloud_runtime.ENROLLMENT_ATTEMPTS + [429]
    inspections = [action for action, _ in elastic.provider.calls if action == "inspect"]
    assert len(inspections) == 1 + cloud_runtime.ENROLLMENT_ATTEMPTS


def test_runtime_credentials_travel_only_in_the_enrollment_response_and_are_revoked(elastic, monkeypatch):
    issued, revoked = [], []

    def issue_runtime_environment(db, lease, settings):
        issued.append(lease.worker_id)
        return {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-synthetic", "ANTHROPIC_BASE_URL": "https://gateway.agenthub.test/v1",
                "lowercase": "ignored", "MULTILINE": "first\nsecond", "QUOTED": 'value"with"quotes', "NUMBER": 42}

    def revoke_runtime_environment(db, lease, settings):
        revoked.append(lease.worker_id)

    gateway = SimpleNamespace(issue_runtime_environment=issue_runtime_environment,
                              revoke_runtime_environment=revoke_runtime_environment)
    monkeypatch.setitem(sys.modules, "app.hosted_gateway", gateway)
    monkeypatch.setattr(app_package, "hosted_gateway", gateway, raising=False)
    owner = elastic.owner()
    assert owner.send(owner.thread()).status_code == 200
    elastic.reconcile()
    lease = elastic.lease(owner)
    machine = Machine(elastic, lease)

    exchanged = machine.exchange()
    assert exchanged.status_code == 200, exchanged.text
    assert exchanged.json()["runtime_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-synthetic",
                                               "ANTHROPIC_BASE_URL": "https://gateway.agenthub.test/v1"}
    assert issued == [lease.worker_id]
    instance = elastic.provider.get(machine.name)
    assert "sk-ant" not in repr((instance.labels, instance.attributes))
    assert "sk-ant" not in repr(cloud_runtime.lease_summary(elastic.lease(owner)))

    assert owner.stop().status_code == 200
    elastic.reconcile(2)
    assert elastic.lease(owner).lifecycle_state == "deleted"
    assert revoked and set(revoked) == {lease.worker_id}

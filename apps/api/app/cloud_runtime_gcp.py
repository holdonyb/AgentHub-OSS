"""Compute Engine adapter and boot script for elastic runtime machines.

The control plane authenticates with the service account attached to its own
host through the metadata server, so no key is stored. Runtime machines are
created without a service account and their metadata never holds a credential.
Each machine proves its identity at first boot instead, see
``app.cloud_runtime.issue_boot_enrollment``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import re
import shlex
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.cloud_runtime import ABSENT, BOOT_PROOF_ATTRIBUTE, CloudProviderError, InstanceSpec, ProviderInstance
from app.core.config import Settings

COMPUTE_API = "https://compute.googleapis.com/compute/v1"
METADATA_TOKEN_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
BOOT_ENROLL_PATH = "/api/assistant/cloud-runtime/boot/enroll"
GUEST_NAMESPACE = "agenthub"
NETWORK_TAG = "agenthub-runtime"
CLI_PACKAGES = {"codex": "@openai/codex", "claude": "@anthropic-ai/claude-code"}
INSERT_POLLS = 4
INSERT_POLL_SECONDS = 1.5

_PROJECT = re.compile(r"[a-z0-9][a-z0-9.:-]{4,62}")
_ZONE = re.compile(r"[a-z]+-[a-z]+[0-9]+-[a-z]")
_NAME = re.compile(r"[a-z]([-a-z0-9]{0,61}[a-z0-9])?")
_MACHINE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_WORKER = re.compile(r"[a-z0-9][a-z0-9-]{0,159}")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ORIGIN = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?")

BOOT_SCRIPT = r"""#!/bin/bash
set -Eeuo pipefail
umask 022
export DEBIAN_FRONTEND=noninteractive

readonly API_URL=@@API_URL@@
readonly WORKER_ID=@@WORKER_ID@@
readonly CLI_PACKAGE=@@CLI_PACKAGE@@
readonly PACKAGE_SHA256=@@PACKAGE_SHA256@@
readonly ENROLL_URL="${API_URL}@@ENROLL_PATH@@"
readonly BUNDLE_URL="${API_URL}/downloads/workers"
readonly STATE_DIR=/var/lib/agenthub-cloud
readonly WORKER_HOME=/opt/agenthub-worker
readonly INSTALL_ROOT="${WORKER_HOME}/agenthub-worker"
readonly TOKEN_PATH="${INSTALL_ROOT}/.runtime/${WORKER_ID}.worker-token"
readonly RUNTIME_ENV=/etc/agenthub-cloud/runtime.env
readonly SERVICE=agenthub-linux-worker.service
readonly METADATA=http://metadata.google.internal/computeMetadata/v1
readonly ATTRIBUTES="${METADATA}/instance/guest-attributes/@@NAMESPACE@@"
HTTPS=(--proto '=https' --proto-redir '=https' --tlsv1.2 --fail --silent --show-error --location --retry 5 --retry-delay 3 --connect-timeout 20 --max-time 300)
LOCAL=(--fail --silent --show-error --retry 5 --retry-delay 2 --max-time 10 -H 'Metadata-Flavor: Google')
APT=(apt-get -o Acquire::Retries=5 -o DPkg::Lock::Timeout=300)
readonly HTTPS LOCAL APT

STEP=init
report() {
  curl --silent --max-time 5 -X PUT -H 'Metadata-Flavor: Google' --data "$1" "${ATTRIBUTES}/boot-status" >/dev/null 2>&1 || true
}
SCRATCH="$(mktemp -d /run/agenthub-boot.XXXXXX)"
readonly SCRATCH
trap 'report "failed:${STEP}"' ERR
trap 'rm -rf "${SCRATCH}"' EXIT

install -d -m 0700 "${STATE_DIR}"
install -d -m 0755 /workspace

if [[ -f "${STATE_DIR}/enrolled" ]]; then
  STEP=restore
  systemctl daemon-reload
  systemctl enable --now "${SERVICE}"
  report restored
  exit 0
fi

STEP=packages
if [[ ! -f "${STATE_DIR}/packages" ]]; then
  "${APT[@]}" update
  "${APT[@]}" install -y --no-install-recommends ca-certificates curl git gnupg openssl python3 python3-venv python3-pip rsync
  install -d -m 0755 /etc/apt/keyrings
  curl "${HTTPS[@]}" -o "${SCRATCH}/nodesource.key" https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key
  gpg --batch --yes --dearmor -o /etc/apt/keyrings/nodesource.gpg "${SCRATCH}/nodesource.key"
  chmod 0644 /etc/apt/keyrings/nodesource.gpg
  echo 'deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main' >/etc/apt/sources.list.d/nodesource.list
  "${APT[@]}" update
  "${APT[@]}" install -y --no-install-recommends nodejs
  npm install --global --no-audit --no-fund "${CLI_PACKAGE}"
  touch "${STATE_DIR}/packages"
fi

STEP=worker-package
if [[ ! -x "${INSTALL_ROOT}/scripts/install-linux-worker.sh" ]]; then
  expected="${PACKAGE_SHA256}"
  if [[ -z "${expected}" ]]; then
    curl "${HTTPS[@]}" -o "${SCRATCH}/manifest.json" "${BUNDLE_URL}/worker-bundles-manifest.json"
    expected="$(python3 -c '
import json
import re
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    bundles = json.load(handle).get("bundles", [])
digest = next((str(item.get("sha256", "")).lower() for item in bundles if item.get("platform") == "linux"), "")
print(digest if re.fullmatch(r"[0-9a-f]{64}", digest) else "")
' "${SCRATCH}/manifest.json")"
  fi
  [[ "${expected}" =~ ^[0-9a-f]{64}$ ]]
  curl "${HTTPS[@]}" -o "${SCRATCH}/worker.tar.gz" "${BUNDLE_URL}/agenthub-worker-linux.tar.gz"
  echo "${expected}  ${SCRATCH}/worker.tar.gz" | sha256sum --check --status
  rm -rf "${WORKER_HOME}.partial"
  install -d -m 0755 "${WORKER_HOME}.partial"
  tar -xzf "${SCRATCH}/worker.tar.gz" -C "${WORKER_HOME}.partial" --no-same-owner
  rm -rf "${WORKER_HOME}"
  mv "${WORKER_HOME}.partial" "${WORKER_HOME}"
fi

if [[ ! -s "${TOKEN_PATH}" ]]; then
  STEP=enroll
  instance="$(curl "${LOCAL[@]}" "${METADATA}/instance/name")"
  secret="$(openssl rand -hex 32)"
  proof="$(printf '%s' "${secret}" | sha256sum | cut -d ' ' -f 1)"
  curl "${LOCAL[@]}" -X PUT --data "${proof}" "${ATTRIBUTES}/@@PROOF_ATTRIBUTE@@" >/dev/null
  (umask 077; printf '{"instance":"%s","worker_id":"%s","proof":"%s"}' "${instance}" "${WORKER_ID}" "${secret}" >"${SCRATCH}/enroll-request.json")
  unset secret
  curl "${HTTPS[@]}" -X POST -H 'Content-Type: application/json' --data-binary "@${SCRATCH}/enroll-request.json" -o "${SCRATCH}/enroll-response.json" "${ENROLL_URL}"
  python3 - "${SCRATCH}/enroll-response.json" "${SCRATCH}/enrollment-token" "${RUNTIME_ENV}" <<'PY'
import json
import os
import re
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
token = str(data.get("enrollment_token") or "")
if not re.fullmatch(r"[A-Za-z0-9_-]{16,200}", token):
    raise SystemExit("The enrollment response is invalid")


def write_private(path, text):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)


write_private(sys.argv[2], token)
environment = data.get("runtime_env") or {}
lines = [
    f"{name}={value}"
    for name, value in environment.items()
    if re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", str(name))
    and isinstance(value, str)
    and re.fullmatch(r"[A-Za-z0-9._~:/@%+=,-]{1,4096}", value)
]
if lines:
    os.makedirs(os.path.dirname(sys.argv[3]), mode=0o700, exist_ok=True)
    write_private(sys.argv[3], "\n".join(lines) + "\n")
PY
  if [[ -s "${RUNTIME_ENV}" ]]; then
    install -d -m 0755 "/etc/systemd/system/${SERVICE}.d"
    printf '[Service]\nEnvironmentFile=-%s\n' "${RUNTIME_ENV}" >"/etc/systemd/system/${SERVICE}.d/10-agenthub-cloud.conf"
  fi
  STEP=install
  installer=(bash "${INSTALL_ROOT}/scripts/install-linux-worker.sh" --api-url "${API_URL}" --worker-id "${WORKER_ID}" --connection-mode public_relay --workspace-root /workspace --max-concurrent-jobs 1)
  if [[ -n "${PACKAGE_SHA256}" ]]; then
    installer+=(--disable-auto-update)
  fi
  AGENTHUB_ENROLLMENT_TOKEN="$(cat "${SCRATCH}/enrollment-token")" "${installer[@]}"
  sed -i 's/^AGENTHUB_ENROLLMENT_TOKEN=.*/AGENTHUB_ENROLLMENT_TOKEN=/' "${INSTALL_ROOT}/.runtime/linux-worker.env"
  curl --silent --max-time 5 -X DELETE -H 'Metadata-Flavor: Google' "${ATTRIBUTES}/@@PROOF_ATTRIBUTE@@" >/dev/null 2>&1 || true
fi

STEP=finalize
systemctl daemon-reload
systemctl enable --now "${SERVICE}"
date -u +%Y-%m-%dT%H:%M:%SZ >"${STATE_DIR}/enrolled"
report ready
"""


class _HttpFailure(CloudProviderError):
    def __init__(self, status: int, reason: str, detail: str) -> None:
        super().__init__(reason, detail)
        self.status = status


def _checked(pattern: re.Pattern[str], value: object, name: str) -> str:
    text = str(value or "").strip()
    if not pattern.fullmatch(text):
        raise CloudProviderError("config_invalid", f"Invalid cloud runtime {name}")
    return text


def _reason_code(value: object) -> str:
    return re.sub(r"[^A-Za-z0-9_.:-]", "_", str(value or ""))[:64]


def _error_body(response: httpx.Response) -> Mapping[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


def _first_error(errors: object) -> Mapping[str, Any]:
    return errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}


def _operation_failure(operation: Mapping[str, Any]) -> CloudProviderError | None:
    error = operation.get("error")
    if not isinstance(error, dict):
        return None
    first = _first_error(error.get("errors"))
    return CloudProviderError(_reason_code(first.get("code")) or "operation_failed", str(first.get("message") or "operation failed"))


def public_base_url(settings: Settings) -> str:
    """The control-plane origin that runtime machines call. It must be HTTPS."""
    value = settings.cloud_runtime_public_base_url.strip().rstrip("/")
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment or not _ORIGIN.fullmatch(value)):
        raise CloudProviderError("config_invalid", "AGENTHUB_CLOUD_RUNTIME_PUBLIC_BASE_URL must be an https:// origin")
    return value


def render_boot_script(spec: InstanceSpec, settings: Settings) -> str:
    """Render the startup script. It carries no credential, only public configuration."""
    package = CLI_PACKAGES.get(spec.backend)
    if package is None:
        raise CloudProviderError("config_invalid", "Unsupported cloud runtime backend")
    version = _checked(_VERSION, settings.cloud_runtime_cli_version, "CLI version")
    pin = str(getattr(settings, "cloud_runtime_worker_package_sha256", "") or "").strip().lower()
    if pin and not _SHA256.fullmatch(pin):
        raise CloudProviderError("config_invalid", "Invalid cloud runtime worker package digest")
    values = {
        "@@API_URL@@": shlex.quote(public_base_url(settings)),
        "@@WORKER_ID@@": shlex.quote(_checked(_WORKER, spec.worker_id, "worker id")),
        "@@CLI_PACKAGE@@": shlex.quote(f"{package}@{version}"),
        "@@PACKAGE_SHA256@@": shlex.quote(pin),
        "@@ENROLL_PATH@@": BOOT_ENROLL_PATH,
        "@@NAMESPACE@@": GUEST_NAMESPACE,
        "@@PROOF_ATTRIBUTE@@": BOOT_PROOF_ATTRIBUTE,
    }
    script = BOOT_SCRIPT
    for placeholder, value in values.items():
        script = script.replace(placeholder, value)
    return script


def instance_body(spec: InstanceSpec, settings: Settings) -> dict[str, Any]:
    zone = _checked(_ZONE, spec.zone, "zone")
    machine = _checked(_MACHINE, spec.machine_type, "machine type")
    labels = dict(spec.labels)
    interface: dict[str, Any] = {
        "network": settings.cloud_runtime_network,
        "accessConfigs": [{"name": "External NAT", "type": "ONE_TO_ONE_NAT"}],
    }
    subnetwork = str(getattr(settings, "cloud_runtime_subnetwork", "") or "").strip()
    if subnetwork:
        interface["subnetwork"] = subnetwork
    return {
        "name": _checked(_NAME, spec.name, "instance name"),
        "machineType": f"zones/{zone}/machineTypes/{machine}",
        "disks": [{
            "boot": True,
            "autoDelete": True,
            "initializeParams": {
                "sourceImage": settings.cloud_runtime_source_image,
                "diskSizeGb": str(int(getattr(settings, "cloud_runtime_boot_disk_gb", 30) or 30)),
                "diskType": f"zones/{zone}/diskTypes/pd-balanced",
                "labels": labels,
            },
        }],
        "networkInterfaces": [interface],
        "serviceAccounts": [],
        "scheduling": {
            "maxRunDuration": {"seconds": str(settings.cloud_runtime_max_run_seconds)},
            "instanceTerminationAction": "DELETE",
        },
        "shieldedInstanceConfig": {"enableSecureBoot": True, "enableVtpm": True, "enableIntegrityMonitoring": True},
        "tags": {"items": [NETWORK_TAG]},
        "labels": labels,
        "metadata": {"items": [
            {"key": "startup-script", "value": render_boot_script(spec, settings)},
            {"key": "enable-guest-attributes", "value": "TRUE"},
            {"key": "block-project-ssh-keys", "value": "TRUE"},
            {"key": "enable-oslogin", "value": "TRUE"},
            {"key": "serial-port-enable", "value": "FALSE"},
        ]},
    }


class GcpComputeProvider:
    """Compute Engine adapter authenticated by the control plane's attached service account."""

    def __init__(
        self,
        http: Callable[..., httpx.Response] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http or httpx.request
        self._sleep = sleep
        self._lock = threading.Lock()
        self._token = ""
        self._token_expires = 0.0

    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.monotonic() < self._token_expires:
                return self._token
            try:
                response = self._http("GET", METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"}, timeout=5.0)
            except httpx.HTTPError as exc:
                raise CloudProviderError("credentials_unavailable", f"metadata token request failed: {type(exc).__name__}") from None
            if response.status_code != 200:
                raise CloudProviderError("credentials_unavailable", f"metadata token request returned {response.status_code}")
            data = response.json()
            self._token = str(data["access_token"])
            self._token_expires = time.monotonic() + max(0.0, float(data.get("expires_in", 300)) - 120.0)
            return self._token

    def _call(
        self,
        method: str,
        path: str,
        *,
        settings: Settings,
        payload: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        project = _checked(_PROJECT, settings.cloud_runtime_project_id, "project id")
        token = self._access_token()
        try:
            response = self._http(
                method,
                f"{COMPUTE_API}/projects/{project}/{path}",
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
                params=params,
                timeout=settings.cloud_runtime_request_timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise CloudProviderError("provider_unreachable", f"{method} {path} failed: {type(exc).__name__}") from None
        if response.status_code == 401:
            with self._lock:
                self._token = ""
        if response.status_code >= 400:
            error = _error_body(response)
            reason = _reason_code(_first_error(error.get("errors")).get("reason")) or f"http_{response.status_code}"
            raise _HttpFailure(response.status_code, reason,
                               f"{method} {path} returned {response.status_code}: {str(error.get('message') or '')[:300]}")
        return response.json() if response.content else {}

    def _instance_path(self, name: str, zone: str) -> str:
        return f"zones/{_checked(_ZONE, zone, 'zone')}/instances/{_checked(_NAME, name, 'instance name')}"

    def _await_insert(self, operation: Mapping[str, Any], zone: str, settings: Settings) -> None:
        name = str(operation.get("name") or "")
        for attempt in range(INSERT_POLLS + 1):
            failure = _operation_failure(operation)
            if failure is not None:
                raise failure
            if operation.get("status") == "DONE" or not name or attempt == INSERT_POLLS:
                return
            self._sleep(INSERT_POLL_SECONDS)
            try:
                operation = self._call("GET", f"zones/{zone}/operations/{name}", settings=settings)
            except CloudProviderError:
                return

    def create(self, *, spec: InstanceSpec, settings: Settings) -> ProviderInstance:
        body = instance_body(spec, settings)
        try:
            operation = self._call("POST", f"zones/{spec.zone}/instances", settings=settings, payload=body)
        except _HttpFailure as exc:
            if exc.status == 409:
                return self.inspect(name=spec.name, zone=spec.zone, settings=settings)
            raise
        self._await_insert(operation, spec.zone, settings)
        return ProviderInstance(
            name=spec.name,
            state="PROVISIONING",
            operation_id=str(operation.get("name") or "") or None,
            instance_id=str(operation["targetId"]) if operation.get("targetId") else None,
            labels=dict(spec.labels),
        )

    def inspect(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance:
        try:
            data = self._call("GET", self._instance_path(name, zone), settings=settings)
        except _HttpFailure as exc:
            if exc.status == 404:
                return ProviderInstance(name=name, state=ABSENT)
            raise
        address = None
        for interface in data.get("networkInterfaces", []):
            for access in interface.get("accessConfigs", []):
                address = access.get("natIP") or address
        return ProviderInstance(
            name=name,
            state=str(data.get("status") or "UNKNOWN"),
            address=address,
            instance_id=str(data["id"]) if data.get("id") else None,
            labels=dict(data.get("labels") or {}),
        )

    def _mutate(self, method: str, suffix: str, pending: str, *, name: str, zone: str, settings: Settings) -> ProviderInstance:
        try:
            operation = self._call(method, self._instance_path(name, zone) + suffix, settings=settings)
        except _HttpFailure as exc:
            if exc.status == 404:
                return ProviderInstance(name=name, state=ABSENT)
            raise
        return ProviderInstance(name=name, state=pending, operation_id=str(operation.get("name") or "") or None)

    def start(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance:
        return self._mutate("POST", "/start", "PROVISIONING", name=name, zone=zone, settings=settings)

    def stop(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance:
        return self._mutate("POST", "/stop", "STOPPING", name=name, zone=zone, settings=settings)

    def delete(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance:
        return self._mutate("DELETE", "", "DELETING", name=name, zone=zone, settings=settings)

    def boot_attributes(self, *, name: str, zone: str, settings: Settings) -> Mapping[str, str]:
        try:
            data = self._call(
                "GET",
                self._instance_path(name, zone) + "/getGuestAttributes",
                settings=settings,
                params={"queryPath": f"{GUEST_NAMESPACE}/"},
            )
        except _HttpFailure as exc:
            if exc.status == 404:
                return {}
            raise
        items = (data.get("queryValue") or {}).get("items") or []
        return {
            str(item.get("key")): str(item.get("value") or "")
            for item in items
            if isinstance(item, dict) and item.get("namespace") == GUEST_NAMESPACE
        }


_SHARED: GcpComputeProvider | None = None
_SHARED_LOCK = threading.Lock()


def shared_provider() -> GcpComputeProvider:
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED is None:
            _SHARED = GcpComputeProvider()
        return _SHARED

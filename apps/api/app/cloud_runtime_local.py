"""Deterministic in-memory cloud for local development and regression tests.

It follows the provider contract closely enough to exercise the lifecycle:
operations can stay in flight until ``settle`` is called, instances carry
labels, an immutable instance id and guest attributes, and any call can be made
to fail once. Set ``app.state.cloud_runtime_provider`` to an instance before the
application starts to use it in place of a real cloud.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import itertools
import threading

from app.cloud_runtime import ABSENT, CloudProviderError, InstanceSpec, ProviderInstance
from app.core.config import Settings

REMOVED = "REMOVED"


@dataclass
class LocalInstance:
    name: str
    zone: str
    state: str
    instance_id: str
    labels: dict[str, str]
    worker_id: str = ""
    backend: str = ""
    machine_type: str = ""
    attributes: dict[str, str] = field(default_factory=dict)
    pending: str | None = None


class LocalCloudProvider:
    def __init__(self, *, auto_settle: bool = True) -> None:
        self.auto_settle = auto_settle
        self.instances: dict[tuple[str, str], LocalInstance] = {}
        self.calls: list[tuple[str, str]] = []
        self._failures: dict[str, list[Exception]] = {}
        self._ids = itertools.count(7000000000001)
        self._lock = threading.RLock()

    def fail_next(self, action: str, error: Exception | None = None) -> None:
        with self._lock:
            self._failures.setdefault(action, []).append(
                error or CloudProviderError("provider_error", f"simulated {action} failure")
            )

    def mutations(self) -> list[str]:
        with self._lock:
            return [action for action, _ in self.calls if action not in {"inspect", "boot_attributes"}]

    def get(self, name: str, zone: str | None = None) -> LocalInstance | None:
        with self._lock:
            for (instance_zone, instance_name), instance in self.instances.items():
                if instance_name == name and zone in {None, instance_zone}:
                    return instance
            return None

    def settle(self, name: str | None = None) -> None:
        """Finish in-flight operations, as the provider eventually would."""
        with self._lock:
            for key, instance in list(self.instances.items()):
                if name is not None and instance.name != name:
                    continue
                self._settle(key, instance)

    def publish(self, name: str, key: str, value: str) -> None:
        """Write a guest attribute, which only code running on the instance can do."""
        with self._lock:
            instance = self.get(name)
            if instance is None:
                raise KeyError(name)
            instance.attributes[key] = value

    def remove(self, name: str) -> None:
        """Delete an instance behind the control plane's back."""
        with self._lock:
            for key, instance in list(self.instances.items()):
                if instance.name == name:
                    del self.instances[key]

    def halt(self, name: str) -> None:
        """Stop an instance behind the control plane's back."""
        with self._lock:
            instance = self.get(name)
            if instance is not None:
                instance.state, instance.pending = "TERMINATED", None

    def seed(self, name: str, *, zone: str, labels: Mapping[str, str] | None = None, state: str = "RUNNING") -> LocalInstance:
        """Place an instance that the control plane did not create."""
        with self._lock:
            instance = LocalInstance(name=name, zone=zone, state=state, instance_id=str(next(self._ids)),
                                     labels=dict(labels or {}))
            self.instances[(zone, name)] = instance
            return instance

    def _enter(self, action: str, name: str) -> None:
        self.calls.append((action, name))
        queued = self._failures.get(action)
        if queued:
            raise queued.pop(0)

    def _settle(self, key: tuple[str, str], instance: LocalInstance) -> None:
        if instance.pending is None:
            return
        if instance.pending == REMOVED:
            self.instances.pop(key, None)
        else:
            instance.state = instance.pending
        instance.pending = None

    def _transition(self, instance: LocalInstance, state: str, pending: str) -> None:
        instance.state, instance.pending = state, pending
        if self.auto_settle:
            self._settle((instance.zone, instance.name), instance)

    def _view(self, instance: LocalInstance | None, name: str) -> ProviderInstance:
        if instance is None:
            return ProviderInstance(name=name, state=ABSENT)
        return ProviderInstance(name=name, state=instance.state, instance_id=instance.instance_id,
                                labels=dict(instance.labels))

    def create(self, *, spec: InstanceSpec, settings: Settings) -> ProviderInstance:
        with self._lock:
            self._enter("create", spec.name)
            instance = self.instances.get((spec.zone, spec.name))
            if instance is None:
                instance = LocalInstance(
                    name=spec.name,
                    zone=spec.zone,
                    state="PROVISIONING",
                    instance_id=str(next(self._ids)),
                    labels=dict(spec.labels),
                    worker_id=spec.worker_id,
                    backend=spec.backend,
                    machine_type=spec.machine_type,
                )
                self.instances[(spec.zone, spec.name)] = instance
                self._transition(instance, "PROVISIONING", "RUNNING")
            return self._view(instance, spec.name)

    def inspect(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance:
        with self._lock:
            self._enter("inspect", name)
            return self._view(self.instances.get((zone, name)), name)

    def start(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance:
        with self._lock:
            self._enter("start", name)
            instance = self.instances.get((zone, name))
            if instance is not None and instance.state in {"TERMINATED", "SUSPENDED"}:
                self._transition(instance, "PROVISIONING", "RUNNING")
            return self._view(instance, name)

    def stop(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance:
        with self._lock:
            self._enter("stop", name)
            instance = self.instances.get((zone, name))
            if instance is not None and instance.state not in {"TERMINATED", "SUSPENDED"} and instance.pending != REMOVED:
                self._transition(instance, "STOPPING", "TERMINATED")
            return self._view(instance, name)

    def delete(self, *, name: str, zone: str, settings: Settings) -> ProviderInstance:
        with self._lock:
            self._enter("delete", name)
            instance = self.instances.get((zone, name))
            if instance is not None:
                self._transition(instance, "STOPPING", REMOVED)
            return self._view(self.instances.get((zone, name)), name)

    def boot_attributes(self, *, name: str, zone: str, settings: Settings) -> Mapping[str, str]:
        with self._lock:
            self._enter("boot_attributes", name)
            instance = self.instances.get((zone, name))
            return dict(instance.attributes) if instance is not None else {}

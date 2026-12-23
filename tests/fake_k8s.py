"""CustomObjectsApi double with what the operator relies on for safety:
UIDs, resourceVersion compare-and-swap and merge patches of the status."""

from __future__ import annotations

import copy
from typing import Any

from kubernetes.client import ApiException

from vastai_operator.operations import SERVING, Journal, Ref


def merge(target: dict[str, Any], patch: dict[str, Any]) -> None:
    """RFC 7386, as the API server applies a status merge patch."""
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict):
            if not isinstance(target.get(key), dict):
                target[key] = {}
            merge(target[key], value)
        else:
            target[key] = value


class FakeK8s:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.status_patches: list[dict[str, Any]] = []

    def add(self, plural: str, name: str, **obj: Any) -> dict[str, Any]:
        meta = {"name": name, "uid": f"uid-{name}", "generation": 1, "resourceVersion": "1"}
        stored = {
            "metadata": meta | obj.pop("metadata", {}),
            "spec": obj.pop("spec", {}),
            "status": obj.pop("status", {}),
        }
        self.objects[(plural, name)] = stored
        return stored

    def get_namespaced_custom_object(
        self, *, group: str, version: str, namespace: str, plural: str, name: str,
        **_: Any,
    ) -> dict[str, Any]:
        obj = self.objects.get((plural, name))
        if obj is None:
            raise ApiException(status=404)
        return copy.deepcopy(obj)

    def patch_namespaced_custom_object_status(
        self, *, group: str, version: str, namespace: str, plural: str, name: str,
        body: dict[str, Any], **_: Any,
    ) -> dict[str, Any]:
        obj = self._current(plural, name, body)
        self.status_patches.append(copy.deepcopy(body))
        merge(obj["status"], body["status"])
        obj["metadata"]["resourceVersion"] = str(int(obj["metadata"]["resourceVersion"]) + 1)
        return copy.deepcopy(obj)

    def _current(self, plural: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
        obj = self.objects.get((plural, name))
        if obj is None:
            raise ApiException(status=404)
        wanted = body.get("metadata") or {}
        for key in ("uid", "resourceVersion"):
            if key in wanted and wanted[key] != obj["metadata"][key]:
                raise ApiException(status=409)
        return obj

    def list_namespaced_custom_object(
        self, *, group: str, version: str, namespace: str, plural: str, label_selector: str,
        **_: Any,
    ) -> dict[str, Any]:
        key, _, value = label_selector.partition("=")
        return {"items": [
            copy.deepcopy(obj) for (kind, _), obj in self.objects.items()
            if kind == plural and (obj["metadata"].get("labels") or {}).get(key) == value
        ]}

    def list_cluster_custom_object(
        self, *, group: str, version: str, plural: str, **_: Any
    ) -> dict[str, Any]:
        return {"items": [
            copy.deepcopy(obj) for (kind, _), obj in self.objects.items() if kind == plural
        ]}

    def create_namespaced_custom_object(
        self, *, group: str, version: str, namespace: str, plural: str, body: dict[str, Any],
        dry_run: str | None = None, **_: Any,
    ) -> dict[str, Any]:
        name = body["metadata"]["name"]
        if (plural, name) in self.objects:
            raise ApiException(status=409)
        new = copy.deepcopy(body)
        if dry_run:
            return new
        return copy.deepcopy(self.add(plural, name, metadata=new["metadata"], spec=new["spec"]))

    def patch_namespaced_custom_object(
        self, *, group: str, version: str, namespace: str, plural: str, name: str,
        body: dict[str, Any], **_: Any,
    ) -> dict[str, Any]:
        obj = self._current(plural, name, body)
        merge(obj, copy.deepcopy(body))
        obj["metadata"]["resourceVersion"] = str(int(obj["metadata"]["resourceVersion"]) + 1)
        return copy.deepcopy(obj)

    def delete_namespaced_custom_object(
        self, *, group: str, version: str, namespace: str, plural: str, name: str, **_: Any,
    ) -> None:
        if self.objects.pop((plural, name), None) is None:
            raise ApiException(status=404)


class OpenJournal(Journal):
    """A journal that always allows the launch and remembers what it was told."""

    def __init__(self) -> None:
        super().__init__(Ref("ns", "inst", "uid-inst"), SERVING, {})
        self.begun: list[int] = []
        self.rejections = 0

    async def open(self, client: Any) -> None:
        return

    async def begin(self, rental: dict[str, Any], cost: Any = None) -> str:
        self.begun.append(rental["offerId"])
        return f"vastop/inst/uid-inst/{len(self.begun)}"

    async def rejected(self) -> None:
        self.rejections += 1

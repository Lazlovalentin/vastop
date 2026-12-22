"""Rollout of a changed VastInstanceGroup spec over its children.

A change that replaces rentals goes to at most ``maxSurge`` children at a time;
the next one gets it when those serve the new revision and are healthy. A child
whose replacement failed keeps its old rental and its place, so the rollout
stops there. Everything is read from the children, therefore a restarted
operator continues where the last one stopped.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import operations
from .releases import launch_request
from .resolver import is_versioned
from .surge import serving

# The group's fields a child got last, to remove what the group drops.
APPLIED = "vast.ai/group-applied-spec"
# Child fields that instanceTemplate may not set: the group sets them.
RESERVED = frozenset({"templateRef", "templateBinding", "orderRef", "apiKeySecretRef", "surge"})
# Child fields that do not belong to a revision.
_PER_CHILD = frozenset({"orderRef", "apiKeySecretRef", "surge"})

Children = Mapping[str, dict[str, Any]]


@dataclass(frozen=True)
class Revision:
    """What every child of the group should have in its spec."""

    spec: dict[str, Any]

    @classmethod
    def of(cls, group: Mapping[str, Any], binding: dict[str, Any] | None = None) -> Revision:
        spec = {**(group.get("instanceTemplate") or {}), "templateRef": group["templateRef"]}
        if binding:
            spec["templateBinding"] = binding
        return cls(_without_nulls(spec))

    @property
    def applied(self) -> str:
        return json.dumps(self.spec, sort_keys=True)

    @property
    def replaces_rentals(self) -> bool:
        """False when the children are told to keep their rentals on a change."""
        keeps = self.spec.get("recreateOnRefChange") is False
        return not (keeps or operations.observe_only(self.spec))

    def next_changes(
        self, children: Children, max_surge: int
    ) -> list[tuple[str, dict[str, Any]]]:
        """Merge patches for the children that may get this revision now."""
        busy = {name for name, child in children.items() if self._busy(child)}
        changes = []
        for name in sorted(children, key=lambda n: (len(n), n)):
            child = children[name]
            patch = self._patch(child)
            if patch is None:
                continue
            if self._replaces(child):
                if name not in busy and len(busy) >= max_surge:
                    continue
                busy.add(name)
            changes.append((name, patch))
        return changes

    def outdated(self, children: Children) -> list[str]:
        return sorted(name for name, child in children.items() if not self._served_by(child))

    def describe(self, children: Children) -> str:
        """What the rollout is waiting for."""
        for name in self.outdated(children):
            status = children[name].get("status") or {}
            if not self._asked(children[name]):
                continue
            if status.get("blueGreenFailedTemplate") and not status.get("rolloverInstanceId"):
                return f"stopped at {name}: its replacement failed, the old rental serves"
            return f"waiting for {name}"
        return "waiting for healthy replicas"

    def _patch(self, child: dict[str, Any]) -> dict[str, Any] | None:
        live = child.get("spec") or {}
        stored = (child["metadata"].get("annotations") or {}).get(APPLIED)
        # A child from before 0.8 has no record: all it has came from the group.
        applied = (
            json.loads(stored) if stored
            else {key: value for key, value in live.items() if key not in _PER_CHILD}
        )
        patch: dict[str, Any] = {}
        if changes := _merge_patch(applied, live, self.spec):
            patch["spec"] = changes
        if stored != self.applied:
            patch["metadata"] = {"annotations": {APPLIED: self.applied}}
        return patch or None

    def _replaces(self, child: dict[str, Any]) -> bool:
        status = child.get("status") or {}
        rented = status.get("instanceId") or status.get("operation")
        return self.replaces_rentals and bool(rented) and not self._served_by(child)

    def _busy(self, child: dict[str, Any]) -> bool:
        """Not serving, unproven, or on its way to this revision."""
        status = child.get("status") or {}
        unproven = (child.get("spec") or {}).get("healthCheck") and not status.get("workerHealthy")
        return bool(
            not serving(status) or unproven
            or status.get("rolloverInstanceId") or status.get("operation")
            or (self._asked(child) and not self._served_by(child))
        )

    def _asked(self, child: dict[str, Any]) -> bool:
        return bool(_launch_identity(child.get("spec") or {}) == _launch_identity(self.spec))

    def _served_by(self, child: dict[str, Any]) -> bool:
        """Whether the child's rental was launched for this revision."""
        status = child.get("status") or {}
        if not status.get("instanceId"):
            return False
        if is_versioned(self.spec):
            return bool(status.get("launchRequest") == launch_request(self.spec))
        name = str(status.get("resolvedTemplate") or "").partition("@")[0]
        return not status.get("templateBinding") and name in ("", self.spec["templateRef"]["name"])


def _launch_identity(spec: Mapping[str, Any]) -> Any:
    if is_versioned(spec):
        return launch_request(spec)
    return (spec.get("templateRef") or {}).get("name")


def _without_nulls(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_nulls(item) for key, item in value.items() if item is not None}
    return value


def _merge_patch(applied: Any, live: Any, wanted: dict[str, Any]) -> dict[str, Any]:
    """Merge patch that sets ``wanted`` and removes what only ``applied`` has.
    Other fields of ``live``, such as CRD defaults, stay."""
    patch: dict[str, Any] = {
        key: None for key in applied if key not in wanted
    }
    for key, value in wanted.items():
        have = live.get(key)
        if isinstance(value, dict) and isinstance(have, dict):
            before = applied.get(key)
            nested = _merge_patch(before if isinstance(before, dict) else {}, have, value)
            if nested:
                patch[key] = nested
        elif have != value:
            patch[key] = value
    return patch

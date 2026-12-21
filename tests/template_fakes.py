"""In-memory stand-ins for the template controller's two edges.

``FakeTemplateClient`` mimics the VastClient methods the template handler
calls, storing templates the way Vast.ai returns them on readback (env as a
docker-options string, image with its tag, login user and password echoed
back). ``FakeInstances`` is the CustomObjectsApi slice the handler lists
VastInstances through.
"""

from __future__ import annotations

from typing import Any

from vastai_operator.vast_client import VastAPIError, VastClient


class FakeTemplateClient(VastClient):
    def __init__(self) -> None:  # no SDK, no key
        self.templates: dict[str, dict[str, Any]] = {}
        self.creates: list[dict[str, Any]] = []
        self.deletes: list[dict[str, Any]] = []
        self.rentals: list[dict[str, Any]] = []
        self.account_env: dict[str, str] = {}
        self.create_error: VastAPIError | None = None
        self.lose_answer = False  # create succeeds on Vast.ai, the answer is lost
        self.tamper: dict[str, Any] = {}  # fields Vast.ai stores differently
        self._next = 100

    async def create_template(self, **kwargs: Any) -> dict[str, Any]:
        self.creates.append(kwargs)
        if self.create_error is not None:
            raise self.create_error
        self._next += 1
        env = self._build_env_string(kwargs.get("env"), kwargs.get("ports"))
        login = (kwargs.get("image_login") or "").split(" ")
        row = {
            "id": self._next,
            "hash_id": f"hash-{self._next}",
            "name": kwargs["name"],
            "image": kwargs["image"],
            "env": env,
            "onstart": kwargs.get("onstart"),
            "runtype": kwargs.get("runtype"),
            "use_ssh": kwargs.get("runtype") in ("ssh", "jupyter"),
            "recommended_disk_space": float(kwargs["disk_gb"]),
            "private": kwargs.get("private", True),
            "docker_login_repo": login[0] or None,
            "docker_login_user": login[1] if len(login) > 1 else None,
            "docker_login_pass": " ".join(login[2:]) or None,
        }
        row.update(self.tamper)
        self.templates[row["hash_id"]] = row
        if self.lose_answer:
            self.lose_answer = False
            raise VastAPIError("create_template failed: Read timed out")
        return {"success": True, "template": dict(row)}

    async def get_template(self, hash_id: str) -> dict[str, Any] | None:
        row = self.templates.get(hash_id)
        return dict(row) if row else None

    async def find_templates(self, name: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.templates.values() if r["name"] == name]

    async def delete_template(
        self, *, hash_id: str | None = None, template_id: int | None = None
    ) -> None:
        self.deletes.append({"hash_id": hash_id, "template_id": template_id})
        self.templates.pop(hash_id or "", None)

    async def list_instances(self) -> list[dict[str, Any]]:
        return list(self.rentals)

    async def list_env_vars(self) -> dict[str, Any]:
        return {k: "*****" for k in self.account_env}


class FakeInstances:
    """list_namespaced_custom_object over a fixed set of VastInstances."""

    def __init__(self, *instances: dict[str, Any]) -> None:
        self.items = list(instances)

    def list_namespaced_custom_object(self, group, version, namespace, plural):  # type: ignore[no-untyped-def]
        assert plural == "vastinstances"
        return {"items": list(self.items)}


def instance(
    name: str, template: str, resolved: str | None = None, rollover: str | None = None
) -> dict[str, Any]:
    status = {}
    if resolved:
        status["resolvedTemplate"] = resolved
    if rollover:
        status["rolloverResolvedTemplate"] = rollover
    return {
        "metadata": {"name": name},
        "spec": {"templateRef": {"name": template}},
        "status": status,
    }

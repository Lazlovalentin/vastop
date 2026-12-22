"""Versioned templateRef on real Vast.ai. COSTS MONEY.

    VASTOP_E2E_KIND=kind-vastop-test VASTOP_REAL_VAST=1 \\
        uv run pytest tests/e2e_kind/test_real_vast_versions.py -v -s

The test plays CI: it registers two private templates with the payload CI
sends. The operator runs in preserve mode, finds them by name and owner, rents
from 0.0.1, keeps the rental when 0.0.9 does not exist, then moves to 0.0.2
blue-green. Teardown deletes the two templates by the ids it got, and the
rentals it created.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from .harness import CHART, Cluster, instance_cr, wait_until
from .test_real_vast import SECRET, _ours, account_env, pytestmark, real  # noqa: F401
from .test_real_vast_ubuntu import (
    BLUE_GREEN,
    HEALTH_CHECK,
    ONSTART,
    SELF_HEALING,
    _healthy,
    _order,
)

NAME = "vastop-e2e-versions"
REPOSITORY = "docker.io/library/ubuntu"
IMAGE = (
    f"{REPOSITORY}:24.04"
    "@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09"
)


def _publish(
    sdk: Any, version: str, name: str = NAME, onstart: str = ONSTART
) -> dict[str, Any]:
    response = sdk.client.post("/template/", json_data={
        "name": f"{name}-v{version}", "image": IMAGE, "tag": None, "href": None, "repo": None,
        "env": f"-e RELEASE=v{version} -p 8080:8080", "onstart": onstart, "jup_direct": False,
        "ssh_direct": False, "use_jupyter_lab": False, "runtype": "ssh", "use_ssh": True,
        "jupyter_dir": None, "docker_login_repo": None, "extra_filters": {},
        "recommended_disk_space": 16.0, "readme": None, "readme_visible": True, "desc": None,
        "private": True,
    })
    response.raise_for_status()
    template: dict[str, Any] = response.json()["template"]
    return template


@pytest.fixture(scope="module")
def versions(cluster: Cluster, real: dict[str, Any]) -> Iterator[dict[str, Any]]:  # noqa: F811
    sdk = real["sdk"]
    owner = sdk.client.get("/users/current/").json()["id"]
    cluster.install_operator(
        CHART, "vastop", "e2e", api_key_secret=SECRET,
        config={"syncIntervalSeconds": 15, "healthProbeIntervalSeconds": 10,
                "orderRefreshSeconds": 120, "templateMode": "preserve"},
        release_policy={
            "accountEnv": account_env(sdk),
            "creatorIds": {"default": owner}, "roles": {NAME: {"images": [REPOSITORY]}},
        },
    )
    published: dict[str, Any] = {}
    try:
        for version in ("0.0.1", "0.0.2"):
            published[version] = _publish(sdk, version)
        yield published
    finally:
        # Rentals first; the fixture `real` checks the rest of the account.
        cluster.delete("vastinstances", "ver-i")
        for template in published.values():
            sdk.delete_template(template_id=template["id"])


def _version(version: str) -> dict[str, Any]:
    return {"templateRef": {"name": NAME, "version": version}}


def _condition(cluster: Cluster) -> tuple[Any, Any]:
    conditions = cluster.status("vastinstances", "ver-i").get("conditions") or [{}]
    return conditions[0].get("status"), conditions[0].get("reason")


def _rented_template(real: dict[str, Any], iid: int) -> Any:  # noqa: F811
    return next(r for r in real["sdk"].show_instances() if r["id"] == iid)["template_hash_id"]


def test_real_versions(
    cluster: Cluster, real: dict[str, Any], versions: dict[str, Any]  # noqa: F811
) -> None:
    spec = {**_version("0.0.1"), "healthCheck": HEALTH_CHECK, "updateStrategy": BLUE_GREEN,
            **SELF_HEALING}
    instance = instance_cr("ver-i", NAME, "ver-o")
    instance["spec"] |= spec
    cluster.apply(_order("ver-o"), instance)
    blue = wait_until(
        lambda: _healthy(cluster, real, "ver-i"), timeout=1500, interval=10, what="0.0.1 healthy"
    )
    blue_id = int(blue["instanceId"])
    assert blue["templateBinding"]["hashId"] == versions["0.0.1"]["hash_id"]
    assert _rented_template(real, blue_id) == versions["0.0.1"]["hash_id"]
    assert _condition(cluster) == ("True", "TemplateResolved")
    print(f"\n0.0.1 healthy on {blue_id}")

    cluster.patch_spec("vastinstances", "ver-i", _version("0.0.9"))
    wait_until(
        lambda: _condition(cluster) == ("False", "TemplateNotFound"),
        timeout=120, what="0.0.9 not found",
    )
    assert _ours(cluster, "ver-i") == {blue_id}
    print("0.0.9 refused, rental kept")

    cluster.patch_spec("vastinstances", "ver-i", _version("0.0.2"))

    def _promoted() -> dict[str, Any] | None:
        real["created"] |= _ours(cluster, "ver-i")
        status = cluster.status("vastinstances", "ver-i")
        moved = status.get("instanceId") not in (None, blue_id)
        return status if moved and not status.get("rolloverInstanceId") else None

    green = wait_until(_promoted, timeout=1800, interval=10, what="0.0.2 promoted")
    green_id = int(green["instanceId"])
    assert green["templateBinding"]["hashId"] == versions["0.0.2"]["hash_id"]
    assert green["previousTemplateBinding"]["hashId"] == versions["0.0.1"]["hash_id"]
    assert _rented_template(real, green_id) == versions["0.0.2"]["hash_id"]
    assert blue_id not in {row["id"] for row in real["sdk"].show_instances()}
    print(f"0.0.2 promoted on {green_id}")

    cluster.delete("vastinstances", "ver-i")
    assert green_id not in {row["id"] for row in real["sdk"].show_instances()}

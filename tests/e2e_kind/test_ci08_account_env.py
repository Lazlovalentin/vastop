"""CI08 on kind + fakevast: one HF_TOKEN on the account, and nothing else."""

from __future__ import annotations

import json
from typing import Any

from .harness import CHART, Cluster, FakeAdmin, instance_cr, order_cr, wait_until

MARKER = "MARKER-hf-value"
REPOSITORY = "registry.example/worker"
POLICY = {
    "creatorIds": {"default": 1},
    "accountEnv": ["HF_TOKEN"],
    "roles": {"tmpl": {"images": [REPOSITORY], "requiredAccountEnv": ["HF_TOKEN"]}},
}


def _token(name: str) -> dict[str, Any]:
    return {
        "apiVersion": "vast.ai/v1alpha1", "kind": "VastEnvVar", "metadata": {"name": name},
        "spec": {"key": "HF_TOKEN", "valueFrom": {"secretKeyRef": {"name": "hf", "key": "token"}}},
    }


def _blocked(cluster: Cluster, name: str, text: str) -> None:
    wait_until(
        lambda: any(
            c["status"] == "False" and text in c["message"]
            for c in cluster.status("vastinstances", name).get("conditions", [])
        ),
        what=f"{name} blocked: {text}",
    )


def _writes(fake: FakeAdmin) -> int:
    return sum(1 for c in fake.state()["calls"]
               if c["path"] == "/api/v0/secrets/" and c["method"] != "GET")


def test_account_env(cluster: Cluster, fake: FakeAdmin) -> None:
    cluster.install_operator(
        CHART, "vastop", "e2e", config={"templateMode": "preserve"}, release_policy=POLICY
    )
    fake._call("POST", "/api/v0/template/", {
        "name": "tmpl-v0.0.1", "image": f"{REPOSITORY}:v1@sha256:{'a' * 64}", "env": "",
        "onstart": "sleep infinity", "runtype": "ssh", "use_ssh": True, "private": True,
        "recommended_disk_space": 20.0, "extra_filters": {}, "docker_login_repo": None,
    })
    instance = instance_cr("a", "tmpl", "o")
    instance["spec"]["templateRef"] = {"name": "tmpl", "version": "0.0.1"}
    cluster.apply(order_cr("o"), instance)
    _blocked(cluster, "a", "HF_TOKEN is missing")
    assert fake.creates() == []

    # The token arrives from the Secret; the waiting launch goes ahead.
    cluster.apply(
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "hf"},
         "stringData": {"token": MARKER}},
        _token("hf-token"),
    )
    wait_until(
        lambda: cluster.status("vastinstances", "a").get("phase") == "Running",
        timeout=180, what="Running",
    )
    assert fake.state()["secrets"] == ["HF_TOKEN"]
    (rental,) = fake.instances()
    writes = _writes(fake)

    # A second owner and a leftover made by hand stop the next launch only.
    cluster.apply(_token("second"))
    wait_until(
        lambda: cluster.status("vastenvvars", "second").get("phase") == "Failed", what="refused"
    )
    fake._call("POST", "/api/v0/secrets/", {"key": "REDIS_CLIENT_CERT_0", "value": "x"})
    instance["metadata"]["name"] = "b"
    cluster.apply(instance)
    _blocked(cluster, "b", "REDIS_CLIENT_CERT_0 is not allowed")
    _blocked(cluster, "b", "HF_TOKEN has several owners")
    assert [i["id"] for i in fake.instances()] == [rental["id"]]
    assert _writes(fake) == writes + 1, "only the key made by hand"

    # Deleting the refused owner keeps the key.
    cluster.delete("vastenvvars", "second")
    assert "HF_TOKEN" in fake.state()["secrets"]
    everything = cluster.operator_logs(tail=5000) + json.dumps(
        [cluster.status("vastinstances", n) for n in ("a", "b")]
        + [cluster.status("vastenvvars", "hf-token")]
    )
    assert MARKER not in everything
    cluster.kubectl("delete", "secret", "hf", "-n", "vastop-e2e", check=False)

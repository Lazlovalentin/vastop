"""Drive a real operator in a local kind cluster against the fake Vast.ai API.

Nothing here talks to Vast.ai or spends money: the operator's ``VAST_URL``
points at the fakevast Deployment in the same cluster. The harness refuses any
kubectl context that is not a kind cluster, so a stray run can never touch a
real cluster.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import time
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "vastai-operator"
NAMESPACE = "vastop-e2e"
SYSTEM_NS = "vastop-system"
RELEASE = "vastop"
GROUP = "vast.ai"
VERSION = "v1alpha1"


class Cluster:
    def __init__(self, context: str) -> None:
        if not context.startswith("kind-"):
            raise RuntimeError(f"refusing to run e2e against non-kind context {context!r}")
        self.context = context

    # ---- kubectl ---------------------------------------------------------

    def kubectl(self, *args: str, stdin: str | None = None, check: bool = True) -> str:
        proc = subprocess.run(
            ["kubectl", "--context", self.context, *args],
            input=stdin,
            capture_output=True,
            text=True,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"kubectl {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout

    def apply(self, *docs: dict[str, Any], namespace: str = NAMESPACE) -> None:
        payload = "\n---\n".join(json.dumps(d) for d in docs)
        self.kubectl("apply", "-n", namespace, "-f", "-", stdin=payload)

    def apply_files(self, *paths: Path, server_side: bool = False) -> None:
        args = ["apply"]
        if server_side:
            args += ["--server-side", "--force-conflicts"]
        for p in paths:
            args += ["-f", str(p)]
        self.kubectl(*args)

    def get(self, plural: str, name: str, namespace: str = NAMESPACE) -> dict[str, Any] | None:
        out = self.kubectl(
            "get", f"{plural}.{GROUP}", name, "-n", namespace, "-o", "json", check=False
        )
        return json.loads(out) if out.strip() else None

    def status(self, plural: str, name: str, namespace: str = NAMESPACE) -> dict[str, Any]:
        obj = self.get(plural, name, namespace) or {}
        return obj.get("status") or {}

    def delete(self, plural: str, name: str, namespace: str = NAMESPACE, wait: bool = True) -> None:
        self.kubectl(
            "delete",
            f"{plural}.{GROUP}",
            name,
            "-n",
            namespace,
            "--ignore-not-found",
            f"--wait={'true' if wait else 'false'}",
            "--timeout=120s",
        )

    def patch_spec(self, plural: str, name: str, patch: dict[str, Any]) -> None:
        self.kubectl(
            "patch",
            f"{plural}.{GROUP}",
            name,
            "-n",
            NAMESPACE,
            "--type=merge",
            "-p",
            json.dumps({"spec": patch}),
        )

    def dry_run(self, doc: dict[str, Any]) -> tuple[bool, str]:
        proc = subprocess.run(
            [
                "kubectl",
                "--context",
                self.context,
                "apply",
                "--dry-run=server",
                "-n",
                NAMESPACE,
                "-f",
                "-",
            ],
            input=json.dumps(doc),
            capture_output=True,
            text=True,
        )
        return proc.returncode == 0, proc.stderr + proc.stdout

    # ---- helm ------------------------------------------------------------

    def helm(self, *args: str) -> str:
        proc = subprocess.run(
            ["helm", "--kube-context", self.context, *args], capture_output=True, text=True
        )
        if proc.returncode != 0:
            raise RuntimeError(f"helm {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout

    def install_operator(
        self,
        chart: Path,
        image: str,
        tag: str,
        *,
        replicas: int = 1,
        extra_env: dict[str, str] | None = None,
        api_key_secret: str | None = None,
        config: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
        release_policy: dict[str, Any] | None = None,
        values: dict[str, Any] | None = None,
    ) -> None:
        """helm upgrade --install, replacing CRDs first like Flux CreateReplace.

        Without ``api_key_secret`` the operator talks to the in-cluster fake
        with a dummy key. With it, VAST_URL is left unset, so the operator
        reaches the real Vast.ai API with the key from that Secret.
        """
        self.apply_files(*sorted((chart / "crds").glob("*.yaml")), server_side=True)
        extra_values = values or {}
        env = dict(extra_env or {})
        if api_key_secret is None:
            env.setdefault("VAST_URL", f"http://fakevast.{NAMESPACE}.svc:8080")
            env.setdefault("VAST_TEMPLATE_VERIFY_INTERVAL", "5")
        values = {
            "replicaCount": replicas,
            "image": {"repository": image, "tag": tag, "pullPolicy": "Never"},
            "createNamespace": False,
            "config": {
                "syncIntervalSeconds": 4,
                "healthProbeIntervalSeconds": 3,
                "orderRefreshSeconds": 8,
                "templateMode": "manage",  # most scenarios use VastTemplates
                **(config or {}),
            },
            "vastApiKey": (
                {"create": False, "existingSecret": api_key_secret}
                if api_key_secret
                else {"create": True, "value": "fake-e2e-key"}
            ),
            "extraEnv": [{"name": k, "value": v} for k, v in env.items()],
            **({"metrics": metrics} if metrics else {}),
            **({"releasePolicy": release_policy} if release_policy else {}),
            **extra_values,
        }
        path = Path(os.environ.get("TMPDIR", "/tmp")) / "vastop-e2e-values.json"
        path.write_text(json.dumps(values))
        self.helm(
            "upgrade",
            "--install",
            RELEASE,
            str(chart),
            "-n",
            SYSTEM_NS,
            "--create-namespace",
            "-f",
            str(path),
            "--wait",
            "--timeout",
            "180s",
        )

    def operator_logs(self, tail: int = 200) -> str:
        return self.kubectl(
            "logs",
            "-n",
            SYSTEM_NS,
            "-l",
            "app.kubernetes.io/instance=" + RELEASE,
            f"--tail={tail}",
            "--all-containers",
            "--prefix",
            check=False,
        )

    # ---- fakevast --------------------------------------------------------

    def deploy_fake(self) -> None:
        self.kubectl("create", "namespace", NAMESPACE, check=False)
        labels = {"app": "fakevast"}
        deployment = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "fakevast"},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": labels},
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "containers": [
                            {
                                "name": "fakevast",
                                "image": "vastop-fakevast:e2e",
                                "imagePullPolicy": "Never",
                                "args": ["--port", "8080", "--public-ip", "$(POD_IP)"],
                                "env": [
                                    {
                                        "name": "POD_IP",
                                        "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}},
                                    }
                                ],
                                "ports": [{"containerPort": 8080}],
                                "readinessProbe": {
                                    "httpGet": {"path": "/_admin/state/", "port": 8080},
                                    "periodSeconds": 2,
                                },
                            }
                        ],
                    },
                },
            },
        }
        service = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "fakevast"},
            "spec": {"selector": labels, "ports": [{"port": 8080, "targetPort": 8080}]},
        }
        self.apply(deployment, service)
        self.kubectl("rollout", "status", "-n", NAMESPACE, "deploy/fakevast", "--timeout=120s")

    @contextlib.contextmanager
    def fake_admin(self) -> Iterator[FakeAdmin]:
        with self.port_forward("svc/fakevast", 8080) as base:
            admin = FakeAdmin(base)
            wait_until(admin.ping, timeout=30, what="fakevast port-forward")
            yield admin

    @contextlib.contextmanager
    def port_forward(
        self, target: str, port: int, namespace: str = NAMESPACE
    ) -> Iterator[str]:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            local = s.getsockname()[1]
        proc = subprocess.Popen(
            [
                "kubectl",
                "--context",
                self.context,
                "port-forward",
                "-n",
                namespace,
                target,
                f"{local}:{port}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            yield f"http://127.0.0.1:{local}"
        finally:
            proc.terminate()
            proc.wait(timeout=10)


class FakeAdmin:
    def __init__(self, base: str) -> None:
        self.base = base

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            # Outside /_admin/ the fake asks for some key, like Vast.ai.
            headers={"Content-Type": "application/json", "Authorization": "Bearer test"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read() or b"null")

    def ping(self) -> bool:
        try:
            self._call("GET", "/_admin/state/")
            return True
        except OSError:
            return False

    def reset(self) -> None:
        self._call("POST", "/_admin/reset/")

    def state(self) -> dict[str, Any]:
        return self._call("GET", "/_admin/state/")

    def add_offers(self, *offers: dict[str, Any]) -> None:
        self._call("POST", "/_admin/offers/", list(offers))

    def remove_offer(self, offer_id: int) -> None:
        self._call("DELETE", f"/_admin/offers/{offer_id}/")

    def patch_instance(self, iid: int, **changes: Any) -> None:
        self._call("POST", f"/_admin/instances/{iid}/", changes)

    def kill_instance(self, iid: int) -> None:
        self._call("DELETE", f"/_admin/instances/{iid}/")

    def faults(self, **faults: Any) -> None:
        self._call("POST", "/_admin/faults/", faults)

    def set_account(self, **fields: Any) -> None:
        self._call("POST", "/_admin/account/", fields)

    def instances(self) -> list[dict[str, Any]]:
        return self.state()["instances"]

    def creates(self) -> list[dict[str, Any]]:
        return [
            c
            for c in self.state()["calls"]
            if c["method"] == "PUT" and c["path"].startswith("/api/v0/asks/")
        ]

    def destroys(self) -> list[dict[str, Any]]:
        return [
            c
            for c in self.state()["calls"]
            if c["method"] == "DELETE" and c["path"].startswith("/api/v0/instances/")
        ]


def wait_until(
    fn: Callable[[], Any], timeout: float = 90, interval: float = 1.0, what: str = "condition"
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {what} (last={last!r})")


# ---- manifests -------------------------------------------------------------


def template_cr(
    name: str, image: str = "registry.example/worker:v1", **spec: Any
) -> dict[str, Any]:
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "VastTemplate",
        "metadata": {"name": name},
        "spec": {
            "image": image,
            "diskGB": 20,
            "runtype": "args",
            "onstart": "sleep infinity",
            **spec,
        },
    }


def order_cr(name: str, **spec: Any) -> dict[str, Any]:
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "VastOrder",
        "metadata": {"name": name},
        "spec": {
            "gpu": {"names": ["RTX_4090"]},
            "price": {"maxPerHour": 1.0},
            "verifiedOnly": False,
            **spec,
        },
    }


def instance_cr(name: str, template: str, order: str, **spec: Any) -> dict[str, Any]:
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "VastInstance",
        "metadata": {"name": name},
        "spec": {"templateRef": {"name": template}, "orderRef": {"name": order}, **spec},
    }


HEALTH_CHECK = {
    "port": 8080,
    "path": "/healthz",
    "initialDelaySeconds": 0,
    "intervalSeconds": 5,
    "failureThreshold": 2,
    "timeoutSeconds": 2,
}

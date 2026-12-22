"""P02 on kind + fakevast with a real cert-manager and the policies of P01.

The cluster needs cert-manager, approver-policy, the namespace ``vast-enrollment``,
the ServiceAccount ``enrollment``, the Issuer ``gpu-worker`` and a
CertificateRequestPolicy of the same name; the trust domain is read from it.

The test plays the agent inside a rental: it takes the one-time token from the
env that the operator sent to Vast.ai and talks to the service over TLS. Skipped
when the cluster has no ``gpu-worker`` issuer.
"""

from __future__ import annotations

import base64
import dataclasses
import http.client
import json
import ssl
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from cryptography import x509

from tests.pki import PEM, Ca, Key, make_csr, new_key, write_key, write_server_certificate

from .harness import (
    CHART,
    HEALTH_CHECK,
    NAMESPACE,
    SYSTEM_NS,
    Cluster,
    FakeAdmin,
    instance_cr,
    order_cr,
    wait_until,
)

PKI_NS = "vast-enrollment"
REPOSITORY = "registry.example/worker"
IMAGE = f"{REPOSITORY}:v1@sha256:{'a' * 64}"
URL = "https://enroll.example.com"
OPERATOR = f"system:serviceaccount:{SYSTEM_NS}:vastop-vastai-operator"
SERVICE = f"system:serviceaccount:{PKI_NS}:enrollment"
DEPLOYMENT = "vastop-vastai-operator-enrollment"


@dataclasses.dataclass
class Agent:
    """The program in a rental that keeps its certificate."""

    folder: Path
    base: str
    launch_id: str
    token: str
    key: Key = dataclasses.field(default_factory=new_key)
    certificate: str = ""

    def post(self, path: str, **body: str) -> tuple[int, dict[str, Any]]:
        context = ssl.create_default_context(cafile=str(self.folder / "server-ca.crt"))
        if path == "/v1/renew":
            write_key(self.folder / "client.key", self.key)
            (self.folder / "client.crt").write_text(self.certificate)
            context.load_cert_chain(self.folder / "client.crt", self.folder / "client.key")
        port = urlsplit(self.base).port or 0
        connection = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=15)
        try:
            connection.request("POST", path, json.dumps({"launchId": self.launch_id, **body}))
            answer = connection.getresponse()
            return answer.status, json.loads(answer.read())
        finally:
            connection.close()

    def until_final(self, path: str, **body: str) -> tuple[int, dict[str, Any]]:
        """Repeats the same request as long as the service asks for that."""
        last: list[tuple[int, dict[str, Any]]] = []

        def _done() -> bool:
            try:
                last[:] = [self.post(path, **body)]
            except OSError:  # the port-forward or a pod is not up yet
                return False
            return last[0][0] not in (202, 503)

        wait_until(_done, timeout=90, what=f"a final answer from {path}")
        return last[0]

    def identity(self) -> str:
        code, answer = self.until_final("/v1/identity", token=self.token)
        assert code == 200, answer
        return str(answer["identity"])

    def enroll(self) -> x509.Certificate:
        csr = make_csr(x509.UniformResourceIdentifier(self.identity()), key=self.key)
        code, answer = self.until_final("/v1/enroll", token=self.token, csr=csr)
        assert code == 200, answer
        self.certificate = answer["certificate"]
        return x509.load_pem_x509_certificate(self.certificate.encode())

    def renew(self) -> tuple[int, dict[str, Any]]:
        key = new_key()
        old = x509.load_pem_x509_certificate(self.certificate.encode())
        code, answer = self.until_final("/v1/renew", csr=make_csr(*_names(old), key=key))
        if code == 200:
            self.key, self.certificate = key, answer["certificate"]
        return code, answer


def _names(cert: x509.Certificate) -> list[x509.GeneralName]:
    return list(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value)


def _domain(cluster: Cluster) -> str:
    allowed = cluster.kubectl("get", "certificaterequestpolicy", "gpu-worker",
                              "-o", "jsonpath={.spec.allowed.uris.values[0]}")
    return str(urlsplit(allowed).hostname)


def _worker_ca(cluster: Cluster) -> str:
    """The public CA certificate, from its request and not from the Secret."""
    found = json.loads(cluster.kubectl("get", "certificaterequest", "-n", PKI_NS, "-o", "json"))
    for item in found["items"]:
        issued = item.get("status", {}).get("certificate")
        if item["metadata"]["name"].startswith("gpu-worker-ca-") and issued:
            return base64.b64decode(issued).decode()
    raise AssertionError("the gpu-worker CA has no certificate")


def _launch(fake: FakeAdmin, rental: int) -> dict[str, str]:
    """The env that this rental was created with."""
    label = next(i["label"] for i in fake.instances() if i["id"] == rental)
    for call in fake.creates():
        if call["body"].get("label") == label:
            env: dict[str, str] = call["body"]["env"]
            return env
    raise AssertionError(f"no create call for rental {rental}")


def _record(cluster: Cluster, launch_id: str) -> dict[str, Any]:
    return cluster.get("vastenrollments", launch_id, PKI_NS) or {}


def _publish(fake: FakeAdmin, version: str) -> None:
    fake._call("POST", "/api/v0/template/", {
        "name": f"media-v{version}", "image": IMAGE, "env": f"-e RELEASE={version}",
        "onstart": "sleep infinity", "runtype": "ssh", "use_ssh": True,
        "recommended_disk_space": 20.0, "private": True, "extra_filters": {},
        "docker_login_repo": None,
    })


def _can(cluster: Cluster, who: str, verb: str, what: str, *extra: str) -> bool:
    answer = cluster.kubectl(
        "auth", "can-i", verb, what, "-n", PKI_NS, "--as", who, *extra, check=False
    )
    return answer.strip().endswith("yes")


def prepare_pki(cluster: Cluster, folder: Path) -> dict[str, Any]:
    """The service's TLS files and the worker CA; returns the chart values."""
    if not cluster.kubectl(
        "get", "issuers.cert-manager.io", "gpu-worker", "-n", PKI_NS, "-o", "name", check=False
    ).strip().startswith("issuer"):
        pytest.skip("no gpu-worker issuer: see the head of this file")
    server_ca = Ca("server-ca")
    write_server_certificate(folder, server_ca)
    (folder / "server-ca.crt").write_bytes(server_ca.cert.public_bytes(PEM))
    cluster.apply(
        {"apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/tls",
         "metadata": {"name": "enrollment-tls"},
         "stringData": {n: (folder / n).read_text() for n in ("tls.crt", "tls.key")}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "gpu-worker-trust"},
         "data": {"ca.crt": _worker_ca(cluster)}},
        namespace=PKI_NS,
    )
    return {
        "rbac": {"secretNamespaces": [NAMESPACE]},
        "enrollment": {
            "enabled": True, "url": URL, "trustDomain": _domain(cluster),
            "tlsSecretName": "enrollment-tls",
        },
    }


def restart_service(cluster: Cluster) -> None:
    """A changed server certificate from an earlier run needs a fresh pod."""
    cluster.kubectl("rollout", "restart", f"deploy/{DEPLOYMENT}", "-n", PKI_NS)
    cluster.kubectl("rollout", "status", f"deploy/{DEPLOYMENT}", "-n", PKI_NS, "--timeout=120s")


@pytest.fixture(scope="module")
def pki(cluster: Cluster, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    folder = tmp_path_factory.mktemp("pki")
    values = prepare_pki(cluster, folder)
    cluster.install_operator(
        CHART, "vastop", "e2e",
        release_policy={
            "creatorIds": {"default": 1},
            "roles": {"media": {"images": [REPOSITORY], "enrollment": True}},
        },
        values=values,
    )
    restart_service(cluster)
    yield folder
    cluster.kubectl("delete", "vastenrollments.vast.ai", "--all", "-n", PKI_NS, check=False)


def test_worker_certificates(cluster: Cluster, fake: FakeAdmin, pki: Path) -> None:
    for version in ("0.0.1", "0.0.2"):
        _publish(fake, version)
    worker = instance_cr("gpu", "unused", "offers", healthCheck=HEALTH_CHECK,
                         updateStrategy={"type": "BlueGreen"})
    worker["spec"]["templateRef"] = {"name": "media", "version": "0.0.1"}
    cluster.apply(order_cr("offers"), worker)
    identities = f"spiffe://{_domain(cluster)}/worker"
    first = _serving(cluster, "0.0.1")
    env = _launch(fake, first)
    launch_id = env["VASTOP_LAUNCH_ID"]
    assert env["VASTOP_ENROLLMENT_URL"] == URL
    token = env["VASTOP_ENROLLMENT_TOKEN"]
    assert token not in json.dumps(_record(cluster, launch_id))

    with cluster.port_forward(f"svc/{DEPLOYMENT}", 443, PKI_NS) as base:
        agent = Agent(pki, base, launch_id, token)
        # The operator confirmed the rental, cert-manager signed, approver-policy approved.
        certificate = agent.enroll()
        assert [n.value for n in _names(certificate)] == [f"{identities}/{first}/1"]
        certificate.verify_directly_issued_by(
            x509.load_pem_x509_certificate(_worker_ca(cluster).encode()))

        thief = Agent(pki, base, launch_id, token)
        code, _ = thief.until_final("/v1/enroll", token=token, csr=make_csr(
            *_names(certificate), key=thief.key))
        assert code == 409  # the token is spent on the CSR of the agent

        assert agent.renew()[0] == 200
        renewed = x509.load_pem_x509_certificate(agent.certificate.encode())
        assert renewed.serial_number != certificate.serial_number
        assert _record(cluster, launch_id)["status"]["certificate"]["notAfter"]

        _check_api_rules(cluster, launch_id)

        # Another release: a new rental with its own identity; the old one is revoked.
        cluster.patch_spec("vastinstances", "gpu", {"templateRef": {"version": "0.0.2"}})
        second = _serving(cluster, "0.0.2")
        assert second != first
        wait_until(lambda: first not in [i["id"] for i in fake.instances()], what="first is gone")
        assert _record(cluster, launch_id)["spec"]["revokedAt"]
        assert agent.renew()[0] == 403

        env = _launch(fake, second)
        newer = Agent(pki, base, env["VASTOP_LAUNCH_ID"], env["VASTOP_ENROLLMENT_TOKEN"])
        assert [n.value for n in _names(newer.enroll())] == [
            f"{identities}/{second}/2"]

        cluster.delete("vastinstances", "gpu")
        assert not _record(cluster, newer.launch_id)
        assert newer.renew()[0] == 401

    logs = cluster.operator_logs(1000) + cluster.kubectl(
        "logs", "-n", PKI_NS, f"deploy/{DEPLOYMENT}", "--all-pods=true", "--tail=1000")
    assert token not in logs
    assert newer.token not in logs


def _serving(cluster: Cluster, version: str) -> int:
    status = wait_until(
        lambda: (s := cluster.status("vastinstances", "gpu")).get("templateBinding", {})
        .get("version") == version and s.get("workerHealthy") and s,
        timeout=180, what=f"gpu serves {version}",
    )
    return int(status["instanceId"])


def _check_api_rules(cluster: Cluster, launch_id: str) -> None:
    """What only a real API server can say: immutable fields and RBAC."""
    for change in ({"rentalId": 1}, {"rentalId": None}, {"generation": 9},
                   {"tokenDigest": "sha256:" + "0" * 64}):
        before = _record(cluster, launch_id)["spec"]
        cluster.kubectl("patch", "vastenrollments.vast.ai", launch_id, "-n", PKI_NS,
                        "--type=merge", "-p", json.dumps({"spec": change}), check=False)
        assert _record(cluster, launch_id)["spec"] == before, change

    assert _can(cluster, OPERATOR, "create", "vastenrollments.vast.ai")
    assert not _can(cluster, OPERATOR, "get", "secrets")
    assert not _can(cluster, OPERATOR, "patch", "vastenrollments.vast.ai", "--subresource=status")
    assert not _can(cluster, OPERATOR, "create", "certificaterequests.cert-manager.io")
    assert _can(cluster, SERVICE, "patch", "vastenrollments.vast.ai", "--subresource=status")
    assert not _can(cluster, SERVICE, "patch", "vastenrollments.vast.ai")
    assert not _can(cluster, SERVICE, "list", "vastenrollments.vast.ai")
    assert not _can(cluster, SERVICE, "get", "secrets")

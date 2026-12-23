"""The token broker over real HTTPS, against a fake Cloudflare over real HTTP."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import http.client
import json
import logging
import ssl
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from kubernetes.client import ApiException

from tests.fakecloudflare import SECRET, TOKEN, FakeCloudflare, connector_token
from tests.pki import (
    DOMAIN,
    ENROLLMENTS,
    PEM,
    Ca,
    PkiK8s,
    new_key,
    now,
    uri,
    write_key,
    write_server_certificate,
)
from vastai_operator.cloudflare import broker as module
from vastai_operator.cloudflare.api import CloudflareApi
from vastai_operator.cloudflare.broker import LAUNCHES, Broker, BrokerHandler, read_only
from vastai_operator.cloudflare.routes import PLURAL, tunnel_spec
from vastai_operator.config import CONFIG
from vastai_operator.enrollment_service import Files, Server

WORKER, RENTAL = "0a1b2c3d4e5f", 4711
PAST = "2026-01-01T00:00:00+00:00"
PATH = "/v1/connector/start"
NAMESPACES = {ENROLLMENTS: "vast-enrollment", LAUNCHES: "vast-enrollment", PLURAL: "prod"}
Reply = tuple[int, dict[str, Any], dict[str, str]]


class Registry(PkiK8s):
    """Counts calls, checks namespaces and can break one kind of object."""

    broken = ""
    after_create: Callable[[], None] = staticmethod(lambda: None)

    def _enter(self, plural: str) -> None:
        if plural == self.broken:
            raise ApiException(status=500, reason=SECRET)

    def get_namespaced_custom_object(self, **kw: Any) -> dict[str, Any]:
        assert kw["namespace"] == NAMESPACES[kw["plural"]]
        assert kw["_request_timeout"]
        return super().get_namespaced_custom_object(**kw)

    def create_namespaced_custom_object(self, **kw: Any) -> dict[str, Any]:
        assert kw["namespace"] == NAMESPACES[kw["plural"]]
        kw["body"]["metadata"]["creationTimestamp"] = now().isoformat()
        with self.lock:
            made = super().create_namespaced_custom_object(**kw)
            self.after_create()
            return made


class Place:
    """A registry, a Cloudflare and as many broker replicas as a test wants."""

    def __init__(self, folder: Path, cloudflare: FakeCloudflare, base_url: str) -> None:
        self.folder, self.cf, self.base_url = folder, cloudflare, base_url
        self.k8s, server_ca = Registry(Ca()), Ca("server-ca")
        write_server_certificate(folder, server_ca)
        (folder / "ca.crt").write_bytes(self.k8s.ca.pem)
        (folder / "server-ca.crt").write_bytes(server_ca.cert.public_bytes(PEM))
        self.now = 1000.0
        self.servers: list[Server] = []
        self.replica()

    def replica(self) -> Server:
        files = Files(*(self.folder / name for name in ("tls.crt", "tls.key", "ca.crt")))
        cloudflare = CloudflareApi(TOKEN, self.base_url, read_only, timeout=0.5)
        settings = dataclasses.replace(CONFIG, enrollment_trust_domain=DOMAIN)
        rules = Broker(self.k8s, cloudflare, settings, clock=lambda: self.now)
        server = Server(("127.0.0.1", 0), rules, files, BrokerHandler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.servers.append(server)
        return server

    def stop(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()
        self.servers = []

    def rental(self, name: str = WORKER, rental: int = RENTAL, **spec: Any) -> dict[str, Any]:
        """A launch record, and its tunnel as the controller leaves it; the tunnel."""
        route = str(uuid.uuid4())
        record = self.k8s.add(ENROLLMENTS, name, spec={
            "instance": {"namespace": "prod", "name": "gpu", "uid": "uid-gpu"},
            "generation": 1, "role": "media", "rentalId": rental,
            "route": {"id": route, "hostname": f"gpu-{route}.example.com"}, **spec,
        })
        tunnel = self.cf.add_tunnel(f"gpu-{route}")
        return self.k8s.add(PLURAL, name, spec=tunnel_spec(record), status={
            "phase": "Provisioned", "accountId": "a" * 32, "tunnelId": tunnel["id"],
        })

    def certificate(self, *names: x509.GeneralName, **options: Any) -> Path:
        """Certificate and key in one file."""
        key = new_key()
        cert = self.k8s.ca.sign(key.public_key(), *(names or [uri(RENTAL)]), **options)
        path = self.folder / f"{uuid.uuid4()}.pem"
        write_key(path, key)
        path.write_bytes(path.read_bytes() + cert.public_bytes(PEM))
        self.latest(cert, names[0] if names else uri(RENTAL))
        return path

    def latest(self, cert: x509.Certificate, name: x509.GeneralName) -> None:
        """What the enrollment service stores with the certificate that it has issued."""
        for (plural, _), obj in self.k8s.objects.items():
            if plural == ENROLLMENTS and f"/worker/{obj['spec']['rentalId']}/" in str(name.value):
                der = cert.public_bytes(serialization.Encoding.DER)
                obj["status"] = {"certificate": {"sha256": hashlib.sha256(der).hexdigest()}}

    def connect(self, client: Path | None, server: Server | None = None) -> Any:
        context = ssl.create_default_context(cafile=str(self.folder / "server-ca.crt"))
        if client:
            context.load_cert_chain(client)
        port = (server or self.servers[0]).server_address[1]
        return http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=10)

    def post(self, client: Path | None, body: Any, server: Server | None = None) -> Reply:
        connection = self.connect(client, server)
        try:
            connection.request("POST", PATH, json.dumps(body))
            answer = connection.getresponse()
            text = answer.read().decode()
            if answer.status != 200:
                self.assert_no_secret(f"{text} {answer.headers}")
            return answer.status, json.loads(text), dict(answer.headers)
        finally:
            connection.close()

    def start(
        self, launch: str | None = None, *, worker: str = WORKER, client: Path | None = None,
        server: Server | None = None, **more: Any,
    ) -> Reply:
        """One call, long enough after the last one."""
        self.now += 60
        body = {"workerId": worker, "launchId": launch or str(uuid.uuid4()), **more}
        return self.post(client or self.certificate(), body, server)

    def assert_no_secret(self, seen: str) -> None:
        for secret in (SECRET, TOKEN, *(connector_token(t)[-40:] for t in self.cf.tunnels)):
            assert secret not in seen

    def launches(self) -> list[dict[str, Any]]:
        return [o for (plural, _), o in self.k8s.objects.items() if plural == LAUNCHES]

    def token_calls(self) -> int:
        return sum(call.endswith("/token") for call in self.cf.calls)


@pytest.fixture
def place(tmp_path: Path) -> Iterator[Place]:
    fake = FakeCloudflare()
    server = fake.serve()
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    running = Place(tmp_path, fake, f"http://127.0.0.1:{server.server_address[1]}")
    yield running
    running.stop()
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def _no_leaks(
    place: Place, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> Iterator[None]:
    """After every test: no token in a log of any level, on the console or in Kubernetes."""
    caplog.set_level(logging.DEBUG)
    yield
    out, err = capfd.readouterr()
    # In a teardown caplog.text is empty already; the records of the test are not.
    logs = "".join(f"{r.getMessage()} {vars(r)!r}\n" for r in caplog.get_records("call"))
    place.assert_no_secret(logs + out + err + repr(place.k8s.objects))


# ---------- the allowed way ----------


def test_gives_the_token_of_its_own_tunnel(place: Place) -> None:
    tunnel_id = place.rental()["status"]["tunnelId"]
    place.rental("ffffffffffff", 99)
    launch = str(uuid.uuid4())
    code, answer, headers = place.start(launch)
    assert (code, answer) == (200, {"tunnelId": tunnel_id, "token": connector_token(tunnel_id)})
    assert headers["Cache-Control"] == "no-store"
    (spent,) = place.launches()
    assert spent["metadata"]["name"] == f"{WORKER}-{launch}"
    assert spent["spec"] == {
        "launchId": launch, "rentalId": RENTAL, "generation": 1, "tunnelId": tunnel_id}
    (owner,) = spent["metadata"]["ownerReferences"]
    assert (owner["kind"], owner["name"], owner["uid"]) == (
        "VastEnrollment", WORKER, f"uid-{WORKER}")


def test_token_is_never_cached(place: Place) -> None:
    tunnel_id = place.rental()["status"]["tunnelId"]
    old = place.start()[1]["token"]
    rotated = connector_token(tunnel_id, f"{SECRET}-2")
    place.cf.tunnels[tunnel_id]["token"] = rotated
    assert place.start()[1]["token"] == rotated != old
    assert place.token_calls() == 2


@pytest.mark.parametrize("phase", ["Provisioned", "Connected"])
def test_does_not_wait_for_a_connector(place: Place, phase: str) -> None:
    place.rental()["status"]["phase"] = phase
    assert place.start()[0] == 200


@pytest.mark.parametrize("phase", ["Pending", "Failed", None])
def test_tunnel_is_not_ready(place: Place, phase: str | None) -> None:
    launch, tunnel = str(uuid.uuid4()), place.rental()
    tunnel["status"]["phase"] = phase
    code, _, headers = place.start(launch)
    assert (code, headers["Retry-After"]) == (202, "5")
    assert not place.launches()
    assert not place.token_calls()
    tunnel["status"]["phase"] = "Provisioned"
    assert place.start(launch)[0] == 200


def test_tunnel_object_does_not_exist_yet(place: Place) -> None:
    place.rental()
    del place.k8s.objects[(PLURAL, WORKER)]
    assert place.start()[0] == 202


# ---------- a launch ID works once ----------


def test_repeated_launch_id(place: Place) -> None:
    place.rental()
    launch = str(uuid.uuid4())
    assert place.start(launch)[0] == 200
    code, answer, _ = place.start(launch)
    assert code == 409
    assert "token" not in answer
    assert place.token_calls() == 1, "a spent ID costs no call to Cloudflare"
    place.stop()
    place.replica()
    assert place.start(launch)[0] == 409, "a restart forgets nothing"
    assert place.start()[0] == 200, "a restart of cloudflared uses a new ID"


def test_replicas_race_for_one_launch_id(place: Place) -> None:
    place.rental()
    place.replica()
    body = {"workerId": WORKER, "launchId": str(uuid.uuid4())}
    client = place.certificate()
    # Both have read the token before either of them creates the launch.
    barrier, real = threading.Barrier(2), place.k8s.create_namespaced_custom_object

    def together(**kw: Any) -> dict[str, Any]:
        barrier.wait(5)
        return real(**kw)

    place.k8s.create_namespaced_custom_object = together  # type: ignore[method-assign]
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda s: place.post(client, body, s), place.servers))
    assert sorted(code for code, _, _ in replies) == [200, 409]
    assert sum("token" in answer for _, answer, _ in replies) == 1
    assert len(place.launches()) == 1


def test_lost_answer_needs_a_new_launch_id(place: Place) -> None:
    place.rental()
    body = {"workerId": WORKER, "launchId": str(uuid.uuid4())}
    done = threading.Event()
    place.k8s.after_create = done.set  # type: ignore[method-assign]
    connection = place.connect(place.certificate())
    connection.request("POST", PATH, json.dumps(body))
    assert done.wait(5)
    connection.close()  # the answer is never read
    assert place.start(body["launchId"])[0] == 409
    assert place.start()[0] == 200


# ---------- who may ask ----------


def test_needs_a_client_certificate(place: Place) -> None:
    place.rental()
    body = {"workerId": WORKER, "launchId": str(uuid.uuid4())}
    assert place.post(None, body)[0] == 401


def test_foreign_ca_fails_the_handshake(place: Place) -> None:
    place.rental()
    key, path = new_key(), place.folder / "foreign.pem"
    write_key(path, key)
    foreign = Ca().sign(key.public_key(), uri(RENTAL)).public_bytes(PEM)
    path.write_bytes(path.read_bytes() + foreign)
    with pytest.raises((ssl.SSLError, ConnectionError, http.client.HTTPException)):
        place.start(client=path)


def test_expired_certificate_of_a_resumed_session(place: Place) -> None:
    """TLS does not look at the dates again when it resumes a session."""
    start = now() - dt.timedelta(hours=25)
    cert = place.k8s.ca.sign(new_key().public_key(), uri(RENTAL), start=start)
    place.rental()
    with pytest.raises(module.Answer) as refused:
        place.servers[0].service.start(
            cert.public_bytes(serialization.Encoding.DER), WORKER, "x")
    assert refused.value.code == 401


@pytest.mark.parametrize("names", [
    [x509.UniformResourceIdentifier(f"spiffe://other.example/worker/{RENTAL}/1")],
    [x509.UniformResourceIdentifier(f"spiffe://{DOMAIN}/worker/{RENTAL}/1/x")],
    [x509.UniformResourceIdentifier(f"spiffe://{DOMAIN}/gateway/{RENTAL}/1")],
    [x509.DNSName("worker.example.com")],
    [uri(RENTAL), uri(99)],
], ids=["domain", "suffix", "role", "dns", "two"])
def test_certificate_of_something_else(place: Place, names: list[x509.GeneralName]) -> None:
    place.rental()
    assert place.start(client=place.certificate(*names))[0] == 403
    assert not place.token_calls()


def test_certificate_without_names(place: Place) -> None:
    key = new_key()
    ca = place.k8s.ca
    cert = (
        x509.CertificateBuilder().subject_name(x509.Name([])).issuer_name(ca.cert.subject)
        .public_key(key.public_key()).serial_number(1)
        .not_valid_before(now()).not_valid_after(now() + dt.timedelta(hours=1))
        .sign(ca.key, hashes.SHA256())
    )
    with pytest.raises(module.Answer) as refused:
        place.servers[0].service.start(
            cert.public_bytes(serialization.Encoding.DER), WORKER, "x")
    assert refused.value.code == 403


def test_another_rentals_tunnel(place: Place) -> None:
    place.rental()
    other = place.rental("ffffffffffff", 99)["status"]["tunnelId"]
    assert place.start(worker="ffffffffffff")[0] == 403
    # The request cannot name a tunnel; what it says about one is ignored.
    code, answer, _ = place.start(tunnelId=other, accountId="b" * 32)
    assert code == 200
    assert answer["tunnelId"] != other
    assert not [call for call in place.cf.calls if other in call]


def test_superseded_certificate(place: Place) -> None:
    place.rental()
    old, new = place.certificate(), place.certificate()
    assert place.start(client=old)[0] == 401
    assert not place.cf.calls
    assert place.start(client=new)[0] == 200


def test_certificate_whose_renewal_may_be_lost(place: Place) -> None:
    """The worker has only the old one until it gets the answer to its renewal."""
    place.rental()
    old = place.certificate()
    status = place.k8s.objects[(ENROLLMENTS, WORKER)]["status"]
    credential = status["certificate"]["sha256"]
    place.certificate()
    place.k8s.objects[(ENROLLMENTS, WORKER)]["status"]["request"] = {"credential": credential}
    assert place.start(client=old)[0] == 200


def test_status_points_to_another_rentals_tunnel(place: Place) -> None:
    """Whoever may write the namespace of the workload can change that status."""
    tunnel = place.rental()
    other = place.rental("ffffffffffff", 99)["status"]["tunnelId"]
    tunnel["status"]["tunnelId"] = other
    code, answer, _ = place.start()
    assert (code, list(answer)) == (403, ["message"])
    assert not place.token_calls()
    assert not place.launches()


def test_tunnel_was_deleted_at_cloudflare(place: Place) -> None:
    tunnel = place.rental()
    place.cf.tunnels[tunnel["status"]["tunnelId"]]["deleted_at"] = PAST
    assert place.start()[0] == 403
    assert not place.token_calls()


def test_stale_generation(place: Place) -> None:
    place.rental(generation=2)
    assert place.start(client=place.certificate(uri(RENTAL, 1)))[0] == 403
    assert place.start(client=place.certificate(uri(RENTAL, 2)))[0] == 200


@pytest.mark.parametrize("change", [
    {"revokedAt": PAST}, {"rentalId": None}, {"route": None},
], ids=["revoked", "not confirmed", "no route"])
def test_rental_is_not_active(place: Place, change: dict[str, Any]) -> None:
    place.rental()
    place.k8s.objects[(ENROLLMENTS, WORKER)]["spec"].update(change)
    assert place.start()[0] == 403
    assert not place.token_calls()


@pytest.mark.parametrize("plural", [ENROLLMENTS, PLURAL])
def test_object_that_is_being_deleted(place: Place, plural: str) -> None:
    place.rental()
    place.k8s.objects[(plural, WORKER)]["metadata"]["deletionTimestamp"] = PAST
    assert place.start()[0] == 403
    assert not place.token_calls()


def test_tunnel_is_being_removed(place: Place) -> None:
    place.rental()["status"]["phase"] = "Revoking"
    assert place.start()[0] == 403


@pytest.mark.parametrize("change", [
    {"instance": {"name": "gpu", "uid": "other"}}, {"rentalId": 99}, {"generation": 2},
    {"route": {"id": "x", "hostname": "www.example.com"}},
], ids=["instance", "rental", "generation", "route"])
def test_tunnel_object_made_by_hand(place: Place, change: dict[str, Any]) -> None:
    place.rental()["spec"].update(change)
    assert place.start()[0] == 403
    assert not place.token_calls()


@pytest.mark.parametrize("status", [
    {"tunnelId": "../../../zones"}, {"accountId": "a/b"}, {"tunnelId": None},
])
def test_unusable_status_never_reaches_cloudflare(place: Place, status: dict[str, Any]) -> None:
    place.rental()["status"].update(status)
    assert place.start()[0] == 503
    assert not place.cf.calls


@pytest.mark.parametrize("worker", ["../secrets", "0A1B2C3D4E5F", "0a1b2c3d4e5f\n", ""])
def test_worker_id_is_checked_before_it_is_used(place: Place, worker: str) -> None:
    place.k8s.broken = ENROLLMENTS  # a read would answer 503
    assert place.start(worker=worker)[0] == 403


@pytest.mark.parametrize("launch", ["x", str(uuid.uuid4()).upper(), f"{uuid.uuid4()}\n"])
def test_launch_id_must_be_a_uuid(place: Place, launch: str) -> None:
    place.rental()
    assert place.start(launch)[0] == 400


# ---------- given up while Cloudflare answers ----------


def _revoke(place: Place) -> None:
    place.k8s.objects[(ENROLLMENTS, WORKER)]["spec"]["revokedAt"] = PAST


def _replace_tunnel(place: Place) -> None:
    place.k8s.objects[(PLURAL, WORKER)]["status"]["tunnelId"] = str(uuid.uuid4())


def _renew(place: Place) -> None:
    place.k8s.objects[(ENROLLMENTS, WORKER)]["status"]["certificate"]["sha256"] = "new"


@pytest.mark.parametrize(
    "change, code", [(_revoke, 403), (_replace_tunnel, 503), (_renew, 401)])
def test_change_during_the_call(
    place: Place, change: Callable[[Place], None], code: int
) -> None:
    place.rental()
    place.k8s.after_create = lambda: change(place)  # type: ignore[method-assign]
    status, answer, _ = place.start()
    assert status == code
    assert "token" not in answer


# ---------- failures ----------


@pytest.mark.parametrize("plural", [ENROLLMENTS, PLURAL, LAUNCHES])
def test_registry_is_down(place: Place, plural: str) -> None:
    place.rental()
    place.k8s.broken = plural
    code, answer, headers = place.start()
    assert (code, answer) == (503, {"message": "try again later"})
    assert headers["Retry-After"] == "15"


def test_launch_cannot_be_stored(place: Place) -> None:
    place.rental()

    def refuse(**_: Any) -> dict[str, Any]:
        raise ApiException(status=500)

    place.k8s.create_namespaced_custom_object = refuse  # type: ignore[method-assign]
    code, answer, _ = place.start()
    assert (code, answer) == (503, {"message": "try again later"})
    assert place.token_calls() == 1


@pytest.mark.parametrize("fault, code, retry", [
    ({"status": 403}, 502, "60"),
    ({"status": 404}, 502, "60"),
    ({"status": 500}, 502, "60"),
    ({"lost": True}, 502, "60"),
    ({"status": 429, "headers": {"Retry-After": "40"}}, 503, "41"),
    ({"delay": 1.0}, 504, "15"),
], ids=["403", "404", "500", "broken", "429", "timeout"])
def test_cloudflare_fails(place: Place, fault: dict[str, Any], code: int, retry: str) -> None:
    """The _no_leaks fixture reads the logs: every failing answer repeats the token."""
    place.rental()
    launch = str(uuid.uuid4())
    place.cf.fail("GET", "/token$", **fault)
    status, answer, headers = place.start(launch)
    assert (status, headers["Retry-After"], headers["Cache-Control"]) == (code, retry, "no-store")
    assert list(answer) == ["message"]
    assert not place.launches(), "a failure at Cloudflare does not spend the launch ID"
    place.stop()
    place.replica()
    assert place.start(launch)[0] == 200


def test_tunnel_cannot_be_checked(place: Place) -> None:
    place.rental()
    place.cf.fail("GET", "/cfd_tunnel/[^/]+$", status=403)
    assert place.start()[0] == 502
    assert not place.token_calls()


def test_rate_limit_of_cloudflare_stops_further_calls(place: Place) -> None:
    place.rental()
    place.cf.fail("GET", "/token$", status=429, headers={"Retry-After": "40"})
    assert [place.start()[0], place.start()[0]] == [503, 503]
    assert place.token_calls() == 1


@pytest.mark.parametrize("raw", [
    connector_token(str(uuid.uuid4())), SECRET, "", {"token": SECRET},
], ids=["another tunnel", "not base64", "empty", "object"])
def test_answer_is_not_the_token_of_this_tunnel(place: Place, raw: Any) -> None:
    tunnel_id = place.rental()["status"]["tunnelId"]
    place.cf.tunnels[tunnel_id]["token"] = raw or " "
    code, answer, _ = place.start()
    assert code == 502
    assert "token" not in answer
    assert not place.launches()


def test_token_is_not_in_a_repr(place: Place) -> None:
    tunnel_id = place.rental()["status"]["tunnelId"]
    cloudflare = CloudflareApi(TOKEN, place.base_url, read_only)
    token = cloudflare.connector_token("a" * 32, tunnel_id)
    assert token.value == connector_token(tunnel_id)
    assert token.value not in repr(token)


def test_broker_cannot_change_anything_at_cloudflare(place: Place) -> None:
    tunnel_id = place.rental()["status"]["tunnelId"]
    cloudflare = CloudflareApi(TOKEN, place.base_url, read_only)
    with pytest.raises(PermissionError):
        cloudflare.delete_tunnel("a" * 32, tunnel_id)
    assert not place.cf.calls


# ---------- limits ----------


def _age(place: Place, seconds: float) -> None:
    for launch in place.launches():
        made = now() - dt.timedelta(seconds=seconds)
        launch["metadata"]["creationTimestamp"] = made.isoformat()


def test_limits_per_rental(place: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "LIMITS", ((600, 2), (86400, 3)))
    place.rental()
    place.rental("ffffffffffff", 99)
    assert [place.start()[0] for _ in range(3)] == [200, 200, 429]
    assert 590 <= int(place.start()[2]["Retry-After"]) <= 601
    other = place.start(worker="ffffffffffff", client=place.certificate(uri(99)))
    assert other[0] == 200, "one rental does not use up the room of another"
    _age(place, 700)
    assert [place.start()[0] for _ in range(2)] == [200, 429]
    assert int(place.start()[2]["Retry-After"]) > 80000
    _age(place, 90000)
    assert place.start()[0] == 200


def test_replicas_cannot_exceed_the_limit(place: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "LIMITS", ((600, 1),))
    place.rental()

    def another_replica() -> None:
        first = place.launches()[0]
        twin = {**first["metadata"], "name": f"{WORKER}-other"}
        place.k8s.objects[(LAUNCHES, "other")] = {**first, "metadata": twin}

    place.k8s.after_create = another_replica  # type: ignore[method-assign]
    code, answer, _ = place.start()
    assert code == 429
    assert "token" not in answer


def test_calls_are_spaced_out(place: Place) -> None:
    """A call that Cloudflare failed leaves no launch, but still counts here."""
    place.rental()
    place.cf.fail("GET", "/token$", status=500)
    client = place.certificate()
    body = {"workerId": WORKER, "launchId": str(uuid.uuid4())}
    assert place.post(client, body)[0] == 502
    code, _, headers = place.post(client, body)
    assert (code, headers["Retry-After"]) == (429, "6")
    assert place.token_calls() == 1
    place.now += 5
    assert place.post(client, body)[0] == 200


# ---------- the process ----------


def test_other_paths(place: Place) -> None:
    for method, path, code in (("GET", "/healthz", 200), ("POST", "/v1/enroll", 404)):
        connection = place.connect(None)
        connection.request(method, path, "{}")
        assert connection.getresponse().status == code
        connection.close()


def test_main_serves_https(place: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[Any] = []

    class Recorded(Server):
        def serve_forever(self, poll_interval: float = 0.5) -> None:
            made.append((self.service, self.RequestHandlerClass))
            self.server_close()

    settings = dataclasses.replace(CONFIG, enrollment_trust_domain=DOMAIN)
    monkeypatch.setattr(module, "CONFIG", settings)
    monkeypatch.setattr(module, "Server", Recorded)
    monkeypatch.setattr(module.config, "load_incluster_config", lambda: None)
    files = Files(*(place.folder / name for name in ("tls.crt", "tls.key", "ca.crt")))
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="CLOUDFLARE_API_TOKEN"):
        module.main(files, 0)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", TOKEN)
    module.main(files, 0)
    ((service, handler),) = made
    assert isinstance(service, Broker)
    assert handler is BrokerHandler


def test_process_has_no_operator_handlers() -> None:
    code = "import sys, vastai_operator.cloudflare.broker; print(*sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "vastai_operator.cloudflare.broker" in out.stdout
    assert "vastai_operator.handlers" not in out.stdout

"""Certificate agent of test_real_vast_flow.py; runs inside the rental over SSH.

Reads the one-time token from the environment of the container, as a real agent
would, and prints only status codes and the certificate. Needs openssl.
The CA of the enrollment service comes in as CA_PEM, set above this file.
"""

import http.client
import json
import ssl
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path("/root/agent")
CONFIG = "[req]\ndistinguished_name=dn\nprompt=no\nreq_extensions=ext\n[dn]\n[ext]\nsubjectAltName=URI:"


def container_env():
    raw = Path("/proc/1/environ").read_bytes().split(b"\0")
    return dict(item.decode().split("=", 1) for item in raw if b"=" in item)


def post(url, path, body, client=None):
    context = ssl.create_default_context(cafile=str(HOME / "ca.pem"))
    if client:
        context.load_cert_chain(HOME / f"{client}.crt", HOME / f"{client}.key")
    for _ in range(30):
        connection = http.client.HTTPSConnection(url.hostname, url.port, context=context, timeout=20)
        connection.request("POST", path, json.dumps(body))
        answer = connection.getresponse()
        code, content = answer.status, json.loads(answer.read())
        connection.close()
        if code not in (202, 503):
            break
        time.sleep(2)
    return code, content


def csr(name, identity):
    (HOME / "csr.cnf").write_text(CONFIG + identity + "\n")
    subprocess.run(
        ["openssl", "req", "-new", "-sha256", "-nodes", "-newkey", "ec", "-pkeyopt",
         "ec_paramgen_curve:prime256v1", "-keyout", HOME / f"{name}.key",
         "-out", HOME / f"{name}.csr", "-config", HOME / "csr.cnf", "-subj", "/"],
        check=True, capture_output=True)
    return (HOME / f"{name}.csr").read_text()


def main():
    HOME.mkdir(mode=0o700, exist_ok=True)
    (HOME / "ca.pem").write_text(CA_PEM)  # noqa: F821
    env = container_env()
    url = urlsplit(env["VASTOP_ENROLLMENT_URL"])
    base = {"launchId": env["VASTOP_LAUNCH_ID"]}
    login = {**base, "token": env["VASTOP_ENROLLMENT_TOKEN"]}

    code, answer = post(url, "/v1/identity", login)
    report = {"identity_code": code, "identity": answer.get("identity")}
    code, answer = post(url, "/v1/enroll", {**login, "csr": csr("first", report["identity"])})
    (HOME / "first.crt").write_text(answer.get("certificate", ""))
    report |= {"enroll_code": code, "certificate": answer.get("certificate")}
    code, _ = post(url, "/v1/enroll", {**login, "csr": csr("thief", report["identity"])})
    report["reuse_code"] = code
    code, answer = post(
        url, "/v1/renew", {**base, "csr": csr("second", report["identity"])}, client="first")
    report |= {"renew_code": code, "renewed": answer.get("certificate")}
    print(json.dumps(report))


main()

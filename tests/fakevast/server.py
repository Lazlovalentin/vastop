"""In-memory fake of the Vast.ai REST API, for local integration tests.

It serves the routes the ``vastai`` SDK calls (point the SDK at it with the
``VAST_URL`` env var) plus an ``/_admin`` API that tests use to seed offers,
change instance state and inject faults. Every rented instance also gets its
own HTTP listener so the operator's health prober has a real worker to probe.

Stdlib only, so the same file runs in pytest and in a container.

Run:  python tests/fakevast/server.py --port 8080 --public-ip 127.0.0.1
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit


@dataclass
class Worker:
    """The per-instance HTTP endpoint the health prober reaches."""

    server: ThreadingHTTPServer
    port: int
    healthy: bool = True
    ready_after: float = 0.0  # epoch seconds; 503 until then


@dataclass
class Faults:
    """Failures the next calls should see. Counters decrement as they fire."""

    # create: answer with this HTTP status instead of renting.
    create_status: list[int] = field(default_factory=list)
    # create: rent the machine, then hold the response this many seconds
    # (longer than the client timeout = an ambiguous create).
    create_delay_seconds: float = 0.0
    create_delay_count: int = 0
    destroy_status: list[int] = field(default_factory=list)
    show_status: list[int] = field(default_factory=list)
    template_create_status: list[int] = field(default_factory=list)
    # template search: answer with this status; hold the answer; split it into
    # pages; return rows although name and creator_id do not match.
    template_search_status: list[int] = field(default_factory=list)
    template_search_delay_seconds: float = 0.0
    template_page_size: int = 0
    account_status: list[int] = field(default_factory=list)
    secrets_status: list[int] = field(default_factory=list)
    template_search_ignores_filters: bool = False
    retry_after: str | None = None  # header of every injected 429
    # new instances: seconds in "loading" before "running", and whether
    # their worker answers the health probe.
    boot_seconds: float = 2.0
    new_instance_healthy: bool = True


def _start_error(body: dict[str, Any], template: dict[str, Any] | None) -> str | None:
    """Reproduce Vast.ai's runtype=args behaviour seen live on 2026-12-21.

    The onstart string becomes the container entrypoint as a single argv
    element -- with or without an ``args`` list -- so docker tries to exec a
    file named after the whole command line.
    """
    runtype = body.get("runtype") or (template or {}).get("runtype")
    if runtype != "args":
        return None
    # onstart becomes the entrypoint even when args are sent; a null onstart
    # in the request clears the template's.
    onstart = body.get("onstart") if "onstart" in body else (template or {}).get("onstart")
    if not onstart or " " not in str(onstart).strip():
        return None
    return (
        "Error response from daemon: failed to create task for container: "
        f'exec: "{onstart}": stat {onstart}: no such file or directory: unknown\n'
        "Error: failed to start containers"
    )


class FakeVast:
    """State behind the HTTP handlers. All public methods take the lock."""

    def __init__(self, public_ip: str = "127.0.0.1", worker_bind: str = "0.0.0.0") -> None:
        self.lock = threading.RLock()
        self.public_ip = public_ip
        self.worker_bind = worker_bind
        self.offers: dict[int, dict[str, Any]] = {}
        self.instances: dict[int, dict[str, Any]] = {}
        self.templates: dict[int, dict[str, Any]] = {}
        self.secrets: dict[str, str] = {}
        self.account: dict[str, Any] = {
            "id": 1, "email": "owner@example.com", "balance": 0, "credit": 1000.0,
            "has_billing": False, "billing_failed": False, "autobill_threshold": None,
        }
        self.workers: dict[int, Worker] = {}
        self.calls: list[dict[str, Any]] = []
        self.faults = Faults()
        self._next_instance = 1000
        self._next_template = 500

    # ---- seeding ---------------------------------------------------------

    def reset(self) -> None:
        with self.lock:
            for worker in self.workers.values():
                worker.server.shutdown()
            self.__init__(self.public_ip, self.worker_bind)  # type: ignore[misc]

    def add_offer(self, offer: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            oid = int(offer["id"])
            base = {
                "id": oid,
                "ask_contract_id": oid,
                "machine_id": oid * 10,
                "host_id": oid * 100,
                "gpu_name": "RTX 4090",
                "num_gpus": 1,
                "gpu_ram": 24000,
                "cuda_max_good": 13.0,
                "cpu_ram": 64000,
                "cpu_cores_effective": 16,
                "disk_space": 200,
                "dph_total": 0.30,  # with a disk of 5 GB, as the SDK asks for
                "storage_cost": 0.0,  # USD per GB and month
                "min_bid": 0.10,
                "reliability2": 0.99,
                "inet_down": 500,
                "inet_up": 500,
                "geolocation": "US",
                "verified": True,
                "rentable": True,
                "rented": False,
                "external": False,
            }
            base.update(offer)
            self.offers[oid] = base
            return base

    # ---- offers ----------------------------------------------------------

    def search(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        offer_type = query.get("type", "on-demand")
        with self.lock:
            rows = [dict(o) for o in self.offers.values() if _matches(o, query)]
        if offer_type == "bid":
            for row in rows:
                row["dph_total"] = row.get("min_bid", row["dph_total"])
        rows.sort(key=lambda r: r["dph_total"])
        return rows

    # ---- instances -------------------------------------------------------

    def create_instance(self, offer_id: int, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            if self.faults.create_status:
                code = self.faults.create_status.pop(0)
                return code, {"success": False, "error": "injected", "msg": f"fault {code}"}
            offer = self.offers.get(offer_id)
            if offer is None or offer.get("rented"):
                return 400, {"success": False, "error": "no_such_ask", "msg": "offer unavailable"}
            iid = self._next_instance
            self._next_instance += 1
            offer["rented"] = True
            offer["rentable"] = False  # real search drops rented machines
            env = body.get("env") or {}
            template = None
            if body.get("template_hash_id") or body.get("template_hash"):
                wanted = body.get("template_hash_id") or body.get("template_hash")
                template = next(
                    (t for t in self.templates.values() if t["hash_id"] == wanted), None
                )
            bid = body.get("price")
            billed_gb = float(body.get("disk") or 0) - (0 if bid else 5)
            storage = offer["storage_cost"] * max(0.0, billed_gb) / 720
            row = {
                "id": iid,
                "machine_id": offer["machine_id"],
                "host_id": offer["host_id"],
                "ask_id": offer_id,
                "actual_status": "loading",
                "cur_state": "running",
                "intended_status": "running",
                "status_msg": "pulling image",
                "public_ipaddr": self.public_ip,
                "ssh_port": 22000 + (iid % 1000),
                "dph_total": float(bid or offer["dph_total"]) + storage,
                "storage_total_cost": 0.01,  # part of dph_total
                "is_bid": bid is not None,
                "min_bid": offer["min_bid"],
                "start_date": time.time(),
                "end_date": None,
                "label": body.get("label"),
                "image_uuid": body.get("image") or (template or {}).get("image"),
                "onstart": body.get("onstart") or body.get("onstart_cmd"),
                "template_hash_id": (template or {}).get("hash_id"),
                "template_id": (template or {}).get("id"),
                "image_args": body.get("args") or [],
                "extra_env": [[k, v] for k, v in env.items()] if isinstance(env, dict) else [],
                "geolocation": offer["geolocation"],
                "gpu_name": offer["gpu_name"],
                "ports": {},
                "_request": body,
            }
            self.instances[iid] = row
            self._start_worker(iid)
            start_error = _start_error(body, template)
            if start_error:
                # What the real host reports when docker cannot exec the
                # container command: actual_status stays "created".
                row["actual_status"] = "created"
                row["intended_status"] = "stopped"
                row["cur_state"] = "stopped"
                row["status_msg"] = start_error
            delay = 0.0
            if self.faults.create_delay_count > 0:
                self.faults.create_delay_count -= 1
                delay = self.faults.create_delay_seconds
        if delay:
            time.sleep(delay)
        return 200, {"success": True, "new_contract": iid}

    def _start_worker(self, iid: int) -> None:
        fake = self

        class _Health(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                with fake.lock:
                    worker = fake.workers.get(iid)
                    ok = worker is not None and worker.healthy and time.time() >= worker.ready_after
                self.send_response(200 if ok else 503)
                self.end_headers()
                self.wfile.write(b"ok" if ok else b"not ready")

            def log_message(self, *_: Any) -> None:
                return

        server = ThreadingHTTPServer((self.worker_bind, 0), _Health)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.workers[iid] = Worker(
            server=server, port=port, healthy=self.faults.new_instance_healthy
        )
        self.instances[iid]["ports"] = {
            "8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": str(port)}],
        }

    def _advance(self, row: dict[str, Any]) -> dict[str, Any]:
        """Move a booting instance to running once its boot time has passed."""
        booted = time.time() - row["start_date"] >= self.faults.boot_seconds
        if row["actual_status"] == "loading" and booted:
            row["actual_status"] = "running"
            row["status_msg"] = "success, running"
        return _public(row)

    def show(self, iid: int) -> dict[str, Any] | None:
        with self.lock:
            row = self.instances.get(iid)
            return self._advance(row) if row else None

    def list_instances(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self._advance(r) for r in self.instances.values()]

    def destroy(self, iid: int) -> int:
        with self.lock:
            if self.faults.destroy_status:
                return self.faults.destroy_status.pop(0)
            row = self.instances.pop(iid, None)
            if row is None:
                return 404
            offer = self.offers.get(row["ask_id"])
            if offer is not None:
                offer["rented"] = False
                offer["rentable"] = True
            worker = self.workers.pop(iid, None)
        if worker is not None:
            worker.server.shutdown()
        return 200

    def set_label(self, iid: int, label: str) -> bool:
        with self.lock:
            row = self.instances.get(iid)
            if row is None:
                return False
            row["label"] = label
            return True

    def patch_instance(self, iid: int, changes: dict[str, Any]) -> bool:
        with self.lock:
            row = self.instances.get(iid)
            if row is None:
                return False
            worker = self.workers.get(iid)
            if worker is not None:
                if "healthy" in changes:
                    worker.healthy = bool(changes.pop("healthy"))
                if "ready_in_seconds" in changes:
                    worker.ready_after = time.time() + float(changes.pop("ready_in_seconds"))
            row.update(changes)
            return True

    # ---- templates -------------------------------------------------------

    def create_template(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            if self.faults.template_create_status:
                code = self.faults.template_create_status.pop(0)
                return code, {"success": False, "msg": f"fault {code}"}
            tid = self._next_template
            self._next_template += 1
            stored = {k: v for k, v in body.items() if k != "docker_login_pass"}
            stored["has_login_pass"] = bool(body.get("docker_login_pass"))
            digest = json.dumps(stored, sort_keys=True, default=str) + str(tid)
            stored["id"] = tid
            stored["hash_id"] = hashlib.md5(digest.encode()).hexdigest()
            stored["creator_id"] = 1
            self.templates[tid] = stored
            return 200, {"success": True, "template": dict(stored)}

    def find_templates(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(t) for t in self.templates.values() if _matches(t, query)]

    def add_template(self, **fields: Any) -> dict[str, Any]:
        """A template somebody else (CI, a person) registered; full readback row."""
        with self.lock:
            tid = self._next_template
            self._next_template += 1
            row = {
                "id": tid, "hash_id": hashlib.md5(str(tid).encode()).hexdigest(),
                "creator_id": 1, "private": True, "runtype": "ssh", "env": "", "onstart": None,
                "recommended_disk_space": 16.0, "docker_login_repo": None, "args_str": None,
                "command": None, "vm": False, "volume_info": None, "extra_filters": "{}",
            } | fields
            self.templates[row["id"]] = row
            return row

    def search_templates(self, query: dict[str, Any], after: str | None) -> tuple[int, Any]:
        """GET /template/. Seen live 2026-12-22: no result is success=false."""
        with self.lock:
            faults = self.faults
            if faults.template_search_status:
                code = faults.template_search_status.pop(0)
                return code, {"success": False, "msg": f"fault {code}"}
            delay = faults.template_search_delay_seconds
            rows = self.find_templates({} if faults.template_search_ignores_filters else query)
        if delay:
            time.sleep(delay)
        if not rows:
            return 200, {"success": False, "msg": "No templates found"}
        start, token = int(after or 0), None
        if faults.template_page_size:
            end = start + faults.template_page_size
            token = str(end) if end < len(rows) else None
            rows = rows[start:end]
        answer = {"success": True, "templates_found": len(rows), "templates": rows}
        return 200, answer | ({"next_token": token} if token else {})

    def delete_template(self, body: dict[str, Any]) -> int:
        with self.lock:
            tid = body.get("template_id")
            if tid is None and body.get("hash_id"):
                tid = next(
                    (t["id"] for t in self.templates.values() if t["hash_id"] == body["hash_id"]),
                    None,
                )
            if tid is None or int(tid) not in self.templates:
                return 404
            del self.templates[int(tid)]
            return 200

    def record(
        self, method: str, path: str, query: dict[str, str], body: Any, caller: str
    ) -> None:
        with self.lock:
            self.calls.append(
                {"t": time.time(), "method": method, "path": path, "query": query, "body": body,
                 "caller": caller}
            )

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "offers": list(self.offers.values()),
                "instances": [
                    _public(r) | {"request": r["_request"]} for r in self.instances.values()
                ],
                "templates": list(self.templates.values()),
                "secrets": sorted(self.secrets),
                "calls": list(self.calls),
            }


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if not k.startswith("_")}


_OPS = {
    "eq": lambda a, b: a == b,
    "neq": lambda a, b: a != b,
    "gt": lambda a, b: a > b,
    "gte": lambda a, b: a >= b,
    "lt": lambda a, b: a < b,
    "lte": lambda a, b: a <= b,
    "in": lambda a, b: a in b,
    "notin": lambda a, b: a not in b,
}


def _coerce(actual: Any, expected: Any) -> Any:
    """The SDK sends numbers as strings ('0.5'); compare them as numbers."""
    is_number = isinstance(actual, int | float) and not isinstance(actual, bool)
    if is_number and isinstance(expected, str):
        try:
            return float(expected)
        except ValueError:
            return expected
    if isinstance(actual, bool) and isinstance(expected, str):
        return expected.lower() == "true"
    return expected


def _matches(row: dict[str, Any], query: dict[str, Any]) -> bool:
    """Apply the SDK's ``{field: {op: value}}`` filters to fields the row has.

    Unknown fields are ignored, like a lenient server; a filter on a field the
    row does carry must hold.
    """
    for key, cond in query.items():
        if not isinstance(cond, dict) or key not in row:
            continue
        for op, expected in cond.items():
            check = _OPS.get(op)
            if check is None:
                continue
            actual = row[key]
            if key == "geolocation":
                # Vast.ai matches the country code against "State, CC".
                actual = str(actual).rsplit(",", 1)[-1].strip()
            if key == "gpu_name" and isinstance(expected, list):
                expected = [str(x).replace("_", " ") for x in expected]
            elif key == "gpu_name" and isinstance(expected, str):
                expected = expected.replace("_", " ")
            expected = _coerce(actual, expected)
            try:
                if not check(actual, expected):
                    return False
            except TypeError:
                return False
    return True


def make_handler(fake: FakeVast) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: Any) -> None:
            return

        def _body(self) -> Any:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            raw = self.rfile.read(length)
            try:
                return json.loads(raw)
            except ValueError:
                return {}

        def _send(self, code: int, payload: Any) -> None:
            data = json.dumps(payload, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if code == 429 and fake.faults.retry_after:
                self.send_header("Retry-After", fake.faults.retry_after)
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(data)

        def _route(self, method: str) -> None:
            parts = urlsplit(self.path)
            path = parts.path.rstrip("/") + "/"
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            body = self._body()
            if not path.startswith("/_admin/"):
                if not self.headers.get("Authorization", "").startswith("Bearer "):
                    self._send(401, {"success": False, "msg": "no api key"})
                    return
                # The (dummy) API key tells operator processes apart in HA tests.
                fake.record(method, path, query, body, self.headers["Authorization"][7:])
            try:
                code, payload = dispatch(fake, method, path, query, body)
            except Exception as exc:  # surfaced to the client, never crash the server
                code, payload = 500, {"success": False, "msg": repr(exc)}
            self._send(code, payload)

        def do_GET(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

        def do_PUT(self) -> None:
            self._route("PUT")

        def do_DELETE(self) -> None:
            self._route("DELETE")

    return Handler


def _seg(path: str, index: int) -> str:
    return path.strip("/").split("/")[index]


def dispatch(
    fake: FakeVast, method: str, path: str, query: dict[str, str], body: Any
) -> tuple[int, Any]:
    if path.startswith("/_admin/"):
        return _admin(fake, method, path, body)

    if method == "POST" and path == "/api/v0/bundles/":
        return 200, {"offers": fake.search(body)}

    if method == "PUT" and path.startswith("/api/v0/asks/"):
        return fake.create_instance(int(_seg(path, 3)), body)

    if path.startswith("/api/v0/instances/") and path.count("/") == 5:
        iid = int(_seg(path, 3))
        if method == "GET":
            with fake.lock:
                if fake.faults.show_status:
                    code = fake.faults.show_status.pop(0)
                    return code, {"success": False, "msg": f"fault {code}"}
            row = fake.show(iid)
            if row is None:
                return 404, {"success": False, "error": "no_such_instance", "msg": "not found"}
            return 200, {"instances": row}
        if method == "DELETE":
            code = fake.destroy(iid)
            return code, {"success": code == 200}
        if method == "PUT" and "label" in body:
            ok = fake.set_label(iid, str(body["label"]))
            return (200 if ok else 404), {"success": ok}

    if method == "GET" and path == "/api/v1/instances/":
        return 200, {"instances": fake.list_instances(), "next_token": None}

    if path == "/api/v0/template/":
        if method == "POST":
            return fake.create_template(body)
        if method == "GET":
            raw = query.get("select_filters")
            filters = json.loads(raw) if raw else {}
            return fake.search_templates(filters, query.get("after_token"))
        if method == "DELETE":
            code = fake.delete_template(body)
            return code, {"success": code == 200}

    if method == "GET" and path == "/api/v0/users/current/":
        with fake.lock:
            if fake.faults.account_status:
                return fake.faults.account_status.pop(0), {"msg": fake.account["email"]}
            return 200, fake.account | {"api_key": "secret"}

    if path == "/api/v0/secrets/":
        return _secrets(fake, method, body)

    return 404, {"success": False, "msg": f"fake has no route {method} {path}"}


def _secrets(fake: FakeVast, method: str, body: dict[str, Any]) -> tuple[int, Any]:
    with fake.lock:
        key = body.get("key")
        if method == "GET":
            if fake.faults.secrets_status:
                return fake.faults.secrets_status.pop(0), {"success": False, "msg": "fault"}
            return 200, {"success": True, "secrets": {k: "*****" for k in fake.secrets}}
        if method == "POST":
            if key in fake.secrets:
                return 400, {"success": False, "msg": "exists"}
            fake.secrets[key] = body.get("value", "")
            return 200, {"success": True}
        if method == "PUT":
            if key not in fake.secrets:
                return 404, {"success": False, "msg": "missing"}
            fake.secrets[key] = body.get("value", "")
            return 200, {"success": True}
        if method == "DELETE":
            if fake.secrets.pop(key, None) is None:
                return 404, {"success": False, "msg": "missing"}
            return 200, {"success": True}
    return 405, {"success": False}


def _admin(fake: FakeVast, method: str, path: str, body: Any) -> tuple[int, Any]:
    if path == "/_admin/state/":
        return 200, fake.snapshot()
    if path == "/_admin/reset/" and method == "POST":
        fake.reset()
        return 200, {"ok": True}
    if path == "/_admin/offers/" and method == "POST":
        rows = body if isinstance(body, list) else [body]
        return 200, [fake.add_offer(r) for r in rows]
    if path.startswith("/_admin/offers/") and method == "DELETE":
        with fake.lock:
            fake.offers.pop(int(_seg(path, 2)), None)
        return 200, {"ok": True}
    if path.startswith("/_admin/instances/") and method == "POST":
        ok = fake.patch_instance(int(_seg(path, 2)), dict(body))
        return (200 if ok else 404), {"ok": ok}
    if path.startswith("/_admin/instances/") and method == "DELETE":
        return fake.destroy(int(_seg(path, 2))), {"ok": True}
    if path == "/_admin/account/" and method == "POST":
        with fake.lock:
            fake.account.update(body)
        return 200, {"ok": True}
    if path == "/_admin/faults/" and method == "POST":
        with fake.lock:
            for key, value in body.items():
                setattr(fake.faults, key, value)
        return 200, {"ok": True}
    return 404, {"msg": f"no admin route {method} {path}"}


def serve(fake: FakeVast, host: str = "0.0.0.0", port: int = 0) -> ThreadingHTTPServer:
    """Start the API in a daemon thread; returns the server (port in server_address)."""
    server = ThreadingHTTPServer((host, port), make_handler(fake))
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Fake Vast.ai API")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--public-ip", default="127.0.0.1")
    args = parser.parse_args()
    fake = FakeVast(public_ip=args.public_ip)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(fake))
    print(f"fake vast listening on {args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

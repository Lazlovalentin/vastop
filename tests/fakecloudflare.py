"""Stdlib stand-in for the Cloudflare API: tunnels, their ingress, DNS records.

It behaves like the public API schema where the controller depends on it: a
tunnel name is unique, a tunnel with connections cannot be deleted, a create
answers with secrets. ``python fakecloudflare.py 8080`` runs it in a pod; there
``/_admin/`` reads and changes the state.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

TOKEN = "cf-test-api-token"
SECRET = "SYNTHETIC-TUNNEL-SECRET"
CREATED = "2026-01-01T00:00:00Z"

Answer = tuple[int, Any]


def connector_token(tunnel_id: str, secret: str = SECRET) -> str:
    """Synthetic, in the form that cloudflared reads."""
    encoded = base64.b64encode(secret.encode()).decode()
    fields = {"a": "a" * 32, "t": tunnel_id, "s": encoded}
    return base64.b64encode(json.dumps(fields).encode()).decode()


class FakeCloudflare:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.tunnels: dict[str, dict[str, Any]] = {}
        self.ingress: dict[str, list[dict[str, Any]]] = {}
        self.records: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        # Each: method, path (regex), times, and either "status" (+ "headers"),
        # answered instead of doing it, or "lost": done, but never answered, or
        # "delay": done, and answered after so many seconds.
        self.faults: list[dict[str, Any]] = []

    # ---------- what a test does ----------

    def fail(self, method: str, path: str, times: int = 1, **fault: Any) -> None:
        self.faults.append({"method": method, "path": path, "times": times, **fault})

    def add_tunnel(self, name: str, **fields: Any) -> dict[str, Any]:
        tunnel = {
            "id": str(uuid.uuid4()), "name": name, "status": "inactive", "deleted_at": None,
            "created_at": CREATED, "config_src": "cloudflare", **fields,
        }
        self.tunnels[tunnel["id"]] = tunnel
        return tunnel

    def add_record(self, **fields: Any) -> dict[str, Any]:
        record = {"id": uuid.uuid4().hex, "proxied": False, "comment": None, **fields}
        self.records[record["id"]] = record
        return record

    def count(self, call: str) -> int:
        return sum(bool(re.match(call, c)) for c in self.calls)

    def live(self) -> list[dict[str, Any]]:
        return [t for t in self.tunnels.values() if not t["deleted_at"]]

    # ---------- the API ----------

    def answer(self, method: str, path: str, query: dict[str, str], body: Any) -> Answer | None:
        """None: the connection breaks before the answer."""
        with self.lock:
            self.calls.append(f"{method} {path}")
            fault = next((
                f for f in self.faults
                if f["times"] and f["method"] == method and re.search(f["path"], path)
            ), None)
            if fault:
                fault["times"] -= 1
                if "status" in fault:
                    # Real answers can repeat what was sent; so does this one.
                    told = connector_token(path.split("/")[-2]) if "/token" in path else body
                    return fault["status"], _error(10000, f"{SECRET} {told}")
            result = self._route(method, path.strip("/").split("/"), query, body or {})
        fault = fault or {}
        time.sleep(fault.get("delay", 0))
        return None if fault.get("lost") else result

    def _route(self, method: str, parts: list[str], query: dict[str, str], body: Any) -> Answer:
        if parts[0] == "accounts" and parts[2] == "cfd_tunnel":
            if len(parts) == 3:
                return self._list_tunnels(query) if method == "GET" else self._create(body)
            tunnel = self.tunnels.get(parts[3])
            if tunnel is None:
                return 404, _error(1002, "Tunnel not found")
            return self._tunnel(method, tunnel, parts[4:], body)
        if parts[0] == "zones" and parts[2] == "dns_records":
            return self._dns(method, parts[3:], query, body)
        return 404, _error(7003, "no route")

    def _list_tunnels(self, query: dict[str, str]) -> Answer:
        found = [
            t for t in self.tunnels.values()
            if query.get("name", t["name"]) == t["name"]
            and not (query.get("is_deleted") == "false" and t["deleted_at"])
        ]
        return _page(found, query)

    def _create(self, body: dict[str, Any]) -> Answer:
        if any(t["name"] == body["name"] for t in self.live()):
            return 409, _error(1013, "You already have a tunnel with this name")
        assert body["config_src"] == "cloudflare"
        tunnel = self.add_tunnel(body["name"])
        secrets = {"token": SECRET, "credentials_file": {"TunnelSecret": SECRET}}
        return 200, _ok({**tunnel, **secrets})

    def _tunnel(self, method: str, tunnel: dict[str, Any], rest: list[str], body: Any) -> Answer:
        if rest == ["configurations"]:
            if method == "PUT":
                self.ingress[tunnel["id"]] = [
                    {**rule, "originRequest": {}} for rule in body["config"]["ingress"]
                ]
            rules = self.ingress.get(tunnel["id"])
            return 200, _ok({"config": {"ingress": rules} if rules else None, "version": 1})
        if rest == ["token"]:
            return 200, _ok(tunnel.get("token") or connector_token(tunnel["id"]))
        if rest == ["connections"]:
            if not tunnel.get("reconnects"):
                tunnel["status"] = "down"
            return 200, _ok(None)
        if method == "DELETE":
            if tunnel["status"] in ("healthy", "degraded"):
                return 400, _error(1022, "active connections")
            tunnel["deleted_at"] = CREATED
        return 200, _ok(tunnel)

    def _dns(self, method: str, rest: list[str], query: dict[str, str], body: Any) -> Answer:
        if method == "GET":
            wanted = query["name.exact"]
            return _page([r for r in self.records.values() if r["name"] == wanted], query)
        if method == "POST":
            if any(r["name"] == body["name"] for r in self.records.values()):
                return 400, _error(81053, "a record with that host already exists")
            return 200, _ok(self.add_record(**body))
        record = self.records.get(rest[0])
        if record is None:
            return 404, _error(81044, "record does not exist")
        if method == "DELETE":
            del self.records[rest[0]]
            return 200, _ok({"id": rest[0]})
        record.update(body)
        return 200, _ok(record)

    # ---------- HTTP ----------

    def serve(self, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                url = urlsplit(self.path)
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                if url.path == "/_admin/":
                    return self._send(200, fake.admin(body))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._send(403, _error(9109, "invalid token"))
                answer = fake.answer(self.command, url.path, dict(parse_qsl(url.query)), body)
                if answer is None:
                    self.close_connection = True
                    self.connection.close()
                    return None
                return self._send(*answer)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

            def _send(self, status: int, body: Any) -> None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for fault in fake.faults:
                    if fault.get("status") == status:
                        for key, value in fault.get("headers", {}).items():
                            self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_: Any) -> None:
                return

        return ThreadingHTTPServer((host, port), Handler)

    def admin(self, change: dict[str, Any] | None) -> dict[str, Any]:
        """A POST can add a fault or update a tunnel; always returns the state."""
        with self.lock:
            change = change or {}
            if "fault" in change:
                self.fail(**change["fault"])
            if "tunnel" in change:
                self.tunnels[change["tunnel"]["id"]].update(change["tunnel"])
            if "record" in change:
                self.add_record(**change["record"])
            return {
                "tunnels": self.live(), "ingress": self.ingress,
                "records": list(self.records.values()), "calls": self.calls,
            }


def _ok(result: Any) -> dict[str, Any]:
    return {"success": True, "errors": [], "messages": [], "result": result}


def _error(code: int, message: str) -> dict[str, Any]:
    return {"success": False, "errors": [{"code": code, "message": message}], "result": None}


def _page(rows: list[Any], query: dict[str, str]) -> Answer:
    size, page = int(query["per_page"]), int(query["page"])
    return 200, _ok(rows[size * (page - 1):size * page])


if __name__ == "__main__":
    FakeCloudflare().serve("0.0.0.0", int(sys.argv[1])).serve_forever()

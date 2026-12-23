"""Thin wrapper around the Vast.ai SDK.

The wrapper exists so that:
  * handlers can be unit-tested by injecting a fake client;
  * SDK-shape differences between `vastai` and `vastai-sdk` are isolated here;
  * blocking SDK calls run in a worker thread (kopf handlers are async).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

try:
    from vastai import VastAI  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - fallback to deprecated package name
    from vastai_sdk import VastAI  # type: ignore[import-not-found,no-redef]

from . import enrollment, leadership
from .config import CONFIG
from .cost import rental_cost
from .labels import owner_uid
from .leadership import NotLeaderError, NotSentError

logger = logging.getLogger(__name__)


_API_KEY_RE = re.compile(r"(api_key=)[^\s&'\"]+")
_URL_RE = re.compile(r"https?://\S+")


def redact(text: str) -> str:
    """Replace Vast.ai API keys in arbitrary text with a placeholder.

    The SDK passes the key as a query parameter, so every requests exception it
    raises carries the key inside the URL. Those strings are written to CR
    status and to the operator log, and from there into long-retention log
    storage, so they must never leave this module intact.
    """
    return _API_KEY_RE.sub(r"\1<redacted>", text)


# Vast.ai cuts a template search at this many rows and does not say so.
TEMPLATE_SEARCH_LIMIT = 2048
_MAX_TEMPLATE_PAGES = 20
# The whole answer to a template search without a result (HTTP 200).
_NO_TEMPLATES = {"success": False, "msg": "No templates found"}

# Offers fetched per search; placement filters them client-side.
SEARCH_LIMIT = 500
# The disk that is part of the price of an offer.
SEARCH_DISK_GB = 5.0


class VastAPIError(RuntimeError):
    """Raised when the Vast.ai API returns an error or no matching offer.

    Redacts its own message so no construction site can leak the API key by
    interpolating an SDK exception.
    """

    def __init__(
        self, message: str, status_code: int | None = None, retry_after: float | None = None
    ) -> None:
        super().__init__(redact(message))
        self.status_code = status_code
        self.retry_after = retry_after

    @property
    def rejected(self) -> bool:
        """The API answered with a 4xx: the request was refused, nothing was created.

        Only then is it safe to try another offer. A 5xx, a timeout or a
        dropped connection leaves the outcome unknown.
        """
        return self.status_code is not None and 400 <= self.status_code < 500


class TemplateWritesDisabledError(VastAPIError):
    """A template write in preserve mode (VAST_TEMPLATE_MODE); nothing was sent."""


def http_status(exc: Exception) -> int | None:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def _retry_after(exc: Exception) -> float | None:
    """Seconds from a Retry-After header, at most an hour. Dates are ignored."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    value = str(headers.get("Retry-After") or "")
    return min(float(value), 3600.0) if value.isdecimal() else None


def _read_error(what: str, exc: Exception) -> VastAPIError:
    """Without the text of the answer: it can hold credentials of a template."""
    return VastAPIError(
        f"{what} failed: {type(exc).__name__}",
        status_code=http_status(exc), retry_after=_retry_after(exc),
    )


def api_detail(exc: Exception) -> str:
    """Error text plus the API response body, when the SDK exception carries one.

    requests raises HTTPError with the response attached, but str() on it yields
    only the status line and the URL. Vast.ai explains its 4xx rejections in the
    body, so without this every rejection is indistinguishable -- a value that is
    too long, a name that already exists and an account limit all read as a bare
    "400 Client Error". Truncated because an HTML error page would otherwise fill
    the log and the resource status.
    """
    text = str(exc)
    body = getattr(getattr(exc, "response", None), "text", None)
    if isinstance(body, str):
        body = body.strip()
        if body:
            text = f"{text}: {body[:500]}"
    return text


def _without(value: str, text: str) -> str:
    """Drop a secret that Vast.ai repeated in its error."""
    return text.replace(value, "<value>") if value else text


def _is_not_found(exc: Exception) -> bool:
    """True when an SDK exception reports a missing resource (404).

    The HTTP status is authoritative when the exception carries a response.
    Only without one is the text consulted, and then with URLs stripped: the
    request URL holds the instance id and the API key, and either can contain
    the digits "404", which would turn any failure on that instance into "the
    rental is gone" -- a destroy that silently did nothing, a live rental
    reported as lost.
    """
    status = http_status(exc)
    if status is not None:
        return status == 404
    msg = _URL_RE.sub("", str(exc)).lower()
    return "not found" in msg or re.search(r"\b404\b", msg) is not None


@dataclass(frozen=True)
class OfferFilters:
    """Structured search filters translated into the Vast.ai query language.

    All ``min_*`` fields are lower bounds; ``None`` means "don't filter".
    ``rental_type`` selects the market: ``on-demand`` (ask) or ``interruptible``
    (bid). RAM sizes are GB — the SDK query parser multiplies cpu_ram/gpu_ram
    by 1000 itself, so we emit GB values verbatim.
    """

    gpu_names: tuple[str, ...] = ()
    num_gpus: int = 1
    min_gpu_ram_gb: float | None = None
    min_cuda_version: float | None = None
    min_cpu_cores: int | None = None
    min_ram_gb: float | None = None
    min_disk_gb: float = 32
    min_download_mbps: float | None = 100
    min_upload_mbps: float | None = None
    min_cpu_ghz: float | None = None
    min_reliability: float | None = None
    countries: tuple[str, ...] = ()
    min_price_per_hour: float | None = None
    max_price_per_hour: float | None = None
    rental_type: str = "on-demand"
    verified_only: bool = True

    @property
    def sdk_offer_type(self) -> str:
        """Vast.ai calls interruptible offers 'bid'."""
        return "bid" if self.rental_type == "interruptible" else "on-demand"

    def with_rental_type(self, rental_type: str) -> OfferFilters:
        return replace(self, rental_type=rental_type)

    def to_query(self) -> str:
        parts = [
            f"num_gpus={self.num_gpus}",
            f"disk_space>={self.min_disk_gb}",
            "rentable=true",
        ]
        if len(self.gpu_names) == 1:
            parts.append(f"gpu_name={self.gpu_names[0]}")
        elif self.gpu_names:
            parts.append(f"gpu_name in [{','.join(self.gpu_names)}]")
        if self.min_gpu_ram_gb is not None:
            parts.append(f"gpu_ram>={self.min_gpu_ram_gb}")
        if self.min_cuda_version is not None:
            parts.append(f"cuda_vers>={self.min_cuda_version}")
        if self.min_cpu_cores is not None:
            parts.append(f"cpu_cores>={self.min_cpu_cores}")
        if self.min_ram_gb is not None:
            parts.append(f"cpu_ram>={self.min_ram_gb}")
        if self.min_download_mbps is not None:
            parts.append(f"inet_down>={self.min_download_mbps}")
        if self.min_upload_mbps is not None:
            parts.append(f"inet_up>={self.min_upload_mbps}")
        if self.min_cpu_ghz is not None:
            parts.append(f"cpu_ghz>={self.min_cpu_ghz}")
        if self.min_reliability is not None:
            parts.append(f"reliability>={self.min_reliability}")
        if len(self.countries) == 1:
            parts.append(f"geolocation={self.countries[0]}")
        elif self.countries:
            parts.append(f"geolocation in [{','.join(self.countries)}]")
        if self.min_price_per_hour is not None:
            parts.append(f"dph_total>={self.min_price_per_hour}")
        if self.max_price_per_hour is not None:
            parts.append(f"dph_total<={self.max_price_per_hour}")
        # `verified=any` clears the SDK's seeded verified=true default.
        parts.append("verified=true" if self.verified_only else "verified=any")
        return " ".join(parts)


@dataclass(frozen=True)
class Offer:
    id: int
    gpu_name: str
    num_gpus: int
    dph_total: float
    disk_space: float
    inet_down: float
    inet_up: float = 0.0
    min_bid: float = 0.0
    cpu_cores: int = 0
    cpu_ram_gb: float = 0.0
    gpu_ram_gb: float = 0.0
    geolocation: str = ""
    reliability: float = 0.0
    machine_id: int | None = None
    host_id: int | None = None
    # Highest CUDA version the host's driver supports; None when not reported.
    cuda_version: float | None = None
    # USD per GB and month; dph_total holds it for SEARCH_DISK_GB only.
    storage_cost: float | None = None

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> Offer:
        return cls(
            id=int(raw["id"]),
            gpu_name=str(raw.get("gpu_name", "")),
            num_gpus=int(raw.get("num_gpus", 1)),
            dph_total=float(raw.get("dph_total", 0.0)),
            disk_space=float(raw.get("disk_space", 0.0)),
            inet_down=float(raw.get("inet_down", 0.0)),
            inet_up=float(raw.get("inet_up") or 0.0),
            min_bid=float(raw.get("min_bid") or 0.0),
            cpu_cores=int(raw.get("cpu_cores") or 0),
            # Raw API reports cpu_ram/gpu_ram in MB.
            cpu_ram_gb=round(float(raw.get("cpu_ram") or 0.0) / 1024, 1),
            gpu_ram_gb=round(float(raw.get("gpu_ram") or 0.0) / 1024, 1),
            geolocation=str(raw.get("geolocation") or ""),
            reliability=float(raw.get("reliability2") or raw.get("reliability") or 0.0),
            machine_id=_opt_id(raw.get("machine_id")),
            host_id=_opt_id(raw.get("host_id")),
            cuda_version=float(raw.get("cuda_max_good") or 0.0) or None,
            storage_cost=None if (cost := raw.get("storage_cost")) is None else float(cost),
        )


def _opt_id(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class InstanceState:
    id: int
    status: str
    public_ip: str | None
    ssh_port: int | None
    dph_total: float
    # Container port -> externally reachable host port, e.g. {8080: 40123}.
    ports: dict[int, int] | None = None
    # Rental contract end as unix epoch; None for open-ended rentals.
    end_date: float | None = None
    # First line of Vast.ai's status_msg when the host could not start the
    # container (bad entrypoint, missing image, OCI error). Vast.ai leaves
    # actual_status at "created" in that case, so without this the instance
    # would look like it is still booting forever.
    container_error: str | None = None
    # What Vast.ai wants the instance to be. "stopped" while the container is
    # still loading means the host gave up on starting it.
    intended_status: str | None = None
    # A bid: Vast.ai pauses it (stopped) when somebody bids more.
    is_bid: bool = False
    label: str | None = None
    template_hash: str | None = None
    # What the rental was started with, as Vast.ai reports it.
    image: str | None = None
    onstart: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] | None = field(default=None, repr=False)

    @property
    def start_failure(self) -> str | None:
        """Why the container will not come up on this host, or None."""
        if self.container_error:
            return self.container_error
        if self.intended_status == "stopped" and self.status in ("loading", "created"):
            return f"Vast.ai stopped the instance while it was {self.status}"
        return None

    def external_port(self, container_port: int) -> int | None:
        return (self.ports or {}).get(container_port)

    @staticmethod
    def _parse_ports(raw_ports: Any) -> dict[int, int] | None:
        """Vast.ai mirrors docker's port map: {'8080/tcp': [{'HostPort': '40123'}]}."""
        if not isinstance(raw_ports, dict):
            return None
        parsed: dict[int, int] = {}
        for key, bindings in raw_ports.items():
            try:
                container = int(str(key).split("/", 1)[0])
            except ValueError:
                continue
            if isinstance(bindings, list) and bindings:
                host_port = bindings[0].get("HostPort")
                if host_port:
                    try:
                        parsed[container] = int(host_port)
                    except ValueError:
                        continue
        return parsed or None

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> InstanceState:
        return cls(
            id=int(raw["id"]),
            status=_reported_status(raw),
            public_ip=raw.get("public_ipaddr") or None,
            ssh_port=int(raw["ssh_port"]) if raw.get("ssh_port") else None,
            dph_total=rental_cost(raw),
            ports=cls._parse_ports(raw.get("ports")),
            end_date=float(raw["end_date"]) if raw.get("end_date") else None,
            container_error=_container_error(raw),
            intended_status=str(raw["intended_status"]) if raw.get("intended_status") else None,
            is_bid=bool(raw.get("is_bid")),
            label=str(raw["label"]) if raw.get("label") else None,
            template_hash=raw.get("template_hash_id") or None,
            image=raw.get("image_uuid") or None,
            onstart=raw.get("onstart") or None,
            args=tuple(map(str, raw.get("image_args") or ())),
            env=_rental_env(raw.get("extra_env")),
        )


def _reported_status(raw: dict[str, Any]) -> str:
    """The host has not reported yet while actual_status is empty. That Vast.ai
    intends to run the instance does not mean that it runs."""
    intended = raw.get("intended_status")
    return str(raw.get("actual_status") or (intended if intended != "running" else None) or "unknown")


@dataclass(frozen=True)
class Account:
    # Prepaid dollars left. ``balance`` of the same answer is something else and
    # stays 0 on a prepaid account.
    credit: float
    # Vast.ai charges the saved card when the credit falls below this; 0 = never.
    autobilling_threshold: float

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> Account:
        charges = raw.get("has_billing") and not raw.get("billing_failed")
        return cls(
            credit=float(raw["credit"]),
            autobilling_threshold=float(raw.get("autobill_threshold") or 0) if charges else 0.0,
        )


_START_ERROR_MARKERS = (
    "error response from daemon",
    "failed to start containers",
    "oci runtime create failed",
    "failed to create task for container",
    "pull access denied",
    "manifest unknown",
)


def _container_error(raw: dict[str, Any]) -> str | None:
    """Detect a container that the host failed to start.

    Only reported while the instance is not running: a running container's
    status_msg may still carry an old error from an earlier start attempt.
    """
    if str(raw.get("actual_status") or "").lower() == "running":
        return None
    msg = str(raw.get("status_msg") or "").strip()
    lowered = msg.lower()
    if not any(marker in lowered for marker in _START_ERROR_MARKERS):
        return None
    first = msg.splitlines()[0] if msg else ""
    return first[:300]


def _rental_env(raw: Any) -> dict[str, str] | None:
    """Name to value, None when unknown. Vast.ai lists ``[[name, value], ...]``
    with the published ports among them; the SDK makes it a dict."""
    if not isinstance(raw, dict):
        return None
    return {str(k): str(v) for k, v in raw.items() if not str(k).startswith("-p ")}


def args_for_onstart(onstart: str) -> list[str]:
    """Container argv for a runtype=args launch of a shell command line."""
    return ["sh", "-c", onstart]


class NotOwnedError(VastAPIError):
    """The rental belongs to another VastInstance; it must not be touched."""


# Last inventory per API key: (monotonic time, rows).
_inventory: dict[str, tuple[float, list[dict[str, Any]]]] = {}


class VastClient:
    """Async-friendly facade over the synchronous Vast.ai SDK."""

    def __init__(self, api_key: str, owner_uid: str | None = None) -> None:
        """``owner_uid`` is the VastInstance this client acts for; without it
        the client cannot destroy rentals."""
        if not api_key:
            raise VastAPIError("Vast.ai API key is empty")
        self._owner_uid = owner_uid
        self._api_key = api_key
        self._sdk = VastAI(api_key=api_key)
        self._once: Any = None

    @property
    def _sdk_once(self) -> Any:
        """An SDK that sends each request exactly once.

        The SDK retries every method on a timeout, a dropped connection and
        502/503/504 -- PUT /asks/{id}/ and POST /template/ included. When the
        first attempt reached Vast.ai and only the answer was lost, a retry
        rents a second machine or registers a second template. Calls that
        create something go through this client; the caller decides what to
        do about an unknown outcome.
        """
        if self._once is None:
            try:
                self._once = VastAI(api_key=self._api_key, retry=1)
            except TypeError:  # an SDK (or test double) without the retry knob
                logger.warning("Vast.ai SDK has no retry setting; creates may be retried")
                self._once = self._sdk
        return self._once

    async def _run(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def _run_write(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """A call that changes the account: only the active operator may send it.

        Checked again afterwards, so an operator that lost the lease during a
        slow call does not record a result the new leader is settling.
        """

        def _guarded() -> Any:
            try:
                leadership.guard()
            except NotLeaderError as exc:
                raise NotSentError(str(exc)) from exc
            result = fn(*args, **kwargs)
            leadership.guard()
            return result

        return await asyncio.to_thread(_guarded)

    async def search_offers(self, filters: OfferFilters) -> list[Offer]:
        try:
            raw = await self._run(
                self._sdk.search_offers,
                query=filters.to_query(),
                type=filters.sdk_offer_type,
                order="dph_total",
                # Region and subdivision are filtered here, not by Vast.ai: a
                # short page of the cheapest offers in a country can miss the
                # wanted states entirely.
                limit=SEARCH_LIMIT,
                storage=SEARCH_DISK_GB,
            )
        except Exception as exc:
            raise VastAPIError(f"search_offers failed: {api_detail(exc)}") from exc
        offers = [Offer.from_api(o) for o in self._as_list(raw)]
        offers.sort(key=lambda o: o.dph_total)
        return offers

    async def create_instance(
        self,
        *,
        offer_id: int,
        image: str | None,
        disk_gb: int,
        env: dict[str, str] | None,
        onstart: str | None,
        ssh_key: str | None,
        runtype: str = "ssh",
        template_hash_id: str | None = None,
        bid_price_per_hour: float | None = None,
        label: str | None = None,
    ) -> int:
        kwargs: dict[str, Any] = {
            "id": offer_id,
            "disk": disk_gb,
            "runtype": runtype,
        }
        if label:
            kwargs["label"] = label
        if bid_price_per_hour is not None:
            # Interruptible (bid) rental: the offer only runs while our bid
            # stays above the host's min_bid.
            kwargs["price"] = bid_price_per_hour
        if template_hash_id:
            kwargs["template_hash"] = template_hash_id
        if image:
            kwargs["image"] = image
        if env:
            kwargs["env"] = dict(env)
        if onstart and runtype == "args":
            # runtype=args: Vast.ai makes `onstart` the container entrypoint
            # as ONE argv element ("python3 /x.py" -> exec of a file with that
            # name), even when an args list is sent too. Seen live on
            # 2026-12-21 (image_args was right, onstart still exec'd). So the
            # command goes only as argv through a shell, and onstart stays
            # null, which also clears any onstart stored on the template.
            kwargs["args"] = args_for_onstart(onstart)
        elif onstart:
            kwargs["onstart_cmd"] = onstart
        if ssh_key:
            kwargs["extra"] = {"ssh_key": ssh_key}
        token = (env or {}).get(enrollment.TOKEN_ENV, "")

        try:
            raw = await self._run_write(self._sdk_once.create_instance, **kwargs)
        except NotLeaderError:
            raise
        except Exception as exc:
            raise VastAPIError(
                f"create_instance failed: {_without(token, api_detail(exc))}",
                status_code=http_status(exc),
            ) from exc
        instance_id = self._extract_instance_id(raw)
        if instance_id is None:
            raise VastAPIError(f"create_instance returned no id: {_without(token, repr(raw))}")
        logger.info("Created Vast.ai instance %s from offer %s", instance_id, offer_id)
        return instance_id

    async def get_instance(self, instance_id: int) -> InstanceState | None:
        try:
            raw = await self._run(self._sdk.show_instance, id=instance_id)
        except Exception as exc:
            if _is_not_found(exc):
                return None
            raise VastAPIError(f"show_instance failed: {api_detail(exc)}") from exc
        if not raw:
            return None
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not raw:
            return None
        return InstanceState.from_api(raw)

    @staticmethod
    def _build_env_string(env: dict[str, str] | None, ports: list[int] | None) -> str | None:
        """Vast.ai templates take a single docker-options string for env+ports."""
        parts: list[str] = []
        if env:
            parts.extend(f"-e {k}={v}" for k, v in env.items())
        if ports:
            parts.extend(f"-p {int(p)}:{int(p)}" for p in ports)
        return " ".join(parts) if parts else None

    @staticmethod
    def _check_template_write() -> None:
        if CONFIG.preserve_templates:
            raise TemplateWritesDisabledError("this operator does not change Vast.ai templates")

    async def create_template(
        self,
        *,
        name: str,
        image: str,
        runtype: str,
        disk_gb: int,
        env: dict[str, str] | None,
        ports: list[int] | None,
        onstart: str | None,
        description: str | None,
        private: bool,
        image_login: str | None,
    ) -> dict[str, Any]:
        self._check_template_write()
        kwargs: dict[str, Any] = {
            "name": name,
            "image": image,
            "disk_space": float(disk_gb),
            "public": not private,
        }
        if runtype == "ssh":
            kwargs["ssh"] = True
        elif runtype == "jupyter":
            kwargs["jupyter"] = True
        env_str = self._build_env_string(env, ports)
        if env_str:
            kwargs["env"] = env_str
        if onstart:
            kwargs["onstart_cmd"] = onstart
        if description:
            kwargs["desc"] = description
        if image_login:
            kwargs["login"] = image_login

        # The SDK keeps only the registry host from ``login`` and drops the
        # credentials (sdk.create_template: login.split(" ")[0] ->
        # docker_login_repo), so a private-registry template registered through
        # it can never pull. When full "<registry> <user> <pass>" credentials
        # are given, POST /template/ directly with docker_login_user/pass —
        # the fields the Vast.ai web console itself uses.
        login_parts = image_login.split(" ") if image_login else []
        sdk_http = getattr(self._sdk_once, "client", None)
        if len(login_parts) >= 3 and sdk_http is not None:
            payload = {
                "name": name,
                "image": image,
                "tag": None,
                "href": None,
                "repo": None,
                "env": env_str,
                "onstart": onstart,
                "jup_direct": False,
                "ssh_direct": False,
                "use_jupyter_lab": runtype == "jupyter",
                "runtype": runtype,
                "use_ssh": runtype in ("ssh", "jupyter"),
                "jupyter_dir": None,
                "docker_login_repo": login_parts[0],
                "docker_login_user": login_parts[1],
                "docker_login_pass": " ".join(login_parts[2:]),
                "extra_filters": {},
                "recommended_disk_space": float(disk_gb),
                "readme": None,
                "readme_visible": True,
                "desc": description,
                "private": private,
            }

            def _send() -> Any:
                r = sdk_http.post("/template/", json_data=payload)
                r.raise_for_status()
                return r.json()

        else:

            def _send() -> Any:
                return self._sdk_once.create_template(**kwargs)

        try:
            raw = await self._run_write(_send)
        except NotLeaderError:
            raise
        except Exception as exc:
            raise VastAPIError(f"create_template failed: {api_detail(exc)}") from exc
        if not isinstance(raw, dict):
            raise VastAPIError(f"create_template returned unexpected shape: {raw!r}")
        return raw

    async def get_template(self, hash_id: str) -> dict[str, Any] | None:
        """Read a template back from Vast.ai by hash. None when it does not exist.

        The row includes ``docker_login_user`` / ``docker_login_pass`` in clear
        text; callers must never write the raw row to status or logs.
        """
        try:
            rows = await self._run(
                self._sdk.search_templates, query={"hash_id": {"eq": hash_id}}
            )
        except Exception as exc:
            raise VastAPIError(
                f"search_templates failed: {api_detail(exc)}", status_code=http_status(exc)
            ) from exc
        for row in rows or []:
            if isinstance(row, dict) and row.get("hash_id") == hash_id:
                return row
        return None

    async def find_templates(
        self, name: str, *, creator_id: int | None = None, hash_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Templates with exactly this name.

        With ``creator_id`` the list is complete or the call fails. The SDK
        turns every unexpected answer into an empty list, so this reads the
        answer itself, and once: the caller has its own backoff. Rows hold
        registry credentials and must not reach a status or a log.
        """
        if creator_id is not None:
            query: dict[str, Any] = {"name": {"eq": name}, "creator_id": {"eq": creator_id}}
            if hash_id is not None:
                query["hash_id"] = {"eq": hash_id}
            try:
                found: list[dict[str, Any]] = await self._run(self._search_all_templates, query)
                return found
            except VastAPIError:
                raise
            except Exception as exc:
                raise _read_error("template search", exc) from exc
        try:
            rows = await self._run(self._sdk.search_templates, query={"name": {"eq": name}})
        except Exception as exc:
            raise VastAPIError(
                f"search_templates failed: {api_detail(exc)}", status_code=http_status(exc)
            ) from exc
        return [r for r in rows or [] if isinstance(r, dict) and r.get("name") == name]

    def _search_all_templates(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        args: dict[str, Any] = {"select_cols": ["*"], "select_filters": query}
        found: list[dict[str, Any]] = []
        for _ in range(_MAX_TEMPLATE_PAGES):
            response = self._sdk_once.client.get("/template/", query_args=args)
            response.raise_for_status()
            answer = response.json()
            if answer == _NO_TEMPLATES and not found:
                return found
            if not isinstance(answer, dict) or answer.get("success") is not True:
                break
            rows = answer.get("templates")
            if not isinstance(rows, list) or not 0 < len(rows) < TEMPLATE_SEARCH_LIMIT:
                break
            found += rows
            # Vast.ai sends no token here today; other lists of its API do.
            if not answer.get("next_token"):
                return found
            args["after_token"] = answer["next_token"]
        raise VastAPIError("Vast.ai returned an incomplete template search")

    async def show_account(self) -> Account:
        try:
            return Account.from_api(await self._run(self._sdk.show_user))
        except Exception as exc:
            raise _read_error("show_user", exc) from None  # the answer holds personal data

    async def list_instances(self, max_age: float = 0.0) -> list[dict[str, Any]]:
        """Every rental on the account, raw rows (label, template hash, status).

        ``max_age`` accepts a listing another caller fetched that recently.
        """
        cached = _inventory.get(self._api_key)
        if cached is not None and time.monotonic() - cached[0] < max_age:
            return cached[1]
        started = time.monotonic()
        try:
            rows = await self._run(self._sdk.show_instances)
        except Exception as exc:
            raise VastAPIError(
                f"show_instances failed: {api_detail(exc)}", status_code=http_status(exc)
            ) from exc
        listing = [r for r in rows or [] if isinstance(r, dict)]
        _inventory[self._api_key] = (started, listing)
        return listing

    async def update_template(
        self,
        *,
        hash_id: str,
        name: str,
        image: str,
        runtype: str,
        disk_gb: int,
        env: dict[str, str] | None,
        ports: list[int] | None,
        onstart: str | None,
        description: str | None,
        private: bool,
        image_login: str | None,
    ) -> dict[str, Any]:
        self._check_template_write()
        # SDK's update_template is a thin wrapper that does NOT translate
        # high-level flags (ssh=True/jupyter=True) the way create_template does.
        # It forwards directly to ``offers.update_template``, which expects the
        # flat fields: runtype, use_ssh, use_jupyter_lab, etc.
        use_ssh = runtype in ("ssh", "jupyter")
        use_jupyter_lab = runtype == "jupyter"
        kwargs: dict[str, Any] = {
            "name": name,
            "image": image,
            "disk_space": float(disk_gb),
            "private": private,
            "runtype": runtype,
            "use_ssh": use_ssh,
            "use_jupyter_lab": use_jupyter_lab,
        }
        env_str = self._build_env_string(env, ports)
        if env_str:
            kwargs["env"] = env_str
        if onstart:
            kwargs["onstart_cmd"] = onstart
        if description:
            kwargs["desc"] = description
        if image_login:
            # offers.update_template wants docker_login_repo (just the registry token).
            kwargs["docker_login_repo"] = image_login.split(" ", 1)[0]
        try:
            raw = await self._run_write(self._sdk.update_template, hash_id=hash_id, **kwargs)
        except NotLeaderError:
            raise
        except Exception as exc:
            raise VastAPIError(f"update_template failed: {api_detail(exc)}") from exc
        return raw if isinstance(raw, dict) else {}

    async def delete_template(
        self,
        *,
        hash_id: str | None = None,
        template_id: int | None = None,
    ) -> None:
        self._check_template_write()
        if not hash_id and not template_id:
            raise VastAPIError("delete_template requires hash_id or template_id")
        kwargs: dict[str, Any] = {}
        if template_id is not None:
            kwargs["template_id"] = template_id
        else:
            kwargs["hash_id"] = hash_id
        try:
            await self._run_write(self._sdk.delete_template, **kwargs)
        except NotLeaderError:
            raise
        except Exception as exc:
            if _is_not_found(exc):
                logger.info("Vast.ai template %s already gone", hash_id or template_id)
                return
            raise VastAPIError(f"delete_template failed: {api_detail(exc)}") from exc

    async def create_env_var(self, name: str, value: str) -> dict[str, Any]:
        """Create an account-level Vast.ai env var (POST /secrets/)."""
        try:
            raw = await self._run_write(self._sdk.create_env_var, name=name, value=value)
        except NotLeaderError:
            raise
        except Exception as exc:
            raise VastAPIError(f"create_env_var failed: {_without(value, api_detail(exc))}") from exc
        return raw if isinstance(raw, dict) else {}

    async def update_env_var(self, name: str, value: str) -> dict[str, Any]:
        """Update an existing account-level env var (PUT /secrets/)."""
        try:
            raw = await self._run_write(self._sdk.update_env_var, name=name, value=value)
        except NotLeaderError:
            raise
        except Exception as exc:
            raise VastAPIError(f"update_env_var failed: {_without(value, api_detail(exc))}") from exc
        return raw if isinstance(raw, dict) else {}

    async def delete_env_var(self, name: str) -> None:
        """Delete an account-level env var (DELETE /secrets/). Idempotent."""
        try:
            await self._run_write(self._sdk.delete_env_var, name=name)
        except NotLeaderError:
            raise
        except Exception as exc:
            if _is_not_found(exc):
                logger.info("Vast.ai env var %s already gone", name)
                return
            raise VastAPIError(f"delete_env_var failed: {api_detail(exc)}") from exc

    async def list_env_vars(self) -> dict[str, Any]:
        """Return account env vars keyed by name (values masked — existence check)."""
        try:
            raw = await self._run(self._sdk.show_env_vars, show_values=False)
        except Exception as exc:
            raise VastAPIError(f"show_env_vars failed: {api_detail(exc)}") from exc
        return raw if isinstance(raw, dict) else {}

    async def account_env_names(self) -> set[str]:
        """Names of all account env vars, or an error: never a guess of "none"."""

        def _read() -> Any:
            response = self._sdk_once.client.get("/secrets/")
            response.raise_for_status()
            return response.json()

        try:
            answer = await self._run(_read)
        except Exception as exc:
            raise _read_error("list of account env vars", exc) from exc
        secrets = answer.get("secrets") if isinstance(answer, dict) else None
        if not isinstance(secrets, dict) or answer.get("success") is not True:
            raise VastAPIError("Vast.ai returned no list of account env vars")
        return set(secrets)

    async def destroy_instance(self, instance_id: int) -> None:
        """Destroy a rental of this client's owner. An already gone one is fine.

        A rental labelled for another VastInstance is refused. One without an
        operator label is accepted: rentals from before 0.6 have none, and the
        caller took the id from its own status.
        """
        if self._owner_uid is None:
            raise NotOwnedError(f"no owner given for destroying instance {instance_id}")
        state = await self.get_instance(instance_id)
        # An empty answer is not proof that it is gone: DELETE anyway, a 404 is fine.
        owner = owner_uid(state.label) if state is not None else None
        if owner is not None and owner != self._owner_uid:
            raise NotOwnedError(f"instance {instance_id} belongs to VastInstance uid {owner}")
        await enrollment.revoke_rental(self._owner_uid, instance_id)
        try:
            await self._run_write(self._sdk.destroy_instance, id=instance_id)
        except NotLeaderError:
            raise
        except Exception as exc:
            if _is_not_found(exc):
                logger.info("Instance %s already gone", instance_id)
                return
            raise VastAPIError(f"destroy_instance failed: {api_detail(exc)}") from exc

    @staticmethod
    def _as_list(raw: Any) -> list[dict[str, Any]]:
        if raw is None:
            return []
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict) and "offers" in raw:
            return list(raw["offers"])
        return [raw]

    @staticmethod
    def _extract_instance_id(raw: Any) -> int | None:
        if isinstance(raw, dict):
            for key in ("new_contract", "id", "instance_id"):
                if key in raw and raw[key] is not None:
                    return int(raw[key])
        if isinstance(raw, int):
            return raw
        return None

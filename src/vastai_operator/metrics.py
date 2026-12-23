"""Prometheus metrics of every VastInstance, for alerting through Alertmanager.

The values are read from the Kubernetes API during the scrape and nothing is
kept in memory, except those of the Vast.ai account (see ``account.py``). When that read fails the scrape fails: Prometheus then reports
the operator as down instead of seeing "no problems".
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from wsgiref.simple_server import WSGIServer

from kubernetes import client as k8s_client
from kubernetes import config
from prometheus_client import start_http_server
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector, CollectorRegistry

from . import account, enrollment
from .config import CONFIG
from .problems import current_problems, parse_time, rental_gone

logger = logging.getLogger(__name__)
k8s_config: Any = config  # the kubernetes package has no type hints

API_TIMEOUT_SECONDS = 8  # below Prometheus' default scrape timeout of 10s
PAGE_SIZE = 500
PORT = 8080

ListInstances = Callable[[], Iterable[dict[str, Any]]]


class InstanceLister:
    """Lists VastInstances of all namespaces with its own API client.

    The server answers before kopf has loaded a kubeconfig (a standby waits for
    the leader Lease), so it cannot use the global client configuration.
    """

    def __init__(self) -> None:
        self._api: Any = None
        self._lock = threading.Lock()

    def _client(self) -> Any:
        with self._lock:
            if self._api is None:
                configuration = k8s_client.Configuration()
                load_config(configuration)
                self._api = k8s_client.CustomObjectsApi(k8s_client.ApiClient(configuration))
            return self._api

    def __call__(self) -> Iterator[dict[str, Any]]:
        yield from self._pages(self._client().list_cluster_custom_object, CONFIG.kind_plural)

    def enrollments(self) -> Iterator[dict[str, Any]]:
        yield from self._pages(
            self._client().list_namespaced_custom_object,
            CONFIG.enrollment_namespace,
            enrollment.PLURAL,
        )

    def tunnels(self) -> Iterator[dict[str, Any]]:
        yield from self._pages(self._client().list_cluster_custom_object, "vasttunnels")

    @staticmethod
    def _pages(call: Callable[..., Any], *where: str) -> Iterator[dict[str, Any]]:
        token = ""
        while True:
            page = call(
                CONFIG.api_group,
                CONFIG.api_version,
                *where,
                limit=PAGE_SIZE,
                _continue=token,
                _request_timeout=API_TIMEOUT_SECONDS,
            )
            yield from page.get("items") or []
            token = (page.get("metadata") or {}).get("continue") or ""
            if not token:
                return


def load_config(configuration: Any) -> None:
    try:
        k8s_config.load_incluster_config(client_configuration=configuration)
    except k8s_config.ConfigException:
        k8s_config.load_kube_config(client_configuration=configuration)


class InstanceCollector(Collector):
    def __init__(
        self,
        list_instances: ListInstances,
        is_leader: Callable[[], bool],
        list_enrollments: ListInstances = tuple,
    ) -> None:
        self._list_instances = list_instances
        self._list_enrollments = list_enrollments
        self._is_leader = is_leader

    def describe(self) -> Iterable[Metric]:
        return []  # keeps registration from calling the Kubernetes API

    def collect(self) -> Iterator[Metric]:
        leader = self._is_leader()
        yield GaugeMetricFamily(
            "vastop_leader", "1 on the active operator replica, 0 on a standby.", value=leader
        )
        if leader:  # one source, or every alert would exist once per replica
            yield from _instance_metrics(self._list_instances())
            yield _certificate_metric(self._list_enrollments())
            yield from _account_metrics()


def _instance_metrics(instances: Iterable[dict[str, Any]]) -> list[Metric]:
    key = ["namespace", "vastinstance"]
    info = GaugeMetricFamily(
        "vastop_instance_info",
        "Always 1; phase and Vast.ai rental id of a VastInstance.",
        labels=[*key, "phase", "instance_id"],
    )
    problem = GaugeMetricFamily(
        "vastop_instance_problem",
        "1 while the VastInstance has the problem named by the event label.",
        labels=[*key, "event"],
    )
    last_event = GaugeMetricFamily(
        "vastop_instance_last_event_timestamp_seconds",
        "Unix time at which the event last happened to the VastInstance.",
        labels=[*key, "event"],
    )
    cost = GaugeMetricFamily(
        "vastop_instance_cost_dollars_per_hour",
        "Price of a rental of the VastInstance, GPU and storage. Both rentals are paid"
        " while a replacement is in flight.",
        labels=[*key, "rental"],
    )
    for obj in instances:
        meta = obj["metadata"]
        for rental, price in _costs(obj.get("status") or {}):
            cost.add_metric([meta["namespace"], meta["name"], rental], price)
        if meta.get("deletionTimestamp"):
            continue  # somebody removes it on purpose
        labels = [meta["namespace"], meta["name"]]
        status = obj.get("status") or {}
        rental = status.get("instanceId") or status.get("observedInstanceId") or ""
        info.add_metric([*labels, str(status.get("phase") or "Pending"), str(rental)], 1)
        for event in sorted(current_problems(status)):
            problem.add_metric([*labels, event], 1)
        for event, when in sorted((status.get("lastEvents") or {}).items()):
            happened = parse_time(when)
            if happened is not None:
                last_event.add_metric([*labels, event], happened.timestamp())
    return [info, problem, last_event, cost]


def _costs(status: dict[str, Any]) -> Iterator[tuple[str, float]]:
    """Prices of the rentals that exist now. A lost one leaves its price in status."""
    rented = status.get("instanceId") or status.get("observedInstanceId")
    for rental, exists, key in (
        ("current", rented and not rental_gone(status), "actualCostPerHour"),
        ("replacement", status.get("rolloverInstanceId"), "rolloverCostPerHour"),
    ):
        price = status.get(key)
        if exists and price is not None:
            yield rental, float(price)


def _account_metrics() -> Iterator[Metric]:
    """No personal data in labels. All of it is about the operator's own API key."""
    if not account.polling():
        return
    yield GaugeMetricFamily(
        "vastop_account_last_success_timestamp_seconds",
        "Unix time at which the Vast.ai account of the operator's own API key was last read,"
        " 0 if never.",
        value=account.last_success(),
    )
    reading = account.current()
    if reading is None:
        return
    yield GaugeMetricFamily(
        "vastop_account_credit_dollars",
        "Prepaid credit left on the account of the operator's own API key.",
        value=reading.account.credit,
    )
    yield GaugeMetricFamily(
        "vastop_account_spend_dollars_per_hour",
        "Price of all rentals on that account, also those the operator does not manage.",
        value=reading.spend_per_hour,
    )
    yield GaugeMetricFamily(
        "vastop_account_autobilling_threshold_dollars",
        "Vast.ai charges the saved card when the credit falls below this; 0 if it does not.",
        value=reading.account.autobilling_threshold,
    )


def _certificate_metric(records: Iterable[dict[str, Any]]) -> Metric:
    expiry = GaugeMetricFamily(
        "vastop_worker_certificate_expiry_timestamp_seconds",
        "Unix time at which the latest certificate of a rental expires.",
        labels=["namespace", "vastinstance", "rental_id"],
    )
    for obj in records:
        spec = obj["spec"]
        certificate = (obj.get("status") or {}).get("certificate") or {}
        end = parse_time(certificate.get("notAfter"))
        if end is not None and not spec.get("revokedAt"):
            owner = spec["instance"]
            labels = [owner["namespace"], owner["name"], str(spec["rentalId"])]
            expiry.add_metric(labels, end.timestamp())
    return expiry


def serve(
    port: int = PORT,
    *,
    is_leader: Callable[[], bool] = lambda: True,
    list_instances: ListInstances | None = None,
    collector: Collector | None = None,
) -> WSGIServer:
    """Serve /metrics from a daemon thread, by default those of the operator."""
    registry = CollectorRegistry()
    lister = InstanceLister()
    registry.register(collector or InstanceCollector(
        list_instances or lister, is_leader, lister.enrollments if enrollment.enabled() else tuple
    ))
    server, _ = start_http_server(port, registry=registry)
    logger.info("Serving metrics on port %s", server.server_port)
    return server


def serve_or_warn(**kwargs: Any) -> None:
    """Metrics are not worth stopping the operator for; VastOperatorDown fires."""
    try:
        serve(**kwargs)
    except OSError as exc:
        logger.error("No metrics, cannot listen on port %s: %s", PORT, exc)

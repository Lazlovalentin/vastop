"""Prometheus metrics of every VastInstance, for alerting through Alertmanager.

The values are read from the Kubernetes API during the scrape and nothing is
kept in memory. When that read fails the scrape fails: Prometheus then reports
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

from . import enrollment
from .config import CONFIG
from .problems import current_problems, parse_time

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
    for obj in instances:
        meta = obj["metadata"]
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
    return [info, problem, last_event]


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

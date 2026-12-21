"""Fixtures for the kind e2e suite. Skipped unless VASTOP_E2E_KIND names a kind context.

Prepare once (images must be loaded into the kind cluster):

    kind create cluster --name vastop-test
    docker build -t vastop:e2e . && kind load docker-image --name vastop-test vastop:e2e
    docker build -t vastop-fakevast:e2e tests/fakevast
    kind load docker-image --name vastop-test vastop-fakevast:e2e
    VASTOP_E2E_KIND=kind-vastop-test uv run pytest tests/e2e_kind -v

The upgrade tests also need the released 0.3.9 image in the cluster and its
chart extracted to VASTOP_OLD_CHART (see test_o01_upgrade.py).
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from .harness import NAMESPACE, Cluster, FakeAdmin

CONTEXT = os.environ.get("VASTOP_E2E_KIND", "")

pytestmark = pytest.mark.skipif(not CONTEXT, reason="VASTOP_E2E_KIND not set")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if CONTEXT:
        return
    skip = pytest.mark.skip(reason="VASTOP_E2E_KIND not set")
    for item in items:
        if "e2e_kind" in str(item.fspath):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def cluster() -> Cluster:
    c = Cluster(CONTEXT)
    c.deploy_fake()
    return c


@pytest.fixture(scope="session")
def _admin_session(cluster: Cluster) -> Iterator[FakeAdmin]:
    with cluster.fake_admin() as admin:
        yield admin


@pytest.fixture
def fake(cluster: Cluster, _admin_session: FakeAdmin) -> Iterator[FakeAdmin]:
    """A clean fake and a clean namespace for every test."""
    _clean_crs(cluster)
    _admin_session.reset()
    _admin_session.add_offers(
        {"id": 101, "dph_total": 0.30},
        {"id": 102, "dph_total": 0.35},
        {"id": 103, "dph_total": 0.40},
        {"id": 104, "dph_total": 0.45},
    )
    yield _admin_session
    _clean_crs(cluster)


def _clean_crs(cluster: Cluster) -> None:
    for plural in (
        "vastalerts",
        "vastinstancegroups",
        "vastinstances",
        "vastorders",
        "vasttemplates",
        "vastenvvars",
    ):
        cluster.kubectl(
            "delete",
            f"{plural}.vast.ai",
            "--all",
            "-n",
            NAMESPACE,
            "--wait=true",
            "--timeout=90s",
            check=False,
        )


@pytest.fixture(scope="module")
def fake_operator(cluster: Cluster) -> Cluster:
    """The checkout's operator, installed against the in-cluster fake API."""
    from .harness import CHART

    cluster.install_operator(CHART, "vastop", "e2e")
    return cluster

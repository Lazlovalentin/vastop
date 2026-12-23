"""Launch timeout, failed machines and spend limits on kind + fakevast."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from .harness import CHART, Cluster, FakeAdmin, instance_cr, order_cr, template_cr, wait_until
from .test_o03_placement import _group_cr

LIMIT = 1.0  # what the whole account may cost per hour


@pytest.fixture(scope="module")
def limited(cluster: Cluster) -> Iterator[Cluster]:
    cluster.install_operator(CHART, "vastop", "e2e", config={"maxHourlyCostUSD": LIMIT})
    yield cluster
    cluster.install_operator(CHART, "vastop", "e2e")


def _status(cluster: Cluster, name: str) -> dict[str, Any]:
    return cluster.status("vastinstances", name)


def _spent(fake: FakeAdmin) -> float:
    return sum(row["dph_total"] for row in fake.instances())


def test_a_rental_that_does_not_come_up_moves_and_its_machine_is_remembered(
    limited: Cluster, fake: FakeAdmin
) -> None:
    fake.faults(boot_seconds=9999)
    limited.apply(template_cr("tmpl"), order_cr("order"))
    limited.apply(instance_cr(
        "late", "tmpl", "order", launchTimeoutSeconds=60,
        restartPolicy="Always", restartGraceSeconds=0, minRestartIntervalSeconds=0,
    ))
    first = wait_until(lambda: _status(limited, "late").get("instanceId"), what="first rental")
    machine = _status(limited, "late")["machineId"]
    fake.patch_instance(first, actual_status="created")  # stuck for good
    fake.faults(boot_seconds=2)

    def moved() -> dict[str, Any] | None:
        status = _status(limited, "late")
        done = status.get("phase") == "Running" and status.get("instanceId") != first
        return status if done else None

    status = wait_until(moved, timeout=150, what="the rental moved")
    assert status["machineId"] != machine
    assert "LaunchTimedOut" in status["lastEvents"]
    assert not status.get("launchTimedOut")
    assert [row["id"] for row in fake.instances()] == [status["instanceId"]]
    failed = limited.status("vastorders", "order")["failedMachines"]
    assert [entry["machineId"] for entry in failed] == [machine]

    # The machine is on offer again and the cheapest: the next launch avoids it.
    wait_until(
        lambda: machine in [
            o.get("machineId") for o in limited.status("vastorders", "order")["matchingOffers"]
        ],
        what="the failed machine is on offer again",
    )
    limited.apply(instance_cr("next", "tmpl", "order"))
    other = wait_until(lambda: _status(limited, "next").get("machineId"), what="next rental")
    assert other != machine


def test_the_account_limit_holds_for_a_group_and_gives_way_when_there_is_room(
    limited: Cluster, fake: FakeAdmin
) -> None:
    """0.30 + 0.35 fit below 1.00, the third machine at 0.40 does not."""
    limited.apply(template_cr("tmpl"), order_cr("order"))
    limited.apply(_group_cr("pool", "order", "tmpl", 3))

    def refused() -> dict[str, Any] | None:
        status = limited.status("vastinstancegroups", "pool")
        return status if "spend limit" in str(status.get("message")) else None

    group = wait_until(refused, timeout=120, what="the group reports the limit")
    assert group["phase"] == "Degraded"
    assert "of at most $1.000/h" in group["message"]
    # The refusal can come first: launches on their way count too.
    wait_until(lambda: len(fake.instances()) == 2, what="two rentals")
    assert _spent(fake) <= LIMIT

    limited.patch_spec("vastinstancegroups", "pool", {"replicas": 2})
    wait_until(
        lambda: limited.status("vastinstancegroups", "pool").get("phase") == "Ready",
        timeout=120, what="the group is Ready again",
    )
    assert len(fake.instances()) == 2


def test_an_update_over_the_limit_keeps_the_rental(limited: Cluster, fake: FakeAdmin) -> None:
    """This path destroys first, so the refusal must come before the destroy."""
    limited.apply(template_cr("tmpl"), order_cr("order"))
    limited.apply(instance_cr("one", "tmpl", "order"))
    rental = wait_until(
        lambda: _status(limited, "one").get("phase") == "Running"
        and _status(limited, "one")["instanceId"],
        what="running",
    )
    for offer in (102, 103, 104):
        fake.remove_offer(offer)
    fake.add_offers({"id": 301, "dph_total": 1.5})
    limited.apply(order_cr("dear", price={"maxPerHour": 5.0}, refreshIntervalSeconds=30))
    wait_until(
        lambda: limited.status("vastorders", "dear").get("cheapestOfferId") == 301,
        what="only the dear offer",
    )
    limited.patch_spec("vastinstances", "one", {"orderRef": {"name": "dear"}})
    refusal = wait_until(lambda: _status(limited, "one").get("spendLimit"), what="refusal")
    assert "The rental is kept" in refusal["message"]
    assert [row["id"] for row in fake.instances()] == [rental]

    # 0.95 fits only because the 0.30 of the rental it replaces does not count.
    fake.add_offers({"id": 302, "dph_total": 0.95})
    moved = wait_until(
        lambda: _status(limited, "one").get("instanceId") not in (None, rental)
        and _status(limited, "one"),
        timeout=180, what="the update went through",
    )
    assert moved["offerId"] == 302
    assert [row["id"] for row in fake.instances()] == [moved["instanceId"]]
    assert _spent(fake) <= LIMIT

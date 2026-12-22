"""O03 on kind + fakevast: region limits, host spread, fallback, maxSurge.

The fake answers like Vast.ai: country filter on the server, "State, CC"
geolocation, host/machine ids on every offer. Everything after the search
runs in the real operator pod.
"""

from __future__ import annotations

import time

from .harness import GROUP as API_GROUP
from .harness import (
    HEALTH_CHECK,
    Cluster,
    FakeAdmin,
    order_cr,
    template_cr,
    wait_until,
)
from .harness import VERSION as API_VERSION

SYNC = 4

EAST_WEST = [
    # Two cheap offers on one host in New Jersey: only one may be used.
    {"id": 201, "dph_total": 0.20, "geolocation": "New Jersey, US", "host_id": 7, "machine_id": 70},
    {"id": 202, "dph_total": 0.21, "geolocation": "New Jersey, US", "host_id": 7, "machine_id": 71},
    {"id": 203, "dph_total": 0.30, "geolocation": "Virginia, US", "host_id": 8, "machine_id": 80},
    {"id": 204, "dph_total": 0.10, "geolocation": "California, US", "host_id": 9, "machine_id": 90},
    {"id": 205, "dph_total": 0.12, "geolocation": "Texas, US", "host_id": 10, "machine_id": 100},
    {"id": 206, "dph_total": 0.05, "geolocation": "Czechia, CZ", "host_id": 11, "machine_id": 110},
    {"id": 207, "dph_total": 0.15, "geolocation": "", "host_id": 12, "machine_id": 120},
    {"id": 208, "dph_total": 0.95, "geolocation": "New York, US", "host_id": 13, "machine_id": 130},
]


def _group_cr(name: str, order: str, template: str, replicas: int, **spec: object) -> dict:
    return {
        "apiVersion": f"{API_GROUP}/{API_VERSION}",
        "kind": "VastInstanceGroup",
        "metadata": {"name": name},
        "spec": {
            "replicas": replicas,
            "templateRef": {"name": template},
            "orderRef": {"name": order},
            **spec,
        },
    }


def _seed(fake: FakeAdmin) -> None:
    fake.reset()
    fake.add_offers(*EAST_WEST)


def _east_order(name: str = "east", **placement: object) -> dict:
    return order_cr(
        name,
        price={"maxPerHour": 2.0},
        placement={
            "region": "us-east",
            "unknownLocation": "reject",
            "spreadBy": ["hostId"],
            "maxHourlyCostUSD": 0.90,
            **placement,
        },
    )


def test_us_east_order_status(fake_operator: Cluster, fake: FakeAdmin) -> None:
    c = fake_operator
    _seed(fake)
    c.apply(_east_order(preferredSubdivisions=["VA"]))
    st = wait_until(
        lambda: (s := c.status("vastorders", "east")).get("matchCount") and s, what="east offers"
    )
    ids = [o["id"] for o in st["matchingOffers"]]
    # VA preferred first; NJ next by price; CA/TX/CZ/unknown/over-budget NY dropped.
    assert ids == [203, 201, 202]
    first = st["matchingOffers"][0]
    assert first["country"] == "US" and first["subdivision"] == "VA" and first["preferred"]
    assert first["hostId"] == 8 and first["machineId"] == 80, "fields survive CRD pruning"
    assert st["regionInUse"] == "us-east" and st["fellBackToRegion"] is False
    assert st["rejectedOffers"] == {
        "above maxHourlyCostUSD": 1,
        "subdivision not allowed": 2,
    }, "CZ never returned: countries are filtered server-side; the blank one is not US either"
    assert st["cheapestOfferId"] == 203


def test_group_never_shares_a_host(fake_operator: Cluster, fake: FakeAdmin) -> None:
    c = fake_operator
    _seed(fake)
    c.apply(
        template_cr("pt"),
        _east_order(),
        _group_cr("pg", "east", "pt", 3, instanceTemplate={"healthCheck": HEALTH_CHECK}),
    )
    wait_until(lambda: c.status("vastorders", "east").get("matchCount"), what="offers")
    st = wait_until(
        lambda: (s := c.status("vastinstancegroups", "pg")).get("phase") == "Degraded" and s,
        timeout=120,
        what="group degraded",
    )
    assert "2 placeable offers for 3 replicas" in st["message"]
    rented = wait_until(
        lambda: (r := [i for i in fake.state()["instances"]]) and len(r) == 2 and r,
        timeout=120,
        what="two rentals",
    )
    hosts = sorted(i["host_id"] for i in rented)
    assert hosts == [7, 8], "one NJ offer only: 201 and 202 share host 7"
    time.sleep(SYNC * 3)
    assert len(fake.state()["instances"]) == 2, "the third replica must not double up a host"
    for name in ("pg-0", "pg-1"):
        status = c.status("vastinstances", name)
        if status.get("instanceId"):
            assert status.get("hostId") in (7, 8)


def test_region_outage_falls_back_visibly(fake_operator: Cluster, fake: FakeAdmin) -> None:
    """T19: east has no capacity -> the allowed fallback, flagged in status."""
    c = fake_operator
    _seed(fake)
    for oid in (201, 202, 203, 208):
        fake.remove_offer(oid)
    c.apply(_east_order("east-fb", fallbackRegions=["us-central", "us-west"]))
    st = wait_until(
        lambda: (s := c.status("vastorders", "east-fb")).get("matchCount") and s,
        what="fallback offers",
    )
    assert st["regionInUse"] == "us-central" and st["fellBackToRegion"] is True
    assert [o["id"] for o in st["matchingOffers"]] == [205]


def test_region_outage_without_fallback_refuses(fake_operator: Cluster, fake: FakeAdmin) -> None:
    c = fake_operator
    _seed(fake)
    for oid in (201, 202, 203, 208):
        fake.remove_offer(oid)
    c.apply(template_cr("rt"), _east_order("east-nf"), _group_cr("rg", "east-nf", "rt", 1))
    st = wait_until(
        lambda: (s := c.status("vastorders", "east-nf")).get("phase") == "NoMatch" and s,
        what="no match",
    )
    assert st["fellBackToRegion"] is False and st["regionInUse"] == "us-east"
    time.sleep(SYNC * 3)
    assert fake.state()["instances"] == [], "no silent move outside the policy"


def test_group_blue_green_respects_max_surge(fake_operator: Cluster, fake: FakeAdmin) -> None:
    c = fake_operator
    fake.reset()
    fake.add_offers(
        *[
            {
                "id": 300 + i,
                "dph_total": 0.2 + i / 100,
                "geolocation": "Ohio, US",
                "host_id": 30 + i,
                "machine_id": 300 + i,
            }
            for i in range(6)
        ]
    )
    c.apply(
        template_cr("st"),
        order_cr("so", placement={"region": "us-east", "spreadBy": ["hostId"]}),
        _group_cr(
            "sg",
            "so",
            "st",
            3,
            maxSurge=1,
            instanceTemplate={
                "healthCheck": HEALTH_CHECK,
                "updateStrategy": {"type": "BlueGreen", "timeoutSeconds": 300},
            },
        ),
    )
    wait_until(
        lambda: c.status("vastinstancegroups", "sg").get("readyReplicas") == 3,
        timeout=180,
        what="3 ready",
    )
    c.patch_spec("vasttemplates", "st", {"env": {"RELEASE": "v2"}})

    peak = 0
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        children = [c.status("vastinstances", f"sg-{i}") for i in range(3)]
        peak = max(peak, sum(1 for s in children if s.get("rolloverInstanceId")))
        if all(s.get("resolvedTemplate") == "st@2" for s in children):
            break
        time.sleep(1)
    else:
        raise AssertionError("group did not finish the blue-green update")
    assert peak == 1, f"maxSurge=1 but {peak} replacements ran at once"
    assert len(fake.state()["instances"]) == 3, "every blue was destroyed after promotion"

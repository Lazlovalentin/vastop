"""O02 on kind + fakevast: versioned templates, retention, delete guard, policy."""

from __future__ import annotations

import time

from .harness import Cluster, FakeAdmin, instance_cr, order_cr, template_cr, wait_until

SYNC = 4


def _template_posts(fake: FakeAdmin) -> list[dict]:
    return [
        c
        for c in fake.state()["calls"]
        if c["method"] == "POST" and c["path"] == "/api/v0/template/"
    ]


def _vast_templates(fake: FakeAdmin) -> set[str]:
    return {t["hash_id"] for t in fake.state()["templates"]}


def test_release_retention_and_cleanup(fake_operator: Cluster, fake: FakeAdmin) -> None:
    c = fake_operator
    c.apply(template_cr("rel-t", retainPrevious=0), order_cr("rel-o"))
    v1 = wait_until(
        lambda: c.status("vasttemplates", "rel-t").get("vastTemplateHash"), what="v1 registered"
    )
    assert c.status("vasttemplates", "rel-t")["phase"] == "Ready"
    wait_until(lambda: c.status("vastorders", "rel-o").get("matchCount"), what="offers")
    c.apply(instance_cr("rel-i", "rel-t", "rel-o"))
    wait_until(
        lambda: c.status("vastinstances", "rel-i").get("phase") == "Running",
        what="instance running",
    )

    c.patch_spec("vasttemplates", "rel-t", {"image": "registry.example/worker:v2"})
    v2 = wait_until(
        lambda: (h := c.status("vasttemplates", "rel-t").get("vastTemplateHash")) != v1 and h,
        what="v2 registered",
    )
    # The Recreate strategy moves the instance to v2; afterwards nothing uses v1.
    wait_until(
        lambda: c.status("vastinstances", "rel-i").get("resolvedTemplate") == "rel-t@2",
        what="instance on v2",
    )
    wait_until(lambda: v1 not in _vast_templates(fake), timeout=60, what="v1 pruned")
    assert v2 in _vast_templates(fake)
    assert c.status("vasttemplates", "rel-t")["previousTemplates"] == []


def test_referenced_template_is_not_deleted(fake_operator: Cluster, fake: FakeAdmin) -> None:
    c = fake_operator
    c.apply(template_cr("ref-t"), order_cr("ref-o"))
    h = wait_until(
        lambda: c.status("vasttemplates", "ref-t").get("vastTemplateHash"), what="registered"
    )
    wait_until(lambda: c.status("vastorders", "ref-o").get("matchCount"), what="offers")
    c.apply(instance_cr("ref-i", "ref-t", "ref-o"))
    wait_until(lambda: c.status("vastinstances", "ref-i").get("phase") == "Running", what="running")

    c.delete("vasttemplates", "ref-t", wait=False)
    time.sleep(SYNC * 3)
    obj = c.get("vasttemplates", "ref-t")
    assert obj is not None and obj["metadata"].get("deletionTimestamp"), "held by finalizer"
    assert h in _vast_templates(fake)

    c.delete("vastinstances", "ref-i")
    wait_until(
        lambda: c.get("vasttemplates", "ref-t") is None,
        timeout=90,
        what="template deleted after its user went away",
    )
    assert h not in _vast_templates(fake)


def test_enforced_policy_rejects_latest_without_api_call(
    fake_operator: Cluster, fake: FakeAdmin
) -> None:
    c = fake_operator
    c.apply(template_cr("pol-t", image="registry.example/worker:latest", policy={"enforce": True}))
    st = wait_until(
        lambda: (s := c.status("vasttemplates", "pol-t")).get("phase") == "Invalid" and s,
        what="Invalid",
    )
    assert "latest" in st["message"]
    assert _template_posts(fake) == []


def test_unenforced_findings_are_reported(fake_operator: Cluster, fake: FakeAdmin) -> None:
    c = fake_operator
    c.apply(template_cr("aud-t", env={"REDIS_URL": "redis://:pw@10.0.0.1:6379/0"}))
    st = wait_until(
        lambda: (s := c.status("vasttemplates", "aud-t")).get("phase") == "Ready" and s,
        what="Ready",
    )
    assert st["policyFindings"] == ["env REDIS_URL looks like a credential"]
    assert "pw@" not in str(st)


def test_template_deleted_outside_is_detected(fake_operator: Cluster, fake: FakeAdmin) -> None:
    c = fake_operator
    c.apply(template_cr("ext-t"))
    wait_until(lambda: c.status("vasttemplates", "ext-t").get("phase") == "Ready", what="Ready")
    fake.reset()  # wipes the template on the "Vast.ai" side
    st = wait_until(
        lambda: (s := c.status("vasttemplates", "ext-t")).get("phase") == "Failed" and s,
        timeout=60,
        what="Failed after external delete",
    )
    assert "no longer exists" in st["message"]

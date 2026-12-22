"""The Helm chart ships its own copy of the CRDs; it must match deploy/crds.

Flux installs the chart copy, the tests and the raw manifests use the other.
0.3.9 shipped a chart copy without orderRef.offerId, so clusters installed
from the chart silently pruned VastInstanceGroup's offer pins.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("crd_drift", ROOT / "scripts" / "crd_drift.py")
assert _spec and _spec.loader
crd_drift = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(crd_drift)


def test_helm_crds_match_raw_crds() -> None:
    raw = crd_drift.load_dir(crd_drift.RAW_DIR)
    helm = crd_drift.load_dir(crd_drift.HELM_DIR)
    assert set(raw) == set(helm)
    for name in raw:
        assert crd_drift.diff(raw[name], helm[name]) == [], name


def test_every_crd_kind_is_served_by_a_handler_module() -> None:
    plurals = {name.split(".", 1)[0] for name in crd_drift.load_dir(crd_drift.RAW_DIR)}
    sources = "".join(
        p.read_text() for folder in ("handlers", "cloudflare")
        for p in (ROOT / "src" / "vastai_operator" / folder).glob("*.py")
    )
    plurals -= {"vastenrollments"}  # no handler: enrollment.py and the service use it
    missing = [p for p in plurals if f'"{p}"' not in sources]
    assert not missing, f"CRDs without a handler: {missing}"


def test_diff_reports_added_removed_and_changed() -> None:
    left = {"a": 1, "b": 2, "c": 3}
    right = {"a": 1, "b": 5, "d": 4}
    assert crd_drift.diff(left, right) == ["  ~ b: 2 -> 5", "  - c", "  + d"]


def test_flatten_keys_named_lists_by_name() -> None:
    flat = crd_drift._flatten({"versions": [{"name": "v1", "served": True}], "x": [1, 2]})
    assert flat == {"versions[v1].name": "v1", "versions[v1].served": True, "x": [1, 2]}


def _spec_schema(plural: str) -> dict:
    import yaml

    for path in Path(crd_drift.RAW_DIR).glob("*.yaml"):
        crd = yaml.safe_load(path.read_text())
        if crd["spec"]["names"]["plural"] == plural:
            schema = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]
            return schema["properties"]["spec"]
    raise AssertionError(f"no CRD for {plural}")


def _assert_kept(schema: dict, value: object, path: str) -> None:
    """Every key in ``value`` must be in ``schema``; the API server drops the rest."""
    if not isinstance(value, dict) or schema.get("x-kubernetes-preserve-unknown-fields"):
        return
    props = schema.get("properties") or {}
    for key, sub in value.items():
        assert key in props, f"{path}.{key} is not in the CRD schema and would be pruned"
        _assert_kept(props[key], sub, f"{path}.{key}")


def test_group_child_spec_survives_pruning() -> None:
    """A child field missing from the VastInstance schema is silently dropped.

    Seen live: spec.surge.spreadBy was pruned, so replacements ignored the
    siblings' hosts and two replicas ended up on one host."""
    from vastai_operator.handlers import group

    pool = group.Pool([], ("hostId", "machineId"))
    surge_spec = group._surge_spec("g", {"maxSurge": 2}, pool)
    spec = {"templateRef": {"name": "t", "version": "0.0.1"}, "apiKeySecretRef": {"name": "s"}}
    body = group._child_body(
        "g", "uid", "g-0", "ns", spec, "o", 7, surge_spec,
        group.Revision.of(spec, {"fullName": "t-v0.0.1"}),
    )
    _assert_kept(_spec_schema("vastinstances"), body["spec"], "spec")

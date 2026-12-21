"""Compare CRD schemas: raw manifests, the Helm chart copy, and a live cluster.

Usage:
    python scripts/crd_drift.py                      # raw vs Helm only
    python scripts/crd_drift.py --context kind-test  # also vs the live cluster
    python scripts/crd_drift.py --ref v0.3.9         # also vs a git tag

Prints every schema path that exists in one source but not another, or whose
leaf value differs. Exits 1 when the raw and Helm copies disagree, because
the chart is what Flux installs and the raw copy is what tests read.
Differences against the cluster or a tag are reported, not failed on: they
are the upgrade delta to review.

Reads only. It never applies anything to a cluster.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "deploy" / "crds"
HELM_DIR = ROOT / "deploy" / "helm" / "vastai-operator" / "crds"

# Fields the API server adds on its own; they are not part of our manifests.
_SERVER_SIDE = {"conversion"}
_SERVER_SIDE_PATHS = {"names.listKind"}


def _flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(node, dict):
        for key, value in node.items():
            out.update(_flatten(value, f"{prefix}.{key}" if prefix else key))
    elif isinstance(node, list) and all(isinstance(x, dict) and "name" in x for x in node):
        for item in node:
            out.update(_flatten(item, f"{prefix}[{item['name']}]"))
    else:
        out[prefix] = node
    return out


def _spec_of(doc: dict[str, Any]) -> dict[str, Any]:
    spec = dict(doc.get("spec") or {})
    for key in _SERVER_SIDE:
        spec.pop(key, None)
    return spec


def load_dir(directory: Path) -> dict[str, dict[str, Any]]:
    """Map CRD name (plural.group) to its flattened spec."""
    result: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.glob("*.yaml")):
        doc = yaml.safe_load(path.read_text())
        result[doc["metadata"]["name"]] = _flatten(_spec_of(doc))
    return result


def load_git_ref(ref: str, rel_dir: str = "deploy/crds") -> dict[str, dict[str, Any]]:
    names = subprocess.run(
        ["git", "-C", str(ROOT), "ls-tree", "--name-only", f"{ref}:{rel_dir}"],
        check=True, capture_output=True, text=True,
    ).stdout.split()
    result: dict[str, dict[str, Any]] = {}
    for name in names:
        if not name.endswith(".yaml"):
            continue
        text = subprocess.run(
            ["git", "-C", str(ROOT), "show", f"{ref}:{rel_dir}/{name}"],
            check=True, capture_output=True, text=True,
        ).stdout
        doc = yaml.safe_load(text)
        result[doc["metadata"]["name"]] = _flatten(_spec_of(doc))
    return result


def load_cluster(context: str, names: list[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name in names:
        proc = subprocess.run(
            ["kubectl", "--context", context, "get", "crd", name, "-o", "json"],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            continue
        flat = _flatten(_spec_of(json.loads(proc.stdout)))
        result[name] = {k: v for k, v in flat.items() if k not in _SERVER_SIDE_PATHS}
    return result


def diff(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for key in sorted(set(left) | set(right)):
        if key not in right:
            lines.append(f"  - {key}")
        elif key not in left:
            lines.append(f"  + {key}")
        elif left[key] != right[key]:
            lines.append(f"  ~ {key}: {left[key]!r} -> {right[key]!r}")
    return lines


def compare(
    label: str, left: dict[str, dict[str, Any]], right: dict[str, dict[str, Any]]
) -> int:
    """Print the differences between two CRD sets; return how many there were."""
    total = 0
    for name in sorted(set(left) | set(right)):
        if name not in right:
            print(f"[{label}] {name}: missing on the right")
            total += 1
            continue
        if name not in left:
            print(f"[{label}] {name}: only on the right")
            total += 1
            continue
        lines = diff(left[name], right[name])
        if lines:
            print(f"[{label}] {name}: {len(lines)} difference(s)")
            print("\n".join(lines))
            total += len(lines)
    if total == 0:
        print(f"[{label}] identical")
    return total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--context", help="kubectl context to read live CRDs from")
    parser.add_argument("--ref", help="git ref to compare the raw CRDs against")
    args = parser.parse_args(argv)

    raw = load_dir(RAW_DIR)
    helm = load_dir(HELM_DIR)
    status = 1 if compare("raw -> helm", raw, helm) else 0

    if args.ref:
        compare(f"{args.ref} -> raw", load_git_ref(args.ref), raw)
    if args.context:
        compare(f"{args.context} -> raw", load_cluster(args.context, sorted(raw)), raw)
    return status


if __name__ == "__main__":
    sys.exit(main())

"""The template contract shared with the repository that publishes templates.

``fixtures/template_releases.json`` and ``template_release.py`` are the same
files in both repositories. MARKER stands for a secret: it may appear in the
input and never in a problem or a result.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from vastai_operator import template_release as contract
from vastai_operator.template_release import ReleaseError, Template

FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "template_releases.json").read_text()
)
CREATOR = FIXTURES["creatorId"]
RELEASES = FIXTURES["releases"]
MEDIA_1, MEDIA_2, FLYAWAYS, HEALTH = RELEASES
NAME = "media-5090-v0.0.1"


def _title(case: dict[str, Any]) -> str:
    return case["title"]


def _select(*rows: dict[str, Any]) -> Template:
    return contract.select_template(rows, NAME, CREATOR)


def _row(**changes: Any) -> dict[str, Any]:
    return {**MEDIA_1["readback"], **changes}


def test_both_repositories_have_the_same_contract_file() -> None:
    content = Path(contract.__file__).read_bytes()
    assert hashlib.sha256(content).hexdigest() == FIXTURES["contractSha256"], (
        "template_release.py changed: update the fixtures and copy both files to the other repo"
    )


# ---------- name and version ----------


@pytest.mark.parametrize("version", ["0.0.1", "0.0.2", "0.1.0", "1.0.0", "10.20.30"])
def test_full_name(version: str) -> None:
    assert contract.full_name("media-5090", version) == f"media-5090-v{version}"


@pytest.mark.parametrize("case", FIXTURES["invalidReferences"], ids=_title)
def test_invalid_reference(case: dict[str, Any]) -> None:
    with pytest.raises(ReleaseError) as caught:
        contract.full_name(case["name"], case["version"])
    assert len(caught.value.problems) == 1
    assert case["problem"] in str(caught.value)


# ---------- manifest ----------


@pytest.mark.parametrize("case", RELEASES, ids=_title)
def test_manifest_and_readback_give_the_same_fingerprint(case: dict[str, Any]) -> None:
    manifest, readback = case["manifest"], case["readback"]
    name = contract.full_name(manifest["name"], manifest["version"])
    config = contract.config_from_manifest(manifest, case["image"])
    assert config == case["config"]
    assert contract.fingerprint(name, config) == case["fingerprint"]

    template = contract.select_template([readback], name, CREATOR)
    assert contract.drift(config, template.config) == []
    assert template.fingerprint == case["fingerprint"]
    assert (template.id, template.hash_id) == (readback["id"], readback["hash_id"])
    assert "MARKER" not in repr(template)


def test_releases_on_one_image_are_different() -> None:
    assert MEDIA_1["image"] == MEDIA_2["image"] == FLYAWAYS["image"]
    assert len({case["fingerprint"] for case in RELEASES}) == len(RELEASES)


def test_order_does_not_change_the_fingerprint() -> None:
    manifest = copy.deepcopy(MEDIA_1["manifest"])
    manifest["env"] = dict(reversed(manifest["env"].items()))
    manifest["ports"].reverse()
    config = contract.config_from_manifest(manifest, MEDIA_1["image"])
    assert contract.fingerprint(NAME, config) == MEDIA_1["fingerprint"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("onstart", "/app/other.sh"), ("diskGB", 121), ("ports", [8000]), ("runtype", "args"),
        ("env", {}), ("privateImage", False),
    ],
)
def test_every_field_changes_the_fingerprint(field: str, value: Any) -> None:
    manifest = {**MEDIA_1["manifest"], field: value}
    config = contract.config_from_manifest(manifest, MEDIA_1["image"])
    assert contract.fingerprint(NAME, config) != MEDIA_1["fingerprint"]


def test_name_and_image_digest_change_the_fingerprint() -> None:
    config = MEDIA_1["config"]
    other_image = {**config, "image": config["image"].replace("a" * 64, "d" * 64)}
    assert contract.fingerprint(NAME, other_image) != MEDIA_1["fingerprint"]
    assert contract.fingerprint("media-5090-v0.0.2", config) != MEDIA_1["fingerprint"]


@pytest.mark.parametrize("case", FIXTURES["invalidManifests"], ids=_title)
def test_invalid_manifest(case: dict[str, Any]) -> None:
    manifest = copy.deepcopy(MEDIA_1["manifest"])
    target = manifest
    for key in case["path"][:-1]:
        target = target[key]
    target[case["path"][-1]] = case["value"]
    with pytest.raises(ReleaseError) as caught:
        contract.config_from_manifest(manifest, MEDIA_1["image"])
    assert case["problem"] in str(caught.value)
    assert "MARKER" not in str(caught.value)


@pytest.mark.parametrize(
    "image",
    [
        "", "registry.example.com/team/body-reshape-worker-vast:v8.3.0",
        "registry.example.com/team/body-reshape-worker-vast@sha256:" + "a" * 64,
        "registry.example.com/other/image:v8.3.0@sha256:" + "a" * 64,
    ],
)
def test_pushed_image_needs_tag_digest_and_the_same_repository(image: str) -> None:
    with pytest.raises(ReleaseError, match="the pushed image is not"):
        contract.config_from_manifest(MEDIA_1["manifest"], image)


def test_args_needs_a_command() -> None:
    with pytest.raises(ReleaseError, match="runtype args needs onstart"):
        contract.config_from_manifest({**HEALTH["manifest"], "onstart": None}, HEALTH["image"])


# ---------- lookup ----------


def test_search_asks_for_the_exact_name_and_owner() -> None:
    assert contract.search_query(NAME, CREATOR) == {
        "name": {"eq": NAME}, "creator_id": {"eq": CREATOR},
    }


def test_the_same_template_on_two_pages_is_one_template() -> None:
    assert _select(_row(), _row()).id == MEDIA_1["readback"]["id"]


def test_foreign_template_with_our_name_does_not_get_in_the_way() -> None:
    assert _select(_row(id=9, creator_id=7), _row()).id == MEDIA_1["readback"]["id"]


@pytest.mark.parametrize(
    ("rows", "reason", "problem"),
    [
        ([], "TemplateNotFound", "has no template"),
        ([_row(name="media-5090-v0.0.10")], "TemplateNotFound", "has no template"),
        ([_row(name="Media-5090-v0.0.1")], "TemplateNotFound", "has no template"),
        ([_row(creator_id=7)], "TemplateRejected", "another account"),
        ([_row(creator_id=None)], "TemplateRejected", "another account"),
        ([_row(), _row(id=9)], "TemplateAmbiguous", "2 templates"),
        ([_row(private=False)], "TemplateRejected", "not private"),
        ([_row(private=None)], "TemplateRejected", "not private"),
        ([_row(hash_id="")], "TemplateRejected", "no usable id and hash"),
        ([_row(id="501")], "TemplateRejected", "no usable id and hash"),
        ([_row(vm=True)], "TemplateRejected", "template sets vm"),
        ([_row(args_str="MARKER")], "TemplateRejected", "template sets args_str"),
        ([_row(image="registry.example.com/w:v1")], "TemplateRejected", "@sha256"),
        ([_row(recommended_disk_space=1.5)], "TemplateRejected", "disk must be"),
        ([_row(recommended_disk_space=None)], "TemplateRejected", "disk must be"),
        ([_row(env="-e HF_TOKEN=MARKER")], "TemplateRejected", "HF_TOKEN looks like a credential"),
        ([_row(env="-e A=1 -e A=MARKER")], "TemplateRejected", "docker options"),
        ([_row(env="-e MARKER")], "TemplateRejected", "docker options"),
        ([_row(env="-p 80:MARKER")], "TemplateRejected", "docker options"),
        ([_row(env="-p 80:81")], "TemplateRejected", "docker options"),
        ([_row(env="--entrypoint MARKER")], "TemplateRejected", "docker options"),
        ([_row(env="-e A=1 --privileged")], "TemplateRejected", "docker options"),
        ([_row(env="-e 'A=MARKER")], "TemplateRejected", "unbalanced quotes"),
    ],
)
def test_refused_search_result(rows: list[dict[str, Any]], reason: str, problem: str) -> None:
    with pytest.raises(ReleaseError) as caught:
        _select(*rows)
    assert caught.value.reason == reason
    assert problem in str(caught.value)
    assert "MARKER" not in str(caught.value)


@pytest.mark.parametrize(
    "field", ["id", "hash_id", "private", "image", "runtype", "env", "onstart",
              "recommended_disk_space", "docker_login_repo"],
)
def test_incomplete_readback_is_refused(field: str) -> None:
    row = _row()
    del row[field]
    with pytest.raises(ReleaseError, match=f"did not return {field}"):
        _select(row)


@pytest.mark.parametrize(
    ("changes", "difference"),
    [
        ({"image": MEDIA_1["image"].replace("a" * 64, "d" * 64)}, "image differs"),
        ({"onstart": "echo MARKER"}, "onstart differs"),
        ({"onstart": ""}, "onstart differs"),
        ({"docker_login_repo": ""}, "registry differs"),
        ({"env": "-e NUM_MEDIA_WORKERS=MARKER"}, "env NUM_MEDIA_WORKERS differs"),
        ({"env": None}, "env NUM_MEDIA_WORKERS missing on Vast.ai"),
        ({"env": "-e EXTRA=MARKER"}, "env EXTRA not declared in the template"),
        ({"recommended_disk_space": 10.0}, "disk_gb differs"),
    ],
)
def test_changed_template_is_drift(changes: dict[str, Any], difference: str) -> None:
    template = _select(_row(**changes))
    found = contract.drift(MEDIA_1["config"], template.config)
    assert difference in found
    assert "MARKER" not in " ".join(found)
    assert template.fingerprint != MEDIA_1["fingerprint"]

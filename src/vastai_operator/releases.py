"""Find the Vast.ai template of a versioned ``templateRef``.

Every launch asks Vast.ai for the exact name and the trusted owner, checks the
answer against the contract and the operator's policy, and compares it with
the binding this object already has for that version. The result is reported as
the condition ``TemplateResolved``; its reason tells why a launch waits. A
failed lookup only stops launches: nothing here touches a rental.

The next attempt after a failure is kept in ``status.templateLookup``, so that
timers, retries and a restarted operator share one backoff.
"""

from __future__ import annotations

import datetime as dt
import random
from collections.abc import Iterable, Mapping
from typing import Any

import kopf

from . import account_env, enrollment, operations
from .config import CONFIG
from .operations import Journal
from .resolver import TemplateSpec, is_versioned, resolve_api_key
from .template_policy import TemplatePolicy
from .template_release import (
    ReleaseError,
    Template,
    config_problems,
    full_name,
    select_template,
    spec_hash,
)
from .timeutils import seconds_since
from .vast_client import InstanceState, VastAPIError, VastClient, args_for_onstart

CONDITION = "TemplateResolved"
LOOKUP_FAILED = "TemplateLookupFailed"
DRIFTED = "TemplateDrifted"

BACKOFF_SECONDS = 15.0
MAX_BACKOFF_SECONDS = 600.0

# Bindings this object holds, newest use first: what serves, what a launch was
# started for, and what served before (for a rollback). A group's child also
# has the group's binding, in spec.templateBinding.
_PINS = ("templateBinding", "candidateTemplateBinding", "previousTemplateBinding")


class TemplateUnresolved(kopf.TemporaryError):
    """No launch until the template is confirmed; ``reason`` is the condition's."""

    def __init__(self, reason: str, message: str, delay: float) -> None:
        super().__init__(f"{reason}: {message}", delay=delay)
        self.reason = reason


def launch_request(spec: Mapping[str, Any]) -> str:
    """Digest of everything in a manifest that decides what a rental runs.

    Cheap to compare on every tick; only a difference needs a search.
    """
    return spec_hash({
        "policy": CONFIG.release_policy.version,
        "template": dict(spec["templateRef"]),
        "onstart": spec.get("onstartOverride"),
        "env": spec.get("envOverrides") or {},
    })


async def resolve(client: VastClient, spec: Mapping[str, Any], journal: Journal) -> TemplateSpec:
    ref, status, request = spec["templateRef"], journal.seen, launch_request(spec)
    lookup = status.get("templateLookup") or {}
    if lookup.get("request") != request:
        lookup = {}  # a corrected manifest does not wait for the old one
    wait = -(seconds_since(lookup.get("retryAt")) or 0.0)
    if wait > 0:
        message = f"{_condition(status).get('message')} (waiting to search again)"
        raise TemplateUnresolved(str(lookup["reason"]), message, delay=wait)

    retry_after = None
    try:
        template = await _find(client, spec, journal.ref.namespace)
        binding = _binding(ref, template)
        _check_pins([spec.get("templateBinding"), *map(status.get, _PINS)], binding)
        config = _launch_config(spec, template)
        await _check_account_env(client, spec, journal.ref.namespace)
    except ReleaseError as exc:
        reason, message = exc.reason, str(exc)
    except VastAPIError as exc:
        reason, retry_after = LOOKUP_FAILED, exc.retry_after
        message = f"{exc} ({exc.status_code or 'no answer'})"
    else:
        await _report(journal, status, "True", CONDITION, f"Using {template.name}", None)
        return _template_spec(spec, config, binding)

    failures = int(lookup.get("failures") or 0) + 1
    delay = max(_backoff(failures), retry_after or 0.0)
    retry_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=delay)
    await _report(journal, status, "False", reason, message, {
        "request": request, "reason": reason, "failures": failures,
        "retryAt": retry_at.isoformat(),
    })
    raise TemplateUnresolved(reason, message, delay=delay)


async def _find(client: VastClient, spec: Mapping[str, Any], namespace: str) -> Template:
    ref = spec["templateRef"]
    wanted = full_name(ref["name"], ref["version"])
    creator_id = CONFIG.release_policy.creator_id(spec, namespace)
    if creator_id is None:
        raise ReleaseError(["the operator has no trusted creator id for this account"])
    role = CONFIG.release_policy.roles.get(ref["name"])
    if role is None:
        raise ReleaseError([f"the operator's policy has no role {ref['name']}"])
    rows = await client.find_templates(wanted, creator_id=creator_id)
    template = select_template(rows, wanted, creator_id)
    # The launch names the hash, so the content must be that of the hash.
    rows = await client.find_templates(wanted, creator_id=creator_id, hash_id=template.hash_id)
    if select_template(rows, wanted, creator_id) != template:
        raise ReleaseError(["the template changed while it was read"], DRIFTED)
    problems = role.problems(template.config)
    if problems:
        raise ReleaseError(problems)
    return template


async def _check_account_env(
    client: VastClient, spec: Mapping[str, Any], namespace: str
) -> None:
    api_key = resolve_api_key(dict(spec), namespace)
    role = CONFIG.release_policy.roles[spec["templateRef"]["name"]]
    problems = await account_env.problems(client, api_key, role)
    if problems:
        raise ReleaseError(problems)


def _binding(ref: Mapping[str, Any], template: Template) -> dict[str, Any]:
    return {
        "name": ref["name"],
        "version": ref["version"],
        "fullName": template.name,
        "creatorId": template.creator_id,
        "id": template.id,
        "hashId": template.hash_id,
        "fingerprint": template.fingerprint,
    }


def _check_pins(pins: Iterable[Any], binding: Mapping[str, Any]) -> None:
    """A version never changes: other content under the same name is refused."""
    for pin in pins:
        if not pin or pin.get("fullName") != binding["fullName"]:
            continue
        changed = sorted(field for field in binding if pin.get(field) != binding[field])
        if changed:
            raise ReleaseError(
                [f"{binding['fullName']} is not what was used before: {', '.join(changed)} "
                 "changed"], DRIFTED,
            )


def _launch_config(spec: Mapping[str, Any], template: Template) -> dict[str, Any]:
    """The template with the overrides of the manifest, as far as they are allowed."""
    onstart, env = spec.get("onstartOverride"), spec.get("envOverrides") or {}
    config = {**template.config, "env": {**template.config["env"], **env}}
    if onstart is not None:
        config["onstart"] = onstart
    role = CONFIG.release_policy.roles[spec["templateRef"]["name"]]
    problems = role.override_problems(onstart, env) + config_problems(config)
    if problems:
        raise ReleaseError(problems)
    return config


def _template_spec(
    spec: Mapping[str, Any], config: dict[str, Any], binding: dict[str, Any]
) -> TemplateSpec:
    return TemplateSpec(
        name=binding["name"],
        generation=0,
        image=config["image"],
        disk_gb=config["disk_gb"],
        env=dict(config["env"]),
        onstart=config["onstart"],
        ssh_key=None,
        runtype=config["runtype"],
        template_hash_id=binding["hashId"],
        template_phase="Ready",
        policy=TemplatePolicy(enforce=True),
        binding=binding,
        enroll=CONFIG.release_policy.roles[binding["name"]].enrollment,
        launch_request=launch_request(spec),
        # The effective values: an override that repeats the template's own
        # value does not make another revision.
        launch_revision="sha256:" + spec_hash({
            "policy": CONFIG.release_policy.version,
            "hash": binding["hashId"],
            "fingerprint": binding["fingerprint"],
            "config": config,
        }),
    )


def _backoff(failures: int) -> float:
    delay = min(BACKOFF_SECONDS * 2.0 ** min(failures - 1, 10), MAX_BACKOFF_SECONDS)
    return delay * random.uniform(0.8, 1.2)


def _condition(status: Mapping[str, Any]) -> dict[str, Any]:
    found = (c for c in status.get("conditions") or [] if c.get("type") == CONDITION)
    return next(found, {})


async def _report(
    journal: Journal, status: Mapping[str, Any], value: str, reason: str, message: str,
    lookup: dict[str, Any] | None,
) -> None:
    conditions, old = list(status.get("conditions") or []), _condition(status)
    if lookup is None and (old.get("status"), old.get("message")) == (value, message):
        return
    condition = {
        "type": CONDITION, "status": value, "reason": reason, "message": message,
        "lastTransitionTime": (
            old["lastTransitionTime"] if old.get("status") == value
            else dt.datetime.now(dt.UTC).isoformat()
        ),
    }
    await operations.store(journal.ref, {
        "conditions": [c for c in conditions if c.get("type") != CONDITION] + [condition],
        "templateLookup": lookup,
    })


def runs_template(state: InstanceState, template: TemplateSpec) -> bool:
    """Whether a rental from before versions already is what ``template`` launches.

    Its status has no launch revision, so the answer comes from the rental.
    Anything unknown or different means no: then it is replaced as usual.
    """
    if state.template_hash != template.template_hash_id or state.image != template.image:
        return False
    command = args_for_onstart(template.onstart or "")
    same_command = (
        list(state.args) == command if template.runtype == "args"
        else state.onstart == template.onstart
    )
    if state.env is None or not same_command:
        return False
    account = CONFIG.release_policy.account_env
    own = {name: value for name, value in state.env.items() if name not in account}
    return own == template.env


async def prepare(
    client: VastClient, spec: Mapping[str, Any], journal: Journal
) -> TemplateSpec | None:
    """Before a rental is destroyed to replace it: would the launch be allowed?

    Returns the confirmed template, so that the launch right after the destroy
    does not depend on a second search. None for a VastTemplate reference.
    """
    template = await resolve(client, spec, journal) if is_versioned(spec) else None
    await journal.open(client)
    if template is not None and template.enroll:
        await enrollment.preflight(journal.ref, template)
    return template

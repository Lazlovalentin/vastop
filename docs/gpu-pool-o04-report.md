# GPU pool card O04: report

One active operator, no repeated paid calls, ObserveOnly. Built on 0.5.0
(`feat/gpu-pool-operator`), released as 0.6.0. No production change.

Evidence classes: **mock** (stubbed API), **local integration** (real SDK over
HTTP against `tests/fakevast`, or real processes against the kind API server),
**real** (Vast.ai account).

## Design

| Risk | Answer | Code |
|---|---|---|
| Two replicas work at once | Lease taken in kopf's startup; a standby watches nothing. Lost Lease → process exits | `leadership.py` |
| A paused leader resumes a paid call (T13) | The Lease is re-read before and after every Vast.ai write | `VastClient._run_write` |
| Two handlers of one object overlap | One at a time per UID, on a snapshot of the live object, result stored before the next starts | `operations.exclusive` |
| A create succeeds but its result is lost (T01, T14) | Intent with a unique label is stored first (compare-and-swap); the next run looks the label up and adopts | `operations.py` |
| The outcome stays unknown | Wait 180 s (longer than the SDK's 120 s timeout), only then launch again | `operations.settle` |
| Several candidates | No new rentals, nothing destroyed, `status.operationBlocked`, VastAlert `OperationBlocked` | `operations.py`, `alert.py` |
| Destroying somebody else's rental (T20) | `destroy_instance` reads the label first and refuses another owner's UID | `vast_client.py` |
| Rentals without ownership | `managementPolicy: ObserveOnly`, id kept in `observedInstanceId` | `handlers/instance.py` |
| maxSurge after a failover | An unsettled replacement counts as an occupied slot | `surge.py` |

A Lease does not make external calls exactly-once. What remains: a create that
Vast.ai carries out more than 180 s after it was sent. It is not adopted; it
blocks new launches and raises the alert.

## Review

An independent review of the first version found 11 defects, 9 of them
reproduced: overlapping handlers could rent twice or lose the new id, a
replayed update destroyed the adopted rental, a delete could leak a late
rental, a block could go unreported. All are fixed. Each has a regression
test in `tests/test_operations.py`, except the narrow alert/sync overlap,
which `test_overlapping_handlers_end_with_one_rental` covers with random
schedules.

## Results

| Level | Command | Result |
|---|---|---|
| mock + local integration | `uv run pytest --cov` | 697 passed, 98.7 % line and branch coverage (gate 96 %) |
| mutation | 26 safety checks removed one at a time | all caught by the tests |
| local integration | `pytest tests/e2e_kind/test_o04_ha.py` (two processes, two chart pods) | 9 passed |
| local integration | `test_o01_upgrade.py`, `test_o02_templates.py`, `test_o03_placement.py` | 16 passed, on the image before the last VastAlert/Slack fix |
| real | `VASTOP_REAL_VAST=1 pytest tests/e2e_kind/test_real_vast_ha.py` | 1 passed, run twice |
| static | ruff, helm lint, `scripts/crd_drift.py`, trivy image, SonarQube gate | clean; mypy 28 errors, the same as before |

Real Vast.ai: the label comes back unchanged in `show_instances`. After the
status lost the id, the restarted operator adopted the same rental and created
no second one. Deleting an ObserveOnly object left the rental running. The
crash was reproduced by editing the status while the operator was stopped; a
real SIGKILL between create and status is covered against fakevast only.
Pre-existing rentals were untouched, no test rental or template is left.

Changed: `src/vastai_operator/` (new `leadership.py`, `operations.py`,
`labels.py`; `handlers/`, `launcher.py`, `vast_client.py`, `surge.py`,
`resolver.py`, `slack.py`, `config.py`), both CRD copies, chart, `deploy/`,
`tests/`, release CI (coverage gate).

## Not verified

- Two operator pods against real Vast.ai.
- How long Vast.ai can take to carry out a create after a client timeout;
  180 s is an assumption.
- The upgrade 0.5.0 to this version in a live cluster (0.3.9 to this version
  is tested in kind).

## Handoff

P02 can rely on: one active operator, `status.operation`, the label
`vastop/<name>/<uid>/<operation>`. H01 has to add the drain check before
`destroy_instance` in `handlers/instance.py`. Slack is to be replaced by
Alertmanager in a separate task.

## Not covered here

- Drain conditions before a destroy: the operator has no drain signal yet
  (cards C01–C04, H01).
- Rentals from before labels: found only by their recorded id. An unlabelled
  rental that is recorded nowhere stays invisible.

## Rollback

`helm rollback` to 0.5.0 with one replica and strategy `Recreate`. 0.5.0
ignores `status.operation`, so check that it is empty first:

```bash
kubectl get vi -A -o json | jq -r '.items[] | select(.status.operation) | .metadata.name'
```

ObserveOnly does not exist in 0.5.0: it would treat such an object as managed.
Delete ObserveOnly objects **before** the rollback (this leaves the rental
running). Keep the new CRDs.

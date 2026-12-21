# GPU pool cards O01–O03: report

Branch `feat/gpu-pool-operator` (from `main` = v0.4.0, commit 2289209). Nothing
committed or pushed; no production cluster changes. Unmerged branch
`fix/instance-self-heal` was squash-merged into the working tree (not
committed) because O01 builds on it.

Evidence classes used below:

- **mock** — unit tests with stubbed SDK / k8s API.
- **local integration** — real SDK over HTTP against `tests/fakevast`, or the
  operator image in kind (`kind-vastop-test`) against fakevast.
- **real** — real Vast.ai account, cheapest verified machine.

## O01 · Upgrade 0.3.9 → 0.4 and BlueGreen

Done:

- Blue-green replacement no longer asks for the offer the blue rental holds
  (`exclude_offers`), and a 4xx on create moves to the next candidate (up to
  3). A 5xx/timeout stops: the rental may exist.
- `create_instance`/`create_template` go through an SDK with `retry=1`. The
  stock SDK retries a timed-out `PUT /asks/` and rents twice (reproduced in
  `test_wire_fakevast.py::test_plain_sdk_would_rent_three_times`).
- `rolloverReason` inferred from markers when absent (survives an operator
  restart mid-rollout).
- `scripts/crd_drift.py`: raw vs Helm CRDs, vs a git tag, vs a live cluster
  (read-only). Live 0.3.9 CRD lacks `orderRef.offerId` (0.3.9 Helm copy bug).
- `docs/upgrade-0.3.9-to-0.4.md`: CRD delta, rollback procedure, hazard
  (0.3.9 does not know BlueGreen and recreates blue on rollback mid-rollout).

Found on real Vast.ai, fixed:

- **`runtype=args` + `onstart` never starts.** Vast.ai uses `onstart` as the
  container entrypoint as one argv element (`exec: "python3 /healthserver.py":
  no such file or directory`), also when an `args` list is sent, and keeps
  `actual_status=created`. The operator showed `Creating` forever. Now the
  command goes only as `args=["sh","-c",onstart]`, `args` templates are
  registered without onstart, and a start error is phase `Failed`
  ("Container failed to start: …"), which `restartPolicy: Always` and alerts
  act on.

Evidence: mock (blue-green, self-heal, container error, offer fallback);
local integration (`tests/e2e_kind/test_o01_upgrade.py` 6/6: upgrade keeps
rental, BG timeout keeps blue, BG without healthCheck, rollback hazard, safe
rollback); real — see "Real Vast.ai runs".

## O02 · Templates as versioned releases

Done: `template_policy.py` (mutable tag, secret-looking env values, inline
registry password; `enforce` → `Invalid`, nothing registered), adoption of an
identical existing template, readback verification (`specHash`, `drift`,
`Drifted`), `retainPrevious` + `previousTemplates` with in-use protection
(VastInstance markers + account rentals by `template_hash_id`), delete guard,
legacy templates only report drift. Single-attempt template POST.

Evidence: mock (`test_template_policy.py`, `test_template_release.py`); local
integration (`test_wire_fakevast.py` round-trip with real SDK; kind suite
`test_o02_templates.py`).

## O03 · Regions and host separation

Done:

- `placement.py`: region presets (`us-east`, `us-central`, `us-west`, `us`,
  `ca-east`, `ca-west`, `eu`), hard limits (countries, states/provinces,
  unknown location, `maxHourlyCostUSD`), soft `preferredSubdivisions`,
  `fallbackRegions` (only when the primary has zero acceptable offers),
  `spreadBy`. Unknown states are never guessed.
- Order status: per-offer `country`, `subdivision`, `preferred`, `machineId`,
  `hostId`; `region`, `regionInUse`, `fellBackToRegion`, `rejectedOffers`.
  Offers are published best-first; the resolver keeps that order.
- Group: no two children on one machine/host (`spreadBy`), counting what a
  child rents (incl. a rollover replacement); `Degraded` with "N placeable
  offers". `maxSurge` gates blue-green and rollover replacements
  (`surge.py`, `status.surgeWait`).
- A pinned group child's replacement no longer asks for its own rented pin;
  it picks from the pool minus siblings' offers and hosts.
- CRDs (raw + Helm identical), example `deploy/examples/30-regional-orders.yaml`.

Tests: missing fields, forbidden country, unknown state, same host, more
expensive (preferred) offer above budget, unavailable inventory, maxSurge;
T03 (east vs west, missing geolocation, same host id, over budget), T19
(region outage → allowed fallback, visibly; no fallback → NoMatch, no rental).

Evidence: mock + anonymized real offers (`test_placement.py`, 68 tests);
local integration (`tests/e2e_kind/test_o03_placement.py`).

## Real Vast.ai runs

`tests/e2e_kind/test_real_vast.py`, operator image in kind with the real API
key, template `valentynandreishyn/vast-healthcheck-test:latest`
(`runtype: args`, `onstart: python3 /healthserver.py`, port 8080), Order
max $0.08/h verified, VastInstance `updateStrategy: BlueGreen` + healthCheck.

| Attempt | Rental | Outcome |
|---|---|---|
| 1 | 67167664 (Quadro P4000, Texas, $0.041/h) | Container never started (`onstart` exec'd as one argv). Operator stuck in `Creating`. Stopped, cleaned up. |
| 2 | 67169584 | `args` sent, `onstart` still sent: same start error. New detection put the instance in `Failed` with the daemon message. Stopped, cleaned up. |
| 3 | blue 67171361, green 67171850 | Blue Running, 503 during the image's 2-min warm-up, then healthy. Template env change → green launched next to blue, health-gated, **promoted after 162 s**, blue destroyed. Test passed in 325 s. |

After every attempt: only the 3 pre-existing production rentals remained
(65817439, 65817447, 65818202, untouched), no test template left on the
account. Total spend ≈ $0.03 (about 35 rental-minutes at $0.041/h).

### Ubuntu worker with a custom health check (`test_real_vast_ubuntu.py`)

Template `ubuntu:22.04`, `runtype: ssh`, port 8080, `onstart` installs
python3 if missing and runs a small `/healthz` server (503 "warming" for
45 s, then 200 `ok <RELEASE> <hostname>`). The release is an env var, so a
template change is a real new Vast.ai template.

Run 1 (image from before the code review):

| Test | What happened |
|---|---|
| instance BlueGreen | Blue 67177768 healthy after 101 s (Korea, host 159006). Env change → green 67177987 promoted after 92 s, blue destroyed. Test then failed on its own assumption: it waited for v1 to be pruned while `retainPrevious` defaulted to 1. Test fixed (`retainPrevious: 0`). |
| group, 2 replicas, `maxSurge: 1`, `spreadBy: [hostId, machineId]` | Replicas on distinct hosts (159006, 348665), group Ready. Template change: one green at a time (`replacementWait: waiting for a surge slot (1/1 in use)`). Green 67179272 hung: `actual_status=loading`, `intended_status=stopped`, no ports. Old code would wait out the 1500 s timeout and then give up the version. |
| hot fix during the run | Operator rebuilt with start-failure detection: the stuck green was destroyed, its offer added to `replacementFailedOffers`, the next green 67181585 came up healthy and was promoted. |
| failure found | Both greens ended on host 159006. Cause: `spec.surge.spreadBy` was missing from the VastInstance CRD schema and was pruned by the API server, so replacements did not know the spread rule. Unit tests could not see pruning; `test_group_child_spec_survives_pruning` now guards it. |

Cleanup after run 1: only the 3 production rentals remained.

Run 2 (image with all review and live fixes): **2/2 passed in 669 s.**

| Test | Result |
|---|---|
| instance BlueGreen | blue 67186094 healthy after 102 s; green 67186335 promoted after 101 s; v1 template pruned; delete left nothing |
| group | 2 replicas healthy after 133 s on distinct hosts; rolled to v2 in 277 s, peak surge 1, greens on distinct hosts; scale-down and delete destroyed every rental |

Cleanup: only 65817439, 65817447, 65818202 on the account; no `ub-t`/`ubg-t`
template. Spend for both runs ≈ $0.08.

## Results (2026-12-21)

| Suite | Result |
|---|---|
| Unit + wire (`uv run pytest`) | 452 passed, 19 skipped (kind/real suites skip without env) |
| kind `test_o01_upgrade.py` | 6/6 |
| kind `test_o02_templates.py` | 5/5 |
| kind `test_o03_placement.py` | 5/5 |
| real `test_real_vast.py` | 1/1 (attempt 3, after two fixes) |
| real `test_real_vast_ubuntu.py` | 2/2 (run 2) |
| ruff | clean |
| mypy | 28 errors, all pre-existing (baseline 42) |
| aislop | 85/100 (baseline 82) |
| `scripts/crd_drift.py` | raw == helm |
| independent code review | 29 findings; high and medium fixed, see CHANGELOG |

## Commands

```bash
uv run pytest -q                       # unit + wire tests
uv run ruff check src tests
uv run mypy src                        # 30 errors, all pre-existing kopf signature/untyped calls (baseline 42)
aislop scan                            # 85/100 (baseline 82)
uv run python scripts/crd_drift.py     # raw == helm
VASTOP_E2E_KIND=kind-vastop-test uv run pytest tests/e2e_kind -v
VASTOP_E2E_KIND=kind-vastop-test VASTOP_REAL_VAST=1 uv run pytest tests/e2e_kind/test_real_vast.py -v -s
```

## Not verified

- Placement against a live Order on the real account (only the anonymized
  fixture and fakevast).
- maxSurge with real rentals (fakevast only).
- Rollback of the new CRD fields to 0.4.0: fields are additive; 0.4.0 ignores
  them (status `preserve-unknown-fields`), but not exercised.
- Multi-replica operator: surge claims are in-process (single active
  replica). O04 (lease/ownership) is the place to make them shared.

## Rollback

Working tree only. `git stash push -u -m o01-o03` or `git checkout main --
.` plus removing the untracked files listed by `git status`. CRD changes are
additive; re-applying the 0.4.0 CRDs removes the new schema fields.

## Handoff to O04

- Write durable intent (status/annotation) *before* `create_instance`, and
  label rentals deterministically, so a lost create answer (5xx/timeout,
  `VastAPIError.status_code is None`) can be reconciled via
  `VastClient.list_instances()` instead of left to luck.
- `surge.py` claims and `launch_instance` assume one active operator; O04's
  lease should guard both.
- fakevast already has `create_delay_*` faults and per-call logs for
  two-process tests (T01/T13/T14/T20).

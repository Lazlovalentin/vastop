# Upgrading from 0.3.9 to 0.4.x

Production (`digitalocean-nyc2`, namespace `vastai-system`) runs chart and image
0.3.9, installed by Flux from `touchretouch-gitops/vastai/operator`. This note
records what changes on upgrade, what was verified, and how to roll back.

## CRD delta

Only `vastinstances.vast.ai` changes. Compare any time with:

```bash
uv run python scripts/crd_drift.py --ref v0.3.9                     # tag vs checkout
uv run python scripts/crd_drift.py --context <kube-context>         # live vs checkout (read-only)
```

| Field | Kind | Default | Effect on existing objects |
|---|---|---|---|
| `spec.updateStrategy.{type,requireHealthy,timeoutSeconds}` | new, optional | none at object level (`type` defaults to `Recreate` only when the block is set) | absent = `Recreate`, the 0.3.9 behaviour |
| `spec.restartPolicy` | new | `Never` | defaulted on read; `Never` = 0.3.9 behaviour |
| `spec.restartGraceSeconds`, `spec.minRestartIntervalSeconds` | new | 300 / 300 | only read with `restartPolicy: Always` |
| `spec.orderRef.offerId` | **missing from the 0.3.9 chart copy** | — | the live cluster prunes it today; VastInstanceGroup pins only work after the upgrade |
| `status.rolloverReason`, `status.rolloverRequireHealthy`, `status.blueGreenFailedTemplate`, `status.restartCount`, `status.lastRestart*`, `status.phaseTransitionTime` | new | — | written by 0.4 only |
| printer column `Restarts` | new | — | cosmetic |

The raw manifests (`deploy/crds/`) and the chart copy
(`deploy/helm/vastai-operator/crds/`) are identical in 0.4;
`tests/test_crd_sync.py` fails the build if they drift again.

Helm never upgrades files in a chart's `crds/` directory. The production
HelmRelease sets `install.crds` and `upgrade.crds` to `CreateReplace`, so Flux
does replace them. A plain `helm upgrade` outside Flux does not: apply
`deploy/crds/` first.

## Verified on an isolated kind cluster

`tests/e2e_kind/test_o01_upgrade.py` runs the released 0.3.9 image and chart
and the checkout's image against `tests/fakevast` (a fake Vast.ai API; no
real rentals). All six scenarios pass:

1. **Upgrade keeps the rental.** A VastInstance launched by 0.3.9 keeps its
   `instanceId`, `offerId`, `resolvedTemplate`, `resolvedOrder` and
   `lastLaunchTime`; no create and no destroy happen across four sync cycles
   after the upgrade. `updateStrategy` stays absent (Recreate) and
   `restartPolicy` reads as `Never`: the upgrade does not switch any live
   rental to the new strategy.
2. **Schema.** Every example from 0.3.9 and from the checkout passes
   `kubectl apply --dry-run=server` against the new CRDs.
3. **Green timeout.** BlueGreen with a health check: a green whose worker
   never answers is destroyed after `timeoutSeconds`, blue keeps serving, the
   failed template version is recorded in `status.blueGreenFailedTemplate` and
   is not retried on later syncs.
4. **No healthCheck.** BlueGreen without `spec.healthCheck` promotes green as
   soon as Vast.ai reports it Running, even when the worker inside is not
   serving. That gate is not enough for the GPU pool; H01 adds a real
   readiness source.
5. **Controller rollback mid-update (hazard).** Rolling back to 0.3.9 while a
   BlueGreen instance has a pending template change makes 0.3.9 apply
   Recreate: it destroys the serving blue, rents a new machine, and leaves the
   in-flight green running beside it. Three rentals, and a gap in service.
6. **Safe rollback procedure.** Setting `recreateOnTemplateUpdate: false` on
   BlueGreen instances before the rollback freezes them: 0.3.9 keeps blue and
   leaves the unhealthy green waiting. After rolling forward and restoring the
   flag, 0.4 aborts the green on its timeout and blue is still the only rental.

Observed: the API server kept `status.rolloverReason` after the CRDs were
replaced with the 0.3.9 schema. 0.4 does not rely on that: when the field is
missing it infers a blue-green replacement from the strategy and from the
template/order the replacement was built from (`_rollover_reason`).

## Fixes made while verifying

- **Replacement asked for the machine it was replacing.** A blue-green (or
  expiry) replacement took the Order's cheapest offer, which is usually the
  one the serving rental just rented; the Order status is only refreshed every
  `VAST_ORDER_REFRESH` (300 s), so the launch failed with 400 until then.
  Replacements now exclude every offer the instance holds.
- **Bad offer trap.** When Vast.ai refuses an offer with a 4xx (taken since
  the last search), the launcher tries the next cheapest, up to three. A 5xx,
  a timeout or a dropped connection stops at once, because the rental may
  exist.
- **Restart reuses the failing host last.** `restartPolicy: Always` moves the
  machine it is leaving to the end of the candidate list instead of first.
- **Unmerged self-heal branch.** `fix/instance-self-heal` (restartPolicy,
  destroy-failure guards, the `404` detection fix, the Helm `offerId` fix) was
  merged together with BlueGreen; a restart no longer runs in the same sync
  that started a green.
- **`runtype: args` templates never started (0.3.9 too).** Vast.ai runs the
  `onstart` string as the container entrypoint, as one argv element, and the
  instance stays `actual_status=created` with a daemon error in `status_msg`
  (seen on a real rental, 2026-12-21). The operator now sends the command as
  `args=["sh","-c",onstart]` with no onstart, registers `args` templates
  without onstart, and reports such an instance as `Failed` ("Container
  failed to start: …") instead of `Creating`. Production templates use
  `runtype: ssh` and are not affected. An existing `args` template shows
  `onstart differs` drift after the upgrade until its next spec change.

## Rollback

Before moving Flux back to 0.3.9:

1. List BlueGreen instances:
   `kubectl get vastinstances -A -o json | jq -r '.items[] | select(.spec.updateStrategy.type=="BlueGreen") | "\(.metadata.namespace)/\(.metadata.name) \(.status.rolloverInstanceId // "-")"'`
2. For each, set `spec.recreateOnTemplateUpdate: false` and do not change
   templateRef/orderRef until the roll-forward.
3. Change the OCIRepository tag. Flux replaces the CRDs; objects keep the new
   fields in etcd.
4. After rolling forward, restore `recreateOnTemplateUpdate: true`. Any green
   still in flight is promoted or aborted by its timeout.

`restartPolicy: Always` has no 0.3.9 equivalent; after a rollback those
instances only mirror state, like before.

## Not verified here

- A real Flux reconcile of the chart (the tests apply CRDs server-side and run
  `helm upgrade`, which is what `CreateReplace` does).
- Production data: production currently has no VastInstance objects, only
  templates, orders and env vars, so no live rental is at risk during the
  upgrade itself.

# Changelog

Releases are cut by pushing a `vX.Y.Z` tag: CI publishes the image
`ghcr.io/lazlovalentin/vastop`, the OCI chart
`ghcr.io/lazlovalentin/vastai-operator` and a GitHub Release with the chart.
Upgrade notes for 0.3.9 → 0.4/0.5: [docs/upgrade-0.3.9-to-0.4.md](docs/upgrade-0.3.9-to-0.4.md).

## 0.5.0

CRDs change (additive only). Apply the new CRDs before the new operator; Flux
with `install/upgrade.crds: CreateReplace` does this.

### Added

- **Regional placement for VastOrder** (`spec.placement`): region presets
  `us-east`, `us-central`, `us-west`, `us`, `ca-east`, `ca-west`, `eu`; hard
  limits `allowedCountries`, `allowedSubdivisions` (US states, CA
  provinces), `unknownLocation: reject`, `maxHourlyCostUSD`; soft
  `preferredSubdivisions`; `fallbackRegions`, tried in order only when the
  primary region has no acceptable offer. Country stays the server-side
  search filter. Status gains per-offer `country`, `subdivision`,
  `preferred`, `machineId`, `hostId`, and `region`, `regionInUse`,
  `fellBackToRegion`, `rejectedOffers`. Example:
  `deploy/examples/30-regional-orders.yaml`.
- **Host separation for VastInstanceGroup**: with the Order's
  `placement.spreadBy: [machineId, hostId]` no two replicas share a machine
  or host, including a replica's in-flight replacement. Too few hosts →
  `Degraded` ("N placeable offers for M replicas").
- **`VastInstanceGroup.spec.maxSurge`** (default 1): how many replicas may run
  a second rental at once during a blue-green update or pre-expiry
  rollover. Waiting replicas report `status.replacementWait`. Replicas are
  kept off each other's hosts only with the Order's `spreadBy`.
- `VastInstance.status.resolvedTemplateHash`: the Vast.ai template a rental
  was launched from; retention also keeps any hash listed there.
- **Versioned templates** (VastTemplate): `spec.policy` (reject mutable
  tags, secret-looking env values, inline registry passwords; `enforce` →
  phase `Invalid` without calling Vast.ai), adoption of an identical
  existing template, readback verification (`status.specHash`, `drift`,
  phase `Drifted`), `spec.retainPrevious` with `status.previousTemplates`;
  an old version is deleted only when no VastInstance and no rental on the
  account still uses it. Deleting a template that is still referenced waits.
- **Self-heal** (from `fix/instance-self-heal`): `spec.restartPolicy:
  Always` replaces a lost, unhealthy or long-stopped rental;
  `restartGraceSeconds`, `minRestartIntervalSeconds`.
- `VastInstance.status.hostId` / `machineId` (and `rolloverHostId` /
  `rolloverMachineId`).
- `scripts/crd_drift.py`: compare raw vs Helm CRDs, a git tag, or a live
  cluster (read-only).
- Test tooling: `tests/fakevast` (HTTP fake of the Vast.ai API with fault
  injection), wire tests with the real SDK, kind e2e suites
  (`tests/e2e_kind`), opt-in real Vast.ai e2e.

### Fixed

- **`runtype: args` templates never started.** Vast.ai runs `onstart` as the
  container entrypoint as a single argv element, also when `args` are sent,
  and the instance stayed `Creating` forever. The command is now sent only
  as `args=["sh","-c",onstart]`, and `args` templates are registered without
  `onstart`. Verified on real rentals.
- A container the host cannot start is now phase `Failed` with
  "Container failed to start: …" instead of `Creating` forever, so
  `restartPolicy: Always` and VastAlert act on it.
- **Double rental on a slow create.** The SDK retried a timed-out
  `PUT /asks/` and `POST /template/`; creates now go out once. A 5xx or
  timeout on create is never retried on another offer.
- **Bad offer trap.** A 4xx on create (offer taken since the last search)
  moves to the next candidate, up to three.
- A blue-green or rollover replacement no longer asks for the offer the
  serving rental holds (also for group replicas pinned to an offer), and
  skips sibling replicas' offers and hosts.
- `restartPolicy: Always` tries the machine it is leaving last, not first,
  also for a group replica pinned to that offer; a restart stays off
  sibling replicas' offers and hosts.
- A VastTemplate edit that keeps the Vast.ai template (`policy`,
  `retainPrevious`, an identical spec) no longer replaces every rental.
- A launch right after a VastTemplate edit no longer takes the previous hash
  under the new generation marker (it waits for the template to register).
- Reverting a VastTemplate to a retained version no longer deletes the live
  template; the current hash is never pruned.
- A template set `Invalid` by an inherited account env var returns to
  `Ready` once the env var is removed.
- A rollover whose old rental expires before the replacement is healthy now
  promotes the replacement instead of leaving the instance `Failed`.
- A failed blue-green launch no longer freezes the status mirror and
  self-heal; the reason is in `status.replacementWait`.
- A ref change on a group replica waits for a surge slot.
- `rental.fallbackToOnDemand` also applies when bid offers exist but
  placement rejects all of them.
- Offer searches ask for 500 results, so region and state filters are not
  applied to a short page of the cheapest offers only.
- Rollover reason survives an operator restart mid-rollout.

### Changed

- `VastOrder.status.matchingOffers` is ordered best-first (preferred
  subdivision, then price) and `cheapestOfferId` is the best-ranked offer.
  Without `placement` the order is unchanged (price).
- The resolver keeps the Order's ranking instead of re-sorting by price.

### Known limitations

- Vast.ai template names are the VastTemplate name without the namespace.
  Two VastTemplates with the same name and content in different namespaces
  share one Vast.ai template; give them different names.

### Upgrade notes

- Rolling back to 0.3.9 in the middle of a blue-green update makes 0.3.9
  recreate the serving rental (it does not know BlueGreen). See the rollback
  procedure in `docs/upgrade-0.3.9-to-0.4.md`.
- An existing `runtype: args` VastTemplate created by 0.5.0 pre-releases may
  report `onstart differs` drift until its next spec change. Production
  templates on `runtype: ssh` are unaffected.

## 0.4.0

- Blue-green `updateStrategy` for VastInstance: the replacement is
  health-gated through its public IP before the old rental is destroyed.
- Dependency bumps; image CVEs cleared.

Earlier releases: see the GitHub Releases page.

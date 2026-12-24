# Changelog

Releases are cut by pushing a `vX.Y.Z` tag: CI publishes the image
`ghcr.io/lazlovalentin/vastop`, the OCI chart
`ghcr.io/lazlovalentin/vastai-operator` and a GitHub Release with the chart.
Upgrade notes for 0.3.9 → 0.4/0.5: [docs/upgrade-0.3.9-to-0.4.md](docs/upgrade-0.3.9-to-0.4.md).

## 0.12.0

### Added

- A rental can get the connector token of its Cloudflare Tunnel against its worker
  certificate, off by default (chart value `cloudflare.broker`). The broker is a
  Deployment of its own with its own ServiceAccount and Cloudflare token; every
  token given out is recorded as a VastConnectorLaunch. Apply the CRDs first.
- The enrollment service can give rentals the public keys of the Gateway tickets
  (`POST /v1/ticket-keys`), off by default (chart value `enrollment.ticketKeys`).
  They come from a ConfigMap and change without a rollout.

## 0.11.1

### Fixed

- An offer with a smaller disk than the template's `diskGB` is no longer rented.
  Vast.ai cut the disk to what the machine has, without an error. Another offer of the
  order is used; without one nothing is launched, a serving rental is kept, and the
  status says why.

### Changed

- **Set `machine.minDiskGB` of every VastOrder to at least the `diskGB` of the templates
  launched through it.** With a lower value the order can list only offers that are too
  small, and nothing is launched.

## 0.11.0

Apply the CRDs before the upgrade: Helm does not update them, and the API server
drops the new fields until then.

### Added

- `VastInstance.spec.launchTimeoutSeconds` (1800 when unset). A rental that is not
  Running in time has the problem `LaunchTimedOut`, with the alert
  `VastInstanceLaunchTimedOut` and a runbook. With `restartPolicy: Always` the
  operator moves it to another machine, and keeps it while no other machine is on
  offer. VastAlert can recreate on `LaunchTimedOut`.
- A VastOrder remembers machines whose rental failed (`status.failedMachines`).
  Every launch through the order uses them last for 24 hours
  (`config.failedMachineSeconds`, `0` turns it off).
- `spec.placement.excludeMachines` and `excludeHosts` of a VastOrder: never rent
  these. Running rentals are not touched.
- Cost metrics: the hourly cost of every VastInstance, with a series of its own for
  a replacement in flight, and the credit, hourly spend and autobilling threshold
  of the account of the operator's own API key, read every 5 minutes
  (`config.accountPollIntervalSeconds`).
- Alerts `VastCreditLow` (credit for less than 48 hours), `VastCreditCritical`
  (12 hours) and `VastCreditUnreadable`, with runbooks. They are on wherever
  `metrics.prometheusRule.enabled` is.
- Spend limits, off by default. `config.maxHourlyCostUSD` limits what all rentals of
  a Vast.ai account cost per hour, also those the operator does not manage.
  `spec.maxHourlyCostUSD` limits a VastInstanceGroup, replacements included. A launch
  above a limit is refused and tried again; no rental is destroyed for it. It shows
  in `status.spendLimit` and in the alert `VastSpendLimitReached`.

### Changed

- **Raise `launchTimeoutSeconds` for images that need more than 30 minutes to
  start**, or their rentals are reported and, with self-healing, moved.
- `status.actualCostPerHour` of a stopped rental is its storage price, and it is
  updated at once when a replacement takes over.
- With a spend limit set, a restart or recreate keeps the old rental while the order
  has no offer. Leave room for one more machine (`maxSurge` per group), or blue-green
  updates and pre-expiry rollovers are refused.

### Fixed

- Self-healing no longer goes back and forth between two broken machines.
- A VastAlert recreate no longer takes an offer or, with `spreadBy`, a host of
  another replica of the group, and no longer replaces a rental that recovered
  before the recreate started.
- A rental whose host has not reported a status yet is shown as Creating, not
  Running.

## 0.10.0

### Added

- `spec.gpu.minCudaVersion` of a VastOrder leaves out hosts whose driver does not
  support that CUDA version, and `status.matchingOffers[].cudaVersion` shows what
  an offer supports. Apply the CRDs first.

### Changed

- An interruptible VastOrder without `rental.bidPricePerHour` and
  `price.maxPerHour` is now `Failed` and publishes no offers. Before, the launch
  sent no bid and Vast.ai rented the machine on-demand at full price.

### Fixed

- A replacement launched before the end of a rental is destroyed when it is not
  ready within `updateStrategy.timeoutSeconds` (30 minutes by default), and the next
  one takes another offer. Before, one on a host with closed ports was kept, and
  paid for, until the old rental ended, and then served although it was broken.
- `status.vastTemplateId` of a VastTemplate no longer keeps the id of the previous
  template when Vast.ai returns none for the new one.
- An offer in `status.matchingOffers` of a VastOrder leaves out what is not known,
  such as `subdivision`. The API server dropped the null anyway, and the operator
  logged a warning on every search.

## 0.9.0

### Added

- A Cloudflare Tunnel and DNS name of its own for every rental, off by default
  (chart value `cloudflare`). A separate Deployment with its own ServiceAccount
  makes, checks and removes them; the operator never sees the Cloudflare token.
  This adds the CRD `vasttunnels`, the field `spec.route` of VastEnrollment and
  four alerts. Rentals launched before get no tunnel. Apply the CRDs first.

### Fixed

- The release workflow retries the push of the chart to GHCR and fails when no
  attempt succeeds. Before, a missing chart went unnoticed.

## 0.8.0

**Breaking: the operator no longer writes templates by default.** With
`config.templateMode: preserve` (the new default) it never creates, replaces or
deletes a template on Vast.ai, and a deleted VastTemplate keeps its finalizer
until it is annotated `vast.ai/templates-handed-over: "true"`. Set `manage` for
the old behaviour. Read
[docs/migrate-to-template-versions.md](docs/migrate-to-template-versions.md)
before upgrading. Update the CRDs and the operator before any manifest gets a
`version`: an older operator ignores it and uses the VastTemplate of that name.

### Added

- `templateRef.version` for VastInstance and VastInstanceGroup: an exact version
  such as `"0.0.1"`. The operator finds the private template
  `<name>-v<version>` of a trusted creator on Vast.ai and checks it before every
  launch. The condition `TemplateResolved` tells why a launch waits. A failed
  lookup never touches a running rental.
- Chart value `releasePolicy`: trusted creators, allowed images per role, allowed
  overrides and allowed account-level env vars.
- `onstartOverride`, and `envOverrides` checked against the policy, for versioned
  templates. `status.launchRevision` identifies what a rental runs. One change is
  one replacement; an equal result replaces nothing.
- A rental of a versioned template starts only when the account-level env vars
  are exactly what the policy allows.
- VastInstanceGroup: `status.updatedReplicas` and the phase `Updating`.
- Client certificates for workers, off by default (chart value `enrollment`, role
  setting `enrollment: true`). Each launch gets a one-time token and a
  VastEnrollment record. A separate service issues and renews the certificate
  through cert-manager, only for a rental the operator launched. The identity is
  revoked before the rental is destroyed. This adds the CRD `vastenrollments`,
  the metric `vastop_worker_certificate_expiry_timestamp_seconds` and the alert
  `VastWorkerCertificateExpiring`.
- `VastInstance.status.launchGeneration` counts the launches of an object.

### Changed

- A changed VastInstanceGroup now reaches its existing children, also the
  removal of a field. Changes that replace rentals go to `maxSurge` children at
  a time and stop at a failed one. After the upgrade, children that differ from
  their group are brought in line, which can replace rentals. Edits made by
  hand on a child are undone.
- A VastInstanceGroup whose `instanceTemplate` sets `templateRef`,
  `templateBinding`, `orderRef`, `apiKeySecretRef` or `surge` is now `Failed` and
  changes nothing. These fields were ignored before.
- In a group with the `Recreate` strategy, a changed VastTemplate replaces the
  children one after the other instead of all at once.
- Of several VastEnvVars with the same key on one account only the oldest writes
  it; the others are `Failed`. Deleting one of them keeps the entry.

### Fixed

- A finished replacement in a VastInstanceGroup kept its `maxSurge` place for two
  minutes, so the next child waited that long. The place is now free on the next
  sync of the child.

## 0.7.0

**Breaking: Slack support is removed.** Alerts now go through Prometheus and
Alertmanager. Read
[docs/migrate-slack-to-alertmanager.md](docs/migrate-slack-to-alertmanager.md)
before upgrading: CRDs and VastAlert manifests must change together, and a
rollback needs a backup of the VastAlerts.

### Removed

- VastAlert `slackWebhookSecretRef`, `customTitle`, `customSummaryTemplate`,
  `clusterName`, `actions.notify`, `status.notifyCount`,
  `status.lastNotifyTime`. A VastAlert now only recreates rentals.

### Added

- Metrics on port 8080 (`/metrics`), and chart values `metrics.podMonitor` and
  `metrics.prometheusRule` (both off by default). Alerts:
  `VastInstanceTerminated`, `VastRentalExpired`, `VastInstanceFailed`,
  `VastInstanceStopped`, `VastWorkerUnhealthy`, `VastOperationBlocked`,
  `VastOperatorDown`. They cover every VastInstance and resolve when the
  problem is gone. Runbooks: [docs/runbooks](docs/runbooks).
- `VastInstance.status.lastEvents`, and a Kubernetes Event for each of them.
- Chart: `rbac.secretNamespaces` limits the Secrets the operator can read to the
  listed namespaces. Default unchanged (cluster-wide `get`).

### Changed

- Deleting a VastInstance no longer raises an alert.

### Fixed

- A VastAlert recreate that failed after `InstanceStopped` or
  `WorkerUnhealthy` was never tried again. It is now retried until it works or
  the instance has recovered.
- `RentalExpired` never fired. A rental that is gone at its end date is now
  reported as expired.

## 0.6.0

CRDs change (additive; `templateRef`/`orderRef` of a VastInstance are now
required by a validation rule instead of `required`). Apply the CRDs first.
Keep the Deployment strategy `Recreate` for this upgrade: 0.5 and older do not
know the leader Lease.

### Added

- **Leader election.** Replicas compete for a `coordination.k8s.io` Lease in
  the operator's namespace. A standby runs no handler and no timer; it takes
  over about 30 seconds after the leader dies, at once after a clean stop. An
  operator that cannot renew its Lease exits. Every Vast.ai write re-checks
  the Lease first. `replicaCount: 2` is supported; `strategyType` is a new
  chart value. New RBAC: a Role for `leases` in the release namespace. Runs
  outside a cluster without `VAST_LEASE_NAMESPACE` elect no leader and say so.
- **No duplicate rental after a lost answer.** Each launch is recorded in
  `VastInstance.status.operation` before the create call and the rental
  carries the label `vastop/<name>/<uid>/<operation>`. After a crash, timeout
  or 5xx the operator looks the label up and adopts the rental. It launches
  again only when nothing appeared for `VAST_CREATE_SETTLE_SECONDS` (180).
- **Blocked launches.** Rentals that carry an instance's label but are not in
  its status stop new launches for that instance
  (`status.operationBlocked`, `status.unrecordedRentals`) until they are
  removed. VastAlert event `OperationBlocked` (notify only).
- **`VastInstance.spec.managementPolicy: ObserveOnly`**: mirror a rental and
  never create, replace or destroy it, also not when the object is deleted.
  With `externalInstanceId` it watches a rental made by hand; without it, it
  pauses all changes to a managed one.

### Changed

- A rental labelled for another VastInstance is never destroyed. Rentals from
  before this version have no label and are managed by their recorded id.
- Deleting a VastInstance waits for a launch with unknown outcome and reports
  rentals it cannot attribute instead of leaving them behind.
- After a 5xx or timeout on create the next attempt can take 180 s (was 60 s).

### Fixed

- Two handlers of one VastInstance (ref change, sync timer, alert recreate)
  running at the same time could rent two machines, or lose the id of the new
  one. They now run one after another.
- An `orderRef` change is applied by the sync timer when the update handler
  could not do it.
- VastAlert: a failed Slack call lost the event and skipped the recreate. The
  recreate no longer depends on Slack and the notification is retried.
- VastAlert recreate launched a second rental when destroying the old one
  failed. It now retries the destroy.
- A replacement whose destroy failed was forgotten and kept running.

### Known issue

- When a VastAlert recreate fails after `InstanceStopped` (also in 0.5.0), it
  is not tried again. `restartPolicy: Always` on the VastInstance does retry.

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

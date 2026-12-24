<!--
  AGENTS.md is the canonical agent guide for this repo (committed to git).
  CLAUDE.md is a symlink to this file, so Claude Code and any AGENTS.md-aware
  tool read identical instructions. Edit AGENTS.md; CLAUDE.md follows.
-->

# Agent guide (AGENTS.md / CLAUDE.md)

This file provides guidance to Claude Code (claude.ai/code) and other coding
agents when working with code in this repository.

## What this repo is

A Kubernetes operator written in Python that reconciles six custom resources
in the `vast.ai/v1alpha1` API group against the [Vast.ai](https://vast.ai) GPU
cloud:

- **`VastOrder`** — a *search query* for offers. Its controller runs the
  Vast.ai offer search on a timer and publishes the matching offer list (plus
  the cheapest) into `.status`. It never creates an instance. The spec uses
  nested filter blocks (`gpu`/`machine`/`location`/`price`/`rental`); the old
  flat fields (`gpuName`, `diskGB`, …) still work as legacy aliases, with the
  nested form winning when both are present. `rental.type: interruptible`
  searches the bid market; `rental.fallbackToOnDemand: true` reruns the search
  on-demand when zero bid offers match. The market actually used is published
  to `status.rentalTypeInUse` (+ `fellBackToOnDemand`, `effectiveBidPerHour`).
  `spec.placement` (`placement.py`) post-filters the results: `region`
  preset (`us-east`/`us-central`/`us-west`/`us`/`ca-east`/`ca-west`/`eu`),
  `allowedCountries`/`allowedSubdivisions` (hard), `preferredSubdivisions`
  (soft, ranked first, never above budget), `unknownLocation: reject`,
  `maxHourlyCostUSD`, `excludeMachines`/`excludeHosts` (hard, also in the
  fallback regions, checked again at launch by `placement.without_excluded`),
  `spreadBy: [machineId, hostId]` (enforced by the group)
  and `fallbackRegions` (tried in order only when the primary has zero
  acceptable offers). Countries stay the server-side filter (the search asks
  for the union of the region's and the fallbacks' countries). Status gains
  per-offer `country`/`subdivision`/`preferred`/`machineId`/`hostId`, plus
  `region`, `regionInUse`, `fellBackToRegion`, `rejectedOffers` (count per
  reason). `matchingOffers` is published **best-first**, not price-first, and
  `cheapestOfferId` is the best-ranked offer (the pick), not necessarily the
  lowest price.
- **`VastTemplate`** — *managed server-side Vast.ai template*. Its controller
  registers a real template at Vast.ai via `create_template`, stores the
  returned `hash_id` + numeric `id` in `.status`. **On spec change, the
  controller does NOT call `update_template`** — that API path rejects updates
  from any caller whose user id wasn't injected as `creator_id` (the SDK
  doesn't populate it, so 400 every time). Instead, on spec change the
  controller `create_template`s a *new* template, writes the new hash to
  `.status`, then `delete_template`s the old one. The hash changes on every
  mutation; the Instance drift detector picks up the generation bump and
  recreates the rental.  On delete, the controller calls `delete_template`
  (uses numeric id; Vast.ai rejects hash-only delete). `VastInstance` launches
  via `template_hash`, so the Vast.ai-side template is the single source of
  truth at launch time. Resolver waits for `status.phase=Ready` before
  allowing Instance launch. Since 0.5 (O02) templates are versioned
  releases: `spec.policy` (`template_policy.py`) rejects mutable tags, secret
  values in env, inline registry passwords (`enforce: true` → phase
  `Invalid`, nothing registered); the controller adopts an identical
  existing template instead of creating a duplicate, verifies the readback
  (`status.specHash`, `drift`, phase `Drifted`), keeps `spec.retainPrevious`
  old versions in `status.previousTemplates` and deletes an older one only
  when no VastInstance marker and no account rental still uses it. Delete is
  refused (TemporaryError) while anything references the template.
- **`VastInstance`** — the *actual rental*. Its controller resolves
  `spec.templateRef` and `spec.orderRef` (same namespace only), picks the
  cheapest offer from the Order's status, and launches an instance using the
  Template's config (placing a bid when the Order resolved to interruptible).
  Periodic timer mirrors instance state into `.status`. If `spec.healthCheck`
  is set, a *dedicated* probe timer (every `VAST_HEALTH_PROBE_INTERVAL`,
  default 24s = 5 probes per 2 minutes) probes the worker over HTTP
  (`publicIp:externalPort/path`, external port resolved from the Vast.ai
  docker port map by the sync timer) and maintains `status.workerHealthy` —
  `null` until first settled verdict, flips to `false` only after
  `failureThreshold` consecutive failures. If `spec.rollover` is set, the
  sync timer also does **graceful pre-expiry rollover**: when the rental's
  remaining lifetime (`status.rentalEndTime`, mirrored from Vast.ai
  `end_date`) drops below `beforeExpirySeconds` (default 600 = 10 min), it
  launches a *replacement* instance alongside the old one and destroys the
  old rental **only after** the replacement reports healthy (or reaches
  Running when `requireHealthy: false`/no `healthCheck`). Zero-downtime
  handoff; the failure paths (terminated/stopped/unhealthy) stay with
  VastAlert recreate.
- **`VastAlert`** — *recreate policy*. Its controller polls the referenced
  VastInstance's status, classifies transitions (InstanceTerminated,
  RentalExpired, InstanceFailed, InstanceStopped, WorkerUnhealthy) and, with
  `actions.recreate`, recreates the rental through the shared
  `launch_instance` helper, patching the VastInstance status directly. The old
  Vast.ai rental is destroyed first if it still exists (matters for
  WorkerUnhealthy, where the rental is alive but the worker is dead). It sends
  no notifications: those come from Prometheus metrics (`metrics.py`) through
  Alertmanager, for every VastInstance.
- **`VastEnvVar`** — *account-level Vast.ai environment variable* (Vast.ai
  calls these "secrets", REST path `/secrets/`). One CR = one key/value entry
  on the **account**, injected into every instance launched on it. The
  controller `create_env_var`s on create, `update_env_var`s on value change,
  and on a **key rename** (`status.vastKey` != new `spec.key`) `create`s the
  new key then `delete`s the old. `on_delete` calls `delete_env_var`. Value
  comes from `spec.value` (inline) or `spec.valueFrom.secretKeyRef` (k8s
  Secret); only a `sha256` hash is written to `status.valueHash` (never the
  value). A reconcile timer (every `VAST_SYNC_INTERVAL`) recreates the entry
  if it vanished from the account and re-pushes the value when the freshly
  resolved hash drifts from `status.valueHash` — this heals a rotated source
  Secret even though kopf never sees a spec change (RBAC is `get`-only on
  Secrets, so the operator cannot watch them). The Vast.ai key is the
  identity and must be unique per account; two VastEnvVars with the same key
  fight.
- **`VastInstanceGroup`** — *replica set of VastInstances on one Order*. Owns
  `spec.replicas` child VastInstance objects (via `ownerReferences`, label
  `vast.ai/group=<name>`) and spreads them across **distinct** offers from the
  Order's `status.matchingOffers` — cheapest-first, skipping offers a sibling
  already pinned (**variant B**). The distinct-offer pin uses a new
  `VastInstance.spec.orderRef.offerId`; absent → cheapest. A child whose pinned
  offer leaves the pool (taken) *before it launches* is reassigned to the next
  free offer, which also defuses the single-instance "bad offer trap". All
  lifecycle (launch/health/rollover/recreate/delete) stays in the VastInstance
  controller; the group only manages the set + assignment. `spec.instanceTemplate`
  carries arbitrary child VastInstance spec fields. Phases: `Ready` (all
  replicas Running), `Scaling`, `Degraded` (fewer distinct offers than
  replicas). Deleting the group GC-deletes children → their finalizers destroy
  the rentals (no explicit group on_delete needed). With the Order's
  `placement.spreadBy`, two children never share a machine/host: the group
  counts what each child rents (`status.hostId`/`machineId`, also the
  `rollover*` replacement) or, before launch, its pinned offer. `spec.maxSurge`
  (default 1) is injected into every child as `spec.surge`; a child asks
  `surge.acquire` before launching a blue-green or rollover replacement and
  waits (`status.replacementWait`) while the group is at the limit.

Built on:

- **Kopf** (`kopf>=1.37`) — handler framework. Handlers live in
  `src/vastai_operator/handlers/` (a package, one module per kind).
  Entrypoint: `python -m vastai_operator`.
- **Vast.ai Python SDK** (`vastai`; falls back to deprecated `vastai-sdk`) —
  wrapped by `src/vastai_operator/vast_client.py`. The wrapper exists so
  handlers can be unit-tested without network access and so SDK shape
  differences are isolated in one place.

## Common commands

```bash
# Install (editable) with dev deps
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Run the operator against your current kubeconfig context
export VAST_API_KEY=...
kopf run -m vastai_operator.handlers --verbose --all-namespaces
# Alternative entrypoint baked into the package:
vastai-operator run --standalone --all-namespaces --verbose

# Tests (pytest-asyncio in auto mode; see pyproject.toml)
pytest
pytest tests/test_handlers.py::test_instance_on_create_resolves_refs_and_launches
pytest --cov   # line + branch coverage; fails under 99% (CI runs this)

# Lint + types
ruff check src tests
mypy src

# Container image
docker build -t vastai-operator:dev .

# Security scanning (Trivy)
# Filesystem: deps + secrets + IaC misconfig. The ignorefile carries the
# accepted KSV-0041 (operator must read Secrets cross-namespace, get-only).
trivy fs --scanners vuln,secret,misconfig --ignorefile .trivyignore.yaml .
# Image: --ignore-unfixed so only *fixable* base-image CVEs gate; the Python
# dependency layer must stay clean (0 vulns).
trivy image --ignore-unfixed --ignorefile .trivyignore.yaml vastai-operator:dev

# Static analysis (SonarQube). Needs a server + token; run a throwaway local one:
#   docker run -d --name sq -p 9000:9000 -e SONAR_ES_BOOTSTRAP_CHECKS_DISABLE=true sonarqube:community
# Then generate coverage and scan (config in sonar-project.properties):
pytest --cov --cov-report=xml:coverage.xml
sonar-scanner -Dsonar.host.url=http://localhost:9000 -Dsonar.token=<TOKEN>
```

## Architecture

Reconciliation is split across these files; understanding all of them is
required before changing behavior:

1. **`vast_client.py`** — `VastClient` wraps the synchronous `vastai.VastAI`
   SDK. Every SDK call is dispatched through `asyncio.to_thread` because Kopf
   handlers are async and the SDK is blocking. Returns dataclasses (`Offer`,
   `InstanceState`) rather than raw dicts; `_extract_instance_id` and
   `_as_list` exist because the SDK has shifted response shapes across
   versions. Raises `VastAPIError` for any non-recoverable API failure.
   `search_offers` takes an `OfferFilters` dataclass (not kwargs);
   `OfferFilters.to_query()` builds the Vast.ai query string and
   `sdk_offer_type` maps `interruptible` → SDK `type="bid"`.
   `create_instance(bid_price_per_hour=...)` forwards the bid as the SDK
   `price` param. `InstanceState.ports` carries the docker port map
   (`{container_port: external_port}`) used by the health prober.

2. **`resolver.py`** — cross-resource lookup. `fetch_template` /
   `fetch_order_pick` use `CustomObjectsApi` to read the referenced
   `VastTemplate` / `VastOrder` and return typed dataclasses with a
   `resolved_marker` (e.g. `"tmpl-a@3"` or `"order-a@5#999"`) that is written
   to `VastInstance.status` so drift is observable. `fetch_order_pick(...,
   offer_id=)` pins a specific offer from `status.matchingOffers` (used by
   VastInstanceGroup to spread replicas); absent → cheapest, and a pinned
   offer that has left `matchingOffers` raises `TemporaryError` so the group
   can reassign. `resolve_api_key` reads
   the Secret named by `apiKeySecretRef`, with the operator's `VAST_API_KEY`
   env var as fallback; both it and `VastEnvVar` value-sourcing go through the
   shared `read_secret_value(ns, name, key)` (404 → TemporaryError, missing
   key → PermanentError).

3. **`handlers/__init__.py`** — imports the per-kind handler modules so kopf
   decorators register at startup. Owns the global `@kopf.on.startup`
   (finalizer, kubeconfig loading).

4. **`handlers/order.py`** — registers against `vastorders`.
   - `@on.create` + `@on.update(field="spec")` run a search.
   - `@kopf.timer(interval=CONFIG.order_refresh_seconds, idle=30)` is the
     primary signal; it short-circuits if `spec.refreshIntervalSeconds` says
     the last result is still fresh. The global kopf interval is the *floor*;
     per-Order spec only throttles further, never speeds up.
   - `_filters_from_spec` merges the nested blocks
     (`gpu`/`machine`/`location`/`price`/`rental`) with the legacy flat
     fields into one `OfferFilters`; nested wins.
   - Interruptible flow: search `type=bid`; if zero offers and
     `rental.fallbackToOnDemand`, rerun the same filters on-demand.
     `_effective_bid` = `rental.bidPricePerHour` else `price.maxPerHour`.
   - Status fields: `phase` (Pending/Ready/NoMatch/Failed), `matchCount`,
     `matchingOffers[]` (now incl. `minBid`, `inetUp`, `cpuCores`, `ramGB`,
     `vramGB`, `cudaVersion`, `geolocation`), `cheapestOfferId`, `cheapestPricePerHour`,
     `lastSearchTime`, `rentalTypeInUse`, `fellBackToOnDemand`,
     `effectiveBidPerHour`.

5. **`handlers/instance.py`** — registers against `vastinstances`.
   - `@on.create` and `@on.update` go through `_launch_and_patch`, which
     wraps the shared `launcher.launch_instance` helper and writes
     `resolvedTemplate` / `resolvedOrder` markers.
   - `@on.update` only triggers recreation when `spec.templateRef.name` or
     `spec.orderRef.name` changes, honoring `spec.recreateOnRefChange`.
   - `@on.delete` destroys the Vast.ai instance **and** any in-flight
     `status.rolloverInstanceId` replacement, so a delete mid-rollover never
     leaks a rental.
   - `@kopf.timer` (sync_interval_seconds) does **four** jobs each tick:
     (a) `_check_template_drift` — fetch the referenced Template, compare
     its `name@generation` marker against `status.resolvedTemplate`. If the
     Template's spec was patched after launch and `spec.recreateOnTemplateUpdate`
     is true, destroy the current Vast.ai instance and call
     `_launch_and_patch` to provision a new one with the new image/env/etc.
     A new generation with the **same** Vast.ai hash (`status.resolvedTemplateHash`,
     e.g. a `policy`/`retainPrevious` edit) is not drift: the marker is just
     moved forward. `fetch_template` refuses (TemporaryError) while the
     Template's `syncedGeneration` lags its generation, so no launch takes the
     old hash under the new marker. No drift check runs while a rollover or
     blue-green replacement is in flight.
     (b) Otherwise mirror Vast.ai live state into `.status` (incl.
     `rentalEndTime` from `end_date`).
     (c) Persist `status.healthExternalPort` (the Vast.ai port mapping for
     `healthCheck.port`) so the probe timer never needs a Vast.ai API call.
     (d) `_maybe_rollover` — pre-expiry graceful replacement (see below).
   - **`_maybe_rollover` / `_finish_rollover`** (`spec.rollover`): when a
     fixed-term rental is within `beforeExpirySeconds` of `end_date`,
     `launch_instance` provisions a replacement and its ids/markers are
     parked under `status.rollover*` (old instance untouched). On subsequent
     sync ticks `_finish_rollover` probes the replacement; once it's healthy
     (or Running when `requireHealthy: false`) it destroys the old rental and
     promotes the replacement into `instanceId`/`offerId`/`resolvedTemplate`/
     `resolvedOrder`/`lastLaunchTime`. The old rental is kept alive until the
     replacement is ready, unless it already vanished (then the replacement is
     promoted as-is). A planned id swap like this must NOT trip the alert
     classifier — see the `_classify_event` note below.
   - **Second timer `probe_health`** (`CONFIG.health_probe_seconds`, env
     `VAST_HEALTH_PROBE_INTERVAL`, default 24s → **5 probes per 2 min**):
     reads `phase`/`publicIp`/`healthExternalPort` mirrored into status,
     GETs the worker endpoint, maintains `status.workerHealthy` /
     `healthFailureCount` / `workerHealthMessage` / `lastHealthProbeTime`.
     Honors `initialDelaySeconds` measured from `status.lastLaunchTime`
     (written by `_launch_and_patch` and the alert recreate path).
     `spec.healthCheck.intervalSeconds` (default 24) only throttles further —
     same floor pattern as Order refresh. Detection latency at defaults:
     3 × 24s ≈ 72s to `workerHealthy=false`, + ≤30s alert poll to fire.

5a. **`launcher.py`** — kopf-free `launch_instance(spec, namespace)` that
    resolves Template + Order and creates the Vast.ai instance. Used by both
    the VastInstance handler and the VastAlert recreate path. Returns a
    `LaunchResult` dataclass; the caller is responsible for writing IDs into
    the owning VastInstance status (via kopf Patch or CustomObjectsApi).

5b. **`handlers/alert.py`** — registers against `vastalerts`.
    - `@on.create` initializes counters and sets phase Watching.
    - `@kopf.timer(30s)` reads the referenced VastInstance via
      `CustomObjectsApi`, calls `_classify_event` to detect a transition vs
      the last observed phase/instanceId, and respects `cooldownSeconds` so
      the same event does not fire twice in quick succession.
    - On fire with `actions.recreate`: `_do_recreate` first destroys the old
      Vast.ai rental if `status.instanceId` still points at one, then calls
      `launch_instance` and patches the VastInstance status with the new
      instanceId so the regular Instance controller picks up from there.
    - `status.pendingRecreate` holds the event until its recreate went through.
      It is retried on every tick while the instance still has a problem,
      ignoring the cooldown, and waits while a launch is unsettled or blocked.
    - Worker events: the watch timer records
      `lastObservedWorkerHealthy`; `_classify_event` fires `WorkerUnhealthy`
      on a `*→false` flip and `WorkerHealthy` on a `false→true` recovery.
      `null` (never probed) never fires either.
    - Recreate eligibility: every subscribed event except those in
      `NEVER_RECREATE` (`WorkerHealthy`, `OperationBlocked`). `InstanceStopped` matters here —
      Vast.ai *pauses* outbid interruptible instances (phase Stopped, rental
      still exists), so spot keepalive = events `[InstanceStopped, …]` +
      `actions.recreate: true`; the recreate path destroys the paused rental
      before relaunching.

5f. **`handlers/envvar.py`** — registers against `vastenvvars`. CRUD an
    account-level Vast.ai env var via `VastClient.create_env_var` /
    `update_env_var` / `delete_env_var` / `list_env_vars` (the SDK's
    `/secrets/` calls). `_env_key(spec, name)` = `spec.key` else the resource
    name; `_resolve_value` reads `spec.value`, `spec.valueTemplate` ($(VAR)
    placeholders filled from Secrets — for URLs with embedded passwords),
    or `spec.valueFrom.secretKeyRef` (via `resolver.read_secret_value`). `@on.create` registers + records
    `vastKey`/`valueHash`; `@on.update(field=spec)` does value-update vs
    key-rename (create-new-then-delete-old, same identity-swap reasoning as
    the Template controller); `@on.delete` removes it; the `@kopf.timer`
    reconcile recreates on external deletion and re-pushes on value-hash
    drift (heals Secret rotation). No cross-resource refs — it's standalone.

5g. **`handlers/group.py`** — registers against `vastinstancegroups`. Thin
    replica manager: `@on.create` sets phase Pending; `@kopf.timer` (every
    `VAST_SYNC_INTERVAL`) runs `reconcile` via `CustomObjectsApi` (sync, like
    alert/resolver). Algorithm: read Order `matchingOffers` (pool), list child
    VastInstances by label `vast.ai/group=<name>`, scale down extras, compute
    `free` = pool minus offers already pinned by surviving children, then
    create missing children (`{group}-{i}`, `ownerReferences` → group) each on
    the next cheapest free offer; heal not-yet-launched children whose pinned
    offer left the pool by reassigning. Children carry `orderRef.offerId`;
    `resolver.fetch_order_pick(..., offer_id=)` honors it (else cheapest). A
    *launched* child (has `status.instanceId`) is never reassigned even though
    its rented offer is no longer in the pool. No group on_delete — k8s GC +
    child finalizers handle teardown. Every reconcile re-patches
    `spec.surge = {group, maxSurge, spreadBy}` on children that differ, so
    groups from before 0.5 get gating too. `placeable` (Degraded vs Scaling)
    counts launched children plus distinct free offers: a rented offer leaves
    the search.

5k. **`leadership.py`** — `start()` runs in kopf's startup activity and returns
    only when this process holds the Lease; kopf watches nothing before
    that, so a standby is idle. A thread renews; on loss the process exits
    with 1 (`os._exit`, no cleanup). `guard()` re-reads the Lease and is
    called by `VastClient._run_write` before and after every Vast.ai write.
    Off when no lease namespace is known (tests, `kopf run` on a laptop).

5l. **`operations.py`** — durable intent. `exclusive(ref, patch)` runs the
    create/update/delete/sync handlers and the alert recreate of one object
    one at a time, gives them a snapshot of the live object, and stores
    `patch.status` before the next one starts. `Journal.open` re-reads the live
    object (uid, deletion, ObserveOnly, pending operation, ids moved on) and
    the account inventory; `Journal.begin` writes `status.operation` with a
    resourceVersion compare-and-swap; the status patch with the new id also
    sets `operation: None`. `settle` adopts, waits (`OperationPending`),
    blocks (`OperationBlocked`) or drops the record. `serving_status` /
    `replacement_status` build the status for the handler, VastAlert and
    adoption alike. `labels.py` holds the rental label format.

5m. **`releases.py`**, **`template_release.py`**, **`release_policy.py`** —
    `templateRef.version`. `releases.resolve` searches Vast.ai for the exact
    `<name>-v<version>` of the trusted creator, validates it, checks the
    overrides and the account env, and returns a `TemplateSpec` with `binding`,
    `launch_request` (digest of the manifest, compared on every tick) and
    `launch_revision` (digest of the effective launch). Failures raise
    `TemplateUnresolved`, a condition reason and a backoff kept in
    `status.templateLookup`. `releases.prepare` runs before every destroy.
    `template_release.py` is the contract shared with CI: the same file is in
    the repository that publishes the templates; change both, and
    `tests/fixtures/template_releases.json`. The policy comes from
    `VAST_RELEASE_POLICY` (chart `releasePolicy`), never from a manifest.

5n. **`account_env.py`** — which account-level env vars exist and which
    VastEnvVar owns a name. `releases.resolve` refuses a launch on a name the
    policy does not allow; `handlers/envvar.py` lets only the oldest owner write.

5o. **`rollout.py`** — `Revision` decides which children of a group get the
    changed spec now. It has no state of its own: everything is read from the
    children. The last applied spec is the annotation `vast.ai/group-applied-spec`.

5p. **`enrollment.py`**, **`enrollment_service.py`**, **`worker_cert.py`** —
    client certificates for workers (opt-in: `VAST_ENROLLMENT_URL` plus
    `enrollment: true` on a role of the release policy; versioned templates
    only). `enrollment.register` stores a `VastEnrollment` named after the launch
    id before the create and returns the token env. `enrollment.reconcile`, at the
    start of every sync tick, writes `spec.rentalId` once the Vast.ai label and
    template hash match the record. `VastClient.destroy_instance` revokes the
    identity first; a failure there stops the destroy. The service is a process of
    its own (`python -m vastai_operator.enrollment_service`, own ServiceAccount):
    the operator writes `spec`, the service writes `status`. It keeps no state;
    `_claim` spends a credential on one CSR with a compare-and-swap.
    `ticket_keys.py` checks the JWK Set of the Gateway that `/v1/ticket-keys`
    serves, on every call; the agent in the rental reads it.
    `worker_cert.py` holds the CSR and certificate checks. The issuer and its
    approval policy live in the GitOps repo, `infrastructure/base/gpu-pki`;
    `tests/pki.py` repeats that policy, so change both.

5q. **`cloudflare/`** — a Cloudflare Tunnel and DNS name per rental (opt-in:
    `VAST_CLOUDFLARE`, needs enrollment). `naming.new_route` makes the random
    route, and `enrollment.register` stores it in the VastEnrollment before the
    rental. `routes.reconcile` runs in the operator after `enrollment.reconcile`:
    one `VastTunnel` per confirmed record, none for others. `controller.py` and
    `tunnels.py` are a process of their own (`python -m
    vastai_operator.cloudflare`, own ServiceAccount, Lease and finalizer), the
    only one with the Cloudflare token. It must not import `handlers`. It checks
    every VastTunnel against its VastEnrollment before it calls Cloudflare.
    `api.py` returns only whitelisted fields, because a create answers with the
    tunnel secret. The chart installs it; there are no raw manifests for it.
    `broker.py` is a third process (`python -m vastai_operator.cloudflare.broker`,
    own ServiceAccount and Cloudflare token): it gives a rental its connector
    token over mTLS. It uses the HTTPS server of `enrollment_service.py`, writes
    only create-only `VastConnectorLaunch` objects, and spends a launch id after
    Cloudflare answered and before the token is sent. Keep that order.
    Do not trust the status of a VastTunnel: it lives in the namespace of the
    workload, so the broker compares the name of the tunnel at Cloudflare with the
    route in the VastEnrollment. The latest certificate of a worker counts, and the one
    before it until the next renewal: the worker may not have got the new one.

5p. **`launch_timeout.py`** — `verdict` decides on freshly read Vast.ai state
    whether a rental is late and stores `status.launchTimedOut`; `problems.py`
    only reads that field. `lastRunningInstanceId` marks a rental that ran
    before: when it loads again it gets the whole limit from
    `phaseTransitionTime`. `elsewhere` returns the exclusions (own offer and
    machine, siblings) for the replacement and raises TemporaryError before the
    destroy when no other machine is on offer.

5q. **`failed_machines.py`** — `VastOrder.status.failedMachines`. `remember` is
    called after the destroy of a rental that failed, only if
    `problems.machine_at_fault` agrees; `rank` puts these machines last in
    `resolver.fetch_order_candidates` and in the group's pool. The match is on
    the machine, not the host. Only this module writes the list
    (compare-and-swap); the Order handler must not, or it would drop entries.

5r. **`account.py`** + **`cost.py`** — credit and spend of the account of the
    operator's own key. `account.start()` runs after the Lease is won and polls
    every `VAST_ACCOUNT_POLL_INTERVAL`; a scrape only reads the last reading. A
    Vast.ai failure never fails the scrape: the reading is dropped after an hour,
    `vastop_account_last_success_timestamp_seconds` stays. `cost.rental_cost` is
    the one place that knows what a listed rental costs.

5s. **`spend.py`** — ceilings on the hourly cost (`CONFIG.max_hourly_cost_usd`,
    `VastInstanceGroup.spec.maxHourlyCostUSD` via `spec.surge`).
    `launch_instance` opens a `Budget` after `Journal.open` and calls `claim`
    per offer; check and claim have no `await` in between. A create that is not
    listed yet counts through the claim, and for a new leader through
    `status.operation.costPerHour`; read these records before a fresh listing,
    never after it. `launcher.check_budget` is the same check
    before a destroy: it subtracts the rental that is given up, reserves the
    room and returns the offers for `launch_instance(offers=)`.
    `spend.committed_cost` counts a stopped rental in full, `cost.hourly_cost`
    only its storage. `offer_price` adds the template's disk: an offer is priced
    with 5 GB, and a bid has no storage in it at all.

5h. **`placement.py`** — kopf-free region/country/subdivision rules for
    `VastOrder.spec.placement`; `place_with_fallback(offers, placement)`
    returns accepted (best-first), rejection counts and the region used.

5i. **`surge.py`** — `acquire` (in-process claim per group, TTL 120s, plus
    siblings' in-flight `rolloverInstanceId`) gates blue-green/rollover
    replacements to `maxSurge`; `sibling_occupancy` returns sibling offers and,
    only for the Order's `spreadBy` fields, sibling hosts/machines. Initial
    launch, restart and replacement all exclude them.

5j. **`template_policy.py`** — `spec_findings` / `account_env_findings` for
    `VastTemplate.spec.policy`. Spec findings with `enforce` → phase `Invalid`
    until the spec changes; inherited account env → `Invalid` until the env
    var is gone (the verify timer re-checks).

5c. **`metrics.py`** + **`problems.py`** — alerting. `current_problems(status)`
    says which problems a VastInstance has *now*. `metrics.serve` starts a
    `/metrics` thread on port 8080 before kopf runs and lists VastInstances
    during each scrape: `vastop_instance_problem`, `vastop_instance_info`,
    `vastop_leader`, and `vastop_instance_last_event_timestamp_seconds` from
    `VastInstance.status.lastEvents`. Only the active replica
    (`leadership.is_active`) reports instances. The rules live in the chart
    (`templates/prometheusrule.yaml`), one runbook per alert in
    `docs/runbooks/`. `_note_events` in `handlers/instance.py` stamps
    `lastEvents` and posts a Kubernetes Event (`kopf.event`; kopf no longer
    posts log messages as Events by itself).

5d. **`health.py`** — kopf-free worker health probing. `HealthCheckConfig`
    parses `VastInstance.spec.healthCheck` (port/path/scheme/timeouts/
    thresholds); `probe(url)` returns `(healthy, detail)` where any HTTP 2xx
    counts as healthy and transport errors are unhealthy. The instance
    handler owns the threshold/initial-delay state machine.

5e. **`timeutils.py`** — `seconds_since(iso) -> float | None` shared by every
    timer throttle (order refresh, alert poll, health probe/initial-delay). A
    missing or unparseable timestamp returns `None` so callers uniformly treat
    it as "no usable prior time → don't throttle". Use this instead of
    re-inlining `try: dt.fromisoformat ... except ValueError: pass`.

6. **`config.py`** — `CONFIG` (an `OperatorConfig`) is the single source of
   runtime knobs. Reads `VAST_SYNC_INTERVAL`, `VAST_SEARCH_TIMEOUT`,
   `VAST_ORDER_REFRESH`, `VAST_HEALTH_PROBE_INTERVAL`, `VAST_TEMPLATE_MODE`,
   `VAST_RELEASE_POLICY`, `VAST_ACCOUNT_POLL_INTERVAL`, `VAST_FAILED_MACHINE_SECONDS`,
   `VAST_MAX_HOURLY_COST_USD` from env. Don't add
   ad-hoc env reads elsewhere.

7. **`deploy/crds/*.yaml`** — schemas. Any new spec field must be added to
   the CRD *and* used in handlers; kopf will not surface fields the API
   server strips. `additionalPrinterColumns` is what shows up in
   `kubectl get ...`.

### How a VastInstance reaches Running

```
VastInstance.spec.{templateRef, orderRef}
    │
    ├── resolver.fetch_template(ns, name)         → TemplateSpec
    │        (image, disk, env, onstart, sshKey)
    │
    ├── resolver.fetch_order_pick(ns, name)       → OrderPick
    │        reads VastOrder.status.cheapestOfferId
    │        (raises TemporaryError if Order has no matches yet)
    │
    └── VastClient.create_instance(offer_id, …)   → instance_id
             │
             └── written to VastInstance.status.{instanceId, offerId,
                  resolvedTemplate, resolvedOrder}
```

`VastInstance` therefore depends on `VastOrder.status` being populated. If
the operator boots and an Instance is reconciled before its Order has had a
search round, `fetch_order_pick` raises `TemporaryError(delay=60)` and kopf
will retry.

### API key resolution

Order, implemented in `resolver.resolve_api_key`:

1. If `spec.apiKeySecretRef` is set, read that namespaced Secret (default key
   `VAST_API_KEY`). Missing secret → `TemporaryError` (retry); missing key →
   `PermanentError`.
2. Otherwise fall back to the operator pod's `VAST_API_KEY` env var.

### Phase semantics

`VastInstance.status.phase` is derived from Vast.ai's `actual_status` by
`_phase_from_status`. Unknown statuses map to `Creating` so the loop keeps
polling rather than declaring failure. If you add phases, update the CRD
enum and the mapping together.

`VastOrder.status.phase` is one of `Pending`, `Ready`, `NoMatch`, `Failed`
and is set directly by the handler.

## Testing conventions

- `tests/conftest.py` stubs the `vastai` module **at import time** (module
  level, not in a fixture). This must run before any test module does
  `from vastai_operator.vast_client import ...`, so don't move that stub into
  a fixture — tests will then hit the real Vast.ai API.
- Handler tests use a `_Patch` shim instead of `kopf.Patch` (kopf's Patch is
  not constructible standalone). The shim only exposes `.status` because
  that's all the handlers touch.
- Resolver tests monkeypatch `resolver._custom` to return a fake
  `CustomObjectsApi`; no kubernetes config is loaded.
- `pytest-asyncio` is in `auto` mode (`pyproject.toml`), so `async def`
  tests don't need a marker.
- `tests/test_e2e_recreate.py` is the controller-chain harness: it drives
  the *real* handler functions (`order.refresh_timer`, `instance.on_create`/
  `sync_status`, `alert.watch`) against an in-memory world — `FakeVast`
  (offers per market + provisioned instances) and `FakeCustom` (dict-backed
  CustomObjectsApi shared by resolver and alert). Only transport edges are
  faked; query building, offer picking, markers, bid propagation,
  classification and recreate run production code. Scenarios covered: host
  reclaims an on-demand instance → InstanceTerminated → recreate on the new
  cheapest offer; interruptible instance outbid (paused) → InstanceStopped →
  destroy + relaunch via on-demand fallback without a bid; reclaim with an
  empty market → recreate raises TemporaryError and succeeds once offers
  return; graceful pre-expiry rollover → replacement launched alongside,
  promoted only after its health probe passes, old rental destroyed, alert
  stays silent on the planned id swap. To add a scenario: seed CRs with
  `_seed_cr` (pass `instance_spec_extra` for healthCheck/rollover), mutate
  `FakeVast` (`reclaim`/`outbid`/`add_offer`/`remove_offer`/`set_expiry`/
  `set_ports`), then `_tick_*` in the order the real timers would fire.
- `tests/fake_k8s.py` is the CustomObjectsApi double with uid and
  resourceVersion checks; `tests/test_operations.py` drives the handlers with
  it and the real SDK against fakevast (`run(..., crash=True)` drops the
  status patch). `tests/e2e_kind/test_o04_ha.py` starts two operator processes
  and uses SIGKILL/SIGSTOP; it scales the in-cluster operator to 0.
- `tests/fakevast/` is a stdlib HTTP fake of the Vast.ai API (offers,
  bundles search, asks create, instances, templates, secrets) with an admin
  API for fault injection (`/_admin/faults/`: create status/delay, boot time,
  unhealthy workers). Every instance gets a real HTTP health listener. It
  reproduces live quirks: rented offers disappear from search, country
  filter matches `"State, CC"`, `runtype=args` + onstart breaks the
  container. `tests/test_wire_fakevast.py` runs the *real* SDK against it
  in-process (what goes over the wire, how many PUTs a slow create sends).
- `tests/e2e_kind/` runs the operator image in kind against fakevast (set
  `VASTOP_E2E_KIND=<kind context>`; refuses non-kind contexts). The SDK
  honours `VAST_URL`, so the chart only needs `extra_env`. Real Vast.ai:
  `VASTOP_REAL_VAST=1` runs `test_real_vast.py` (rents one cheap verified
  machine, BlueGreen template change, destroys only what it created and
  asserts pre-existing rentals are untouched). Rebuild + `kind load` the
  images before running.
- `tests/e2e_kind/test_ci06_migration.py` moves VastTemplate references to
  versions the way production will; `test_ci08_account_env.py` covers inherited
  account env; `test_real_vast_versions.py` is the paid real Vast.ai check,
  `test_real_vast_gpu_pool.py` the one for a group with certificates. Both skip on an
  account with env vars unless `VASTOP_REAL_ACCOUNT_ENV=1`: test hosts get them too.
- `tests/fakecloudflare.py` is the Cloudflare API for `tests/test_cloudflare.py`
  and `tests/e2e_kind/test_c01_tunnels.py`; its error codes were compared with the
  real API. `tests/test_real_cloudflare.py` runs the controller against
  the real one and needs a token, see its head.
- `tests/test_broker.py` calls the broker over real mTLS; its autouse fixture
  looks for the marker token in logs, output and objects after every test.
  `tests/e2e_kind/test_c02_broker.py` needs the cluster of
  `test_p02_enrollment.py`.
- `tests/e2e_kind/test_p02_enrollment.py` issues, renews and revokes worker
  certificates with a real cert-manager. It is skipped unless the cluster has the
  `gpu-worker` issuer and its CertificateRequestPolicy.
- `tests/e2e_kind/test_real_vast_flow.py` is the whole life of a rental on real
  Vast.ai and Cloudflare (6-7 minutes, a few cents): CI publisher, launch by
  version, a GPU job, certificate and tunnel from inside the rental, a killed
  worker with alert, recreate and resolve; and a bid rental with a rollover and a
  lost bid.
- `tests/e2e_kind/test_rental_safety.py` covers launch timeout, failed machines and
  spend limits in kind, `test_real_vast_safety.py` the limit, price and credit
  metrics on real Vast.ai. `tests/test_spend*.py` need `spend.reset()` per test.
- `tests/e2e_kind/test_alertmanager.py` installs kube-prometheus-stack and a
  webhook receiver: alerts must arrive and resolve. Use a kind cluster of its
  own. `tests/test_prometheus_rules.py` renders the chart and runs `promtool`
  (skipped when `helm` or `promtool` is missing).
- `tests/fixtures/offers_rtx5090_anonymized.json` holds 53 real RTX 5090
  offers with ids/hosts/machines remapped and no IPs; placement tests run
  on it.

## Things that will bite you

- **Every path that destroys before it launches calls `check_budget` first**,
  after `releases.prepare`, with the same exclusions as the launch, and passes the
  offers on. A refusal after the destroy leaves no serving rental.
- **A new path that replaces a failed rental must call `failed_machines.remember`**
  after the destroy and before the launch. A new reason that is not the machine's
  fault belongs in `problems.machine_at_fault`.
- **Vast.ai cuts the disk to what the machine has.** Asked for 100 GB, a rental got
  46.8 GB and no error (seen live 2026-12-23). `fetch_order_candidates(min_disk_gb=)`
  drops offers whose `diskSpace` is below the template's `diskGB` (32 by default) and
  raises `DiskTooSmall` when none is left; `check_budget` raises it before a destroy,
  also without a limit. An offer without `diskSpace` passes. A group still pins such
  an offer; the launch then takes another one that no sibling holds.
- **Never compute a launch timeout from the stored phase.** After a downtime of the
  operator the rental may be running by now.
- **The user endpoint returns personal data.** Never log its answer, an error text
  of the account poll or a traceback.
- **A lost rental leaves `actualCostPerHour` in status.** Check
  `problems.rental_gone` before using it.
- **Templates are read-only by default** (`VAST_TEMPLATE_MODE=preserve`). The
  template write methods of `VastClient` refuse in that mode. `tests/conftest.py`
  sets `manage` for the old tests; processes started by a test need it in their
  own env (`tests/e2e_kind/test_o04_ha.py`).
- **A versioned ref never falls back to a VastTemplate**, and a lookup failure
  never destroys a rental. `templateRef` changes are compared by
  `launchRequest`, not by the marker in `resolvedTemplate`.
- **The SDK turns `extra_env` into a dict**; the raw API returns a list of pairs.
- **`VASTOP_*` env of a rental is set by the operator only** (`_launch_env`), is
  new for every launch and must stay out of `launchRevision`. The enrollment
  token must not reach a log, a status or an Event; `create_instance` removes it
  from error texts.
- **A create at Cloudflare is never just repeated.** `createRequestedAt` is stored
  before the call; without an answer the tunnel is looked up by name and the next
  create waits `SETTLE_SECONDS`. Cleanup waits the same time.
- **The connector token must not reach a log, a status, an Event or an exception
  text.** It is a `ConnectorToken`, whose repr hides it, until the broker answers;
  `CloudflareApi` reports a failure by status and code only.
- **Never delete a Cloudflare resource because it looks unused.** Orphans are only
  reported: another cluster may use the same account.
- **`EnrollmentError` is a `kopf.TemporaryError`, not a `VastAPIError`.** It is
  raised before anything was sent to Vast.ai; do not catch it as a refused offer.
- **Do not run two test suites at once**: they exhaust the local ports
  (`Errno 49`), and the local operators of `test_o04_ha.py` run from the
  checkout, so do not edit `src` meanwhile.
- **Every create goes through a `Journal`, every destroy through a client with
  `owner_uid`.** `launch_instance` requires `journal`; `VastClient` without
  `owner_uid` refuses `destroy_instance`. New Vast.ai writes must use
  `_run_write`, never `_run`, and let `NotLeaderError` through: it is not a
  `VastAPIError`, because "refused" would mean "nothing was rented".
- **Never decide on kopf's `status` across an `await`.** In timers it is a live
  view: another handler's write shows up in the middle of a tick, and kopf
  applies a patch only after the handler returned. Work inside
  `operations.exclusive` and use the snapshot it yields.
- **Check that a launch is allowed before the destroy** (`_check_launchable`).
  A launch refused after the destroy leaves no serving rental.
- **Never clear `status.operation` through the kopf patch alone.** `settle`
  removes an abandoned record on the API server itself, because the launch
  that follows re-reads the live object and refuses while it is there.
- **No `None` inside a list in a status.** The API server drops nulls there, and
  kopf then warns that the stored status differs.
- **No CRD default for `managementPolicy`.** A default would appear in the
  diff of every existing object after the CRD upgrade.
- **Kopf finalizer.** `settings.persistence.finalizer = "vast.ai/instance-finalizer"`
  is set in `handlers/__init__.py`. If you change the finalizer string,
  existing CRs in clusters will be stuck until manually patched.
- **Blocking SDK in async handler.** Never call `self._sdk.xxx()` directly
  from a handler — always go through `VastClient` so the call is dispatched
  via `asyncio.to_thread`. A blocking call freezes the entire kopf event loop.
- **Cross-namespace refs are forbidden.** Both `templateRef` and `orderRef`
  are `{name}`-only by design (RBAC simplicity). Don't add a `namespace`
  field without first expanding the ClusterRole in `deploy/rbac.yaml`.
- **Order timer cadence.** The kopf timer runs every
  `CONFIG.order_refresh_seconds` (default 300). `spec.refreshIntervalSeconds`
  only throttles further — it cannot make a single Order refresh faster than
  the global interval. To poll faster, lower the env var.
- **`on_update` for VastInstance calls `_launch` directly**, bypassing kopf's
  normal delivery. That means it shares the same `patch` object and runs in
  the same handler invocation; don't refactor `_launch` to depend on
  decorator-injected kwargs that aren't passed in `on_update`.
- **Vast.ai search query is a single string.** `OfferFilters.to_query()`
  builds a space-separated `key=value` / `key>=value` query. Adding new
  filters means extending `OfferFilters` + `to_query()` — the SDK parses the
  string with its own field whitelist (`vastai/api/query.py: offers_fields`);
  a field not in that set raises. List filters use `field in [A,B]` (no
  spaces inside brackets; underscores in GPU names become spaces SDK-side).
  RAM filters (`cpu_ram`, `gpu_ram`) are written in GB — the SDK multiplies
  by 1000 itself; do NOT pre-convert.
- **`verified=any` vs `verified=true`.** The SDK seeds
  `verified=true rentable=true external=false` defaults into every string
  query. `verifiedOnly: false` therefore must emit `verified=any` to *clear*
  the default — omitting the term keeps the default and silently filters.
- **Legacy vs nested Order fields.** `_filters_from_spec` reads the nested
  blocks first, flat fields second. The CRD defaults flat fields
  (`numGpus=1`, `diskGB=32`, `minDownloadMbps=100`, `rentalType=on-demand`),
  so a nested-only manifest still gets those defaults injected by the API
  server — that's fine because nested values, when present, always win.
- **Bid price flows through Order status, not spec.** Launcher reads
  `OrderPick.bid_price_per_hour` which comes from
  `VastOrder.status.effectiveBidPerHour`. After an on-demand fallback,
  `rentalTypeInUse=on-demand` and no bid is placed — even though
  `spec.rental.type` still says interruptible. Always branch on the status
  field, not on spec.
- **healthCheck.port is the container port.** The prober translates it to
  the external port via the instance's docker port map (`InstanceState.ports`)
  and falls back to the container port only when no mapping exists. The
  port must be EXPOSEd by the image or published via template `ports`,
  otherwise Vast.ai never maps it and probes hit a closed port until
  `failureThreshold` flips `workerHealthy=false`.
- **WorkerUnhealthy recreate destroys a *live* rental.** Unlike
  Terminated/RentalExpired (instance already gone), the unhealthy-worker
  path destroys the still-running instance before relaunching. If you add
  recreate-eligible events, check whether the old rental needs destroying.
- **Call `_note_events` before repairing.** A self-heal can replace a lost
  rental within one tick. Neither a scrape nor a later handler then sees the
  problem; only the time in `status.lastEvents` makes the alert fire.
- **A new problem touches several places**: `problems.py`, the list in
  `prometheusrule.yaml`, a runbook, and for recreate the enum in both CRD
  copies. `tests/test_prometheus_rules.py` checks the first three.
- **A failed API read must fail the scrape.** Returning no instances instead
  would resolve every alert. `VastOperatorDown` covers the failed scrape.
- **Tests must not import `vastai_operator.vast_client` before conftest
  runs.** If you reorganize into subpackages, double-check load order; the
  current module-level stub in conftest depends on conftest running before
  test collection.
- **A lost rental is recognised by its message.** `problems.py` and
  `_classify_event` look for "not found on Vast.ai" in `status.message`,
  written by `handlers/instance.py`; change them together. It counts as
  `RentalExpired` when `status.rentalEndTime` had been reached when the loss
  was seen (`lost_rental`), else as `InstanceTerminated`.
- **A planned id swap must not fire InstanceTerminated.** `_classify_event`
  fires `InstanceTerminated` only when the id is *lost* (`last_id` set,
  current id falsy), NOT on a change `last_id → new valid id`. Rollover,
  template-drift recreate and alert recreate all swap `instanceId` to a fresh
  value; treating that as a termination would notify (and possibly recreate)
  on every healthy handoff. If you re-add id-change detection, exclude these
  planned-swap paths.
- **Every recreate path clears `instanceId` before launching, and the sync
  timer finishes the job.** Template drift, ref change and restart all destroy
  the old rental, set `status.instanceId = None`, then launch. If the launch
  fails, `sync_status` → `_relaunch_if_pending` retries on later ticks whenever
  `instanceId` is empty and `launcher.was_launched(status)` is true. The
  `was_launched` guard is what keeps the timer from racing a still-retrying
  `on_create` into a double rental — do not relax it. For the same reason
  `on_update` swallows a launch failure instead of raising: kopf would replay
  the diff and destroy whatever the timer relaunched meanwhile.
- **One owner per relaunch.** `spec.restartPolicy: Always`
  (`RestartConfig`, `_restart_reason`, `_restart`) makes the VastInstance
  controller replace the rental itself (not found / `workerHealthy=false` /
  Stopped|Failed held past `restartGraceSeconds`, measured from
  `status.phaseTransitionTime`; `minRestartIntervalSeconds` is the floor
  between launches). `alert._do_recreate` therefore returns `None` when the
  instance has `restartPolicy: Always` or a pending relaunch — the alert only
  notifies. If you add another component that launches, give it the same check.
- **A destroy that fails must stop the recreate.** `destroy_instance` already
  treats 404 as success, so any `VastAPIError` from it means the rental may be
  alive; drift and restart raise `TemporaryError` rather than launch a second
  one. `_is_not_found` trusts `exc.response.status_code` and only falls back to
  text with URLs stripped — the URL carries the instance id and the API key,
  either of which can contain "404".
- **VastAlert cooldown defers, it does not drop.** Inside the cooldown `watch`
  leaves `lastObserved*` untouched so the transition is still a transition on
  the first tick after it. Writing them first consumes the edge and the event
  never fires.
- **VastAlert recreate bypasses the VastInstance handler.** It calls
  `launch_instance` directly and `patch_namespaced_custom_object_status` on
  the VastInstance. The Instance handler's `@on.update` won't fire because
  spec didn't change — the Instance's own timer is what picks up the new
  instanceId. Don't add side effects that only the Instance handler runs
  (event emission, finalizer setup) on the create path without also wiring
  them into the launcher or alert recreate path.

## Operational edge cases (live cluster verified, kind 1.35.0)

These have been exercised end-to-end against a real Vast.ai account.

### Verified working

| Scenario | Observed behavior |
|---|---|
| **Instance created before Order has results** | `fetch_order_pick` raises `TemporaryError(delay=60)`. Kopf retries `on_create` every 60s. Once Order's `@kopf.timer` runs and writes `cheapestOfferId`, next Instance retry succeeds. Verified path: Order Pending → Ready (2 offers found) → Instance Resolving → Creating → Running. |
| **Instance references missing Template** | `fetch_template` raises `TemporaryError(delay=30)` (404 from k8s API). Instance phase stays `Resolving`. Log message: `Handler 'on_create' failed temporarily: VastTemplate {ns}/{name} not found`. Kopf retries indefinitely. |
| **Order with impossible `maxPricePerHour` (e.g. $0.0001)** | Vast.ai returns 0 offers. Status: `phase=NoMatch`, `matchCount=0`, `cheapestOfferId=null`. No exception. Downstream Instances using this Order get `TemporaryError` from `fetch_order_pick`. |
| **VastAlert created with `instanceRef` that points at a non-existent Instance** | `_read_instance` returns `None`. Classifier sees `last_id=None` (first observation), returns no event. Alert stays in `Watching` with `notifyCount=0`. Does NOT fire `InstanceTerminated` — that only fires after at least one observation of a real Instance. |
| **VastTemplate spec change → Instance auto-recreates** | Sequence: (1) VastInstance Running with `resolvedTemplate=tmpl@1`. (2) `kubectl patch vasttemplate ... '{"spec":{"diskGB":20}}'` bumps generation to 2. (3) Within one `sync_interval_seconds` cycle (default 60s), `_check_template_drift` returns true. (4) Operator log: `VastTemplate drift detected (was tmpl@1); destroying instance N and recreating`. (5) New Vast.ai instance launched with new spec. Verified ~46s from patch to relaunch. |
| **Worker health probing against a real instance** (2026-06-12) | Image `valentynandreishyn/vast-healthcheck-test:latest` (source: `deploy/healthcheck-test/`) launched on the cheapest verified offer (GTX 1070 Ti, $0.048/hr, `runtype=args`). Vast.ai mapped the EXPOSEd port: `ports: {"8080/tcp": [{"HostPort": "50708"}]}` — exactly the shape `InstanceState._parse_ports` expects. External probe of `publicIp:50708/healthz` returned 503 during the 2-min warm-up, then 200 at ~130s uptime. Full operator probe path validated end-to-end. Instance destroyed after (~$0.005 total). |
| **Interruptible (bid) search via `OfferFilters`** (2026-06-12) | `search_offers(type="bid")` with `gpu_name in [RTX_3090,RTX_4090] gpu_ram>=20 dph_total<=0.25` returned 59 offers with `min_bid` populated (cheapest: $0.0147/hr, min_bid $0.0133). Impossible bid search (B200 ≤ $0.01) returns 0 offers — the fallback branch triggers as designed. Live *launch* of a bid instance not yet exercised (see TODO). |
| **Updated CRDs apply cleanly** (2026-06-12) | All four CRDs `kubectl apply`d to the kind cluster (context `kind-crossplane`); examples 12 + 17 pass `--dry-run=server` against the new schemas. |

### Known bugs / sharp edges

- **Vast.ai does NOT track Docker HEALTHCHECK.** Verified live (2026-06-12):
  an image with a proper `HEALTHCHECK` directive (503 → 200 after 120s) ran
  on a real instance; the full `show_instance` key inventory contains *zero*
  health/check fields, and `actual_status` stayed `running` the whole time
  the container was failing its own healthcheck. Docker-level
  healthy/starting/unhealthy state is invisible through the Vast.ai API.
  This is exactly why the operator probes the worker externally
  (`spec.healthCheck` → `health.probe` over `publicIp:externalPort`) instead
  of relying on the platform. Test harness: `deploy/healthcheck-test/`.

- **Vast.ai `update_template` is unusable.** PUT `/template/` returns 400
  `"Invalid Creator ID"` unless the payload includes `creator_id` matching
  the API key's user. The `vastai` SDK doesn't set this field, so any
  `update_template` call from a normal user 400s. Workaround in
  `handlers/template.py:on_update` — recreate the template (new hash) and
  delete the old one. Side effect: the Vast.ai-side template hash changes on
  every k8s VastTemplate spec mutation. Confirm any consumer that caches
  hashes (none today) reads `status.vastTemplateHash` afresh on each launch.

- **`runtype` is required for the instance to actually run.** Plain
  `ubuntu:22.04` (or any image without a Vast.ai-aware entrypoint) launches
  with `actual_status=running` from Vast.ai's perspective but the Vast UI
  shows "Template not found - this template is not creating" and the
  container has no PID 1. `VastTemplate.spec.runtype` (default `ssh`) is
  forwarded to `create_instance`; valid values: `ssh`, `ssh_proxy`,
  `jupyter`, `jupyter_proxy`, `args`. For `ssh` Vast.ai injects its own sshd
  and the container stays up. For `args` you must supply an `onstart` that
  blocks (e.g. `sleep infinity`) or the container exits immediately.
- **Offer fallback only on a 4xx.** `launch_instance` tries up to
  `MAX_OFFER_ATTEMPTS` candidates, moving on only when Vast.ai *rejects* an
  offer (`VastAPIError.rejected`, any 4xx). A 5xx or a timeout stops at once:
  the rental may exist. `create_instance`/`create_template` use an SDK with
  `retry=1` (`_sdk_once`) because the SDK otherwise retries a timed-out
  PUT /asks/ and rents twice (the retry then gets a 400 that looks like a
  rejection). Reads keep the retrying SDK.
- **`runtype=args` + onstart breaks the container.** Vast.ai uses `onstart`
  as the container entrypoint *as one argv element* (`exec: "python3
  /x.py": no such file`), even when an `args` list is sent too, and leaves
  `actual_status=created` forever. Seen live 2026-12-21. The operator sends
  the command only as `args=["sh","-c",onstart]` with a null onstart, and
  registers `args` templates without onstart. `InstanceState.container_error`
  (status_msg markers) turns such a container into phase `Failed` with
  message "Container failed to start: …" instead of an endless `Creating`.
- **Instance pre-create cost.** Kopf's `@on.create` for VastInstance runs
  almost immediately after `kubectl apply`. If the spec is wrong (missing
  Template, bad image), the *first* attempt may still cause `create_instance`
  to be called on the Vast.ai side once Template+Order resolve — meaning a
  real rental can start before you notice the misconfig. Always validate the
  example manifests with `kubectl apply --dry-run=server` first.
- **kubectl status patches race kopf.** Trying to inject test state via
  `kubectl patch --subresource=status` while kopf is also writing status
  causes lost updates. For test/observation purposes, use a real Instance
  lifecycle rather than synthesizing status.

### Deployment quirks

- Default base image (`python:3.14-slim`; quirk verified on 3.11 and 3.14)
  ships with a group named `operator` already; the Dockerfile must explicitly
  create a uniquely-named user (`vastop`). Renaming back to `operator` will
  fail with `useradd: group operator exists`.
- Container verified on Python 3.14 (2026-06-12): image builds, all 98 tests
  pass inside `python:3.14-slim`, entrypoint reaches kopf startup (fails only
  on missing kubeconfig outside a cluster, as expected). Direct deps pinned
  at latest: kopf 1.44, kubernetes 36.0, vastai 1.0, pydantic 2.13,
  httpx 0.28; floors in `pyproject.toml` match. `uv lock --upgrade` +
  `uv sync --all-extras` is the upgrade path — the repo is uv-managed.
- `kopf.cli.main` is not exposed in `kopf>=1.37`. The entrypoint uses
  `kopf.run(standalone=True, clusterwide=True)` directly — do not put kopf
  CLI subcommands (`run`, `--all-namespaces`) into Deployment args; the
  module-level entrypoint already encodes those.
- `kubectl apply -f deploy/examples/vastinstance-example.yaml` includes a
  placeholder `Secret`. Apply the real Secret with `kubectl create secret
  generic vastai-credentials --from-literal=VAST_API_KEY=...` **first**, then
  apply the example with the `Secret` block filtered out, e.g.:

  ```bash
  python -c 'import yaml,sys; \
    docs=[d for d in yaml.safe_load_all(open(sys.argv[1])) if d and d["kind"]!="Secret"]; \
    print("---\n".join(yaml.safe_dump(d) for d in docs))' \
    deploy/examples/vastinstance-example.yaml | kubectl apply -f -
  ```

### Wire-level observations

- Vast.ai SDK's `search_offers` and `create_instance` raise
  `requests.HTTPError`, not a SDK-typed exception. `VastClient` wraps these
  in `VastAPIError` so handlers can `except VastAPIError` cleanly. If you add
  a new SDK call, wrap it the same way or kopf will see an uncaught
  exception and the status patch you intended (e.g. `phase=Failed`) will
  never write.
- The wrapped `VastAPIError` message contains the raw URL with the API key
  appended as a query param. Do not log it unredacted — strip
  `?api_key=...` before it reaches a log, a status or an Event.
- **SDK strips template registry credentials.** `sdk.create_template` keeps
  only `login.split(" ")[0]` as `docker_login_repo`; user/pass never reach the
  API, so private-registry templates registered through it cannot pull.
  `VastClient.create_template` therefore POSTs `/template/` directly with
  `docker_login_user`/`docker_login_pass` when `imageLogin` carries all three
  parts (the same fields the Vast.ai web console uses).
- `show_instance` exposes `is_bid` and `min_bid` for interruptible rentals,
  and the `ports` map lists each mapping twice (IPv4 `0.0.0.0` + IPv6 `::`
  bindings with the same HostPort); `InstanceState._parse_ports` takes the
  first binding.
- For `runtype=args` you must pass the container command explicitly
  (`create_instance(..., args=[...])`); the image's own `CMD` is not enough.
  Verified live: `args=["python3", "/healthserver.py"]` →
  `status_msg: "success, running <image>"`. Do not also send `onstart` (see
  "runtype=args + onstart" above).
- Offer `geolocation` is `"State, CC"` for US/Canada and `"Country, CC"`
  elsewhere; offers carry `machine_id`, `host_id`; several offers can share
  one host. `show_instances` rows carry `label`, `template_hash_id`,
  `template_id`, `host_id`, `machine_id`, `geolocation`. Template readback
  returns registry login user/pass in clear text — never log it.

## Not verified on real Vast.ai

- A rental that reaches its end date while the operator waits for a replacement.
- An answer of the worker through its public tunnel name: the zone used for the
  tests challenges clients that are not browsers. The connector inside a rental
  does connect.
- A pull from a private registry through a template that CI published.

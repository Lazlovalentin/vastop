# vastai-operator Helm chart

Deploys the Vast.ai Kubernetes operator (CRDs + RBAC + Deployment).

## Install

From the published OCI chart (GitHub Container Registry):

```bash
helm install vastai-operator oci://ghcr.io/lazlovalentin/vastai-operator \
  --namespace vastai-operator-system --create-namespace
```

Or from a local checkout:

```bash
helm install vastai-operator deploy/helm/vastai-operator \
  --namespace vastai-operator-system --create-namespace
```

The default image is `ghcr.io/lazlovalentin/vastop` (tag falls back to the chart
appVersion). Override with `--set image.repository=… --set image.tag=…`.

Wire a global Vast.ai API key (optional — CRs can carry their own
`spec.apiKeySecretRef`):

```bash
# let the chart create the Secret
helm upgrade vastai-operator deploy/helm/vastai-operator -n vastai-operator-system \
  --reuse-values --set vastApiKey.create=true --set vastApiKey.value=YOUR_KEY

# OR reference an existing Secret holding key VAST_API_KEY
helm upgrade vastai-operator deploy/helm/vastai-operator -n vastai-operator-system \
  --reuse-values --set vastApiKey.existingSecret=vastai-credentials
```

## CRDs

The CRDs ship under `crds/`. Helm installs them on first `helm install`
but **does not upgrade them** on `helm upgrade` (standard Helm behaviour). When
the CRD schema changes, re-apply manually:

```bash
kubectl apply -f deploy/crds/
```

## Key values

| Key | Default | Notes |
|-----|---------|-------|
| `replicaCount` | `1` | One replica works, the others stand by (Lease). |
| `image.repository` | `vastai-operator` | Operator image. |
| `image.tag` | `""` | Falls back to `Chart.AppVersion`. |
| `config.syncIntervalSeconds` | `60` | `VAST_SYNC_INTERVAL`. |
| `config.healthProbeIntervalSeconds` | `24` | `VAST_HEALTH_PROBE_INTERVAL` (5 probes / 2 min). |
| `config.searchTimeoutSeconds` | `""` | `VAST_SEARCH_TIMEOUT` (empty = operator default). |
| `config.orderRefreshSeconds` | `""` | `VAST_ORDER_REFRESH` (empty = operator default). |
| `config.failedMachineSeconds` | `86400` | `VAST_FAILED_MACHINE_SECONDS`. How long a machine that failed ranks last in its VastOrder; `0` turns it off. |
| `config.accountPollIntervalSeconds` | `""` | `VAST_ACCOUNT_POLL_INTERVAL` (empty = 300). |
| `config.maxHourlyCostUSD` | `""` | `VAST_MAX_HOURLY_COST_USD`, see [Spend limits](#spend-limits) (empty = no limit). |
| `vastApiKey.create` / `.value` | `false` / `""` | Chart-rendered Secret. |
| `vastApiKey.existingSecret` | `""` | Reference a pre-existing Secret. |
| `serviceAccount.create` | `true` | |
| `rbac.create` | `true` | Cluster-scoped (cross-namespace Secrets + CRs). |
| `metrics.podMonitor.enabled` / `.labels` | `false` / `{}` | Scrape the operator; needs Prometheus Operator. |
| `metrics.prometheusRule.enabled` / `.labels` | `false` / `{}` | Alert rules for Alertmanager. |
| `metrics.prometheusRule.severity` | `{}` | Severity per alert name. |
| `metrics.prometheusRule.creditWarningHours` / `.creditCriticalHours` | `48` / `12` | Alert when the credit lasts fewer hours. |
| `enrollment.enabled` | `false` | Client certificates for workers, see below. |
| `cloudflare.enabled` | `false` | A public name for every rental, see below. |
| `createNamespace` | `false` | Prefer `--create-namespace`. |

## Machines that fail

A rental that is replaced because it failed puts its machine into
`status.failedMachines` of the VastOrder. Every VastInstance and group that rents
through this order then uses the machine only when nothing else is offered.
Entries expire after `config.failedMachineSeconds`. An outbid or expired rental,
or one that disappeared from Vast.ai, does not count.

To never rent a machine or a host again, name it in the order. Rentals that
already run there stay; delete them by hand if they must go.

```yaml
spec:
  placement:
    excludeMachines: [12345] # status.matchingOffers[].machineId
    excludeHosts: [678]      # every machine of this host
```

## Template versions

`templateRef: {name, version}` needs `releasePolicy`. Without a trusted creator id
and a role for the name nothing is launched.

```yaml
config:
  templateMode: preserve       # the operator never writes templates
releasePolicy:
  creatorIds: {default: 12345} # `id` of the Vast.ai user that CI publishes with
  accountEnv: [HF_TOKEN]
  roles:
    media-5090:
      images: [registry.example.com/media-worker]
      requiredAccountEnv: [HF_TOKEN]
```

## Spend limits

Two ceilings on the hourly cost, both off by default:

- `config.maxHourlyCostUSD` counts every rental of the Vast.ai account, also
  those the operator does not manage. With several API keys
  (`apiKeySecretRef`) it applies to each account on its own, not to their sum.
- `spec.maxHourlyCostUSD` of a `VastInstanceGroup` counts its replicas and
  their replacements.

A launch that would exceed one is refused before Vast.ai is asked. It shows in
`status.spendLimit`, raises `VastSpendLimitReached` and is tried again about
once a minute. Cheaper offers of the order that fit are used instead.

- **No rental is destroyed for a limit**, also not when you lower it below what
  runs now.
- A restart or recreate is checked before the old rental is destroyed, and the
  old one does not count. It works at a full budget, and always if the new
  rental costs no more than the old one. If the order has no offer at all, a
  limit also makes it keep the old rental.
- **Blue-green updates and pre-expiry rollovers rent a second machine for a
  while**, and both count. Without room the serving rental stays and the
  replacement waits. A rental that then reaches its end date is gone. Leave room
  for one more machine (`maxSurge` more in a group).
- An offer counts with its price, or the bid for an interruptible one, plus the
  storage price of the template's disk. A limit gives way by 2 %.
- After an upgrade the first launch waits for the next search of its order: older
  results have no storage price.
- A launch that Vast.ai does not list yet counts against every account limit,
  because two API keys can belong to one account.
- Stopped rentals count at their full price: they can resume.
- If the rentals cannot be listed or one has no price, nothing is launched.

## Worker certificates

With `enrollment.enabled` a rental of a role with `enrollment: true` gets a
one-time token. Its agent exchanges it for a client certificate
`spiffe://<trustDomain>/worker/<rental id>/<generation>` and renews that
certificate itself.

```yaml
rbac:
  secretNamespaces: [production] # required, without the enrollment namespace
enrollment:
  enabled: true
  url: https://enroll.example.com
  trustDomain: gpu.example.com
  tlsSecretName: enrollment-tls
releasePolicy:
  roles:
    media-5090:
      images: [registry.example.com/media-worker]
      enrollment: true
```

Before you enable it, the namespace `vast-enrollment` must hold the cert-manager
Issuer `gpu-worker` with its approval policy, the ServiceAccount `enrollment`
with rights on CertificateRequests, the ConfigMap `gpu-worker-trust` (`ca.crt`)
and the server certificate from `tlsSecretName`. Apply the CRDs by hand on an
upgrade. A load balancer or tunnel in front of the Service must pass TLS through,
because renewals authenticate with the client certificate.

A running rental gets no certificate afterwards. Raise `releasePolicy.version` to
replace the rentals. The service answers:

| Call | Body | Answer |
|------|------|--------|
| `POST /v1/identity` | `launchId`, `token` | `identity`, the only URI the CSR may contain |
| `POST /v1/enroll` | `launchId`, `token`, `csr` | `certificate` |
| `POST /v1/renew` over mTLS | `launchId`, `csr` with a new key | `certificate` |
| `POST /v1/ticket-keys` over mTLS | `launchId` | `issuer`, `jwks` (JSON text), see below |

After 202 or 503 repeat the same request, with the same CSR, when `Retry-After`
has passed. Any 4xx is final. The rental finds `VASTOP_LAUNCH_ID`,
`VASTOP_ENROLLMENT_URL` and `VASTOP_ENROLLMENT_TOKEN` in its env.

To revoke an identity by hand, set `spec.revokedAt` of its VastEnrollment to the
current time. This stops renewals; whoever accepts worker connections has to check
the record too, because a certificate that was issued stays valid for up to 24 h.

### Ticket keys

A Gateway that signs tickets for the workers can hand its public keys to them
through this service. Put a JWK Set into a ConfigMap in `enrollment.namespace`:

```yaml
enrollment:
  ticketKeys:
    configMapName: gateway-ticket-keys # key jwks.json
    issuer: https://gateway.example.com
```

`POST /v1/ticket-keys` needs the latest certificate of a rental that is not
revoked, like a renewal. The one before it works until the next renewal, because
the rental may not have received the new one. Without `configMapName` it answers 404.

The file is read on every call, so a change of the ConfigMap needs no rollout.
The kubelet brings it into the pods within about two minutes, not into all of them
at the same moment. The set is served whole or not at all: a private key (`d`), a
key other than Ed25519, an unknown field, a repeated `kid`, an empty set or more
than 16 keys give 503 and an ERROR `The ticket keys are not served`. Certificates
are not affected by that.

## Public names through Cloudflare Tunnels

With `cloudflare.enabled` every new rental of a listed role gets its own remotely
managed Cloudflare Tunnel and the name `<worker>-<uuid>.<zone>`. The tunnel leads
only to one port on the loopback interface of the rental. Tunnel and DNS record
are removed when the rental is given up; a rental never waits for Cloudflare.

```yaml
cloudflare:
  enabled: true
  accountId: 0123456789abcdef0123456789abcdef
  zoneId: 0123456789abcdef0123456789abcdef
  zone: example.com
  existingSecret: cloudflare-token # key CLOUDFLARE_API_TOKEN, release namespace
  roles:
    media-5090: {port: 8000}
```

It needs `enrollment.enabled`, and `enrollment: true` on the role. Give the API
token only Cloudflare Tunnel Edit on the account and DNS Edit on this zone. The
universal certificate covers one level below the domain, so a `zone` such as
`gpu.example.com` needs a certificate for `*.gpu.example.com`.

The operator creates a VastTunnel per rental, in the namespace of the
VastInstance and named after the launch. A VastTunnel made or changed by hand has
no effect, because the controller compares it with the VastEnrollment.

```bash
kubectl get vasttunnels -A
```

`Provisioned` means that tunnel, ingress and DNS exist, `Connected` that
Cloudflare also sees a connector. Neither says that the worker answers. The
rental finds `VASTOP_ROUTE_ID` and `VASTOP_ROUTE_HOSTNAME` in its env. It gets the
connector token from the [broker](#connector-tokens).

- Records and tunnels of others are never changed. If the name is taken, the
  VastTunnel fails with `DnsConflict`.
- A tunnel that somebody deleted at Cloudflare is not made again. Replace the
  rental.
- Before you switch the component off, give up the rentals that have a tunnel and
  wait until `kubectl get vasttunnels -A` is empty. Only the controller removes
  the finalizer.
- Do not look the name up before the phase is `Connected`. A resolver that asks too
  early remembers for up to 30 minutes that the name does not exist.
- Deleting a tunnel does not close all connections of a running connector at once.
  Removing the DNS record, which happens first, is what cuts the rental off.
- The security rules of the zone also apply to these names. Bot Fight Mode answers
  an API client with 403 and `cf-mitigated: challenge` before the request reaches
  the tunnel. Let the callers through with a skip rule, for example by their
  egress addresses.
- Every tunnel costs about 3 API calls a minute. Cloudflare allows 1200 calls in
  5 minutes per user, which is enough for about 80 rentals.

### Connector tokens

`cloudflared` in the rental needs the token of its tunnel. The broker, a
Deployment of its own in `enrollment.namespace`, reads it from Cloudflare for
every call and stores it nowhere. The rental authenticates with its worker
certificate and finds the URL in `VASTOP_CONNECTOR_URL`.

```yaml
cloudflare:
  broker:
    enabled: true
    url: https://connector.example.com
    existingSecret: broker-token # key CLOUDFLARE_API_TOKEN, enrollment.namespace
    tlsSecretName: broker-tls    # server certificate, enrollment.namespace
```

Make a separate API token with Cloudflare Tunnel Edit on the account and nothing
else. Cloudflare has no permission that only reads a connector token, so Edit is
the least possible; the broker itself sends no writes. The chart refuses the
Secret of the controller, but it cannot see what a token may do: check that when
you create it. A load balancer in front of the Service must pass TLS through.

`POST /v1/connector/start` over mTLS takes `workerId`, the value of
`VASTOP_LAUNCH_ID`, and `launchId`, a new lowercase random UUID for every call.

| Answer | Meaning | What the rental does |
|--------|---------|----------------------|
| 200 `tunnelId`, `token` | The tunnel is `Provisioned` or `Connected` | Starts `cloudflared` |
| 202 | The tunnel is not ready | Calls again after `Retry-After` |
| 429 | More than 5 starts in 10 minutes or 50 in a day, or calls within 5 seconds | Calls again after `Retry-After` |
| 502, 503, 504 | Cloudflare or Kubernetes failed | Calls again after `Retry-After` |
| 409 | This `launchId` was used before | Calls again with a new one |
| 401 | No valid certificate, or it is older than the last two | Calls again with its latest certificate |
| 400, 403 | Bad request, the rental is not active, or the tunnel is not its own | Does not repeat it |

Every token that was given out has a VastConnectorLaunch, which holds no secret
and goes away with the VastEnrollment. A lost answer is not repeated: the next
call takes a new `launchId`, and so does a restart of `cloudflared`.

Before it reads a token the broker compares the name of the tunnel at Cloudflare
with the route of the rental, because the VastTunnel lives in the namespace of the
workload and its status may have been changed there.

```bash
kubectl get vastconnectorlaunches -n vast-enrollment
```

A token that was given out stays valid until the tunnel is deleted.

## Alerts

With Prometheus Operator in the cluster:

```yaml
metrics:
  podMonitor: {enabled: true, labels: {release: kube-prometheus-stack}}
  prometheusRule: {enabled: true, labels: {release: kube-prometheus-stack}}
```

Use the labels your Prometheus selects, otherwise it ignores both objects. The
alerts carry `alertname`, `severity`, `namespace` and `vastinstance`; route them
in Alertmanager. What each alert means: [docs/runbooks](../../../docs/runbooks).

`VastInstanceLaunchTimedOut` fires for a rental that is paid for but not Running
within `spec.launchTimeoutSeconds` of the VastInstance (1800 when unset). With
`restartPolicy: Always` the operator also moves it to another machine.

### Cost and credit

| Metric | Meaning |
|--------|---------|
| `vastop_instance_cost_dollars_per_hour` | Price of a rental, GPU and storage. `rental="current"` or, while a blue-green or rollover replacement is in flight, also `rental="replacement"`. Sum both for what the VastInstance costs. |
| `vastop_account_credit_dollars` | Prepaid credit left. |
| `vastop_account_spend_dollars_per_hour` | Price of all rentals on the account, also those the operator does not manage. |
| `vastop_account_autobilling_threshold_dollars` | Credit below which Vast.ai charges the card; 0 without autobilling. |
| `vastop_account_last_success_timestamp_seconds` | When the account was last read, 0 if never. |

Hours left: `vastop_account_credit_dollars / (vastop_account_spend_dollars_per_hour > 0)`.
Traffic is billed too but is in none of the prices. The account metrics cover the
operator's own key (`vastApiKey`) only. Accounts used through `apiKeySecretRef` have
no credit metric and no credit alert. The account is read every 5 minutes; after an
hour without an answer its series disappear, except the time of the last success.

The operator watches **all namespaces** (the entrypoint hard-codes kopf
`clusterwide=True`), which is why the RBAC is a ClusterRole with `get` on
Secrets cluster-wide.

## Uninstall

```bash
helm uninstall vastai-operator -n vastai-operator-system
# CRDs are NOT removed by helm uninstall — delete them explicitly if desired:
kubectl delete -f deploy/crds/
```

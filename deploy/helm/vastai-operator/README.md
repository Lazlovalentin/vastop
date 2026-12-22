# vastai-operator Helm chart

Deploys the Vast.ai Kubernetes operator (CRDs + RBAC + Deployment).

## Install

From the published OCI chart (GitHub Container Registry):

```bash
helm install vastai-operator oci://ghcr.io/lazlovalentin/vastai-operator \
  --version 0.2.0 \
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

The six CRDs ship under `crds/`. Helm installs them on first `helm install`
but **does not upgrade them** on `helm upgrade` (standard Helm behaviour). When
the CRD schema changes, re-apply manually:

```bash
kubectl apply -f deploy/crds/
```

## Key values

| Key | Default | Notes |
|-----|---------|-------|
| `replicaCount` | `1` | Keep at 1 — kopf peering not configured. |
| `image.repository` | `vastai-operator` | Operator image. |
| `image.tag` | `""` | Falls back to `Chart.AppVersion`. |
| `config.syncIntervalSeconds` | `60` | `VAST_SYNC_INTERVAL`. |
| `config.healthProbeIntervalSeconds` | `24` | `VAST_HEALTH_PROBE_INTERVAL` (5 probes / 2 min). |
| `config.searchTimeoutSeconds` | `""` | `VAST_SEARCH_TIMEOUT` (empty = operator default). |
| `config.orderRefreshSeconds` | `""` | `VAST_ORDER_REFRESH` (empty = operator default). |
| `vastApiKey.create` / `.value` | `false` / `""` | Chart-rendered Secret. |
| `vastApiKey.existingSecret` | `""` | Reference a pre-existing Secret. |
| `serviceAccount.create` | `true` | |
| `rbac.create` | `true` | Cluster-scoped (cross-namespace Secrets + CRs). |
| `metrics.podMonitor.enabled` / `.labels` | `false` / `{}` | Scrape the operator; needs Prometheus Operator. |
| `metrics.prometheusRule.enabled` / `.labels` | `false` / `{}` | Alert rules for Alertmanager. |
| `metrics.prometheusRule.severity` | `{}` | Severity per alert name. |
| `createNamespace` | `false` | Prefer `--create-namespace`. |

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

The operator watches **all namespaces** (the entrypoint hard-codes kopf
`clusterwide=True`), which is why the RBAC is a ClusterRole with `get` on
Secrets cluster-wide.

## Uninstall

```bash
helm uninstall vastai-operator -n vastai-operator-system
# CRDs are NOT removed by helm uninstall — delete them explicitly if desired:
kubectl delete -f deploy/crds/
```

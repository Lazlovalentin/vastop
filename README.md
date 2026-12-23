# vastai-operator

A Kubernetes operator that rents and manages GPU instances on
[Vast.ai](https://vast.ai) from custom resources.

Built with [Kopf](https://kopf.readthedocs.io/) and the
[`vastai`](https://github.com/vast-ai/vast-cli) Python SDK.

## Resources

| Kind | What it is |
|---|---|
| `VastOrder` | A search for offers (GPU, price, location), repeated on a timer. Rents nothing. |
| `VastInstance` | One rental: a template on the best offer of an order. Health checks, blue-green updates, replacement before the end date, self-healing. |
| `VastInstanceGroup` | Several `VastInstance`s of one order, spread over offers, machines or hosts. |
| `VastAlert` | Recreates the rental of an instance on chosen events. |
| `VastTemplate` | A Vast.ai template managed from the cluster. Optional: templates that CI publishes are found by name and version. |
| `VastEnvVar` | An account-level environment variable of Vast.ai. |

`VastEnrollment`, `VastTunnel` and `VastConnectorLaunch` are written by the
operator and its services when the chart values `enrollment` and `cloudflare` are
on.

Deleting a `VastInstance` destroys its rental.

## Quick start

### Helm (recommended)

```bash
helm install vastai-operator oci://ghcr.io/lazlovalentin/vastai-operator \
    --namespace vastai-operator-system --create-namespace
```

See [deploy/helm/vastai-operator/README.md](deploy/helm/vastai-operator/README.md)
for values (API-key wiring, sync/probe cadence, RBAC toggles).

### Raw manifests

```bash
# 1. Install CRD + RBAC + operator
kubectl apply -f deploy/namespace.yaml
kubectl apply -f deploy/crds/
kubectl apply -f deploy/rbac.yaml
kubectl apply -f deploy/deployment.yaml

# 2. Create a Secret with your Vast.ai API key
kubectl -n default create secret generic vastai-credentials \
    --from-literal=VAST_API_KEY=YOUR_KEY

# 3. Apply a template, an order and an instance. This rents a machine.
kubectl apply -f deploy/examples/03-template-pytorch.yaml
kubectl apply -f deploy/examples/05-order-rtx4090.yaml
kubectl apply -f deploy/examples/06-instance.yaml

# 4. Watch it
kubectl get vastorders,vastinstances -w
```

The operator writes `VastTemplate`s to Vast.ai only with `VAST_TEMPLATE_MODE=manage`
(chart value `config.templateMode`).

## Spend limits

Off by default: the chart value `config.maxHourlyCostUSD` limits what the whole
Vast.ai account costs per hour, `spec.maxHourlyCostUSD` a `VastInstanceGroup`. See the
[chart README](deploy/helm/vastai-operator/README.md#spend-limits).

## Alerts

The operator serves Prometheus metrics; the chart can install a `PodMonitor` and
alert rules for Alertmanager. See the
[chart README](deploy/helm/vastai-operator/README.md#alerts) and
[runbooks](docs/runbooks).

## Local development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Run the operator against your current kubeconfig context
export VAST_API_KEY=...
kopf run -m vastai_operator.handlers --verbose --all-namespaces

# Tests
pytest

# Lint / typecheck
ruff check src tests
mypy src
```

## Example

```yaml
apiVersion: vast.ai/v1alpha1
kind: VastOrder
metadata: {name: rtx4090}
spec:
  gpu: {names: [RTX_4090], count: 1}
  price: {maxPerHour: 0.60}
  placement: {region: eu}
---
apiVersion: vast.ai/v1alpha1
kind: VastInstance
metadata: {name: worker}
spec:
  templateRef: {name: media-5090, version: "0.0.1"}
  orderRef: {name: rtx4090}
  healthCheck: {port: 8080, path: /healthz}
  updateStrategy: {type: BlueGreen}
```

`templateRef.version` needs the chart value `releasePolicy`; see
[docs/migrate-to-template-versions.md](docs/migrate-to-template-versions.md).
Every field is described in the CRDs (`kubectl explain vastinstance.spec`); more
manifests are in [deploy/examples](deploy/examples/README.md).

## License

MIT

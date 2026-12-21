# VastOperatorDown

Prometheus sees no operator replica that reports itself active. Rentals keep
running and keep costing money, but nothing is replaced or repaired. The other
Vast alerts have no data and may resolve although their problem remains.

```bash
kubectl -n <namespace> get pods -l app.kubernetes.io/name=vastai-operator
kubectl -n <namespace> logs -l app.kubernetes.io/name=vastai-operator --tail=100
```

## What to do

- No running pod: check its events and image.
- Pod runs: open the target in Prometheus. A failed scrape means `/metrics`
  could not list VastInstances; check the operator's RBAC and the API server.
- No target at all: the PodMonitor lacks the labels your Prometheus selects
  (`metrics.podMonitor.labels`).

## When it resolves

An active replica is scraped again.

# VastTunnelControllerDown

No replica of the tunnel controller reports itself active. Tunnels that exist keep working. New rentals get no public route, and tunnels of destroyed rentals stay at Cloudflare.

```bash
kubectl -n <release-namespace> get pods -l app.kubernetes.io/name=vastai-cloudflare
kubectl -n <release-namespace> logs deploy/<release>-vastai-operator-cloudflare --previous
```

## What to do

- The pod does not start: look at its events. The Secret from `cloudflare.existingSecret` may be missing.
- The pod runs, but only waits for the Lease: another pod still holds it. It expires within 30 seconds.
- The pod is fine: check that Prometheus scrapes it (`metrics.podMonitor.enabled`).

## When it resolves

One replica holds the Lease again and Prometheus scrapes it.

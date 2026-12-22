# VastTunnelCleanupIncomplete

A rental was given up, but its tunnel or DNS record at Cloudflare still exists. The destruction of the rental does not wait for this, so it costs nothing at Vast.ai.

```bash
kubectl get vasttunnels -A
kubectl -n <release-namespace> logs deploy/<release>-vastai-operator-cloudflare
```

## What to do

- The controller does not run or `cloudflare.enabled` was switched off: start it again. Only it can finish the deletion.
- An API error in the log: check the token and the state of Cloudflare. The controller keeps trying.
- "is now named": the tunnel was renamed at Cloudflare. Delete it there by hand.
- As a last resort delete the tunnel and the CNAME by hand, then remove the finalizer `vast.ai/tunnel-finalizer` from the VastTunnel.

## When it resolves

The VastTunnel is gone.

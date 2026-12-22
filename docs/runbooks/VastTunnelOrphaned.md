# VastTunnelOrphaned

The Cloudflare account has tunnels named like the tunnel of a rental, `<worker>-<uuid>`, that no VastTunnel of this cluster knows. The controller looks every ten minutes and ignores tunnels younger than 15 minutes.

```bash
kubectl -n <release-namespace> logs deploy/<release>-vastai-operator-cloudflare | grep "without a VastTunnel"
```

## What to do

- Another cluster uses the same account: that is expected. Give each cluster its own account, or silence this alert.
- Otherwise somebody removed a finalizer or deleted the CRD. Check that no rental uses the tunnel, then delete it and its CNAME at Cloudflare.

## When it resolves

Every such tunnel is gone or has a VastTunnel.

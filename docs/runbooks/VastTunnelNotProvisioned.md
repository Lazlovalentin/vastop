# VastTunnelNotProvisioned

A rental should be reachable through its own Cloudflare Tunnel, but the tunnel, its ingress or its DNS record is missing or wrong. The rental itself runs and costs money.

```bash
kubectl get vasttunnels -A -o wide
kubectl -n <release-namespace> logs deploy/<release>-vastai-operator-cloudflare
```

## What to do

Look at the reason of the condition `Provisioned`:

- `CloudflareError`: the API refuses or does not answer. The message has the HTTP status and Cloudflare's error code. 401 or 403 means the token is wrong or lacks Tunnel Edit or DNS Edit. The controller keeps trying.
- `TunnelDeleted` or `TunnelRenamed`: somebody changed the tunnel at Cloudflare. It is not made again, because a deletion may have been meant to cut the rental off. Replace the rental.
- `DnsConflict`: the name has a DNS record that is not ours. Nothing overwrites it. Remove it by hand if it is wrong.
- `Ambiguous`: two tunnels have the name of this rental. Delete the one without connections.
- `NotRegistered`: the VastTunnel does not match its VastEnrollment, or the identity was revoked. A VastTunnel made by hand has no effect; delete it.
- `RoleNotAllowed` or `ZoneChanged`: `cloudflare.roles` or `cloudflare.zone` changed after the launch. Restore the value or replace the rental.

## When it resolves

The controller read tunnel, ingress and DNS back as wanted, or the rental was given up.

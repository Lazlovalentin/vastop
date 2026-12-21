# VastRentalExpired

The rental reached its end date on Vast.ai and is gone.

```bash
kubectl -n <namespace> describe vastinstance <vastinstance>
```

## What to do

- Replacement works as for [VastInstanceTerminated](VastInstanceTerminated.md).
- Set `spec.rollover` to replace a rental before it expires, without downtime.

## When it resolves

The VastInstance has a rental again. The alert follows up to ten minutes later (`eventHoldSeconds`, `keepFiringFor`).

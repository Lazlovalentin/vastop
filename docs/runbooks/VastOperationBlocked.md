# VastOperationBlocked

Vast.ai has rentals that carry the label of this VastInstance but are not in its status. The operator launches nothing for it until a person decides, so that it does not pay twice.

```bash
kubectl -n <namespace> describe vastinstance <vastinstance>
```

## What to do

- Read `status.operationBlocked` and `status.unrecordedRentals` for the ids.
- Look at each rental on Vast.ai. Destroy it if nothing uses it; otherwise remove its label.
- The operator continues by itself on its next sync.

## When it resolves

No unrecorded rental is left. The alert follows up to ten minutes later (`eventHoldSeconds`, `keepFiringFor`).

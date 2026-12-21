# VastInstanceStopped

The rental is paused. Vast.ai pauses an interruptible instance that was outbid.

```bash
kubectl -n <namespace> describe vastinstance <vastinstance>
```

## What to do

- With `restartPolicy: Always` it is replaced after `restartGraceSeconds`; a VastAlert with `actions.recreate: true` and the event `InstanceStopped` replaces it at once.
- Raise `rental.bidPricePerHour` of the VastOrder, or set `rental.fallbackToOnDemand: true`.

## When it resolves

The phase is no longer `Stopped`. The alert follows up to ten minutes later (`eventHoldSeconds`, `keepFiringFor`).

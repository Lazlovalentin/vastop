# VastInstanceTerminated

Vast.ai no longer lists the rental of this VastInstance, or the old rental is gone and no replacement could be launched yet.

```bash
kubectl -n <namespace> describe vastinstance <vastinstance>
```

## What to do

- With `restartPolicy: Always`, or a VastAlert with `actions.recreate: true`, the operator launches a replacement itself. Check `status.message` if that takes longer than a few minutes.
- No matching offers is the usual reason for a delay: look at `matchCount` of the VastOrder and relax its price or placement.
- Without either setting the instance stays `Failed`. Set `restartPolicy: Always` to have it replaced.

## When it resolves

The VastInstance has a rental again. The alert follows up to ten minutes later (`eventHoldSeconds`, `keepFiringFor`).

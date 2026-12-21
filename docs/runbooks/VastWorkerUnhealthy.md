# VastWorkerUnhealthy

The rental runs, but `spec.healthCheck` failed `failureThreshold` times in a row.

```bash
kubectl -n <namespace> describe vastinstance <vastinstance>
```

## What to do

- Read `status.workerHealthMessage`.
- Check the worker logs on Vast.ai (link in the alert).
- A port that the template does not publish can never become healthy: compare `healthCheck.port` with `ports` of the VastTemplate.

## When it resolves

The health check succeeds again. The alert follows up to ten minutes later (`eventHoldSeconds`, `keepFiringFor`).

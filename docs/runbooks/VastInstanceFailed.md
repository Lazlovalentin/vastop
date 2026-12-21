# VastInstanceFailed

The rental exists but its container does not run.

```bash
kubectl -n <namespace> describe vastinstance <vastinstance>
```

## What to do

- Read `status.message`; it carries the error from Vast.ai, for example an image that cannot be pulled.
- Fix the VastTemplate. The change replaces the rental (`recreateOnTemplateUpdate`).
- If only this host is broken, `restartPolicy: Always` moves to another offer after `restartGraceSeconds`.

## When it resolves

The phase is no longer `Failed`. The alert follows up to ten minutes later (`eventHoldSeconds`, `keepFiringFor`).

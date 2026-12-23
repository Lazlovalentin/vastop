# VastInstanceLaunchTimedOut

The rental was launched, is paid for, and did not reach Running within `spec.launchTimeoutSeconds` (1800 when unset). Often the host cannot pull the image.

```bash
kubectl -n <namespace> describe vastinstance <vastinstance>
```

## What to do

- With `restartPolicy: Always`, or a VastAlert with the event `LaunchTimedOut` and `actions.recreate: true`, the operator rents another machine and destroys this rental. It keeps the rental while no other machine is on offer; `status.message` then says so. Relax the price or placement of the VastOrder.
- Without either, nothing is replaced. Set `restartPolicy: Always`, or delete the VastInstance to stop paying.
- If every machine times out, the image is the problem: check its size, its tag and the registry login.
- If the image needs longer than the limit, raise `spec.launchTimeoutSeconds`. That does not replace the rental.
- With `managementPolicy: ObserveOnly` the operator only reports. The time counts from the moment it first saw a rental made by hand loading.

A rental that was Running and loads again, for example after a reboot of the host, gets the whole limit once more.

## When it resolves

The rental runs, or a new one took its place. The alert follows up to ten minutes later (`eventHoldSeconds`, `keepFiringFor`).

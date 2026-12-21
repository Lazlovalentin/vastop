# From Slack to Alertmanager

The operator no longer sends Slack messages. It serves Prometheus metrics; the
chart brings the alert rules, and Alertmanager delivers and resolves the
alerts. `VastAlert` only recreates rentals now.

## What changes for a VastAlert

| Field | Now |
|---|---|
| `slackWebhookSecretRef`, `customTitle`, `customSummaryTemplate`, `clusterName`, `actions.notify` | removed |
| `status.notifyCount`, `status.lastNotifyTime` | no longer written |
| `instanceRef`, `events`, `actions.recreate`, `cooldownSeconds`, `pollIntervalSeconds` | unchanged |

- Every VastInstance is alerted on, with or without a VastAlert. Mute one with a
  silence or route on the label `vastinstance`.
- A VastAlert without `actions.recreate: true` has no effect; delete it.
- Deleting a VastInstance no longer alerts.
- `WorkerHealthy` is the resolved state of the alert `VastWorkerUnhealthy`.

The old CRD requires `slackWebhookSecretRef`, the new one does not know it. No
manifest passes strict validation against both, so change CRD and manifests in
one maintenance window. Existing objects keep working after the CRD upgrade:
the API server drops the removed fields. Applying an *old manifest* again fails.

## Upgrade

1. Save the objects, without the fields that would block a restore:

   ```bash
   kubectl get vastalerts -A -o json | jq '.items[] |= (del(.status) | .metadata |= {name, namespace, labels})' > vastalerts-backup.json
   ```

2. Prepare the route in Alertmanager.
3. Upgrade the CRDs, then the operator right after them. In between, an
   operator up to 0.6 fails on every event of a VastAlert that notifies.
   Set the chart values, with the labels your Prometheus selects:

   ```yaml
   metrics:
     podMonitor: {enabled: true, labels: {release: prometheus-grafana}}
     prometheusRule: {enabled: true, labels: {release: prometheus-grafana}}
   ```

4. Remove the fields above from the VastAlert manifests and apply them.
5. In Prometheus, check that the operator target is up and the group
   `vastai-operator` is loaded.
6. When you are sure not to roll back, delete the Secret with the webhook URL.

With Flux, suspend the Kustomization that holds the VastAlerts before step 3 and
resume it after step 4.

## Roll back

1. Install the previous CRDs and operator.
2. `kubectl apply -f vastalerts-backup.json`. This is required: the new operator rewrites
   the objects, which removes the old fields from storage, and the old operator
   cannot notify without them.

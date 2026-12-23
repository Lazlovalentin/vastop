# Examples

Numbered manifests demonstrating each CRD and common usage patterns.

| File | What it shows |
|------|---------------|
| `01-secrets.yaml` | Vast.ai API key secret (placeholder). |
| `02-template-ubuntu.yaml` | Minimal SSH-only Ubuntu template. |
| `03-template-pytorch.yaml` | PyTorch + Jupyter Lab template (env, onstart). |
| `08-template-llm-inference.yaml` | vLLM OpenAI-compatible inference server. |
| `09-template-stable-diffusion.yaml` | ComfyUI for Stable Diffusion. |
| `10-template-args-only.yaml` | One-shot training job (`runtype: args`). |
| `04-order-cheap-any.yaml` | Cheap any-GPU search (≤ $0.30/hr). |
| `05-order-rtx4090.yaml` | Verified RTX 4090 search. |
| `11-order-h100-train.yaml` | 8x H100 SXM with RAM/CPU/network floors. |
| `12-order-interruptible.yaml` | Interruptible (bid) order, nested filter blocks, on-demand fallback. |
| `06-instance.yaml` | Default Instance (auto-recreate on Template + ref change). |
| `13-instance-no-recreate.yaml` | Pinned Instance (no recreate — production). |
| `14-instance-interruptible.yaml` | Spot Instance referencing the spot Order. |
| `07-alert.yaml` | Recreate the rental on terminated/expired/failed. |
| `15-alert-auto-recreate.yaml` | Spot keepalive — recreate a paused or lost interruptible rental. |
| `17-instance-healthcheck.yaml` | Worker HTTP health probe + recreate on WorkerUnhealthy. |
| `18-instance-rollover.yaml` | Graceful pre-expiry rollover — launch + health-gate replacement before the rental ends. |
| `19-template-healthcheck-ports.yaml` | Template that EXPOSEs a port (`spec.ports`) so health probing maps an external port. |
| `20-template-private-registry.yaml` | Private-registry pull via `imageLogin` + `private: true`. |
| `21-order-geo-pinned.yaml` | US/CA-only order with `location.countries`, `price.minPerHour`, `minCudaVersion`, `minCpuGhz`, `minReliability`. |
| `22-order-legacy-flat.yaml` | Legacy flat-field order (backward-compat; nested form preferred). |
| `23-instance-env-overrides.yaml` | Per-instance `envOverrides` on top of a shared Template's env. |
| `24-envvar-inline.yaml` | Account-level Vast.ai env var (`VastEnvVar`) with an inline value. |
| `25-envvar-from-secret.yaml` | Account-level env var sourced from a Kubernetes Secret. |
| `26-instance-group.yaml` | `VastInstanceGroup` — N replicas spread across distinct offers from one Order. |
| `29-instance-self-heal.yaml` | `restartPolicy: Always` — the instance replaces its own rental when it is lost, unhealthy, stopped past the grace period, or not Running in time. |
| `27-envvar-template.yaml` | Account-level env var composed from a template — $(VAR) placeholders filled from Secrets. |
| `30-regional-orders.yaml` | US East / US West / EU Orders with `placement` (region preset, preferred states, unknown-location reject, host spread, fallback region, excluded machines and hosts, budget) and a group with `maxSurge`. |
| `40-observe-only.yaml` | `managementPolicy: ObserveOnly` with `externalInstanceId` — mirror a rental made by hand, never change or destroy it. |
| `41-template-versions.yaml` | Instance and group that name a template version published by CI (`templateRef.version`). |
| `28-instance-blue-green.yaml` | Blue-green update on ref/template change — new rental health-gated via public IP before the old one is destroyed. |

> **Health probing needs an exposed port.** `17`/`18` reference a template only
> for brevity — for probing to actually map an external port, the referenced
> template must list the health port under `spec.ports` (see
> `19-template-healthcheck-ports.yaml`). An image's `EXPOSE` alone is not enough
> unless Vast.ai maps it.

## Apply order

CRDs and the operator must already be installed (`deploy/crds/`,
`deploy/rbac.yaml`, `deploy/deployment.yaml`). Then for any flow:

1. Apply Secrets first (`01-secrets.yaml` — fill in real values).
2. Apply at least one Template (`02-…`, `03-…`, `08-…`, etc.).
3. Apply at least one Order (`04-…`, `05-…`, etc.).
4. Wait until Template `phase=Ready` (operator registers it on Vast.ai and
   stores the hash in `.status`) and Order `phase=Ready`.
5. Apply an Instance — its `templateRef.name` + `orderRef.name` must match the
   ones above, in the same namespace.
6. Optionally apply a VastAlert pointing at the Instance to have it recreated. Notifications come from Prometheus (chart value `metrics`), not from VastAlert.

```bash
kubectl get vasttemplates,vastorders,vastinstances,vastalerts -n default
```

## Drift recreate flow

1. Apply `02-template-ubuntu.yaml` + `04-order-cheap-any.yaml` + `06-instance.yaml`
   (with `templateRef.name: ubuntu-ssh` and `orderRef.name: cheap-any-gpu`).
2. Wait for the Instance to reach `phase=Running` and note
   `.status.resolvedTemplate` (e.g. `ubuntu-ssh@1`).
3. Mutate the Template:
   ```bash
   kubectl patch vasttemplate ubuntu-ssh --type merge \
     -p '{"spec":{"diskGB":24,"description":"bumped"}}'
   ```
   `metadata.generation` jumps to 2; the operator calls `update_template` on
   Vast.ai.
4. Within ~60s (default `VAST_SYNC_INTERVAL`) the Instance's `sync_status`
   timer detects drift, destroys the old Vast.ai instance, and re-launches
   from the updated template. `.status.resolvedTemplate` now reads `…@2`.

Set `spec.recreateOnTemplateUpdate: false` on the Instance to opt out
(see `13-instance-no-recreate.yaml`).

## End-to-end demos

- `drift-test/` — Mutate a `VastTemplate` and watch the operator auto-recreate
  the running Vast.ai instance. Includes a `run.sh` that asserts the flow.

## Cleanup

Deleting a `VastInstance` destroys the Vast.ai instance.
Deleting a `VastTemplate` deletes the Vast.ai template (by numeric id).
Deleting a `VastOrder` only removes the k8s object — no Vast.ai-side state.
Deleting a `VastAlert` stops the recreates.

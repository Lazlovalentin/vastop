# VastWorkerCertificateExpiring

A worker has not renewed its client certificate in time. Workers renew after about 16 of the 24 hours. The rental keeps working until the certificate expires; then it cannot connect any more and has to be replaced.

```bash
kubectl -n vast-enrollment get vastenrollments,certificaterequests
kubectl -n vast-enrollment logs deploy/<release>-vastai-operator-enrollment
```

## What to do

- Several workers at once: look at the enrollment service, cert-manager and approver-policy. A request that stays without a decision means approver-policy is not running.
- One worker: look at its agent log. The host may have lost its key or cannot reach the enrollment URL.
- An expired certificate cannot be renewed and the one-time token cannot be used again. Replace the rental.

## When it resolves

The worker has a new certificate, or its identity was revoked because the rental was replaced.

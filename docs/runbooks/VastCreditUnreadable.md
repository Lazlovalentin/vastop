# VastCreditUnreadable

The operator could not read the credit and the rentals of the Vast.ai account for
about an hour. Rentals are not affected by that alone, but `VastCreditLow` and
`VastCreditCritical` have no data and cannot warn.

```bash
kubectl -n <namespace> logs -l app.kubernetes.io/name=vastai-operator --tail=-1 | grep 'Cannot read the Vast.ai account'
```

The line names the request, the kind of error and the HTTP status, nothing else:
the full answer could hold personal data.

## What to do

- `HTTPError`: the API key was probably revoked, or it is restricted and may not
  read the user or the instances. Check the key in `vastApiKey`.
- `ConnectionError`, `Timeout`: Vast.ai or the way to it is down.
- `KeyError`: the answer has no credit; Vast.ai changed its API.

Until then look at https://cloud.vast.ai/billing/ yourself.

## When it resolves

The next successful read, at most `VAST_ACCOUNT_POLL_INTERVAL` (5 minutes) later.

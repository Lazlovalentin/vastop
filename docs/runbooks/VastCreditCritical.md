# VastCreditCritical

At the current spend the prepaid Vast.ai credit lasts less than
`creditCriticalHours` (12). At zero Vast.ai stops every rental on the account,
and later deletes them with their data.

## What to do

Add credit now at https://cloud.vast.ai/billing/. The queries and other causes
are in [VastCreditLow](VastCreditLow.md).

If the credit was already used up, check afterwards that the rentals run again:

```bash
kubectl get vastinstances -A
```

## When it resolves

Like [VastCreditLow](VastCreditLow.md).

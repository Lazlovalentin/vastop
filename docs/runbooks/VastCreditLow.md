# VastCreditLow

At the current spend the prepaid Vast.ai credit lasts less than
`creditWarningHours` (48). At zero Vast.ai stops every rental on the account,
and later deletes them with their data.

```promql
vastop_account_credit_dollars
vastop_account_spend_dollars_per_hour        # the whole account
sum by (namespace, vastinstance) (vastop_instance_cost_dollars_per_hour)
```

If the account spends more than the VastInstances together, it holds rentals the
operator does not manage. Traffic is billed as well but is in neither metric.

## What to do

- Add credit at https://cloud.vast.ai/billing/.
- `vastop_account_autobilling_threshold_dollars` above 0: Vast.ai should have
  charged the card by now, because the credit is below the threshold. Check the
  card on the same page.
- Spend is higher than expected: scale down groups, or destroy rentals nobody needs.

## When it resolves

The credit lasts longer again, or autobilling refilled it. It also resolves when
the credit has not been read for an hour; `VastCreditUnreadable` fires then.

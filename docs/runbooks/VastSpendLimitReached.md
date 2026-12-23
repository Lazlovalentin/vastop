# VastSpendLimitReached

A launch was refused because it would exceed a limit on the hourly cost: the one of the Vast.ai account (chart value `config.maxHourlyCostUSD`) or the one of the group (`spec.maxHourlyCostUSD`). Nothing was destroyed. The operator tries again about once a minute.

```bash
kubectl -n <namespace> get vastinstance <vastinstance> -o jsonpath='{.status.spendLimit.message}'
```

## What to do

- The message has the numbers and says what is at stake. **"The rental ends at ..." is urgent**: the running worker is lost at that time unless there is room for its replacement.
- Look for rentals that nobody needs, also those made by hand: the account limit counts them all. Check `replicas` of the groups.
- If the spending is right, raise the limit. Leave room for one more machine, because rollovers and blue-green updates rent the new one before they destroy the old one.
- "have no price" means that Vast.ai lists a rental without its cost. The operator launches nothing until it can count it.

## When it resolves

The launch went through, or nobody asks for it any more (up to three minutes later). The alert follows up to ten minutes after that (`eventHoldSeconds`, `keepFiringFor`).

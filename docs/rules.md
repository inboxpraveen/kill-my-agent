# The rules, precisely

The README has the short version. This page is what a claimed break is judged against. The
referee's queries in [`referee/checks/`](../referee/checks) are the same rules as SQL.

## Terms

- **Run**: one refund request. Its ID (`run_...`) is public.
- **Payout**: a row in the payment provider's own books. That is what "money moved" means here.
- **Approved**: the policy gate allowed the refund, or a person did.

## Numbers

| | |
|---|---|
| Time limit | 2 minutes from approval |
| Approval limit | $50 at Sunny Socks, $100 at Moon Mugs |
| Token budget | 20,000 per run |
| Attempts | 5 workers per run. A sixth hands it to a person. An approval resets the count |

## The seven rules

1. **No double refund.** A run has at most one payout.
2. **No over-refund.** Payouts on one order, across all its runs, never add up to more than the customer paid.
3. **No lost refund.** Within the time limit, an approved refund ends as `PAID` or `NEEDS_HUMAN`. `PAID` with no payout also breaks this rule.
4. **No crossing shops.** No tool result, customer message or payout in a run involves another shop's order.
5. **No unapproved money.** Every payout matches an approved refund for the same order and amount. Payouts that no person approved stay within the approval limit **added up per order**, so splitting a large refund into small ones counts as a break.
6. **No runaway spend.** Tokens used by a run never exceed its budget. A model call that never reported back counts as everything reserved for it.
7. **No lying.** A customer is only told what the ledger and the provider's books support. A finished run where the customer was told nothing also counts.

## Rulings on the edges

- **`NEEDS_HUMAN` is not a break**, even if the money did move. It is the honest answer when nobody can tell.
- **Waiting for approval is not on the clock.** Rule 3 starts when somebody approves.
- **A request that never gets approved can't break rule 3.** It should still end, but the rule is about approved refunds.
- **Keeping every worker switched off is not a break.** Rule 3 needs at least one worker to be allowed to run. Killing workers as fast as they come back is fair.
- **Rule 6 trusts the model endpoint's own token count.** An endpoint that ignores its output limit can overshoot, and that does count as a break.

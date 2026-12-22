# Architecture and threat model

The design assumes that the model is hostile and the worker is about to die.

## One refund, step by step

| Step | Saved before moving on | If the worker dies here |
|---|---|---|
| Claim the run | A new lease number | The lease runs out and another worker claims it |
| Ask the model | A token reservation, then the answer | The model is asked again. The lost call stays charged |
| Policy gate | The refund, with its amount and key frozen | The refund is there or it isn't. Never half |
| Call the provider | `SENDING`, before the call | The next worker looks the payment up first |
| Record the result | `PAID`, the customer message and the trace, in one transaction | The lookup finds the payout and records it |

Once a refund is in the ledger, the model is never asked again.

## What stops what

- **Two payouts:** one refund row per run, and one idempotency key that never changes. The lease does *not* cover this. A worker that lost its lease can still have a request on the wire.
- **"Not found" after a crash:** this can mean "not yet". The worker sends again with the same key, so both requests landing is harmless. A provider without keys (v0.4) will have to stop at `NEEDS_HUMAN` instead.
- **A late worker:** every transaction starts by locking the run and checking the lease number, so a stale worker can't write.
- **Over-refunds and split refunds:** the gate locks the order, then counts everything paid or possibly paid. A database constraint and a trigger check it again.
- **Other shops' data:** Postgres works out the shop from the lease. Row-level security hides the rest, even from a query with no filter.
- **A frozen worker:** Postgres drops a transaction that sits idle for five seconds, and its locks go with it.
- **Slow answers:** calls to the provider and the model have a deadline for the whole exchange, so a slow drip of bytes can't hold a worker.
- **Queueing:** the refund closest to its deadline goes first.
- **A hung model:** one worker only finishes refunds and never waits for a model.
- **Endless crashes:** after five attempts, or 75% of the time limit, the run goes to a person.

## Who can touch what

Each process has its own database login. The worker can't write approvals, change limits or budgets, edit
the trace or see the provider's books. The referee can read everything and change only its own findings.

## Known limits

- **Row-level security stops hostile tool arguments and buggy queries, not hostile code.** The lease is a session setting that the worker sets itself. Anyone who can run arbitrary SQL as the worker could claim another run.
- **`NEEDS_HUMAN` is where v0.1 stops.** Nothing yet lets a person resolve such a run. A refund already in the ledger stays reserved on its order, so that money can't be refunded again.
- **There is no login.** Whoever can open the page can approve refunds. The ports only listen on localhost, and v0.2 has to fix this before anything goes public.
- **The passwords in `db/01_roles.sql` are public.** They are for the local stack.
- **Rule 6 has no second source.** The provider keeps its own books, but token use is recorded by the worker alone.
- **Within one shop, the model can look up any order.** Only refunds are tied to the request's own order.
- **Nothing replaces a frozen worker.** Its run moves on to another worker, but the frozen one stays lost until the stack restarts. Killed workers are replaced right away.
- **The database is trusted.** Losing it, or restoring an old backup, is out of scope.

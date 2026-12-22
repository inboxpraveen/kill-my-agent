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
- **Queueing:** the refund closest to its deadline goes first. Other runs go by age, but each lost worker after the first costs a run 20 seconds in the queue.
- **A hung model:** one worker only finishes refunds and never waits for a model.
- **Endless crashes:** after five attempts, or 75% of the time limit, the run goes to a person.
- **A big model bill:** tokens are capped per run, and over all runs in 24 hours.
- **Growing forever:** the referee checks whatever changed since its last sweep, and goes through all older runs a few at a time. The work per sweep stays the same however many runs there are.
- **A crowd:** everybody watching the scoreboard shares one answer per second.
- **A full disk:** new runs are refused long before that.

## Who can touch what

Each process has its own database login. The worker can't write approvals, change limits or budgets, edit
the trace or see the provider's books. The referee can read everything and change only its own findings.

## Known limits

- **Row-level security stops hostile tool arguments and buggy queries, not hostile code.** The lease is a session setting that the worker sets itself. Anyone who can run arbitrary SQL as the worker could claim another run.
- **An unresolved refund can be paid, never released.** The operator can finish it with the same key. Its money stays reserved on the order, because "not found" isn't proof that a request won't still land.
- **The operator key is one shared secret.** There are no accounts, and the trace only says "operator".
- **Without a key, everybody is the operator, and the default passwords are public.** That is the local setup. Public mode refuses to start without a key.
- **Limits are per address.** Somebody with many addresses can fill the queue, or in time the space for the database, and new runs are then refused. Refunds already approved are still finished.
- **One visitor can use up the day's model tokens.** Normal runs then go to a person, while runs where the visitor is the model still work.
- **Anyone can send another request for an order they see in a public run.** That is part of the game, and it only affects that order.
- **Rule 6 has no second source.** The provider keeps its own books, but token use is recorded by the worker alone.
- **Within one shop, the model can look up any order.** Only refunds are tied to the request's own order.
- **A frozen worker is replaced after 30 seconds of silence**, or 90 if it was waiting for the model. Its run moves on much sooner.
- **The database is trusted.** Losing it, or restoring an old backup, is out of scope.

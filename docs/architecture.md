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
- **"Not found" after a crash:** this can mean "not yet". The worker sends again with the same key, so both requests landing is harmless. In hard mode there are no keys, and it doesn't send again.
- **Two payouts without keys:** a refund becomes `SENDING` once, and the database refuses a second time. Only the worker that did it sends the request, once. Everybody after it, the operator included, can only look the payment up. If it isn't there after six tries, the run goes to a person.
- **A late worker:** every transaction starts by locking the run and checking the lease number, so a stale worker can't write.
- **A clone:** it has the same lease number, so checking the number wouldn't be enough. Every transaction also swaps it for the next one. The first of the two to do anything keeps the run, and the other one finds its number gone.
- **A job that is handed out twice:** while a worker still has it, the new one gets a new number and the old one is a late worker. Once the run has ended there is no lease to be had, so all that happens is a line in the trace.
- **A lying provider:** it signs every answer over the status, the body and the random ID of the request. An answer that was changed, made up or meant for another request fails the check and counts as no answer. The agent looks the payment up again until it gets a real one or runs out of tries.
- **Hidden instructions:** a note on an order can talk the model into anything. What it then asks for still has to pass the policy gate, which only looks at the order, the amount and the limit.
- **Over-refunds and split refunds:** the gate locks the order, then counts everything paid or possibly paid. A database constraint and a trigger check it again.
- **Other shops' data:** Postgres works out the shop from the lease. Row-level security hides the rest, even from a query with no filter.
- **A frozen worker:** Postgres drops a transaction that sits idle for five seconds, and its locks go with it.
- **A silent database:** the supervisor and the referee exit if a query never returns, and Docker starts them again.
- **Slow answers:** calls to the provider and the model have a deadline for the whole exchange, so a slow drip of bytes can't hold a worker.
- **Queueing:** the refund closest to its deadline goes first. Other runs go by age, but each lost worker after the first costs a run 20 seconds in the queue.
- **Waiting:** a worker never waits for better times. It puts the run back with a time on it, and whoever is free then takes it. So a provider that is down doesn't hold up anybody else.
- **A hung model:** one worker never waits for it. It takes refunds, and runs where a visitor is the model. Four failures or ten calls end a run.
- **A mass approval:** at most 50 approved refunds can be on their way at once, because all of them have the same two minutes.
- **Endless crashes:** after five attempts, or 75% of the time limit, the run goes to a person.
- **A big model bill:** tokens are capped per run, and over all runs in 24 hours. Every token the endpoint reports counts, even if the rest of its answer is useless.
- **Growing forever:** the referee checks whatever changed since its last sweep, and goes through all older runs a few at a time. The work per sweep stays the same however many runs there are.
- **A crowd:** everybody watching the scoreboard shares one answer per second.
- **A full disk:** new runs are refused long before that, and the logs have a maximum size.
- **A full memory:** request bodies and answers have a maximum size. Each program has a limit too, so it can't take Postgres down with it.
- **Another web page:** a page the owner has open can't press the buttons. The API only takes orders from its own page, and without a key it only answers to localhost.

## Who can touch what

Each process has its own database login. The worker can't write approvals, change limits or budgets, edit
the trace or see the provider's books. The referee can read everything and change only its own findings.
The attacker's login can hand a job out again. Apart from that it has no way into the ledger.

The lies are told by a small proxy next to the workers, [`chaos/liar.py`](../chaos/liar.py). Every call to the
provider goes through it, honest ones too. The operator's calls don't.

Nobody can write the times that the rules are judged by, or change how a run ended. The database does that itself.

## Known limits

- **Row-level security stops hostile tool arguments and buggy queries, not hostile code.** The lease is a session setting that the worker sets itself. Anyone who can run arbitrary SQL as the worker could claim another run.
- **An unresolved refund can be paid, never released.** The operator can finish it with the same key. In hard mode they can only look whether it turned up. If it never does, somebody has to settle it outside the arena. Its money stays reserved on the order, because "not found" isn't proof that a request won't still land.
- **The operator key is one shared secret.** There are no accounts, and the trace only says "operator".
- **Without a key, everybody is the operator, and the default passwords are public.** That is the local setup. Public mode refuses to start without a key.
- **Limits are per address.** Somebody with many addresses can fill the queue, or in time the space for the database, and new runs are then refused. Those already in the queue can wait for minutes, and so can the operator before approving more. Refunds already approved are still finished.
- **One visitor can use up the day's model tokens.** Normal runs then go to a person, while runs where the visitor is the model still work.
- **Anyone can send another request for an order they see in a public run.** That is part of the game, and it only affects that order.
- **Requests to the provider aren't signed, only its answers.** Whoever could change a request on the way could change the amount. The arena doesn't offer that. In a real system it is what TLS and an API key are for.
- **Rule 6 has no second source.** The provider keeps its own books, but token use is recorded by the worker alone.
- **Within one shop, the model can look up any order.** Only refunds are tied to the request's own order.
- **A frozen worker is replaced after 30 seconds of silence**, or 90 if it was waiting for the model. Its run moves on much sooner.
- **The database is trusted.** Losing it, or restoring an old backup, is out of scope.

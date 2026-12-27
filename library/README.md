# actonce

**Jobs in Postgres that pay, send or book at most once, even if the worker dies halfway.**

An AI agent decides to refund $30. Its worker pays, and crashes before it writes that down. The next worker can't tell, so it pays again. Retries, queues and checkpoints don't fix this by themselves. They are how it happens.

`actonce` writes down what is about to happen before it happens. After a crash it finds out what became of it, and if nobody can, it stops and gets a person. It is one small Python library, and all it needs is the Postgres you already have.

```bash
pip install "actonce[binary]"
```

> **Not on PyPI yet.** Until then: `pip install "actonce[binary] @ git+https://github.com/inboxpraveen/kill-my-agent#subdirectory=library"`

## How it looks

```python
import psycopg
import actonce

DSN = "postgresql://localhost/shop"


def refund(job):
    # Ask your model. The answer is remembered, so a crash can't change its mind.
    cents = job.step("decide", lambda: decide_amount(job.data["order"]))

    # Do it at most once.
    receipt = job.once(
        "pay",
        lambda action: bank.pay(action.request, idempotency_key=action.key),
        look_up=lambda action: bank.find(action.key),
        request={"order": job.data["order"], "cents": cents},
        can_repeat_for=24 * 3600,  # this bank remembers a key for a day, and pays once for it
    )

    # Write to your own tables, exactly once.
    job.write("tell", lambda conn: conn.execute(
        "INSERT INTO mails (body) VALUES (%s)", (f"Refunded {cents} cents: {receipt['id']}",)
    ).rowcount)
    return receipt


with psycopg.connect(DSN) as conn:
    actonce.install(conn)  # its tables, in a schema of their own
    actonce.add(conn, "refund:order-17", {"order": "order-17"}, time_limit=120)

actonce.Worker(DSN, refund).run()
```

The handler starts from the top every time. `step`, `once` and `write` then return what they returned before, so it carries on where the last worker died. Run as many workers as you like.

## What it promises

- **`once` acts at most once.** It never sends twice, unless you say for how long the other side recognizes a key and does nothing twice for it (`can_repeat_for`). After that it only looks. The database refuses anything else. [Two gaps](#what-you-have-to-know) are left, and only keys close them.
- **The request can't change** once it is written down. Not after a crash, not after an approval, not by a model that changed its mind.
- **No job gets lost.** As long as a worker runs, every job ends as `DONE`, or it waits for a person and says why.
- **`write` is exactly once**, because your rows and the note that they are written commit together.

It is not magic "exactly once" for the outside world. Nobody can promise that. If a request got lost and the other side can't be asked, the honest answer is `NEEDS_HUMAN`.

## The job

| | |
|---|---|
| `job.step(name, do)` | Something with a result and no effect, like a model call. It may run again after a crash, but only one result is ever used. Say so if it can take longer than a minute: `seconds=300` |
| `job.once(name, send, ...)` | Something with an effect outside. See below |
| `job.write(name, do)` | Writes to your own tables in the same database |
| `job.spend(most)` | Reserves part of the job's `budget` before a call that costs something: `with job.spend(2000) as bill: ...; bill.used = 1312` |
| `job.give_up(reason)` | Hands the job to a person |

**Give everything a name of its own.** The name is how a job finds what it has done already. In a loop, put a number in it: `job.once(f"pay-{number}", ...)`. Using a name twice is an error, also after a refusal.

Use them only from the handler itself, not from threads and not inside of each other. The exception is `spend` inside of a `step`. Results have to fit into JSON.

### `once`

`send` gets an `action` with a `key` and the `request`. There are three ways it can end:

- **It returns.** Then it happened, and what it returns is the receipt: a dict, a list, text or a number. An object doesn't count, because the response of an HTTP library could just as well be an error. So check it, and return its data.
- **It raises `actonce.Refused`.** Then it didn't happen, for certain. `once` raises it again in your handler. This only counts for the first request. If one before it may have got through, a "no" doesn't settle anything.
- **It raises anything else, or takes longer than `seconds` (30).** Then nobody knows. The job takes a short break and tries to find out, six times over about 12 seconds.

`look_up` returns the receipt, or `None` for "not there yet". **Check in there that it is the receipt for this request.** If you leave it out and can't repeat either, one unclear answer is enough to need a person.

`can_repeat_for` is in seconds. Set it only if the other side promises to do nothing twice for the same key, and to no more than the time it promises. Stripe, for example, may forget a key after 24 hours. It has to be longer than `lease_seconds` and three times `seconds`, or there is no time to repeat anything.

The key is `<job ID>/<name>`. Two databases with the same job IDs make the same keys, so don't let staging and production share an account.

## People

```python
job.once("pay", send, needs_approval=cents > 5000, ...)   # waits here, without keeping a worker busy

actonce.waiting_for_people(conn)                      # what is waiting, why, and what exactly it would do
actonce.approve(conn, "refund:order-17", "pay", by="Asha")
actonce.decline(conn, "refund:order-17", "pay", by="Asha")

# When nobody knows whether it happened:
actonce.retry(conn, "refund:order-17", by="Asha")     # find out once more. It only sends within can_repeat_for
actonce.settle(conn, "refund:order-17", "pay", happened=True, receipt={"id": "seen at the bank"}, by="Asha")
actonce.settle(conn, "refund:order-17", "pay", happened=False, by="Asha")

actonce.close(conn, "refund:order-17", by="Asha")     # nothing more to do. It ends as CLOSED
actonce.show(conn, "refund:order-17")                 # everything about it
actonce.history(conn, "refund:order-17")              # what happened, step by step
```

After `decline`, or `settle` with `happened=False`, the job goes on and `once` raises `Refused`. If your handler doesn't catch it, the job comes back to you, and you can close it. To end a job without its handler running again, for example because you have paid by hand, use `close(..., unknown=True)`. You can still `settle` it afterwards. A job that ran out of budget needs a new one: `retry(..., budget=50_000)`.

All of these use your connection, and so does `add`. They behave like any other statement on it: an order and its job are saved together or not at all, and without `autocommit` nothing is saved until you commit.

`time_limit` is in seconds. The job closest to its deadline goes first, and about every fourth turn goes to the jobs without one. A job that has used up three quarters of its time and has no worker goes to a person, while there is still time to act. At the deadline that happens even if a `step` is still running, and its answer is thrown away. Only a running `once` may finish. While a job waits for an approval the clock stands still, so nobody is reminded.

## What you have to know

- **A worker can freeze at the worst moment.** Just before it sends, it checks the clock, and doesn't send if it has been too long. If it freezes right after that check, others look, find nothing, and a person may decide that it never happened. Then the worker wakes up and sends. An exact copy of a running worker, like a restored snapshot of its machine, can also send a second time from there. No program can close this gap from its own side. A provider with idempotency keys can.
- **If Postgres forgets, so does this.** After a restore from a backup, or a failover to a replica that lagged behind, the latest notes are gone, and it may send again. Here too, only keys help.
- **A dead worker's job waits.** The next one takes it after `lease_seconds` (10), plus `seconds` if the worker died during a slow call. Nobody can tell a dead worker from a slow one any sooner.
- **Slow work belongs in a `step`.** If your handler does anything else for longer than `lease_seconds`, another worker takes over and starts again. After five attempts a person gets the job.
- **`step` doesn't stop a function that hangs.** Another worker takes over the job, but that process is stuck. Give your model calls a timeout.
- **`write` has to be quick.** Postgres ends a transaction in which nothing happens for 5 seconds, and the worker gives up on a statement that takes longer than `db_seconds` (30).
- **Changing a handler changes running jobs.** Names are how it finds what is done already. Give a new name to a step that means something else now.
- **A deleted job is forgotten.** If you clean up `actonce.jobs`, only delete jobs whose ID can't come again. If it does, it pays again.
- **Whoever has the database login can change the tables.** Triggers stop honest mistakes: a changed request, a second send, a job that is done and starts again. They don't stop somebody who wants to.
- **It is not a workflow engine.** No timers, no branches, no async, no dashboard. If you need those, look at [DBOS](https://www.dbos.dev/) or [Temporal](https://temporal.io/).

## How it was tested

It comes from [kill-my-agent](https://github.com/inboxpraveen/kill-my-agent), a refund agent that the public is invited to crash. The arena runs on its own code, not on this library. Both have the same design, and every postmortem from there that applies has a test here.

[`examples/refund_agent.py`](https://github.com/inboxpraveen/kill-my-agent/blob/main/library/examples/refund_agent.py) goes through the same attacks: kills around the payment, clones, late, lost and doubled requests, with a provider that knows idempotency keys and one that doesn't. To see for yourself, from the root of the repo:

```bash
docker compose up -d db
pip install "./library[binary]"
export ACTONCE_DSN=postgresql://postgres:postgres@127.0.0.1:5544/postgres
python -m attack python library/examples/refund_agent.py
python -m attack --hard python library/examples/refund_agent.py
```

CI runs all of that with Postgres 15, 17 and 18, and Python 3.11, 3.13 and 3.14.

## License

Apache-2.0

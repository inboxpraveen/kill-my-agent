# 002: Three slow answers that stopped every worker

**Rule broken:** 3, no lost refund. **Found:** 22 December 2026, in review before launch. No money moved wrongly.

## What happened

The payment provider was replaced by one that answered its first three calls a single byte at a time, one
every three seconds. The first worker hung on its answer. Its lease ran out, the next worker took over the
refund, asked the provider, and hung too. So did the third.

With all the workers stuck, an unrelated refund that had already been approved missed its time limit. The
provider was healthy again by then, but nobody was left to call it. Nothing would ever have freed them.

The arena can't do this yet. It needs a provider that misbehaves, which is what the **Lie** attack will be.

## Why

The call had a five-second timeout. That limit applies to each read from the network, not to the whole
answer, so every byte that arrived started it again. The model endpoint had the same problem.

Leases made it worse. They passed the poisoned refund from worker to worker until none were left.

## The fix

Both calls now go through `agent/http.py`, which hangs up when the whole exchange has used up its time. The
refund is then treated like any other unclear payment: look it up, and never guess.

**Test:** [`tests/breaks/test_002_dripping_provider.py`](../tests/breaks/test_002_dripping_provider.py)

## The lesson

A timeout is only a limit if you know what it's timing.

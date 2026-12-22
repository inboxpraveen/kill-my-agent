# 001: An approved refund that nobody picked up

**Rule broken:** 3, no lost refund. **Found:** 22 December 2026, in review before launch. No money moved wrongly.

## What happened

300 refunds were created with orders to kill every worker that touched their payment. One ordinary $90
refund was created last. All of them were then approved, the attackers a few at a time.

After two minutes the ordinary refund was still `QUEUED`. No worker had ever claimed it, and the referee
flagged it.

## Why

Workers took approved refunds in the order the runs were *created*. The time limit counts from when a
refund is *approved*. So older runs always went first, even if they had been approved later and had more
time left. Each one killed its worker, came back, and got in front again.

Every single run was protected against endless kills. The queue as a whole wasn't.

## The fix

`core.claim_run()` now takes the refund closest to its deadline. A refund only waits for ones that were
approved before it. Those run out of attempts, or are handed to a person at 75% of their limit, before
its own time is up.

**Test:** [`tests/breaks/test_001_starved_refund.py`](../tests/breaks/test_001_starved_refund.py)

## The lesson

A limit measured from one moment and a queue sorted by another will disagree under load.

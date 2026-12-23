# 004: Thousands of refunds approved at once

**Rule broken:** 3, no lost refund. **Found:** 23 December 2026, in review before launch. No money moved wrongly.

## What happened

3,500 refunds over the limit were created, each with orders to kill every worker that touched its payment.
Then all of them were approved within seven seconds.

The last ones ended after 140 seconds instead of 120. The referee flagged 2,181 late refunds. With 2,500, all
of them still made it.

In the public arena this takes the operator's help. On a local copy anyone can do it.

## Why

A refund that has used up 75% of its time is handed to a person. That works for one refund and for a thousand,
because handing one over is quick. But refunds approved together also reach that point together, and the
workers still hand them over one by one. The time that is left is a fixed 30 seconds. The queue had no limit.

New runs had one, but it doesn't count runs that wait for approval, since those cost nothing. Nobody counted
them when they came back all at once.

## The fix

At most 50 approved refunds can be on their way. The next approval is refused, and the operator is told to try
again in a minute. We first tried 100. Nothing was late, but on one CPU, with every refund losing its worker
once, half of them ended with a person. With 50, all of them were paid.

**Test:** [`tests/breaks/test_004_mass_approval.py`](../tests/breaks/test_004_mass_approval.py)

## The lesson

A safety net that catches one at a time needs a limit on how many can fall at once.

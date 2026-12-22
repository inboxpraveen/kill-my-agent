# 003: A frozen worker that kept its refund locked

**Rule broken:** 3, no lost refund. **Found:** 22 December 2026, in review before launch. No money moved wrongly.

## What happened

A worker was frozen, not killed, in the middle of a database transaction. The money had already moved. Two
minutes later the refund was still `SENDING`, although healthy workers were paying other refunds all along.

Freezing it one step earlier also locked the order, and new requests for that order hung.

This needs access to the machine. It can't be done from the arena.

## Why

Every worker transaction locks its run, so that nobody can take over halfway through. A killed worker drops
its connection, and Postgres releases the lock. A frozen one keeps the connection open and the lock with it.
Its lease ran out as planned, but other workers skip runs that are locked.

The existing tests did freeze workers, but only at the kill points, and those all sit between transactions.

## The fix

Postgres now ends any worker transaction that sits idle for five seconds. The lock goes with it, and the
next worker picks the refund up.

**Test:** [`tests/breaks/test_003_frozen_worker.py`](../tests/breaks/test_003_frozen_worker.py)

## The lesson

Dead and frozen are different failures. A lease covers the first. The second also needs a limit on locks.

# 005: A question the database never answered

**Rule broken:** 3, no lost refund. **Found:** 23 December 2026, in review before launch. No money moved wrongly.

## What happened

Six refunds were approved. At the next step of each worker, the supervisor asked the database whether to kill
it, and the network swallowed the question. Two seconds later the network was fine again.

Three minutes later the refunds still hadn't moved, and the referee flagged all six. The workers were healthy.
They were waiting for permission to go on, from a supervisor that was waiting for the database.

The same fault stopped the referee. It didn't crash, so nothing started it again.

This needs a network fault or access to the machine. It can't be done from the arena.

## Why

Every program here is watched by another one. The supervisor replaces workers that go quiet, and Docker
replaces programs that exit. Nobody watched for a supervisor or a referee that was still there and did nothing.

A lost connection normally ends with an error. A connection that stays open and says nothing doesn't.

## The fix

Both now set a timer before they ask. If it runs out, the program exits and Docker starts a new one, with a
new connection. The supervisor waits 30 seconds, as long as it waits for a worker. The referee waits ten
minutes, because its first look at a big database can take a while.

**Test:** [`tests/breaks/test_005_silent_database.py`](../tests/breaks/test_005_silent_database.py)

## The lesson

Whoever watches the others can hang too. It has to be able to give up on itself.

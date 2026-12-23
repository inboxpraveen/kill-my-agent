# 006: Tokens that were spent and never counted

**Rule broken:** 6, no runaway spend, and the referee missed it. **Found:** 23 December 2026, in review before launch.

## What happened

The model endpoint was replaced by one that sent no message, but reported 50,000 used tokens each time. The
agent asked seven times. The endpoint had counted 350,000 tokens for a run with a budget of 20,000.

The ledger said 18,711, so the referee saw nothing wrong. The daily cap believed the same number.

The arena can't do this. It needs an endpoint that misbehaves.

## Why

The agent looked for the message first and for the token count second. Without a message it gave up before it
got to the count, and charged what it had reserved. The same happened to a count written as `50000.0`.

The opposite mistake was in the same place. A call that never reached the endpoint was charged in full, on
purpose, because only an empty budget ended a run that kept failing. So an hour of errors would have used up
the whole day's tokens, and every normal run after it would have gone to a person.

## The fix

The count is read first, whatever else is in the answer. A call that didn't get through or came back as an
error costs nothing, unless the endpoint says so. If nobody can tell, the whole reservation stays charged. What
ends a failing run now is a limit of its own: four failures, or ten calls.

**Test:** [`tests/breaks/test_006_uncounted_tokens.py`](../tests/breaks/test_006_uncounted_tokens.py)

## The lesson

One number was used both to count and to stop. It could only be right for one of them.

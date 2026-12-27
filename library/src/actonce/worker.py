"""Takes jobs and runs your handler on them, and starts over when something dies.

The handler starts from the top each time. Everything it did through `Job` is remembered, so it gets the same
answers again and carries on where the last one stopped.
"""

import logging
import os
import random
import socket
import threading
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from actonce.jobs import JSON, as_json, note, storable

log = logging.getLogger("actonce")

IDLE_SECONDS = 0.5
FIRST_BREAK = 0.4  # after an action that ended with "I don't know". It doubles each time
LONGEST_BREAK = 300
PING_SECONDS = 3  # A connection that says nothing for that long is dead. Many firewalls drop quiet ones without a word
PATIENT_TURNS = 4  # every fourth turn or so goes to the jobs without a deadline
FROZEN_SECONDS = 5  # how long a worker may sit in an open transaction and do nothing


class Refused(Exception):
    """The other side clearly said no, and nothing happened. Raise it in `send`. `once` raises it again.

    It only counts for the very first request. After one that may have got through, a "no" says nothing about that one.
    """


class _TurnOver(BaseException):
    """This worker is done with the job for now. No `except Exception` in a handler can catch it."""


class _LeaseLost(_TurnOver):
    """Another worker has the job."""


class _DatabaseLost(_TurnOver):
    """The connection is gone, and with it every way to write anything down."""


@dataclass(frozen=True)
class Action:
    key: str  # the idempotency key. The same for this job and this action, forever
    request: Any  # what was asked for the first time. A later answer of your model can't change it


@dataclass
class Spending:
    used: int | None = None  # set it when you know. Otherwise everything that was reserved counts


class Job:
    """What your handler gets."""

    def __init__(self, worker: "Worker", row: dict):
        self.id: str = row["id"]
        self.data: JSON = row["data"]
        self.attempt: int = row["attempts"]
        self._worker = worker
        self._lease: int = row["lease"]
        self._thread = threading.current_thread()
        self._holding = False
        self._lease_ends = time.monotonic() + worker.lease_seconds
        self._step_ends = 0.0
        self._used: set[str] = set()
        self._last = row["attempts"] >= row["max_attempts"]

    def step(self, name: str, do: Callable[[], JSON], *, seconds: float = 60) -> JSON:
        """Do something that has a result and no effect, like asking a model, and remember the result.

        After a crash it may run again, but only one result is ever used. `seconds` is the longest it takes.
        After that, or at the deadline of the job, others take it that this worker is dead.
        """
        self._first_time(name)
        with self._hold(seconds) as conn:
            saved = self._saved(conn, "step", name)
        if saved:
            return self._done(name, saved["result"])
        self._step_ends = time.monotonic() + seconds
        try:
            result = do()
        finally:
            self._step_ends = 0.0
        with self._hold() as conn:
            result = self._save(conn, "step", name, result)
        return self._done(name, result)

    def write(self, name: str, do: Callable[[psycopg.Connection], JSON]) -> JSON:
        """Write to your own tables in this database, exactly once. All of it commits together, or none."""
        self._first_time(name)
        with self._hold() as conn:
            saved = self._saved(conn, "write", name)
            result = saved["result"] if saved else self._save(conn, "write", name, do(conn))
        return self._done(name, result)

    def once(
        self, name: str, send: Callable[[Action], JSON], *, request: JSON,
        look_up: Callable[[Action], JSON | None] | None = None, can_repeat_for: float = 0,
        needs_approval: bool = False, seconds: float = 30,
    ) -> JSON:
        """Do something to the outside world at most once, and return the receipt.

        `send` does it. If it returns, it happened. If the first one raises `Refused`, it didn't. If it raises
        anything else, nobody knows. A receipt is a dict, a list, text or a number. An object, like the response
        of an HTTP library, could just as well be an error, so that counts as "nobody knows" too.

        `look_up` finds out, and returns the receipt or None. None only means "not yet", and so does anything empty.

        `can_repeat_for` is for how many seconds the other side remembers `action.key`, and does nothing twice
        for it. Within that time, counted from the first request, `send` may be called again. By default it is
        called once and never again, and all that is left is to look.

        If it can't be found out, the job goes to a person. `send` and `look_up` run in a thread of their own.
        One that takes longer than `seconds` counts as "nobody knows", whatever it does after that.
        """
        self._first_time(name)
        if "/" in name:
            raise ValueError("The name of an action can't have a slash in it, because it becomes part of the key")
        # The key has to be known until the very end: after looking, a send that starts late, and takes its time.
        lead = self._worker.lease_seconds + 3 * seconds
        if not (can_repeat_for == 0 or can_repeat_for > lead):
            raise ValueError(f"can_repeat_for is 0, or more than {lead:g} seconds. Or there is no time to repeat anything")
        with self._hold() as conn:
            action = self._intend(conn, name, as_json(request), can_repeat_for, needs_approval)
        if action["status"] == "DONE":
            return self._done(name, action["receipt"])
        if action["status"] == "REFUSED":
            self._done(name)
            raise Refused(action["reason"])
        if action["status"] == "WAITING":
            raise _TurnOver

        asked = Action(action["key"], action["request"])
        maybe_sent = action["status"] == "SENDING"
        # If the clock of the database was set back, the age is wrong. It may even be negative.
        may_send = not maybe_sent or 0 <= action["age"] < action["can_repeat_for"] - lead
        hopeless = not look_up and not (action["can_repeat_for"] and may_send)
        try:
            receipt = self._look(asked, look_up, seconds) if maybe_sent and look_up else None
            if receipt is None:
                if not may_send:
                    raise LookupError("It isn't there yet, and it must not be sent again")
                began = _clocks()
                with self._hold(seconds, past_deadline=True) as conn:
                    self._update(conn, name, "status = 'SENDING', sends = sends + 1")
                    note(conn, self.id, "sending", action=name)
                in_time = self._worker.lease_seconds  # then all of the call fits into the lease
                receipt = _receipt(_within(seconds, lambda: _unless_late(began, in_time, lambda: send(asked))))
        except Refused as error:
            if maybe_sent:
                self._unknown(name, error, hopeless=hopeless)
            with self._hold() as conn:
                self._update(conn, name, "status = 'REFUSED', reason = %s", storable(str(error)))
                note(conn, self.id, "refused", action=name, reason=str(error))
            self._done(name)
            raise
        except Exception as error:  # noqa: BLE001, because whatever it was, the other side may have done it
            self._unknown(name, error, hopeless=hopeless)
        try:
            with self._hold() as conn:
                self._update(conn, name, "status = 'DONE', receipt = %s", Jsonb(receipt))
                note(conn, self.id, "done", action=name)
        except _TurnOver:
            log.warning("%s of job %s has happened, but this worker can't save it. The receipt: %s", name, self.id, receipt)
            raise
        return self._done(name, receipt)

    @contextmanager
    def spend(self, most: int, *, seconds: float = 60) -> Iterator[Spending]:
        """Reserve `most` of the job's budget before a call that costs something. Set `.used` when you know.

        If it might not fit, the job goes to a person and the call isn't made.
        """
        with self._hold(seconds) as conn:
            row = conn.execute(
                """
                INSERT INTO actonce.spending (job_id, reserved)
                SELECT id, %(most)s FROM actonce.jobs WHERE id = %(id)s AND (budget IS NULL OR budget >= %(most)s + (
                  SELECT coalesce(sum(coalesce(used, reserved)), 0) FROM actonce.spending WHERE job_id = %(id)s))
                RETURNING id
                """,
                {"id": self.id, "most": most},
            ).fetchone()
            if not row:
                self._end(conn, "NEEDS_HUMAN", reason="The next call might not fit the budget")
        if not row:
            raise _TurnOver
        spending = Spending()
        try:
            yield spending
        finally:
            if spending.used is not None:  # also if what came with the bill was useless
                with self._hold() as conn:
                    conn.execute("UPDATE actonce.spending SET used = %s WHERE id = %s", (spending.used, row["id"]))

    def give_up(self, reason: str) -> None:
        """Hand the job to a person."""
        with self._hold() as conn:
            self._end(conn, "NEEDS_HUMAN", reason=reason)
        raise _TurnOver

    # Inside -----------------------------------------------------------------------

    def _first_time(self, name: str) -> None:
        if name in self._used:
            raise RuntimeError(f"{name} is done already. Give everything a name of its own, in a loop with a number in it")

    def _done(self, name: str, result: JSON = None) -> JSON:
        self._used.add(name)
        return result

    @contextmanager
    def _hold(self, slow_call: float = 0, *, past_deadline: bool = False) -> Iterator[psycopg.Connection]:
        """Open a transaction that only the holder of the lease can commit.

        It swaps the lease number for the next one. That stops a worker that comes back late, and an exact
        copy of this one too. The lease then lasts for a slow call that follows, or for the step around this one,
        but not past the deadline. If the worker died in there, a person has to hear about it in time. A call that
        does something outside may go on, because its receipt would be lost.
        """
        if self._holding or threading.current_thread() is not self._thread:
            raise RuntimeError("Use the job only from the handler itself, not from a thread or inside of write()")
        began = time.monotonic()
        seconds = max(slow_call, self._step_ends - began)
        self._holding = True
        try:
            self._worker._reconnect(until=self._lease_ends)  # what this job has just done is worth some patience
            with self._worker._transaction() as conn:
                row = self._swap_lease(conn, seconds, past_deadline)
                yield conn
        finally:
            self._holding = False
        self._lease = row["lease"]  # only now, because a rollback takes the new number back
        self._lease_ends = began + row["seconds"]

    def _swap_lease(self, conn: psycopg.Connection, slow_call: float, past_deadline: bool) -> dict:
        row = conn.execute(
            """
            UPDATE actonce.jobs
            SET lease = lease + 1, free_at = clock_timestamp() + make_interval(secs => greatest(%(short)s, least(
              %(short)s + %(slow)s,
              CASE WHEN NOT %(past)s THEN extract(epoch FROM deadline - clock_timestamp()) END))::float8)
            WHERE id = %(id)s AND lease = %(lease)s AND status = 'RUNNING'
            RETURNING lease, extract(epoch FROM free_at - clock_timestamp())::float8 AS seconds
            """,
            {"short": float(self._worker.lease_seconds), "slow": float(slow_call), "past": past_deadline,
             "id": self.id, "lease": self._lease},
        ).fetchone()
        if row is None:
            raise _LeaseLost
        return row

    def _saved(self, conn: psycopg.Connection, kind: str, name: str) -> dict | None:
        return conn.execute(
            "SELECT result FROM actonce.steps WHERE job_id = %s AND kind = %s AND name = %s", (self.id, kind, name)
        ).fetchone()

    def _save(self, conn: psycopg.Connection, kind: str, name: str, result: JSON) -> JSON:
        result = as_json(result)
        conn.execute(
            "INSERT INTO actonce.steps (job_id, kind, name, result) VALUES (%s, %s, %s, %s)",
            (self.id, kind, name, Jsonb(result)),
        )
        note(conn, self.id, kind, name=name)
        return result

    def _intend(
        self, conn: psycopg.Connection, name: str, request: JSON, can_repeat_for: float, needs_approval: bool
    ) -> dict:
        """Write down what is about to happen, or read what was written down the first time."""
        find = """
            SELECT *, extract(epoch FROM clock_timestamp() - first_sent_at)::float8 AS age
            FROM actonce.actions WHERE job_id = %s AND name = %s
        """
        if action := conn.execute(find, (self.id, name)).fetchone():
            return action
        conn.execute(
            """
            INSERT INTO actonce.actions (job_id, name, key, request, can_repeat_for, status)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (self.id, name, f"{self.id}/{name}", Jsonb(request), float(can_repeat_for),
             "WAITING" if needs_approval else "READY"),
        )
        note(conn, self.id, "intended", action=name, request=request)
        if needs_approval:
            conn.execute("UPDATE actonce.jobs SET status = 'WAITING', reason = %s WHERE id = %s", (name, self.id))
        return conn.execute(find, (self.id, name)).fetchone()

    def _look(self, asked: Action, look_up: Callable[[Action], JSON | None], seconds: float) -> JSON | None:
        with self._hold(seconds, past_deadline=True):
            pass
        found = _within(seconds, lambda: look_up(asked))
        return _receipt(found) if found else None  # an empty list of payments is no payment

    def _unknown(self, name: str, error: Exception, *, hopeless: bool) -> None:
        with self._hold() as conn:
            tries = self._update(conn, name, "tries = tries + 1")["tries"]
            note(conn, self.id, "unknown", action=name, error=f"{type(error).__name__}: {error}")
            if hopeless or tries >= self._worker.tries:
                self._end(conn, "NEEDS_HUMAN", reason=f"Nobody knows whether {name} happened")
            else:
                self._put_back(conn, FIRST_BREAK * 2 ** min(tries - 1, 20), counts=False)
        raise _TurnOver from error

    def _update(self, conn: psycopg.Connection, name: str, change: str, *values: object) -> dict:
        return conn.execute(
            f"UPDATE actonce.actions SET {change} WHERE job_id = %s AND name = %s RETURNING *", (*values, self.id, name)
        ).fetchone()

    def _put_back(self, conn: psycopg.Connection, seconds: float, *, counts: bool) -> None:
        conn.execute(
            """
            UPDATE actonce.jobs SET status = 'QUEUED', attempts = attempts - %s,
              free_at = clock_timestamp() + make_interval(secs => %s) WHERE id = %s
            """,
            (0 if counts else 1, min(seconds, LONGEST_BREAK), self.id),
        )

    def _end(self, conn: psycopg.Connection, status: str, *, result: JSON = None, reason: str | None = None) -> None:
        conn.execute(
            """
            UPDATE actonce.jobs SET status = %s, result = %s, reason = %s, finished_at = clock_timestamp() WHERE id = %s
            """,
            (status, Jsonb(result), storable(reason), self.id),
        )
        note(conn, self.id, "ended", status=status, reason=reason)

    def _fail(self, error: Exception) -> None:
        problem = f"{type(error).__name__}: {error}"
        with self._hold() as conn:
            note(conn, self.id, "failed", error=problem)
            if self._last:
                self._end(conn, "NEEDS_HUMAN", reason=f"Attempt {self.attempt} failed too. {problem}")
            else:
                self._put_back(conn, 2 ** min(self.attempt - 1, 20), counts=True)


class Worker:
    """One worker, with a connection of its own. Run as many processes of it as you like.

    `lease_seconds` is how long the others wait before they take the job of a worker that went quiet.
    `tries` is how often an action may end with "I don't know". `db_seconds` is how long a statement may take.
    """

    def __init__(
        self, dsn: str, handler: Callable[[Job], JSON], *, queue: str = "default", name: str | None = None,
        lease_seconds: float = 10, tries: int = 6, db_seconds: float = 30,
    ):
        self.dsn, self.handler, self.queue = dsn, handler, queue
        self.name = name or f"{socket.gethostname()}:{os.getpid()}"
        self.lease_seconds, self.tries, self.db_seconds = lease_seconds, tries, db_seconds
        self.conn = self._connect()
        self._stopping = threading.Event()

    def _connect(self) -> psycopg.Connection:
        conn = _Impatient.connect(self.dsn, autocommit=True, row_factory=dict_row, connect_timeout=10)
        conn.patience = self.db_seconds
        return conn

    def run(self) -> None:
        """Work until `stop` is called. If the database goes away, wait for it to come back."""
        while not self._stopping.is_set():
            try:
                if not self.run_once():
                    self._stopping.wait(IDLE_SECONDS)
            except psycopg.OperationalError as error:
                log.warning("Lost the database, trying again: %s", error)
                self._stopping.wait(1)
        self.conn.close()

    def stop(self) -> None:
        """Let `run` finish the job it has, and return. Call it from a signal handler or another thread."""
        self._stopping.set()

    def run_once(self) -> bool:
        """Work on one job until it is over, has to wait or fails. Returns False if there was none."""
        try:
            self._reconnect()
            row = self._claim()
            if row:
                self._work(Job(self, row))
        except _DatabaseLost as lost:
            raise psycopg.OperationalError(f"Lost the database: {lost.__cause__ or 'it only reads'}") from lost
        return row is not None

    def _work(self, job: Job) -> None:
        try:
            try:
                result = as_json(self.handler(job))
            except Refused as error:
                job.give_up(f"Refused: {error}")
            except Exception as error:
                log.exception("Job %s failed", job.id)
                job._fail(error)
            else:
                with job._hold() as conn:
                    job._end(conn, "DONE", result=result)
        except _LeaseLost:
            log.warning("Dropped job %s, because another worker has it", job.id)
        except _DatabaseLost:
            raise
        except _TurnOver:
            pass

    def _claim(self) -> dict | None:
        """Take the job that is closest to its deadline, or in some turns the oldest one that has none.

        Before that, hand over everything that ran out of attempts or time. All at once, because jobs that
        were added together also run out of time together. A job that keeps losing its worker moves back.
        """
        with self._transaction() as conn:
            lost = conn.execute(
                """
                UPDATE actonce.jobs j
                SET status = 'NEEDS_HUMAN', finished_at = clock_timestamp(),
                    reason = CASE WHEN attempts >= max_attempts THEN format('No result after %%s attempts', attempts)
                                  ELSE 'Too little time left' END
                WHERE id IN (
                  SELECT id FROM actonce.jobs
                  WHERE queue = %s AND ((status = 'QUEUED' AND clock_timestamp() > deadline - time_limit / 4)
                    OR (status IN ('QUEUED', 'RUNNING') AND free_at <= clock_timestamp()
                        AND (attempts >= max_attempts OR clock_timestamp() > deadline - time_limit / 4)))
                  FOR UPDATE SKIP LOCKED
                )
                RETURNING id, reason
                """,
                (self.queue,),
            ).fetchall()
            for job in lost:
                note(conn, job["id"], "ended", status="NEEDS_HUMAN", reason=job["reason"])
            row = conn.execute(
                """
                UPDATE actonce.jobs
                SET status = 'RUNNING', lease = lease + 1, owner = %s, attempts = attempts + 1,
                    free_at = clock_timestamp() + make_interval(secs => %s)
                WHERE id = (
                  SELECT id FROM actonce.jobs
                  WHERE queue = %s AND status IN ('QUEUED', 'RUNNING') AND free_at <= clock_timestamp()
                    AND attempts < max_attempts
                  ORDER BY (deadline IS NULL) = %s DESC,
                    coalesce(deadline, created_at) + greatest(attempts - 1, 0) * interval '20 seconds'
                  LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                RETURNING *
                """,
                (self.name, self.lease_seconds, self.queue, self._patient_turn()),
            ).fetchone()
            if row:
                note(conn, row["id"], "claimed", worker=self.name, attempt=row["attempts"])
            return row

    @staticmethod
    def _patient_turn() -> bool:
        return random.randrange(PATIENT_TURNS) == 0

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection]:
        """A transaction that doesn't outlive a worker that froze."""
        try:
            with self.conn.transaction():
                # A worker that freezes in here would keep the job locked, lease or no lease. And what is about
                # to be sent has to be on disk before it is.
                self.conn.execute(
                    """
                    SELECT set_config('idle_in_transaction_session_timeout', %s, true),
                      CASE current_setting('synchronous_commit') WHEN 'off' THEN set_config('synchronous_commit', 'on', true) END
                    """,
                    (f"{FROZEN_SECONDS}s",),
                )
                yield self.conn
        except psycopg.Error as error:
            if not self._answers():
                raise _DatabaseLost from error
            raise

    def _reconnect(self, until: float = 0) -> None:
        """Make sure that there is a connection that can write. Keep trying until then, and at least once."""
        error, tried = None, False
        while not self._answers():
            if tried and time.monotonic() > until:
                raise _DatabaseLost from error
            if tried:
                time.sleep(0.2)
            tried = True
            try:
                self.conn = self._connect()
            except psycopg.OperationalError as problem:
                error = problem

    def _answers(self) -> bool:
        if self.conn.closed:
            return False
        self.conn.patience = min(PING_SECONDS, self.db_seconds)
        try:
            # After a failover, this can be a standby that only reads.
            read_only = self.conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        except psycopg.Error:
            read_only = True
        self.conn.patience = self.db_seconds
        if read_only:
            self.conn.close()
        return not read_only


class _Impatient(psycopg.Connection):
    """Gives up when the database says nothing for too long. A query whose answer got lost would wait forever."""

    patience: float = 30

    def wait(self, gen: Generator, *args: Any, **kwargs: Any) -> Any:
        return super().wait(self._limited(gen), *args, **kwargs)

    def _limited(self, gen: Generator) -> Generator:
        """The same generator, except that it ends when nothing has come for too long. Psycopg looks ten times a second."""
        deadline = time.monotonic() + self.patience
        try:
            waits_for = next(gen)
            while True:
                ready = yield waits_for
                if not ready and time.monotonic() > deadline:
                    self.close()  # or the rollback would wait just as long
                    raise psycopg.OperationalError(f"The database said nothing for {self.patience:g} seconds")
                waits_for = gen.send(ready)
        except StopIteration as done:
            return done.value


def _within(seconds: float, do: Callable[[], JSON | None]) -> JSON | None:
    """Do it, but don't wait for longer than this. Most timeouts start again with every byte that comes in."""
    done: list[Callable[[], JSON | None]] = []

    def run() -> None:
        try:
            result = do()
            done.append(lambda: result)
        except BaseException as error:  # noqa: BLE001, because it is raised again in the other thread
            failure = error
            done.append(lambda: _raise(failure))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if not done:
        raise TimeoutError(f"No answer after {seconds:g} seconds")
    return done[0]()


def _raise(error: BaseException) -> None:
    raise error


def _clocks() -> tuple[float, float]:
    """Two of them, because one stops while a machine is suspended, and the other can be set."""
    return time.monotonic(), time.time()


def _unless_late(began: tuple[float, float], seconds: float, do: Callable[[], JSON]) -> JSON:
    """Don't do it if this worker froze in the meantime. Others have looked by now, and may have given up."""
    if max(now - then for now, then in zip(_clocks(), began, strict=True)) > seconds:
        raise TimeoutError("This worker was frozen, so it didn't send")
    return do()


def _receipt(value: JSON) -> JSON:
    """It has happened, so a receipt is kept even if JSON doesn't know everything in it. That becomes text."""
    if not isinstance(value, dict | list | tuple | str | int | float | None):
        raise TypeError(f"This is no receipt, but {type(value).__name__}: {value!r}")
    try:
        return as_json(value, default=str)
    except (TypeError, ValueError, RecursionError):
        return storable(repr(value))

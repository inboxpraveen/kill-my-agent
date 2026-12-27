"""Takes jobs and runs your handler on them, and starts over when something dies.

The handler starts from the top each time. Everything it did through `Job` is remembered, so it gets the same
answers again and carries on where the last one stopped.
"""

import json
import logging
import os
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

from actonce.jobs import JSON, note

log = logging.getLogger("actonce")

IDLE_SECONDS = 0.5
FIRST_BREAK = 0.4  # after an action that ended with "I don't know". It doubles each time
FROZEN_SECONDS = 5  # how long a worker may sit in an open transaction and do nothing


class Refused(Exception):
    """The other side clearly said no, and nothing happened. Raise it in `send`. `once` raises it again."""


class _TurnOver(BaseException):
    """This worker is done with the job for now. No `except Exception` in a handler can catch it."""


class _LeaseLost(_TurnOver):
    """Another worker has the job."""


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

    def step(self, name: str, do: Callable[[], JSON], *, seconds: float = 60) -> JSON:
        """Do something that has a result and no effect, like asking a model, and remember the result.

        After a crash it may run again, but only one result is ever used. `seconds` is the longest it takes.
        """
        with self._hold(seconds) as conn:
            if saved := self._saved(conn, name):
                return saved["result"]
        result = do()
        with self._hold() as conn:
            return self._save(conn, name, result)

    def write(self, name: str, do: Callable[[psycopg.Connection], JSON]) -> JSON:
        """Write to your own tables in this database, exactly once. All of it commits together, or none."""
        with self._hold() as conn:
            if saved := self._saved(conn, name):
                return saved["result"]
            return self._save(conn, name, do(conn))

    def once(
        self, name: str, send: Callable[[Action], JSON], *, request: JSON = None,
        look_up: Callable[[Action], JSON | None] | None = None, can_repeat: bool = False,
        needs_approval: bool = False, seconds: float = 30,
    ) -> JSON:
        """Do something to the outside world at most once, and return the receipt.

        `send` does it. If it returns, it happened. If it raises `Refused`, it didn't. If it raises anything
        else, nobody knows.

        `look_up` finds out, and returns the receipt or None. None only means "not yet".

        `can_repeat` says that sending twice does no harm, because the other side knows `action.key`. Without
        it, `send` is called once and never again, and all that is left is to look.

        If it can't be found out, the job goes to a person. `send` and `look_up` run in a thread of their own.
        One that takes longer than `seconds` counts as "nobody knows", whatever it does after that.
        """
        with self._hold() as conn:
            action = self._intend(conn, name, request, can_repeat, needs_approval)
        if action["status"] == "DONE":
            return action["receipt"]
        if action["status"] == "REFUSED":
            raise Refused(action["reason"])
        if action["status"] == "WAITING":
            raise _TurnOver

        asked = Action(action["key"], action["request"])
        maybe_sent = action["status"] == "SENDING"
        try:
            receipt = self._look(asked, look_up, seconds) if maybe_sent and look_up else None
            if receipt is None:
                if maybe_sent and not action["can_repeat"]:
                    raise LookupError("It isn't there yet, and it must not be sent again")
                with self._hold(seconds) as conn:
                    self._update(conn, name, "status = 'SENDING', sends = sends + 1")
                    note(conn, self.id, "sending", action=name)
                receipt = _within(seconds, lambda: send(asked))
        except Refused as error:
            with self._hold() as conn:
                self._update(conn, name, "status = 'REFUSED', reason = %s", str(error))
                note(conn, self.id, "refused", action=name, reason=str(error))
            raise
        except Exception as error:  # noqa: BLE001, because whatever it was, the other side may have done it
            self._unknown(name, error, hopeless=not look_up and not action["can_repeat"])
        with self._hold() as conn:
            receipt = _as_json(receipt)
            self._update(conn, name, "status = 'DONE', receipt = %s", Jsonb(receipt))
            note(conn, self.id, "done", action=name)
        return receipt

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

    @contextmanager
    def _hold(self, slow_call: float = 0) -> Iterator[psycopg.Connection]:
        """Open a transaction that only the holder of the lease can commit.

        It swaps the lease number for the next one. That stops a worker that comes back late, and an exact
        copy of this one too. The lease then lasts for a slow call that follows.
        """
        if self._holding or threading.current_thread() is not self._thread:
            raise RuntimeError("Use the job only from the handler itself, not from a thread or inside of write()")
        self._holding = True
        try:
            with self._worker.transaction() as conn:
                row = self._swap_lease(conn, self._worker.lease_seconds + slow_call)
                yield conn
        finally:
            self._holding = False
        self._lease = row["lease"]  # only now, because a rollback takes the new number back

    def _swap_lease(self, conn: psycopg.Connection, seconds: float) -> dict:
        row = conn.execute(
            """
            UPDATE actonce.jobs
            SET lease = lease + 1, free_at = clock_timestamp() + make_interval(secs => %s)
            WHERE id = %s AND lease = %s AND status = 'RUNNING' RETURNING lease
            """,
            (seconds, self.id, self._lease),
        ).fetchone()
        if row is None:
            raise _LeaseLost
        return row

    def _saved(self, conn: psycopg.Connection, name: str) -> dict | None:
        return conn.execute(
            "SELECT result FROM actonce.steps WHERE job_id = %s AND name = %s", (self.id, name)
        ).fetchone()

    def _save(self, conn: psycopg.Connection, name: str, result: JSON) -> JSON:
        result = _as_json(result)
        conn.execute(
            "INSERT INTO actonce.steps (job_id, name, result) VALUES (%s, %s, %s)", (self.id, name, Jsonb(result))
        )
        note(conn, self.id, "step", name=name)
        return result

    def _intend(
        self, conn: psycopg.Connection, name: str, request: JSON, can_repeat: bool, needs_approval: bool
    ) -> dict:
        """Write down what is about to happen, or read what was written down the first time."""
        find = "SELECT * FROM actonce.actions WHERE job_id = %s AND name = %s"
        if action := conn.execute(find, (self.id, name)).fetchone():
            return action
        conn.execute(
            """
            INSERT INTO actonce.actions (job_id, name, key, request, can_repeat, status)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (self.id, name, f"{self.id}/{name}", Jsonb(request), can_repeat, "WAITING" if needs_approval else "READY"),
        )
        note(conn, self.id, "intended", action=name, request=request)
        if needs_approval:
            conn.execute("UPDATE actonce.jobs SET status = 'WAITING', reason = %s WHERE id = %s", (name, self.id))
        return conn.execute(find, (self.id, name)).fetchone()

    def _look(self, asked: Action, look_up: Callable[[Action], JSON | None], seconds: float) -> JSON | None:
        with self._hold(seconds):
            pass
        return _within(seconds, lambda: look_up(asked))

    def _unknown(self, name: str, error: Exception, *, hopeless: bool) -> None:
        with self._hold() as conn:
            tries = self._update(conn, name, "tries = tries + 1")["tries"]
            note(conn, self.id, "unknown", action=name, error=f"{type(error).__name__}: {error}")
            if hopeless or tries >= self._worker.tries:
                self._end(conn, "NEEDS_HUMAN", reason=f"Nobody knows whether {name} happened")
            else:
                self._put_back(conn, FIRST_BREAK * 2 ** (tries - 1), counts=False)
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
            (0 if counts else 1, seconds, self.id),
        )

    def _end(self, conn: psycopg.Connection, status: str, *, result: JSON = None, reason: str | None = None) -> None:
        conn.execute(
            """
            UPDATE actonce.jobs SET status = %s, result = %s, reason = %s, finished_at = clock_timestamp() WHERE id = %s
            """,
            (status, Jsonb(result), reason, self.id),
        )
        note(conn, self.id, "ended", status=status, reason=reason)


class Worker:
    """One worker, with a connection of its own. Run as many processes of it as you like.

    `lease_seconds` is how long the others wait before they take the job of a worker that went quiet.
    `tries` is how often an action may end with "I don't know". `db_seconds` is how long Postgres may say nothing.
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
        if self.conn.closed:
            self.conn = self._connect()
        row = self._claim()
        if row is None:
            return False
        job = Job(self, row)
        try:
            try:
                result = self.handler(job)
            except Refused as error:
                job.give_up(f"Refused: {error}")
            except psycopg.OperationalError:
                raise  # the connection is gone, and with it every way to write anything down
            except Exception as error:
                log.exception("Job %s failed", job.id)
                with job._hold() as conn:
                    note(conn, job.id, "failed", error=f"{type(error).__name__}: {error}")
                    job._put_back(conn, 2 ** (job.attempt - 1), counts=True)
            else:
                with job._hold() as conn:
                    job._end(conn, "DONE", result=result)
        except _LeaseLost:
            log.warning("Dropped job %s, because another worker has it", job.id)
        except _TurnOver:
            pass
        return True

    def _claim(self) -> dict | None:
        """Take the job that is closest to its deadline, or else the oldest.

        Before that, hand over everything that ran out of attempts or time. All at once, because jobs that
        were added together also run out of time together. A job that keeps losing its worker moves back.
        """
        with self.transaction() as conn:
            lost = conn.execute(
                """
                UPDATE actonce.jobs j
                SET status = 'NEEDS_HUMAN', finished_at = clock_timestamp(),
                    reason = CASE WHEN attempts >= max_attempts THEN 'Too many crashes' ELSE 'Too little time left' END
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
                  ORDER BY deadline NULLS LAST, created_at + greatest(attempts - 1, 0) * interval '20 seconds'
                  LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                RETURNING *
                """,
                (self.name, self.lease_seconds, self.queue),
            ).fetchone()
            if row:
                note(conn, row["id"], "claimed", worker=self.name, attempt=row["attempts"])
            return row

    @contextmanager
    def transaction(self) -> Iterator[psycopg.Connection]:
        """A transaction that doesn't outlive a worker that froze."""
        try:
            with self.conn.transaction():
                # A worker that freezes in here would keep the job locked, lease or no lease.
                self.conn.execute(f"SET LOCAL idle_in_transaction_session_timeout = '{FROZEN_SECONDS}s'")
                yield self.conn
        except psycopg.OperationalError:
            self.conn.close()  # nothing good comes of it any more
            raise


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


def _as_json(value: JSON) -> JSON:
    """The value as it will come back from the database, so that the first run sees the same as the next."""
    return json.loads(json.dumps(value))

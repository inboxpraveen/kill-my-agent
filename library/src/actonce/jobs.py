"""What your application calls: add a job, look at it, and decide for it.

All of these run on your own connection, like any other statement. Inside a transaction of yours they are part of
it, and without autocommit nothing is saved until you commit.
"""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

JSON = Any


@contextmanager
def together(conn: psycopg.Connection, first: str = "SELECT 1") -> Iterator[None]:
    """All or nothing. By itself it only commits on a connection in autocommit.

    `first` is run first if this starts a new transaction.
    """
    new = conn.info.transaction_status == TransactionStatus.IDLE
    if new and not conn.autocommit:
        conn.execute(first)  # this opens your transaction. Otherwise the next line would open one, and commit it
        new = False
    with conn.transaction():
        if new:
            conn.execute(first)
        yield


def add(
    conn: psycopg.Connection, job_id: str, data: JSON, *,
    queue: str = "default", time_limit: float | None = None, budget: int | None = None, max_attempts: int = 5,
) -> bool:
    """Add a job. Returns False if there is one with this ID already.

    Choose an ID that means the job, like `refund:order-17`, and adding it twice does nothing.

    `time_limit` is in seconds. A job that has used up three quarters of it and has no worker goes to a
    person. `budget` is what `Job.spend` may take, in tokens or whatever you count. `max_attempts` is how
    often a worker may start on it and crash, fail or be too slow.
    """
    data = as_json(data)
    with together(conn), conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            INSERT INTO actonce.jobs (id, queue, data, time_limit, deadline, budget, max_attempts)
            VALUES (%(id)s, %(queue)s, %(data)s, make_interval(secs => %(limit)s),
                    clock_timestamp() + make_interval(secs => %(limit)s), %(budget)s, %(attempts)s)
            ON CONFLICT (id) DO NOTHING
            """,
            {"id": job_id, "queue": queue, "data": Jsonb(data), "limit": time_limit, "budget": budget,
             "attempts": max_attempts},
        )
        if cursor.rowcount:
            note(conn, job_id, "added")
            return True
        same = cursor.execute("SELECT data = %s AS same FROM actonce.jobs WHERE id = %s", (Jsonb(data), job_id))
        if not same.fetchone()["same"]:
            raise ValueError(f"There is a job {job_id} already, with other data")
        return False


def show(conn: psycopg.Connection, job_id: str) -> dict | None:
    """The job as it is now, with its actions."""
    with conn.cursor(row_factory=dict_row) as cursor:
        job = cursor.execute("SELECT * FROM actonce.jobs WHERE id = %s", (job_id,)).fetchone()
        if job:
            actions = cursor.execute("SELECT * FROM actonce.actions WHERE job_id = %s ORDER BY name", (job_id,))
            job["actions"] = {action.pop("name"): action for action in actions}
        return job


def history(conn: psycopg.Connection, job_id: str) -> list[dict]:
    """Everything that happened to the job, oldest first."""
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT at, kind, detail FROM actonce.events WHERE job_id = %s ORDER BY id", (job_id,)
        ).fetchall()


def waiting_for_people(conn: psycopg.Connection, queue: str = "default") -> list[dict]:
    """Jobs that wait for an approval, or that nobody but a person can finish. Oldest first.

    `actions` holds what is to be approved, or what may or may not have happened.
    """
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT id, status, reason, data, created_at, (
              SELECT coalesce(jsonb_agg(jsonb_build_object(
                'name', name, 'status', a.status, 'key', key, 'request', request) ORDER BY name), '[]')
              FROM actonce.actions a WHERE job_id = j.id AND a.status IN ('WAITING', 'SENDING')) AS actions
            FROM actonce.jobs j
            WHERE queue = %s AND status IN ('WAITING', 'NEEDS_HUMAN') ORDER BY created_at
            """,
            (queue,),
        ).fetchall()


def approve(conn: psycopg.Connection, job_id: str, action: str, *, by: str) -> bool:
    """Let an action go ahead that waits for approval. Returns False if it doesn't.

    What it does can't change any more, so this is exactly what `waiting_for_people` shows. The time limit
    starts again.
    """
    return _decide(conn, job_id, action, by, "READY", None)


def decline(conn: psycopg.Connection, job_id: str, action: str, *, by: str, reason: str = "Declined") -> bool:
    """Forbid it. The job goes on, and `Job.once` raises `Refused` there."""
    return _decide(conn, job_id, action, by, "REFUSED", reason)


def _decide(conn: psycopg.Connection, job_id: str, action: str, by: str, status: str, reason: str | None) -> bool:
    with together(conn):
        if not _continue(conn, job_id, "WAITING"):
            return False
        decided = conn.execute(
            """
            UPDATE actonce.actions SET status = %s, reason = %s WHERE job_id = %s AND name = %s AND status = 'WAITING'
            """,
            (status, reason, job_id, action),
        )
        if not decided.rowcount:
            raise ValueError(f"Job {job_id} doesn't wait for {action}")
        note(conn, job_id, "approved" if status == "READY" else "declined", action=action, by=by)
        return True


def retry(conn: psycopg.Connection, job_id: str, *, by: str, budget: int | None = None) -> bool:
    """Give a job that needs a person another chance. Returns False if it doesn't need one.

    It does nothing twice. An action that may have happened is looked up again, and only repeated while
    `can_repeat_for` allows it. `budget` is a new budget for the whole job, including what is spent already.
    """
    with together(conn):
        if not _continue(conn, job_id, "NEEDS_HUMAN"):
            return False
        if budget is not None:
            conn.execute("UPDATE actonce.jobs SET budget = %s WHERE id = %s", (budget, job_id))
        conn.execute("UPDATE actonce.actions SET tries = 0 WHERE job_id = %s AND status = 'SENDING'", (job_id,))
        note(conn, job_id, "retried", by=by)
        return True


def settle(
    conn: psycopg.Connection, job_id: str, action: str, *, happened: bool, receipt: JSON | None = None, by: str
) -> bool:
    """Say what became of an action when only a person could find out. Returns False if nobody needs to.

    If it happened, the job goes on with the receipt you give. If it didn't, `Job.once` raises `Refused`. It is
    never sent again. If it should be, add a new job, but first make sure that the old request can't arrive late.

    On a closed job this is only written down. Its handler doesn't run again.
    """
    if happened == (receipt is None):
        raise ValueError("What happened needs a receipt, and what didn't can't have one")
    status, reason = ("DONE", None) if happened else ("REFUSED", "A person says that it didn't happen")
    with together(conn):
        closed = conn.execute("SELECT 1 FROM actonce.jobs WHERE id = %s AND status = 'CLOSED' FOR UPDATE", (job_id,))
        if not closed.rowcount and not _continue(conn, job_id, "NEEDS_HUMAN"):
            return False
        settled = conn.execute(
            """
            UPDATE actonce.actions SET status = %s, receipt = %s, reason = %s
            WHERE job_id = %s AND name = %s AND (status = 'SENDING' OR (status = 'READY' AND NOT %s))
            """,
            (status, Jsonb(as_json(receipt)) if happened else None, reason, job_id, action, happened),
        )
        if not settled.rowcount:
            raise ValueError(f"Nothing is open about {action} of job {job_id}")
        note(conn, job_id, "settled", action=action, happened=happened, by=by)
        return True


def close(
    conn: psycopg.Connection, job_id: str, *, by: str, reason: str = "Closed by a person", unknown: bool = False
) -> bool:
    """End a job that waits for a person, for good. Its handler doesn't run again. Returns False if it doesn't wait.

    If something may or may not have happened, say `unknown=True` to close it all the same. You can still
    `settle` it afterwards.
    """
    with together(conn):
        closed = conn.execute(
            """
            UPDATE actonce.jobs SET status = 'CLOSED', reason = %s, finished_at = clock_timestamp()
            WHERE id = %s AND status IN ('WAITING', 'NEEDS_HUMAN')
            """,
            (reason, job_id),
        )
        if not closed.rowcount:
            return False
        unsettled = conn.execute("SELECT 1 FROM actonce.actions WHERE job_id = %s AND status = 'SENDING'", (job_id,))
        if unsettled.rowcount and not unknown:
            raise ValueError(f"Something in job {job_id} may or may not have happened. To close it anyway: unknown=True")
        note(conn, job_id, "closed", by=by, reason=reason, unknown=bool(unsettled.rowcount))
        return True


def _continue(conn: psycopg.Connection, job_id: str, status: str) -> bool:
    """Put a job that waits for a person back in the queue, with all of its time and attempts."""
    return bool(conn.execute(
        """
        UPDATE actonce.jobs
        SET status = 'QUEUED', free_at = clock_timestamp(), attempts = 0, reason = NULL, finished_at = NULL,
            deadline = clock_timestamp() + time_limit
        WHERE id = %s AND status = %s
        """,
        (job_id, status),
    ).rowcount)


def note(conn: psycopg.Connection, job_id: str, kind: str, **detail: JSON) -> None:
    conn.execute(
        "INSERT INTO actonce.events (job_id, kind, detail) VALUES (%s, %s, %s)", (job_id, kind, Jsonb(storable(detail)))
    )


def as_json(value: JSON, default: Callable | None = None) -> JSON:
    """The value as it will come back from the database, so that the first run sees the same as the next."""
    return storable(json.loads(json.dumps(value, allow_nan=False, default=default)))


def storable(value: JSON) -> JSON:
    """Postgres can't store the character NUL or half of a surrogate pair, and a model may well produce them."""
    if isinstance(value, str):
        value = value.replace("\0", "\N{REPLACEMENT CHARACTER}")
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, dict):
        return {storable(key): storable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [storable(item) for item in value]
    return value

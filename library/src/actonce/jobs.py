"""What your application calls: add a job, look at it, and decide for it.

All of these run on your own connection. Inside a transaction of yours, they are part of it.
"""

from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

JSON = Any


def add(
    conn: psycopg.Connection, job_id: str, data: JSON, *,
    queue: str = "default", time_limit: float | None = None, budget: int | None = None, max_attempts: int = 5,
) -> bool:
    """Add a job. Returns False if there is one with this ID already.

    Choose an ID that means the job, like `refund:order-17`, and adding it twice does nothing.

    `time_limit` is in seconds. A job that has used up three quarters of it and has no worker goes to a
    person. `budget` is what `Job.spend` may take, in tokens or whatever you count. `max_attempts` is how
    often its worker may crash.
    """
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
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
    """Jobs that wait for an approval, or that nobody but a person can finish. Oldest first."""
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT id, status, reason, data, created_at FROM actonce.jobs
            WHERE queue = %s AND status IN ('WAITING', 'NEEDS_HUMAN') ORDER BY created_at
            """,
            (queue,),
        ).fetchall()


def approve(conn: psycopg.Connection, job_id: str, action: str, *, by: str) -> bool:
    """Let an action go ahead that waits for approval. Returns False if it doesn't.

    What it does can't change any more, so this is exactly what the person saw. The time limit starts again.
    """
    return _decide(conn, job_id, action, by, "READY", None)


def decline(conn: psycopg.Connection, job_id: str, action: str, *, by: str, reason: str = "Declined") -> bool:
    """Forbid it. The job goes on, and `Job.once` raises `Refused` there."""
    return _decide(conn, job_id, action, by, "REFUSED", reason)


def _decide(conn: psycopg.Connection, job_id: str, action: str, by: str, status: str, reason: str | None) -> bool:
    with conn.transaction():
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


def retry(conn: psycopg.Connection, job_id: str, *, by: str) -> bool:
    """Give a job that needs a person another chance. Returns False if it doesn't need one.

    This is always safe. An action that may have happened, and can't be repeated, is only looked up again.
    """
    with conn.transaction():
        if not _continue(conn, job_id, "NEEDS_HUMAN"):
            return False
        conn.execute("UPDATE actonce.actions SET tries = 0 WHERE job_id = %s AND status = 'SENDING'", (job_id,))
        note(conn, job_id, "retried", by=by)
        return True


def settle(conn: psycopg.Connection, job_id: str, action: str, receipt: JSON | None, *, by: str) -> bool:
    """Say what became of an action when only a person could find out. Returns False if nobody needs to.

    With a receipt it happened, and the job goes on from there. With None it didn't, and never will: then
    `Job.once` raises `Refused`. It is never sent again. If it should be, add a new job.
    """
    with conn.transaction():
        if not _continue(conn, job_id, "NEEDS_HUMAN"):
            return False
        settled = conn.execute(
            """
            UPDATE actonce.actions SET status = %s, receipt = %s, reason = %s
            WHERE job_id = %s AND name = %s AND (status = 'SENDING' OR (status = 'READY' AND %s))
            """,
            ("REFUSED", None, "A person says that it didn't happen", job_id, action, True) if receipt is None
            else ("DONE", Jsonb(receipt), None, job_id, action, False),
        )
        if not settled.rowcount:
            raise ValueError(f"Nothing is open about {action} of job {job_id}")
        note(conn, job_id, "settled", action=action, happened=receipt is not None, by=by)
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
        "INSERT INTO actonce.events (job_id, kind, detail) VALUES (%s, %s, %s)", (job_id, kind, Jsonb(detail))
    )

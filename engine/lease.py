"""Numbered leases. Whoever holds the latest number owns the run.

Every transaction swaps the number for the next one. That stops a worker that comes back late, and also
an exact copy of the worker that holds the lease: only one of the two can use a number.
"""

from contextlib import contextmanager
from dataclasses import dataclass

import psycopg

LEASE_GONE = "KMA01"  # raised by core.hold_lease()


class LeaseLost(Exception):
    """Another worker owns this run now. Stop touching it."""


@dataclass
class Lease:
    conn: psycopg.Connection
    run_id: str
    epoch: int
    attempt: int
    exhausted: bool

    @contextmanager
    def txn(self, seconds: float):
        """Open a transaction that only this lease holder can commit.

        It extends the lease by `seconds`, which must cover whatever slow call comes
        next. All ledger access goes through here, because row-level security shows
        nothing to a transaction without a lease.
        """
        with self.conn.transaction():
            try:
                row = self.conn.execute(
                    "SELECT core.hold_lease(%s, %s, %s) AS epoch", (self.run_id, self.epoch, seconds)
                ).fetchone()
            except psycopg.Error as error:
                if error.sqlstate == LEASE_GONE:
                    raise LeaseLost(str(error)) from error
                raise
            yield self.conn
        self.epoch = row["epoch"]  # only now, because a rollback also takes the new number back


def claim(
    conn: psycopg.Connection, owner: str, seconds: float, refunds_only: bool = False
) -> Lease | None:
    row = conn.execute(
        "SELECT * FROM core.claim_run(%s, %s, %s)", (owner, seconds, refunds_only)
    ).fetchone()
    return Lease(conn, **row) if row else None


def put_back(conn: psycopg.Connection, seconds: float) -> None:
    """Let any worker take the run again in `seconds`. Ends this one's turn, inside its last transaction."""
    conn.execute("SELECT core.put_back(%s)", (seconds,))


def take_redelivery(conn: psycopg.Connection, owner: str) -> bool:
    """Take a job that was handed out again although no worker is needed. Returns False if there is none."""
    return conn.execute("SELECT core.take_redelivery(%s) AS taken", (owner,)).fetchone()["taken"]

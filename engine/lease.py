"""Numbered leases. Whoever holds the latest number owns the run."""

from contextlib import contextmanager
from dataclasses import dataclass

import psycopg

LEASE_GONE = "KMA01"  # raised by core.hold_lease()


class LeaseLost(Exception):
    """Another worker owns this run now. Stop touching it."""


@dataclass(frozen=True)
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
                self.conn.execute(
                    "SELECT core.hold_lease(%s, %s, %s)", (self.run_id, self.epoch, seconds)
                )
            except psycopg.Error as error:
                if error.sqlstate == LEASE_GONE:
                    raise LeaseLost(str(error)) from error
                raise
            yield self.conn


def claim(
    conn: psycopg.Connection, owner: str, seconds: float, refunds_only: bool = False
) -> Lease | None:
    row = conn.execute(
        "SELECT * FROM core.claim_run(%s, %s, %s)", (owner, seconds, refunds_only)
    ).fetchone()
    return Lease(conn, **row) if row else None

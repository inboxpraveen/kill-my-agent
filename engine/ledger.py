"""The refund ledger. Every function runs inside a transaction the caller opened.

A state change, its trace event and the customer message always commit together, so a
crash can't leave one without the others.
"""

import secrets

from psycopg.types.json import Jsonb

from engine import messages


def event(conn, run_id: str, kind: str, **payload) -> None:
    conn.execute(
        """
        INSERT INTO core.events (run_id, epoch, kind, payload)
        SELECT id, lease_epoch, %s, %s FROM core.runs WHERE id = %s
        """,
        (kind, Jsonb(payload), run_id),
    )


def _tell_customer(conn, run_id: str, body: str) -> None:
    conn.execute("INSERT INTO core.messages (run_id, body) VALUES (%s, %s)", (run_id, body))


def _finish(conn, run_id: str, status: str, reason: str) -> None:
    conn.execute(
        "UPDATE core.runs SET status = %s, finished_at = clock_timestamp() WHERE id = %s",
        (status, run_id),
    )
    event(conn, run_id, "finished", status=status, reason=reason)


def load(conn, run_id: str) -> tuple[dict, dict | None]:
    """Return the run and its refund, if it has one yet."""
    run = conn.execute("SELECT * FROM core.runs WHERE id = %s", (run_id,)).fetchone()
    refund = conn.execute("SELECT * FROM core.refunds WHERE run_id = %s", (run_id,)).fetchone()
    return run, refund


def short_of_time(conn, run_id: str) -> bool:
    """True once an approved refund is too close to its time limit to risk another try."""
    return conn.execute("SELECT core.short_of_time(%s) AS late", (run_id,)).fetchone()["late"]


def record_refund(conn, run: dict, amount_cents: int, *, needs_approval: bool) -> None:
    """Write down the intent to pay. The amount and key can't change after this."""
    status = "AWAITING_APPROVAL" if needs_approval else "APPROVED"
    conn.execute(
        """
        INSERT INTO core.refunds
          (run_id, shop_id, order_id, amount_cents, idempotency_key, status, approved_at)
        VALUES (%s, %s, %s, %s, %s, %s, CASE WHEN %s THEN NULL ELSE clock_timestamp() END)
        """,
        (run["id"], run["shop_id"], run["order_id"], amount_cents,
         f"refund:{run['id']}", status, needs_approval),
    )
    event(conn, run["id"], "refund_recorded", status=status, amount_cents=amount_cents)
    if needs_approval:
        _tell_customer(conn, run["id"], messages.awaiting_approval(run["order_id"], amount_cents))
        conn.execute("UPDATE core.runs SET status = 'AWAITING_APPROVAL' WHERE id = %s", (run["id"],))


def mark_sending(conn, run_id: str) -> None:
    """After this commits, assume the money may have moved until the provider says otherwise."""
    conn.execute("UPDATE core.refunds SET status = 'SENDING' WHERE run_id = %s", (run_id,))


def mark_paid(conn, refund: dict, provider_ref: str) -> None:
    conn.execute(
        """
        UPDATE core.refunds SET status = 'PAID', provider_ref = %s, settled_at = clock_timestamp()
        WHERE run_id = %s
        """,
        (provider_ref, refund["run_id"]),
    )
    _tell_customer(conn, refund["run_id"], messages.paid(refund["order_id"], refund["amount_cents"]))
    _finish(conn, refund["run_id"], "PAID", "The provider confirmed the payout.")


def decline(conn, run: dict, reason: str) -> None:
    """Turn down a request that has no refund recorded."""
    _tell_customer(conn, run["id"], messages.declined(run["order_id"]))
    _finish(conn, run["id"], "DECLINED", reason)


def escalate(conn, run_id: str, reason: str) -> None:
    """Stop and leave it to a person. Any money stays reserved, because it may have moved."""
    run, refund = load(conn, run_id)
    if refund:
        conn.execute(
            "UPDATE core.refunds SET status = 'UNRESOLVED', settled_at = clock_timestamp() WHERE run_id = %s",
            (run_id,),
        )
    _tell_customer(conn, run_id, messages.needs_human(run["order_id"]))
    _finish(conn, run_id, "NEEDS_HUMAN", reason)


# Everything below is called by the API, never by the worker.


def open_run(conn, *, shop_id: str, order_id: str, message: str, script: list | None) -> str:
    run_id = f"run_{secrets.token_hex(6)}"
    conn.execute(
        "INSERT INTO core.runs (id, shop_id, order_id, message, script) VALUES (%s, %s, %s, %s, %s)",
        (run_id, shop_id, order_id, message, Jsonb(script) if script is not None else None),
    )
    event(conn, run_id, "requested", order_id=order_id, message=message)
    return run_id


def decide(conn, run_id: str, *, approved: bool, decided_by: str) -> bool:
    """Record a person's decision. Returns False if the run isn't waiting for one."""
    run = conn.execute(
        "SELECT * FROM core.runs WHERE id = %s AND status = 'AWAITING_APPROVAL' FOR UPDATE", (run_id,)
    ).fetchone()
    if run is None:
        return False
    conn.execute(
        """
        INSERT INTO core.approvals (run_id, amount_cents, approved, decided_by)
        SELECT run_id, amount_cents, %s, %s FROM core.refunds WHERE run_id = %s
        """,
        (approved, decided_by, run_id),
    )
    event(conn, run_id, "decided", approved=approved, by=decided_by)
    if approved:
        conn.execute(
            "UPDATE core.refunds SET status = 'APPROVED', approved_at = clock_timestamp() WHERE run_id = %s",
            (run_id,),
        )
        conn.execute("UPDATE core.runs SET status = 'QUEUED', attempts = 0 WHERE id = %s", (run_id,))
    else:
        conn.execute("UPDATE core.refunds SET status = 'DECLINED' WHERE run_id = %s", (run_id,))
        decline(conn, run, "A person declined it.")
    return True


def resolve(conn, run_id: str, provider_ref: str | None) -> bool:
    """Record that a person dealt with a NEEDS_HUMAN run. How it ended stays on the record.

    With `provider_ref` its refund was paid after all. Without, it never had a refund and is
    closed. Returns False if there is nothing to resolve.
    """
    run = conn.execute(
        "SELECT * FROM core.runs WHERE id = %s AND status = 'NEEDS_HUMAN' FOR UPDATE", (run_id,)
    ).fetchone()
    refund = load(conn, run_id)[1]
    if run is None or conn.execute("SELECT 1 FROM core.resolutions WHERE run_id = %s", (run_id,)).fetchone():
        return False
    if (refund is None) != (provider_ref is None):
        return False
    if refund:
        conn.execute(
            """
            UPDATE core.refunds SET status = 'PAID', provider_ref = %s, settled_at = clock_timestamp()
            WHERE run_id = %s
            """,
            (provider_ref, run_id),
        )
        _tell_customer(conn, run_id, messages.paid(refund["order_id"], refund["amount_cents"]))
    else:
        _tell_customer(conn, run_id, messages.closed(run["order_id"]))
    outcome = "PAID" if refund else "CLOSED"
    conn.execute("INSERT INTO core.resolutions (run_id, outcome) VALUES (%s, %s)", (run_id, outcome))
    event(conn, run_id, "resolved", outcome=outcome)
    return True

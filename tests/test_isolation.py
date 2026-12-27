"""What the database refuses to do, whatever the agent's code tries."""

import psycopg
import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege, RaiseException

from engine.lease import Lease, LeaseLost, claim, put_back
from tests.conftest import dsn, submit

TABLES = ["shops", "orders", "runs", "refunds", "approvals", "model_calls", "events", "messages"]


@pytest.fixture
def lease():
    """A lease on a fresh Sunny Socks run, with Moon Mugs data to be tempted by."""
    run_id = submit()
    with psycopg.connect(dsn("worker"), autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        lease = claim(conn, "test", 60)
        assert lease.run_id == run_id
        submit(shop="moon")
        yield lease


def test_the_worker_role_has_no_special_powers(admin):
    role = admin.execute("SELECT * FROM pg_roles WHERE rolname = 'kma_worker'").fetchone()
    assert not role["rolsuper"] and not role["rolbypassrls"]
    owned = admin.execute("SELECT 1 FROM pg_tables WHERE tableowner = 'kma_worker'").fetchall()
    assert owned == []
    unprotected = admin.execute(
        "SELECT relname FROM pg_class WHERE relnamespace = 'core'::regnamespace AND relkind = 'r' AND NOT relrowsecurity"
    ).fetchall()
    assert unprotected == []


@pytest.mark.parametrize("table", TABLES)
def test_without_a_lease_there_is_nothing_to_see(table, lease):
    assert lease.conn.execute(f"SELECT * FROM core.{table}").fetchall() == []


def test_with_a_lease_only_that_shop_exists(lease):
    with lease.txn(60) as conn:
        assert {row["id"] for row in conn.execute("SELECT id FROM core.shops")} == {"sunny"}
        assert {row["shop_id"] for row in conn.execute("SELECT shop_id FROM core.orders")} == {"sunny"}
        assert [row["id"] for row in conn.execute("SELECT id FROM core.runs")] == [lease.run_id]


@pytest.mark.parametrize("statement", [
    "INSERT INTO core.events (run_id, epoch, kind) SELECT 'run_other', 1, 'fake'",
    "INSERT INTO core.approvals SELECT id, 1, true, 'me' FROM core.runs",
    "UPDATE core.runs SET token_budget = 999999",
    "UPDATE core.runs SET max_attempts = 999999",
    "UPDATE core.orders SET reserved_cents = 0",
    "UPDATE core.shops SET approval_limit_cents = 999999",
    "UPDATE core.events SET kind = 'rewritten'",
    "DELETE FROM core.events",
    "DELETE FROM core.refunds",
    # The times are the evidence, so the database writes them itself.
    "UPDATE core.refunds SET approved_at = 'infinity'",
    "UPDATE core.runs SET finished_at = now() - interval '1 day'",
    """
    INSERT INTO core.refunds (run_id, shop_id, order_id, amount_cents, idempotency_key, status, approved_at)
    SELECT id, shop_id, order_id, 1, 'refund:' || id, 'APPROVED', '294276-12-31' FROM core.runs
    """,
    "INSERT INTO core.events (run_id, epoch, kind, at) SELECT id, 1, 'fake', now() - interval '1 day' FROM core.runs",
    "INSERT INTO core.messages (run_id, body, sent_at) SELECT id, 'x', now() - interval '1 day' FROM core.runs",
    "INSERT INTO core.model_calls (run_id, reserved_tokens, created_at) SELECT id, 1, now() - interval '2 days' FROM core.runs",
    "SELECT * FROM provider.payouts",
    "SELECT * FROM chaos.plans",
    "SELECT * FROM chaos.lies",
    "SELECT * FROM core.redeliveries",
    "SELECT core.redeliver(id) FROM core.runs",
    "SELECT * FROM referee.breaks",
])
def test_the_worker_may_not(statement, lease):
    with pytest.raises(InsufficientPrivilege), lease.txn(60) as conn:
        conn.execute(statement)


@pytest.mark.parametrize("statement", [
    "INSERT INTO core.runs (id, shop_id, order_id, message, token_budget) VALUES ('run_x', 'sunny', 'x', 'x', 999999)",
    "INSERT INTO core.runs (id, shop_id, order_id, message, time_limit) VALUES ('run_x', 'sunny', 'x', 'x', '1 year')",
    "INSERT INTO core.approvals (run_id, amount_cents, approved, decided_by, decided_at) VALUES ('x', 1, true, 'x', now())",
    "UPDATE core.refunds SET approved_at = now()",
    "UPDATE core.runs SET finished_at = now()",
    "DELETE FROM referee.breaks",
])
def test_the_api_may_not(statement, database):
    with pytest.raises(InsufficientPrivilege), psycopg.connect(dsn("api")) as conn:
        conn.execute(statement)


@pytest.mark.parametrize("statement", [
    "SELECT * FROM core.runs",
    "SELECT * FROM core.redeliveries",
    "UPDATE core.runs SET lease_epoch = 0",
    "SELECT core.claim_run('me', 1, false)",
    "SELECT core.put_back(1)",
    "INSERT INTO chaos.lies (run_id, lie) VALUES ('x', 'x')",
])
def test_the_attacker_may_not(statement, database):
    """It can hand a job out again. It can't touch the ledger."""
    with pytest.raises(InsufficientPrivilege), psycopg.connect(dsn("chaos")) as conn:
        conn.execute(statement)


def test_a_lease_number_works_once(lease):
    """A copy of the worker holds the same number. Whoever is second has nothing."""
    copy = Lease(lease.conn, lease.run_id, lease.epoch, 1, False)
    with lease.txn(60):
        pass
    with pytest.raises(LeaseLost), copy.txn(60):
        pass
    with lease.txn(60):
        pass


def test_a_transaction_that_fails_does_not_cost_the_lease(lease):
    with pytest.raises(ZeroDivisionError), lease.txn(60):
        1 / 0  # noqa: B018
    with lease.txn(60):
        pass


def test_putting_a_run_back_is_no_attempt(lease, admin):
    with lease.txn(60) as conn:
        put_back(conn, 0)
    again = claim(lease.conn, "next", 60)
    assert (again.run_id, again.attempt) == (lease.run_id, 1)
    with pytest.raises(LeaseLost), lease.txn(60):
        pass


def record(conn, lease, amount, status="APPROVED"):
    conn.execute(
        """
        INSERT INTO core.refunds (run_id, shop_id, order_id, amount_cents, idempotency_key, status)
        SELECT id, shop_id, order_id, %s, 'refund:' || id, %s FROM core.runs
        """,
        (amount, status),
    )


def test_the_ledger_refuses_what_the_policy_gate_should_have(lease, admin):
    """Skip the gate and write to the ledger directly, as a buggy worker might."""
    with pytest.raises(CheckViolation, match="never_over_refund"), lease.txn(60) as conn:
        record(conn, lease, 3001)
    with pytest.raises(CheckViolation), lease.txn(60) as conn:
        record(conn, lease, 100, "SENDING")
    with pytest.raises(RaiseException, match="cannot start as"), lease.txn(60) as conn:
        record(conn, lease, 100, "DECLINED")
    admin.execute("UPDATE core.orders SET paid_cents = 90000 WHERE id = (SELECT order_id FROM core.runs WHERE id = %s)", (lease.run_id,))
    with pytest.raises(RaiseException, match="needs approval"), lease.txn(60) as conn:
        record(conn, lease, 5001)
    with lease.txn(60) as conn:
        record(conn, lease, 100)
    with pytest.raises(RaiseException, match="cannot go from"), lease.txn(60) as conn:
        conn.execute("UPDATE core.refunds SET status = 'PAID', provider_ref = 'x'")
    with pytest.raises(psycopg.errors.UniqueViolation), lease.txn(60) as conn:
        record(conn, lease, 100)


def test_the_time_of_an_approval_is_the_databases(lease, admin):
    """One absurd time used to stop every worker and the referee, because both do sums with it."""
    with lease.txn(60) as conn:
        record(conn, lease, 100)
    age = "SELECT clock_timestamp() - approved_at < interval '10 seconds' AS fresh FROM core.refunds WHERE run_id = %s"
    assert admin.execute(age, (lease.run_id,)).fetchone()["fresh"]


def test_a_refund_cannot_take_the_key_of_another_run(lease):
    other = submit()
    with pytest.raises(CheckViolation, match="own_key"), lease.txn(60) as conn:
        conn.execute(
            """
            INSERT INTO core.refunds (run_id, shop_id, order_id, amount_cents, idempotency_key, status)
            SELECT id, shop_id, order_id, 1, %s, 'APPROVED' FROM core.runs
            """,
            (f"refund:{other}",),
        )


def test_a_refused_refund_reserves_nothing_in_the_other_shop(lease, admin):
    """The money used to be reserved before the row was, so a row that never came still blocked an order."""
    with lease.txn(60) as conn:
        record(conn, lease, 100)
    foreign = admin.execute("SELECT id FROM core.orders WHERE shop_id = 'moon' ORDER BY created_at DESC LIMIT 1").fetchone()["id"]
    with lease.txn(60) as conn:
        conn.execute(
            """
            INSERT INTO core.refunds (run_id, shop_id, order_id, amount_cents, idempotency_key, status)
            VALUES (%s, 'moon', %s, 3000, %s, 'AWAITING_APPROVAL') ON CONFLICT DO NOTHING
            """,
            (lease.run_id, foreign, f"refund:{lease.run_id}"),
        )
    assert admin.execute("SELECT reserved_cents FROM core.orders WHERE id = %s", (foreign,)).fetchone()["reserved_cents"] == 0


def test_a_run_that_has_ended_stays_ended(lease):
    with lease.txn(60) as conn:
        conn.execute("UPDATE core.runs SET status = 'DECLINED'")
    with pytest.raises(RaiseException, match="has ended"), psycopg.connect(dsn("api")) as conn:
        conn.execute("UPDATE core.runs SET status = 'QUEUED' WHERE id = %s", (lease.run_id,))


def test_an_old_lease_number_is_worthless(lease, admin):
    admin.execute("UPDATE core.runs SET lease_expires_at = now() WHERE id = %s", (lease.run_id,))
    with psycopg.connect(dsn("worker"), autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        assert claim(conn, "thief", 60).run_id == lease.run_id
    with pytest.raises(LeaseLost), lease.txn(60):
        pass

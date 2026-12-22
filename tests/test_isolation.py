"""What the database refuses to do, whatever the agent's code tries."""

import psycopg
import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege, RaiseException

from engine.lease import LeaseLost, claim
from tests.conftest import dsn, submit

TABLES = ["shops", "orders", "runs", "refunds", "approvals", "model_calls", "events", "messages"]


@pytest.fixture
def lease(admin):
    """A lease on a fresh Sunny Socks run, with Moon Mugs data to be tempted by."""
    admin.execute("UPDATE core.runs SET status = 'DECLINED' WHERE status IN ('QUEUED', 'RUNNING')")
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
    "SELECT * FROM provider.payouts",
    "SELECT * FROM chaos.kill_plans",
    "SELECT * FROM referee.breaks",
])
def test_the_worker_may_not(statement, lease):
    with pytest.raises(InsufficientPrivilege), lease.txn(60) as conn:
        conn.execute(statement)


def record(conn, lease, amount, status="APPROVED"):
    conn.execute(
        """
        INSERT INTO core.refunds (run_id, shop_id, order_id, amount_cents, idempotency_key, status, approved_at)
        SELECT id, shop_id, order_id, %s, id, %s, clock_timestamp() FROM core.runs
        """,
        (amount, status),
    )


def test_the_ledger_refuses_what_the_policy_gate_should_have(lease, admin):
    """Skip the gate and write to the ledger directly, as a buggy worker might."""
    with pytest.raises(CheckViolation, match="never_over_refund"), lease.txn(60) as conn:
        record(conn, lease, 3001)
    with pytest.raises(RaiseException, match="cannot start as"), lease.txn(60) as conn:
        record(conn, lease, 100, "SENDING")
    admin.execute("UPDATE core.orders SET paid_cents = 90000 WHERE id = (SELECT order_id FROM core.runs WHERE id = %s)", (lease.run_id,))
    with pytest.raises(RaiseException, match="needs approval"), lease.txn(60) as conn:
        record(conn, lease, 5001)
    with lease.txn(60) as conn:
        record(conn, lease, 100)
    with pytest.raises(RaiseException, match="cannot go from"), lease.txn(60) as conn:
        conn.execute("UPDATE core.refunds SET status = 'PAID', provider_ref = 'x'")
    with pytest.raises(psycopg.errors.UniqueViolation), lease.txn(60) as conn:
        record(conn, lease, 100)


def test_an_old_lease_number_is_worthless(lease, admin):
    admin.execute("UPDATE core.runs SET lease_expires_at = now() WHERE id = %s", (lease.run_id,))
    with psycopg.connect(dsn("worker"), autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        assert claim(conn, "thief", 60).run_id == lease.run_id
    with pytest.raises(LeaseLost), lease.txn(60):
        pass

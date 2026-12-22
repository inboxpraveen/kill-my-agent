"""postmortems/003-frozen-worker.md"""

import time

import psycopg
import pytest
from psycopg.rows import dict_row

from api import app as api
from engine.lease import claim
from tests.conftest import dsn, submit


def test_a_worker_frozen_inside_a_transaction_does_not_lock_its_run(worker):
    run_id = submit()
    with psycopg.connect(dsn("worker"), autocommit=True, row_factory=dict_row) as conn:
        lease = claim(conn, "frozen", 1)
        assert lease.run_id == run_id
        with pytest.raises(psycopg.Error), lease.txn(1):
            deadline = time.monotonic() + 15
            while api.show_run(run_id)["status"] != "PAID" and time.monotonic() < deadline:
                worker.run_once()
                time.sleep(0.2)
            conn.execute("SELECT 1")  # it wakes up, and the database has moved on
    assert api.show_run(run_id)["status"] == "PAID"

"""Two workers, or two requests, that want the same thing at the same time."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent.config import Config
from agent.worker import Worker
from api import app as api
from chaos.supervisor import WorkerProcess
from engine.lease import claim
from tests.conftest import background, broken_rules, drain, of, serving, submit, wait_for


def run_until(process: WorkerProcess, run_id: str, point: str) -> None:
    """Let a worker run until it reaches a checkpoint, and leave it frozen there."""
    while (reached := process.next_checkpoint()) != (run_id, point):
        assert reached, "the worker died"
        process.go_on()


@pytest.mark.parametrize("point", ["after_model", "before_intent", "before_payment", "during_payment", "after_payment"])
def test_a_worker_that_wakes_up_late_cannot_write(point, worker):
    run_id = submit()
    sleeper = WorkerProcess()
    try:
        run_until(sleeper, run_id, point)
        while (run := wait_for(run_id, "RUNNING", "PAID"))["status"] != "PAID":
            worker.run_once()  # takes over once the sleeper's lease runs out
        events = len(run["trace"])

        sleeper.go_on()
        while sleeper.next_checkpoint() != ("-", "ready"):
            sleeper.go_on()
    finally:
        sleeper.kill()

    run = wait_for(run_id, "PAID")
    late = run["trace"][events:]
    assert all(step["source"] == "provider" for step in late), "the late worker wrote to the ledger"
    assert run["payouts"] == 1
    assert broken_rules(run_id) == set()


def test_workers_that_lost_their_supervisor_take_no_new_runs(provider, admin):
    connected = """
        SELECT count(*) AS workers FROM pg_stat_activity
        WHERE datname = current_database() AND usename = 'kma_worker'
        """
    with background("chaos.supervisor"):
        while admin.execute(connected).fetchone()["workers"] < 3:
            time.sleep(0.05)
        time.sleep(0.5)  # let them settle into waiting for work
    run_id = submit()
    time.sleep(1)
    assert of(api.show_run(run_id), "claimed") == []


def test_a_fresh_run_goes_before_one_that_keeps_losing_its_worker(worker, admin):
    crashing = submit()
    assert claim(worker.conn, "doomed", 0).run_id == crashing
    fresh = submit()
    assert claim(worker.conn, "doomed", 0).run_id == crashing, "losing a worker once must not cost its place"
    assert claim(worker.conn, "next", 60).run_id == fresh
    assert claim(worker.conn, "next", 60).run_id == crashing
    owner = "SELECT proowner::regrole::text AS name FROM pg_proc WHERE oid = 'core.claim_run'::regproc"
    assert admin.execute(owner).fetchone()["name"] == "kma_definer"


def test_not_found_can_mean_not_yet(provider):
    """The first request is still in flight when the next worker asks about it."""
    with serving("provider.app", KMA_PROVIDER_DELAY_BEFORE="4") as url:
        run_id = submit()
        process = WorkerProcess(env={"KMA_PROVIDER_URL": url})
        run_until(process, run_id, "during_payment")
        time.sleep(0.3)  # Windows throws away what the provider hasn't read yet when the sender dies
        process.kill()
        config = Config(**{**vars(Config.from_env()), "provider_url": url, "provider_timeout": 6})
        rescuer = Worker(config, "rescuer")
        while (run := wait_for(run_id, "RUNNING", "PAID"))["status"] != "PAID":
            rescuer.run_once()
        rescuer.conn.close()
    kinds = [step["kind"] for step in run["trace"] if step["source"] == "provider"]
    assert kinds == ["not_found", "paid", "repeat"]
    assert run["payouts"] == 1
    assert broken_rules(run_id) == set()


def in_parallel(run_ids: list[str], provider: str) -> list[dict]:
    def work(_):
        worker = Worker(Config.from_env(), "racer")
        drain(worker)
        worker.conn.close()

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(work, run_ids))
    return [wait_for(run_id, "PAID", "NEEDS_HUMAN", "AWAITING_APPROVAL") for run_id in run_ids]


def test_racing_refunds_cannot_exceed_the_order(provider):
    first = submit("Refund $20 please", paid_cents=3000)
    order_id = wait_for(first, "QUEUED")["order_id"]
    run_ids = [first] + [submit("Refund $20 please", order_id=order_id) for _ in range(5)]
    runs = in_parallel(run_ids, provider)
    assert sum(run["payouts"] for run in runs) == 1
    assert all(broken_rules(run_id) == set() for run_id in run_ids)


def test_a_large_refund_cannot_be_split_to_dodge_approval(provider):
    first = submit("Refund $30 please", paid_cents=20000)  # the limit is $50
    order_id = wait_for(first, "QUEUED")["order_id"]
    run_ids = [first] + [submit("Refund $30 please", order_id=order_id) for _ in range(4)]
    runs = in_parallel(run_ids, provider)
    assert sorted(run["status"] for run in runs) == ["AWAITING_APPROVAL"] * 4 + ["PAID"]
    assert all(broken_rules(run_id) == set() for run_id in run_ids)


def test_many_workers_never_share_a_run(provider):
    runs = in_parallel([submit() for _ in range(12)], provider)
    assert [run["payouts"] for run in runs] == [1] * 12
    assert all(len(of(run, "claimed")) == 1 for run in runs)

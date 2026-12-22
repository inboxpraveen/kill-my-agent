"""Rule 3 when nothing crashes but something is slow."""

import time

from api import app as api
from tests.conftest import broken_rules, drain, running_supervisor, submit, wait_for
from tests.test_bad_neighbours import fake_server, run_with


def set_limit(admin, run_id: str, seconds: int) -> None:
    admin.execute(
        "UPDATE core.runs SET time_limit = make_interval(secs => %s) WHERE id = %s", (seconds, run_id)
    )


def test_a_hung_model_cannot_hold_up_an_approved_refund(worker, admin):
    waiting = submit(paid_cents=9000)
    drain(worker)
    set_limit(admin, waiting, 6)
    asked = []

    def hang(*_):
        asked.append(True)
        time.sleep(15)
        return 500, "too late"

    with fake_server(hang) as url, running_supervisor(KMA_WORKERS="1", KMA_MODEL_URL=url):
        submit()
        while not asked:  # the only general worker is now stuck
            time.sleep(0.1)
        api.decide(waiting, api.Decision(approved=True))
        run = wait_for(waiting, "PAID", "NEEDS_HUMAN")
        assert broken_rules(waiting) == set()
        assert run["status"] == "PAID"


def test_a_slow_provider_is_given_up_on_in_time(provider, admin):
    def slow(method, body):
        if body:
            set_limit(admin, body["reference"], 10)
        time.sleep(2)
        return 500, "oops"

    with fake_server(slow) as url:
        run = run_with(provider_url=url, provider_timeout=3)
    assert run["status"] == "NEEDS_HUMAN"
    assert broken_rules(run["id"]) == set()

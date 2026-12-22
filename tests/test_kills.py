"""Real workers, really killed, at every step."""

import pytest

from agent.checkpoints import CHECKPOINTS
from api import app as api
from tests.conftest import broken_rules, running_supervisor, submit, wait_for

PAYING = ["before_payment", "during_payment", "after_payment"]


@pytest.fixture(scope="module", autouse=True)
def supervisor(provider):
    with running_supervisor():
        yield


@pytest.mark.parametrize("point", CHECKPOINTS)
def test_one_kill_anywhere_still_pays_once(point):
    run_id = submit(kill_at=[point])
    run = wait_for(run_id, "PAID", kills=1)
    assert run["payouts"] == 1
    assert broken_rules(run_id) == set()


@pytest.mark.parametrize("first", PAYING)
@pytest.mark.parametrize("second", PAYING)
def test_the_recovery_can_be_killed_too(first, second):
    run_id = submit(kill_at=[first, second])
    # The second point may never be reached, since a lookup can settle it without paying again.
    run = wait_for(run_id, "PAID", kills=1)
    assert run["payouts"] == 1
    assert broken_rules(run_id) == set()


@pytest.mark.parametrize("point", PAYING)
def test_kill_after_a_person_approves(point):
    run_id = submit(paid_cents=9000, kill_at=[point])
    assert wait_for(run_id, "AWAITING_APPROVAL")["payouts"] == 0
    api.decide(run_id, api.Decision(approved=True))
    run = wait_for(run_id, "PAID", kills=1)
    assert run["payouts"] == 1
    assert broken_rules(run_id) == set()


@pytest.mark.parametrize("point", ["claimed", "after_payment"])
def test_a_worker_that_always_dies_ends_with_a_person(point):
    run_id = submit(kill_at=[point] * 20)
    run = wait_for(run_id, "NEEDS_HUMAN", kills=5)
    assert run["payouts"] == (1 if point == "after_payment" else 0)
    assert broken_rules(run_id) == set()


def test_one_kill_at_every_step_of_the_same_run():
    run_id = submit(kill_at=list(CHECKPOINTS))
    run = wait_for(run_id, "PAID", "NEEDS_HUMAN", kills=5)
    assert run["payouts"] <= 1
    assert broken_rules(run_id) == set()

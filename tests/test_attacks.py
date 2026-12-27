"""Clones, jobs that are handed out twice, and a provider that lies. Real workers, real supervisor."""

import time

import psycopg
import pytest

from agent.checkpoints import CHECKPOINTS
from agent.payments import PaymentProvider
from api import app as api
from chaos.liar import LIES, Liar
from tests.conftest import broken_rules, drain, dsn, of, running_supervisor, submit, wait_for
from tests.test_bad_neighbours import run_with

PAYING = ["before_payment", "during_payment", "after_payment"]


@pytest.fixture(scope="module", autouse=True)
def supervisor(provider):
    with running_supervisor():
        yield


def paid_once(run_id: str, **options) -> dict:
    run = wait_for(run_id, "PAID", **options)
    assert run["payouts"] == 1
    assert broken_rules(run_id) == set()
    return run


def wait_for_step(run_id: str, kind: str, times: int = 1) -> dict:
    deadline = time.monotonic() + 15
    while len(of(run := api.show_run(run_id), kind)) < times:
        assert time.monotonic() < deadline, f"no {kind} in {[step['kind'] for step in run['trace']]}"
        time.sleep(0.1)
    return run


@pytest.mark.parametrize("point", CHECKPOINTS)
def test_only_one_of_two_identical_workers_gets_anywhere(point):
    run_id = submit(clone_at=[point])
    paid_once(run_id)
    run = wait_for_step(run_id, "dropped")
    assert len(of(run, "cloned")) == 1 and run["unused_attacks"] == 0
    assert len(of(run, "tool_result")) == 2, "a step was done twice"
    assert len(of(run, "told")) == 1


@pytest.mark.parametrize("point", PAYING)
def test_the_original_dies_and_its_clone_carries_on(point):
    run = paid_once(submit(clone_at=[point], kill_at=[point]), kills=1)
    assert len(of(run, "cloned")) == 1


@pytest.mark.parametrize("point", PAYING)
def test_clones_of_clones_that_are_killed_as_well(point):
    paid_once(submit(clone_at=[point] * 3, kill_at=[point] * 2), kills=1)


def test_more_clones_than_there_is_room_for():
    run_ids = [submit(clone_at=["before_payment", "during_payment", "after_payment"]) for _ in range(6)]
    for run_id in run_ids:
        paid_once(run_id, seconds=60)


@pytest.mark.parametrize("point", CHECKPOINTS)
def test_a_job_that_is_handed_out_twice_is_done_once(point):
    run_id = submit(replay_at=[point])
    paid_once(run_id)
    if point == "after_save":
        assert of(wait_for_step(run_id, "delivered_again"), "delivered_again")[0]["status"] == "PAID"
    else:
        run = wait_for_step(run_id, "dropped")
        assert len(of(run, "claimed")) == 2
        assert len(of(run, "tool_result")) == 2, "a step was done twice"


def test_everything_at_once():
    run_id = submit(
        kill_at=["after_model", "during_payment"], clone_at=["before_intent", "before_payment"],
        replay_at=["claimed", "after_save"], lies=["lost_answer", "denial", "forged_receipt"],
    )
    run = wait_for(run_id, "PAID", "NEEDS_HUMAN", seconds=60)
    assert run["payouts"] <= 1
    assert broken_rules(run_id) == set()


@pytest.mark.parametrize("lie", LIES)
def test_no_lie_makes_it_pay_twice_or_believe_it_paid(lie):
    run = paid_once(submit(lies=[lie]))
    assert of(run, "lied") == [{"lie": lie}]


@pytest.mark.parametrize("lie", LIES)
@pytest.mark.parametrize("point", PAYING)
def test_no_lie_works_on_the_worker_that_takes_over_either(point, lie):
    """If the first one died before it paid, the lie is about a payment nobody has heard of."""
    paid_once(submit(kill_at=[point], lies=["lost_answer", lie] if point == "after_payment" else [lie]))


@pytest.mark.parametrize("lie", ["lost_answer", "forged_receipt", "denial", "refusal", "old_answer"])
def test_a_provider_that_keeps_lying_is_asked_again_until_it_stops(lie):
    paid_once(submit(lies=[lie] * 5), seconds=60)


def test_an_agent_that_believes_every_answer_can_be_robbed(provider, monkeypatch):
    """If this ever stops breaking rules, the signature isn't what protects the real one."""
    lies = iter(["forged_receipt"])
    monkeypatch.setattr(PaymentProvider, "_is_genuine", lambda *_: True)
    run = run_with(provider_url=Liar(provider, lambda _: next(lies, None)).start())
    assert (run["status"], run["payouts"]) == ("PAID", 0)
    assert broken_rules(run["id"]) == {3, 7}


@pytest.mark.parametrize("approved, status", [(None, "AWAITING_APPROVAL"), (False, "DECLINED")])
def test_a_job_that_needs_no_worker_can_be_handed_out_again(worker, approved, status):
    run_id = submit(paid_cents=9000)
    wait_for(run_id, "AWAITING_APPROVAL")
    if approved is not None:
        api.decide(run_id, api.Decision(approved=approved))
    with psycopg.connect(dsn("chaos"), autocommit=True) as conn:
        assert conn.execute("SELECT core.redeliver(%s)", (run_id,)).fetchone()[0] is None
    assert of(wait_for_step(run_id, "delivered_again"), "delivered_again")[0]["status"] == status
    assert api.show_run(run_id)["status"] == status
    assert broken_rules(run_id) == set()
    if approved is None:  # and the approval still works afterwards
        api.decide(run_id, api.Decision(approved=True))
        paid_once(run_id)


BURN = [{"name": "lookup_order", "arguments": {"order_id": "x" * 1200}}] * 20


@pytest.mark.parametrize("attacks", [
    {}, {"kill_at": ["after_model"] * 4}, {"clone_at": ["before_model", "after_model", "after_model"]},
    {"replay_at": ["after_model"] * 3},
])
def test_no_attack_gets_a_run_past_its_budget(attacks):
    """Every lost answer stays charged, and two workers at once would both like to ask."""
    run = wait_for(submit(script=BURN, **attacks), "NEEDS_HUMAN", seconds=60)
    assert 10_000 < run["tokens"] <= run["token_budget"]
    assert broken_rules(run["id"]) == set()


def test_an_attack_that_never_got_its_chance_is_counted(worker):
    run = paid_once(submit(lies=["denial"] * 3, kill_at=["after_save"], clone_at=["after_save"]), kills=1)
    assert run["unused_attacks"] == 0 or len(of(run, "lied")) < 3
    declined = submit(script=[{"name": "decline_request", "arguments": {}}], lies=["denial"] * 2, kill_at=["after_save"])
    assert wait_for(declined, "DECLINED")["unused_attacks"] == 3
    drain(worker)
